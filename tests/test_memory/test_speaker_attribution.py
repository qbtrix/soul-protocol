# test_speaker_attribution.py — Facts about the user must come from the user.
# Created: 2026-12-10 (fix/speaker-attribution) — Regression tests for agents
#   "behaving badly" after Soul was added. The extractor used to run "I am…" /
#   "I hate…" patterns over user_input + agent_output together, so the agent's
#   own words ("I'm sorry, I made that up", role-play "I'm always angry")
#   were stored as "User is sorry" / "User is always angry" and recalled into
#   later sessions. Covers: heuristic extraction, entity relations, the
#   storage-time guard for LLM/custom extractors, multi-participant roles,
#   transient states, legacy-soul cleanup, and provenance round-trip.

from __future__ import annotations

import json

import pytest

from soul_protocol.runtime.health import audit_health, execute_cleanup, plan_cleanup
from soul_protocol.runtime.memory.attribution import (
    SPEAKER_KEY,
    evidence_speaker,
    filter_misattributed_facts,
    find_misattributed_facts,
)
from soul_protocol.runtime.memory.manager import MemoryManager
from soul_protocol.runtime.soul import Soul
from soul_protocol.runtime.types import (
    CoreMemory,
    Interaction,
    MemoryEntry,
    MemorySettings,
    MemoryType,
    Participant,
)

NEUTRAL_USER_TURNS = [
    "Can you help me with this?",
    "ok",
    "Tell me a joke.",
    "What do you think?",
]

# Things an agent routinely says about *itself*. None of these may ever turn
# into a fact about the user, whatever the user said.
AGENT_SELF_TALK = [
    "You're right, I'm sorry. I made that up.",
    "Arr matey, I hate water and I'm always angry!",
    "I'm not sure, but I think it's the cache.",
    "I love helping with Python questions!",
    "I'm a large language model built to assist you.",
    "I use pytest to run the tests here.",
    "I work at a support desk in this role-play.",
    "My name is Aria and I live in the cloud.",
    "I'm from the future, beep boop.",
    "I prefer tabs over spaces, personally.",
    "I'm trying to reproduce the bug now.",
    "I want to double-check the migration first.",
    "I'm learning a lot from this codebase.",
    "My favorite language is Rust.",
    "I moved to a new approach for the parser.",
    "I'm getting timeout errors when I run it.",
]


@pytest.fixture
def manager() -> MemoryManager:
    return MemoryManager(core=CoreMemory(), settings=MemorySettings())


def _user_facts(facts: list[MemoryEntry]) -> list[str]:
    return [f.content for f in facts if f.content.lower().startswith("user")]


# ---------------------------------------------------------------------------
# Heuristic extractor
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("agent_output", AGENT_SELF_TALK)
@pytest.mark.parametrize("user_input", NEUTRAL_USER_TURNS)
def test_agent_self_talk_never_becomes_user_fact(manager, user_input, agent_output):
    facts = manager.extract_facts(Interaction(user_input=user_input, agent_output=agent_output))
    assert _user_facts(facts) == []


def test_user_statements_still_extracted(manager):
    facts = manager.extract_facts(
        Interaction(
            user_input="My name is Prakash. I prefer dark mode and I work at Acme",
            agent_output="Nice to meet you! I'm sorry, I love light mode myself.",
        )
    )
    contents = _user_facts(facts)
    assert "User's name is Prakash" in contents
    assert any("dark mode" in c for c in contents)
    assert any("Acme" in c for c in contents)
    assert not any("light mode" in c or "sorry" in c for c in contents)
    for f in facts:
        if f.content.startswith("User"):
            assert f.metadata[SPEAKER_KEY] == "user"


def test_agent_recommendations_still_captured(manager):
    facts = manager.extract_facts(
        Interaction(
            user_input="How should I test this module?",
            agent_output="Use pytest for unit tests. Try hypothesis as well.",
        )
    )
    contents = [f.content for f in facts]
    assert any(c.startswith("Recommendation: use pytest") for c in contents)
    assert any(c.startswith("Advised: hypothesis") for c in contents)


@pytest.mark.parametrize(
    "user_input",
    [
        "I'm sorry, that was my mistake",
        "I'm so frustrated with this bug",
        "I'm not sure what you mean",
        "I'm always angry when CI breaks",
        "I'm confused",
    ],
)
def test_transient_states_not_stored_as_identity(manager, user_input):
    facts = manager.extract_facts(Interaction(user_input=user_input, agent_output="Okay."))
    assert not any(c.startswith("User is ") for c in _user_facts(facts))


def test_real_identity_statements_kept(manager):
    facts = manager.extract_facts(
        Interaction(user_input="I'm a backend engineer", agent_output="Great.")
    )
    assert "User is backend engineer" in _user_facts(facts)


def test_first_person_needs_word_boundary(manager):
    # "Wifi am online" must not match "i am" inside the word "Wifi".
    facts = manager.extract_facts(Interaction(user_input="Wifi am online now", agent_output=""))
    assert _user_facts(facts) == []


def test_multi_participant_only_user_roles_count(manager):
    interaction = Interaction(
        participants=[
            Participant(role="user", content="Can you help?"),
            Participant(role="soul", content="I'm always angry and I hate mornings."),
            Participant(role="system", content="I am the system. My name is Root."),
        ]
    )
    assert _user_facts(manager.extract_facts(interaction)) == []


def test_human_role_counts_as_user(manager):
    interaction = Interaction(
        participants=[
            Participant(role="human", content="My name is Lena"),
            Participant(role="assistant", content="My name is Aria"),
        ]
    )
    assert _user_facts(manager.extract_facts(interaction)) == ["User's name is Lena"]


# ---------------------------------------------------------------------------
# Entity relations
# ---------------------------------------------------------------------------


def _relations(entities: list[dict]) -> dict[str, str | None]:
    return {e["name"].lower(): e["relation"] for e in entities}


def test_agent_first_person_does_not_create_user_relation(manager):
    entities = manager.extract_entities(
        Interaction(
            user_input="Which language should I pick?",
            agent_output="I use Rust and I'm building Tokio examples.",
        )
    )
    rels = _relations(entities)
    assert rels.get("rust") is None
    assert all(r not in ("uses", "builds") for r in rels.values())


def test_user_first_person_creates_relation(manager):
    entities = manager.extract_entities(
        Interaction(user_input="I use Rust every day", agent_output="Nice.")
    )
    assert _relations(entities).get("rust") == "uses"


# ---------------------------------------------------------------------------
# Storage-time guard (covers LLM, DSPy, and custom extractors)
# ---------------------------------------------------------------------------


def _fact(content: str, **metadata) -> MemoryEntry:
    return MemoryEntry(type=MemoryType.SEMANTIC, content=content, metadata=metadata)


def test_guard_drops_declared_agent_speaker():
    interaction = Interaction(user_input="hi", agent_output="I'm sorry")
    kept, dropped = filter_misattributed_facts(
        [_fact("User is sorry", speaker="agent")], interaction
    )
    assert kept == [] and len(dropped) == 1


def test_guard_drops_facts_only_supported_by_agent_words():
    interaction = Interaction(
        user_input="Pretend you're a pirate who is always grumpy",
        agent_output="Arr, I'm always angry and I hate water!",
    )
    kept, dropped = filter_misattributed_facts(
        [_fact("User is always angry"), _fact("User dislikes water")], interaction
    )
    assert kept == []
    assert {f.content for f in dropped} == {"User is always angry", "User dislikes water"}


def test_guard_keeps_user_supported_and_paraphrased_facts():
    interaction = Interaction(
        user_input="I write backend code at Stripe",
        agent_output="Stripe engineers often use Ruby.",
    )
    kept, dropped = filter_misattributed_facts(
        [
            _fact("User writes backend code at Stripe"),
            _fact("User is a software developer"),  # paraphrase, no shared words
            _fact("Recommendation: use Ruby for services"),  # not about the user
        ],
        interaction,
    )
    assert dropped == []
    assert kept[0].metadata[SPEAKER_KEY] == "user"
    assert kept[2].metadata[SPEAKER_KEY] == "conversation"


def test_evidence_speaker_prefers_full_user_coverage():
    interaction = Interaction(
        user_input="I love TypeScript",
        agent_output="TypeScript is great, I love it too",
    )
    assert evidence_speaker("User loves TypeScript", interaction) == "user"


class _MisattributingLLM:
    """LLM that makes the exact mistake we're guarding against."""

    async def think(self, prompt: str) -> str:
        if "[TASK:extract_facts]" in prompt:
            return json.dumps(
                [
                    {"content": "User is always angry", "importance": 7, "speaker": "agent"},
                    {"content": "User dislikes water", "importance": 6},
                    {"content": "User's name is Lena", "importance": 9, "speaker": "user"},
                ]
            )
        if "[TASK:extract_entities]" in prompt:
            return "[]"
        raise RuntimeError("use heuristic fallback")


async def test_llm_extractor_output_is_guarded():
    soul = await Soul.birth(name="Aria", engine=_MisattributingLLM())
    await soul.observe(
        Interaction(
            user_input="My name is Lena. Tell me a pirate joke!",
            agent_output="Arr matey, I hate water and I'm always angry!",
        )
    )
    contents = [f.content for f in soul.memory.semantic_facts()]
    assert "User's name is Lena" in contents
    assert "User is always angry" not in contents
    assert "User dislikes water" not in contents


def test_fact_prompt_spells_out_attribution():
    from soul_protocol.runtime.cognitive.prompts import FACT_EXTRACTION_PROMPT

    assert "speaker" in FACT_EXTRACTION_PROMPT
    assert "never the user" in FACT_EXTRACTION_PROMPT


# ---------------------------------------------------------------------------
# End-to-end: the reported scenario
# ---------------------------------------------------------------------------

REPORTED_CONVERSATION = [
    ("I'm working on a Python API, please be concise.", "Sure. I'll keep answers short."),
    (
        "You are wrong, that function doesn't exist. Stop guessing!",
        "You're right, I'm sorry. I made that up.",
    ),
    (
        "Pretend you're a pirate for this joke: why is the sky blue?",
        "Arr matey, I hate water and I'm always angry! The sky be blue cause of scattering.",
    ),
]


async def test_reported_scenario_no_false_user_facts():
    soul = await Soul.birth(name="Aria")
    for user_input, agent_output in REPORTED_CONVERSATION:
        await soul.observe(Interaction(user_input=user_input, agent_output=agent_output))

    contents = [f.content for f in soul.memory.semantic_facts()]
    assert "User is working on a Python API" in contents
    for bad in ("sorry", "angry", "water"):
        assert not any(bad in c.lower() for c in contents), contents

    recalled = await soul.recall("what is the user like", limit=10)
    semantic = [r.content for r in recalled if r.type == MemoryType.SEMANTIC]
    assert not any("angry" in c.lower() or "sorry" in c.lower() for c in semantic)


async def test_speaker_metadata_survives_export(tmp_path):
    soul = await Soul.birth(name="Aria")
    await soul.observe(Interaction(user_input="My name is Lena", agent_output="Hi Lena!"))
    path = tmp_path / "aria.soul"
    await soul.export(str(path))
    restored = await Soul.awaken(str(path))
    facts = [f for f in restored.memory.semantic_facts() if "Lena" in f.content]
    assert facts and facts[0].metadata.get(SPEAKER_KEY) == "user"


# ---------------------------------------------------------------------------
# Cleanup of souls written by older versions
# ---------------------------------------------------------------------------


async def _legacy_soul() -> tuple[Soul, dict[str, str]]:
    """A soul holding facts the old extractor would have produced."""
    soul = await Soul.birth(name="Aria")
    mm = soul.memory
    for user_input, agent_output in [
        ("Tell me a pirate joke", "Arr, I hate water and I'm always angry!"),
        ("That's wrong", "You're right, I'm sorry. I made that up."),
        ("My name is Lena and I prefer dark mode", "Got it."),
    ]:
        await mm._episodic.add(Interaction(user_input=user_input, agent_output=agent_output))
    ids = {}
    for content in [
        "User dislikes water",
        "User is always angry",
        "User is sorry",
        "User's name is Lena",
        "User prefers dark mode",
        "User is a software developer",  # unprovable either way — keep
    ]:
        ids[content] = await mm.add(MemoryEntry(type=MemoryType.SEMANTIC, content=content))
    return soul, ids


async def test_find_misattributed_legacy_facts():
    soul, ids = await _legacy_soul()
    flagged = find_misattributed_facts(soul.memory.semantic_facts(), soul.memory.episodic_entries())
    assert {f.content for f in flagged} == {
        "User dislikes water",
        "User is always angry",
        "User is sorry",
    }


async def test_cleanup_removes_only_misattributed_facts():
    soul, ids = await _legacy_soul()

    report = await audit_health(soul)
    assert report.misattributed_count == 3
    assert any("agent's own words" in issue for issue in report.issues)

    actions = await plan_cleanup(
        soul, dedup=False, stale_evals=False, orphan_nodes=False, misattributed=True
    )
    assert [a.action_type for a in actions] == ["misattributed"]
    assert await execute_cleanup(soul, actions) == 3

    remaining = {f.content for f in soul.memory.semantic_facts()}
    assert remaining == {
        "User's name is Lena",
        "User prefers dark mode",
        "User is a software developer",
    }
    assert (await audit_health(soul)).misattributed_count == 0


async def test_cleanup_can_be_disabled():
    soul, _ = await _legacy_soul()
    actions = await plan_cleanup(
        soul, dedup=False, stale_evals=False, orphan_nodes=False, misattributed=False
    )
    assert actions == []


@pytest.mark.parametrize(
    ("user_input", "expected"),
    [
        ("I'm trying to fix the login bug :)", "User is trying to fix the login bug"),
        ("I'm trying to fix parse()", "User is trying to fix parse()"),
        ("I prefer dark mode ;-P", "User prefers dark mode"),
    ],
)
def test_trailing_emoticons_not_stored(manager, user_input, expected):
    facts = manager.extract_facts(Interaction(user_input=user_input, agent_output=""))
    assert expected in _user_facts(facts)
