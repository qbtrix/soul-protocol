# memory/attribution.py — Speaker attribution for extracted facts.
# Created: 2026-12-10 — Fixes agents "behaving badly" after Soul was added.
#   The heuristic extractor ran first-person patterns ("I am…", "I hate…")
#   over user_input + agent_output glued together, so the agent's own words
#   ("I'm sorry, I made that up", role-play like "I'm always angry") were
#   stored as "User is sorry" / "User is always angry" and recalled into the
#   agent's context on later sessions. This module is the single place that
#   decides who said what:
#     - user_text() / non_user_text() split an Interaction by participant role
#     - is_user_fact() recognises facts whose subject is the user
#     - filter_misattributed_facts() is the storage-time guard that every
#       extraction path (heuristic, LLM, DSPy, custom engines) passes through
#       in MemoryManager.observe(), so a fact about the user can only be
#       stored when the evidence for it came from the user's own turn.
#     - find_misattributed_facts() audits facts already stored in older souls.

from __future__ import annotations

import logging
import re
from collections.abc import Iterable

from soul_protocol.runtime.types import Interaction, MemoryEntry

logger = logging.getLogger(__name__)

# Metadata key stamped on every stored fact so provenance survives export.
SPEAKER_KEY = "speaker"
SPEAKER_USER = "user"
SPEAKER_AGENT = "agent"
SPEAKER_CONVERSATION = "conversation"

# Participant roles that speak *as the user*. Roles are free-form strings
# (see Participant), so everything not in this set — agent, soul, assistant,
# system, observer, tool, … — counts as "not the user".
USER_ROLES: frozenset[str] = frozenset({"user", "human"})

# Facts whose grammatical subject is the user: "User is…", "User's name…",
# "The user prefers…".
_USER_SUBJECT_RE = re.compile(r"^\s*(?:the\s+)?user(?:'s|s'|s)?\b", re.IGNORECASE)

# Words that come from fact templates ("User prefers X", "User is trying to X")
# or are too generic to count as evidence of who said something.
_NON_EVIDENCE_WORDS: frozenset[str] = frozenset(
    {
        # template scaffolding
        "user", "users", "name", "named", "favorite", "favourite",
        "is", "are", "was", "were", "be", "been", "am",
        "prefers", "prefer", "likes", "like", "loves", "love",
        "dislikes", "dislike", "hates", "hate",
        "uses", "use", "using", "works", "work", "working",
        "lives", "live", "living", "from", "at", "for", "in", "on", "to",
        "building", "build", "learning", "learn", "trying", "try",
        "wants", "want", "needs", "need", "asked", "ask", "about",
        "encountered", "error", "errors", "has", "have", "had",
        # function words
        "a", "an", "the", "and", "or", "of", "with", "as", "by", "it", "its",
        "i", "im", "me", "my", "you", "your", "we", "our", "they", "their",
        "he", "she", "his", "her", "this", "that", "these", "those",
        "who", "which", "what", "when", "does", "do", "did",
        "not", "no", "so", "very", "really", "just", "also", "s", "t",
    }
)  # fmt: skip


def _norm(token: str) -> str:
    """Cheap plural folding so 'tests' and 'test' count as the same word."""
    if len(token) > 3 and token.endswith("s") and not token.endswith("ss"):
        return token[:-1]
    return token


def _evidence_tokens(text: str) -> set[str]:
    words = re.findall(r"[a-z0-9]+", text.lower())
    return {_norm(w) for w in words if w not in _NON_EVIDENCE_WORDS and len(w) > 1}


def user_text(interaction: Interaction) -> str:
    """Everything the user said in this interaction (all user-role turns)."""
    return "\n".join(p.content for p in interaction.participants if p.role.lower() in USER_ROLES)


def non_user_text(interaction: Interaction) -> str:
    """Everything said by anyone other than the user (agent, soul, system…)."""
    return "\n".join(
        p.content for p in interaction.participants if p.role.lower() not in USER_ROLES
    )


def is_user_fact(content: str) -> bool:
    """True when the fact's subject is the user ("User is…", "User's name…")."""
    return bool(_USER_SUBJECT_RE.match(content))


def _coverage(tokens: set[str], text: str) -> float:
    if not tokens:
        return 0.0
    return len(tokens & _evidence_tokens(text)) / len(tokens)


def evidence_speaker(content: str, interaction: Interaction) -> str | None:
    """Which side of the conversation the fact's content words came from.

    Compares *coverage* — the share of the fact's content words found in the
    user's turns vs. in everyone else's turns. Returns ``"agent"`` only when
    non-user turns explain the fact strictly better and the user's turns
    don't fully contain it, ``"user"`` when the user's turns explain it at
    least as well, and ``None`` when the fact shares no content words with
    either side (a pure paraphrase — nothing to judge on).

    Coverage rather than "any shared word" matters for role-play: the user
    asking "pretend you're always grumpy" shares the word "always" with the
    agent's "I'm always angry", but the user never said "angry".
    """
    tokens = _evidence_tokens(content)
    if not tokens:
        return None
    user_cov = _coverage(tokens, user_text(interaction))
    other_cov = _coverage(tokens, non_user_text(interaction))
    if user_cov == 0.0 and other_cov == 0.0:
        return None
    if other_cov > user_cov and user_cov < 1.0:
        return SPEAKER_AGENT
    return SPEAKER_USER


def filter_misattributed_facts(
    facts: Iterable[MemoryEntry],
    interaction: Interaction,
) -> tuple[list[MemoryEntry], list[MemoryEntry]]:
    """Drop facts about the user that the user never said.

    A fact whose subject is the user is rejected when either:
      1. the extractor declared it came from a non-user speaker
         (``metadata["speaker"]`` is set and is not ``"user"``), or
      2. its content words appear only in non-user turns — e.g. the agent
         said "I'm always angry" during role-play and an extractor turned
         that into "User is always angry".

    Facts not about the user (recommendations, comparisons, general
    knowledge) pass through. Every kept fact gets ``metadata["speaker"]``
    stamped so provenance survives export and can be audited later.

    Returns:
        ``(kept, dropped)``
    """
    kept: list[MemoryEntry] = []
    dropped: list[MemoryEntry] = []
    has_other_speakers = bool(non_user_text(interaction).strip())

    for fact in facts:
        if not is_user_fact(fact.content):
            fact.metadata.setdefault(SPEAKER_KEY, SPEAKER_CONVERSATION)
            kept.append(fact)
            continue

        declared = fact.metadata.get(SPEAKER_KEY)
        if declared is not None and str(declared).lower() not in USER_ROLES:
            dropped.append(fact)
            continue

        if has_other_speakers and evidence_speaker(fact.content, interaction) == SPEAKER_AGENT:
            dropped.append(fact)
            continue

        fact.metadata[SPEAKER_KEY] = SPEAKER_USER
        kept.append(fact)

    for fact in dropped:
        logger.debug("Dropped misattributed user fact: %r", fact.content)
    return kept, dropped


# ---------------------------------------------------------------------------
# Audit of facts already stored by older versions
# ---------------------------------------------------------------------------

_EPISODE_RE = re.compile(r"^User:\s?(?P<user>.*?)\nAgent:\s?(?P<agent>.*)\Z", re.DOTALL)


def parse_episode(content: str) -> Interaction | None:
    """Rebuild an Interaction from a stored "User: …\\nAgent: …" episode."""
    m = _EPISODE_RE.match(content)
    if not m:
        return None
    return Interaction(user_input=m.group("user"), agent_output=m.group("agent"))


def find_misattributed_facts(
    semantic_facts: Iterable[MemoryEntry],
    episodic_entries: Iterable[MemoryEntry],
) -> list[MemoryEntry]:
    """Find stored user-facts that were taken from the agent's words.

    Older versions (before speaker attribution) stored facts with no speaker
    metadata, so provenance is re-derived from episodic history. The legacy
    heuristic extractor copied phrases verbatim, so a genuine user-fact has
    every content word inside a single user turn. A legacy user-fact is
    flagged when no user turn contains all of its content words but some
    agent turn does.

    Facts stamped with a non-user speaker are flagged; facts stamped
    ``speaker=user`` by the new pipeline are trusted. Facts that no single
    turn fully explains (e.g. LLM paraphrases) are left alone — we only
    remove what we can attribute with confidence.
    """
    user_turns: list[set[str]] = []
    agent_turns: list[set[str]] = []
    for entry in episodic_entries:
        interaction = parse_episode(entry.content)
        if interaction is None:
            continue
        user_turns.append(_evidence_tokens(user_text(interaction)))
        agent_turns.append(_evidence_tokens(non_user_text(interaction)))

    flagged: list[MemoryEntry] = []
    for fact in semantic_facts:
        if not is_user_fact(fact.content):
            continue
        speaker = fact.metadata.get(SPEAKER_KEY)
        if speaker is not None:
            if str(speaker).lower() not in USER_ROLES:
                flagged.append(fact)
            continue
        tokens = _evidence_tokens(fact.content)
        if not tokens:
            continue
        said_by_user = any(tokens <= turn for turn in user_turns)
        said_by_agent = any(tokens <= turn for turn in agent_turns)
        if said_by_agent and not said_by_user:
            flagged.append(fact)
    return flagged
