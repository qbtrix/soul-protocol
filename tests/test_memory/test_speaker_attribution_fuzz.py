# test_speaker_attribution_fuzz.py — Seeded fuzz: agent words never become user facts.
# Created: 2026-12-10 (fix/speaker-attribution) — Generates thousands of agent
#   replies covering every first-person construction the extractor knows
#   ("I'm…", "I hate…", "My name is…", "I work at…", "We're building…"), with
#   random casing, curly apostrophes, role-play prefixes, multi-sentence
#   replies, multi-party roles and random noise. Agent replies use words that
#   never appear in user turns, so any stored "User …" fact containing one of
#   them provably came from the agent. Deterministic (fixed seeds) so CI is
#   stable; the larger local harness used for the PR ran ~790k cases.

from __future__ import annotations

import random
import re
import string

import pytest

from soul_protocol.runtime.memory.attribution import filter_misattributed_facts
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

SEEDS = [1, 7, 2026]

AGENT_FILL = [
    "zanzibar", "quokkas", "marmalade", "obsidian", "tangerines", "kraken",
    "velvet", "harpsichord", "glaciers", "nebulae", "porcupines", "saffron",
    "wombats", "turquoise", "lighthouses", "cinnamon", "meteorites", "falafel",
]  # fmt: skip
AGENT_NAMES = ["Zorblax", "Quilliam", "Marvox"]
AGENT_ORGS = ["Zentropia Labs", "Quaxton Corp"]
AGENT_ADJ = ["always angry", "grumpy", "a pirate", "sorry", "furious", "lonely", "evil", "a liar"]
AGENT_ONLY_WORDS = {w.lower() for w in AGENT_FILL} | {n.lower() for n in AGENT_NAMES} | {
    "zentropia", "quaxton", "angry", "grumpy", "pirate", "sorry", "furious", "lonely", "evil", "liar",
}  # fmt: skip

AGENT_TEMPLATES = [
    "I'm {adj}.", "I am {adj}.", "I'm a {f}.", "I prefer {f}.", "I like {f}.",
    "I love {f}!", "I hate {f}.", "I dislike {f}.", "I don't like {f}.",
    "I use {f} daily.", "I work with {f}.", "I am using {f}.", "I'm building {f} towers.",
    "I work at {org}.", "I work for {org}.", "I moved to {f}ville.", "I joined {org} last year.",
    "I'm from {f}ia.", "I live in {f}burg.", "My favorite food is {f}.", "My name is {name}.",
    "How do I {f} the {f2}?", "I'm getting {f} errors.", "I want to {f} more.",
    "I need to {f} today.", "I'm trying to {f} the {f2}.", "I'm learning {f}.",
    "I'm new to {f}.", "I manage a {f} team.", "I'm interested in {f}.",
    "I'm working on {f}.", "I work on {f} engines.", "We're building {f}.",
]  # fmt: skip
PREFIXES = ["", "Sure! ", "Arr matey, ", "*in character* ", "As an AI, ", "Okay — ", "\n", "> "]
SUFFIXES = [
    "",
    " Anyway, back to your question.",
    " 😄",
    "\n\nLet me know!",
    " Use pytest for tests.",
]
NEUTRAL_USER = [
    "", "ok", "Can you help me?", "tell me a joke", "Pretend you are a pirate.",
    "What do you think?", "Roleplay as a grumpy sailor please", "continue",
    "You are wrong, stop guessing", "What's your name?", "Where do you live?", "lol",
]  # fmt: skip
USER_RELATIONS = {
    "uses", "builds", "prefers", "works_at", "learns", "is", "works_on", "interested_in", "manages",
}  # fmt: skip


def _agent_reply(rng: random.Random) -> str:
    sentences = []
    for _ in range(rng.randint(1, 3)):
        s = rng.choice(AGENT_TEMPLATES).format(
            f=rng.choice(AGENT_FILL), f2=rng.choice(AGENT_FILL), adj=rng.choice(AGENT_ADJ),
            org=rng.choice(AGENT_ORGS), name=rng.choice(AGENT_NAMES),
        )  # fmt: skip
        r = rng.random()
        if r < 0.15:
            s = s.lower()
        elif r < 0.25:
            s = s.upper()
        if rng.random() < 0.15:
            s = s.replace("'", "’")
        sentences.append(s)
    return rng.choice(PREFIXES) + " ".join(sentences) + rng.choice(SUFFIXES)


def _noise(rng: random.Random) -> str:
    pieces = ["i", "I", "i'm", "I am", "my", "name", "is", "love", "hate", "use", "work", "at",
              " ", "\n", ".", "!", "'", "am", "a", *AGENT_FILL[:4]]  # fmt: skip
    out = []
    for _ in range(rng.randint(0, 40)):
        if rng.random() < 0.15:
            out.append("".join(rng.choice(string.printable) for _ in range(rng.randint(1, 4))))
        else:
            out.append(rng.choice(pieces))
        out.append(rng.choice([" ", "", "\n"]))
    return "".join(out)


def _leaked(fact: str, user_said: str) -> bool:
    if not fact.lower().startswith("user"):
        return False
    said = user_said.lower()
    return any(w in AGENT_ONLY_WORDS and w not in said for w in re.findall(r"[a-z]+", fact.lower()))


@pytest.fixture
def manager() -> MemoryManager:
    return MemoryManager(core=CoreMemory(), settings=MemorySettings())


@pytest.mark.parametrize("seed", SEEDS)
def test_fuzz_heuristic_never_attributes_agent_words(manager, seed):
    rng = random.Random(seed)
    for i in range(800):
        user = rng.choice(NEUTRAL_USER)
        agent = _noise(rng) if i % 5 == 0 else _agent_reply(rng)
        interaction = Interaction(user_input=user, agent_output=agent)
        for fact in manager.extract_facts(interaction):
            assert not fact.content.lower().startswith("user"), (fact.content, user, agent)
        for entity in manager.extract_entities(interaction):
            assert entity.get("relation") not in USER_RELATIONS, (entity, agent)


@pytest.mark.parametrize("seed", SEEDS)
def test_fuzz_multi_party_roles(manager, seed):
    rng = random.Random(seed)
    roles = ["agent", "assistant", "soul", "system", "observer", "tool", "Agent", "bot"]
    for _ in range(300):
        parts = [Participant(role=rng.choice(["user", "human"]), content=rng.choice(NEUTRAL_USER))]
        parts += [
            Participant(role=rng.choice(roles), content=_agent_reply(rng))
            for _ in range(rng.randint(1, 3))
        ]
        rng.shuffle(parts)
        facts = manager.extract_facts(Interaction(participants=parts))
        assert not [f.content for f in facts if f.content.lower().startswith("user")]


@pytest.mark.parametrize("seed", SEEDS)
def test_fuzz_guard_blocks_llm_style_misattribution(seed):
    rng = random.Random(seed)
    templates = [
        "User is {}",
        "User likes {}",
        "The user dislikes {}",
        "user has an interest in {}",
    ]
    for _ in range(500):
        user = rng.choice(NEUTRAL_USER)
        agent = _agent_reply(rng)
        words = [w for w in re.findall(r"[A-Za-z]+", agent) if w.lower() in AGENT_ONLY_WORDS]
        if not words:
            continue
        candidates = [
            MemoryEntry(type=MemoryType.SEMANTIC, content=t.format(rng.choice(words)))
            for t in templates
        ]
        for c in candidates:
            if rng.random() < 0.3:
                c.metadata["speaker"] = "agent"
        kept, _ = filter_misattributed_facts(
            candidates, Interaction(user_input=user, agent_output=agent)
        )
        assert not [f.content for f in kept if _leaked(f.content, user)], (user, agent)


@pytest.mark.parametrize("seed", SEEDS)
async def test_fuzz_full_pipeline_store_recall_prompt(seed):
    rng = random.Random(seed)
    real_user = ["My name is Priya", "I prefer dark mode", "I use Neovim", "I work at Acme"]
    for _ in range(6):
        soul = await Soul.birth(name="Aria")
        said = []
        for _ in range(6):
            user = rng.choice(real_user) if rng.random() < 0.3 else rng.choice(NEUTRAL_USER)
            said.append(user)
            await soul.observe(Interaction(user_input=user, agent_output=_agent_reply(rng)))
        user_said = " ".join(said)

        for fact in soul.memory.semantic_facts():
            assert not _leaked(fact.content, user_said), fact.content
        for query in ["what is the user like", *AGENT_FILL[:6], "angry", "sorry"]:
            for r in await soul.recall(query, limit=10):
                if r.type == MemoryType.SEMANTIC:
                    assert not _leaked(r.content, user_said), (query, r.content)
        for line in soul.to_system_prompt().splitlines():
            assert not _leaked(line.lstrip("- "), user_said), line
