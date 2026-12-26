"""What the evaluation reads, and the rules it must keep.

kb_snapshot.json   the knowledge base as production had it on a day: every active entry, word for word. It is what
                   snapshot.sql returns, saved unchanged; its fingerprint is checked, so an entry is corrected in
                   the knowledge base and the file refreshed, never edited here.
scripts/seed_faq.py   29 FAQ answers a script wrote straight into the search index on 4 May 2026. They are in no
                   table and on no admin screen, and production's search delivers them (26 Dec 2026: adding them
                   here took the engine's agreement with production from 41 to 49 of 62 messages). The search is
                   measured over both: `load_corpus()`. An entry's `origin` says which it is.
                   What is still missing is whatever scripts/auto_learn.py wrote: the site's pages, in chunks. Their
                   words are in no file; `run.py --engine qdrant --dump-index` reads them from the index itself.
questions.jsonl    messages asked of it, one JSON object a line, each saying which entries answer it:
                     source   chat      a random sample of the question-like messages clients wrote (read one by one)
                              prod_hit  what the client had written when production's search delivered an entry
                              written   two direct questions for each entry, written for this file
                     expect   titles of the entries that answer it (any one found is a hit); empty: no entry does
                     allow    titles that are about the same subject: delivering one is not counted against the
                              search, and not for it either
                     topic    what the message is about, to count what clients ask that no entry answers
                     prod_delivered   how many entries production's search delivered when a client wrote exactly
                              these words (pipeline_runs.kb_entries_used of the reply, since 17 Nov 2026, replies
                              whose intent is searched); absent: not known. It is what an engine is checked
                              against: one that searches as production does delivers as many.

`problems()` is the gate: the run refuses to start on a file that breaks a rule, and a test keeps both files clean.
What it cannot see is a person's name: the real messages were read before they were written here, and a new one
must be too.
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional

HERE = Path(__file__).resolve().parent
SNAPSHOT = HERE / "kb_snapshot.json"
QUESTIONS = HERE / "questions.jsonl"
SEED_FAQ = HERE.parent.parent / "scripts" / "seed_faq.py"
ORIGINS = ("kb", "seed_faq")        # kb: public.kb_entries, what the admin panel shows | seed_faq: in the index only

SOURCES = ("chat", "prod_hit", "written")
REAL_SOURCES = ("chat", "prod_hit")
TUNNELS = ("sales", "support")
OUR_DOMAIN = "buybusinessclass.com"          # the only e-mail addresses a KB entry may hold are ours
WRITTEN_PER_ENTRY = 2
TEXT_MAX = 240

_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")
_URL = re.compile(r"https?://|www\.", re.I)
_DIGIT_RUN = re.compile(r"\d{3,}")             # a phone, a booking number, a card: none belongs in a question here


@dataclass(frozen=True)
class Entry:
    id: str
    tunnel: str
    title: str
    content: str
    category: str = ""
    updated: str = ""
    created: str = ""
    origin: str = "kb"


_FILE_FIELDS = ("id", "tunnel", "title", "content", "category", "updated", "created")      # what snapshot.sql prints


@dataclass(frozen=True)
class Snapshot:
    taken_at: str
    entries: tuple[Entry, ...]
    fingerprint: str = ""

    def by_title(self) -> dict[str, Entry]:
        return {e.title: e for e in self.entries}

    def by_id(self) -> dict[str, Entry]:
        return {e.id: e for e in self.entries}


def fingerprint(entries: Iterable[Entry]) -> str:
    """What snapshot.sql computes in the database: the md5 of every entry's fields, in the order of their ids. Only
    the database's entries count: the FAQ a script wrote into the index is no part of the file."""
    lines = ["|".join((e.id, e.tunnel, e.title, e.content, e.category, e.updated, e.created))
             for e in sorted(entries, key=lambda e: e.id) if e.origin == "kb"]
    return hashlib.md5("\n".join(lines).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Question:
    id: str
    source: str
    text: str
    tunnel: str = "sales"
    expect: tuple[str, ...] = ()
    allow: tuple[str, ...] = ()
    topic: str = ""
    note: str = ""
    prod_delivered: Optional[int] = None


def load_snapshot(path: Path = SNAPSHOT) -> Snapshot:
    doc = json.loads(Path(path).read_text(encoding="utf-8"))
    # The shape is said here, in words: a list where an object should be would otherwise surface as an
    # AttributeError three lines down, which no caller expects of a file that is merely wrong.
    if not isinstance(doc, dict) or not isinstance(doc.get("entries"), list) \
            or not all(isinstance(e, dict) for e in doc["entries"]):
        raise ValueError(f"{Path(path).name}: not an object with a list of entries, each an object")
    return Snapshot(
        taken_at=str(doc.get("taken_at", "")),
        entries=tuple(Entry(**{k: str(e.get(k, "")) for k in _FILE_FIELDS}) for e in doc["entries"]),
        fingerprint=str(doc.get("fingerprint", "")),
    )


def seeded_faq_id(title: str) -> str:
    """The id scripts/seed_faq.py gives a FAQ answer in the index (its generate_id): a uuid made from the title."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"bbc-faq:{title}"))


def seeded_faq(path: Path = SEED_FAQ) -> tuple[Entry, ...]:
    """The FAQ answers scripts/seed_faq.py puts in the index, with the ids it gives them. Read out of the script's
    own list, so there is one copy of their words; the script is parsed, never run (running it loads a .env and
    is how the answers are written to Qdrant)."""
    tree = ast.parse(Path(path).read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "FAQ_ENTRIES" for t in node.targets):
            rows = ast.literal_eval(node.value)
            return tuple(Entry(id=seeded_faq_id(e["title"]), tunnel=e["tunnel"], title=e["title"],
                               content=e["content"], category=str(e.get("category_id", "")), origin="seed_faq")
                         for e in rows)
    raise ValueError(f"{Path(path).name} no longer defines FAQ_ENTRIES: the FAQ seeded into the index is unknown")


def load_corpus(path: Path = SNAPSHOT) -> Snapshot:
    """Everything known to be in production's index: the database's entries and the FAQ seeded beside them."""
    snapshot = load_snapshot(path)
    return Snapshot(snapshot.taken_at, snapshot.entries + seeded_faq(), snapshot.fingerprint)


def load_questions(path: Path = QUESTIONS) -> list[Question]:
    out = []
    for n, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError as e:
            raise ValueError(f"{Path(path).name} line {n}: not JSON ({e})") from e
        if not isinstance(row, dict):
            raise ValueError(f"{Path(path).name} line {n}: not an object")
        delivered = row.get("prod_delivered")
        out.append(Question(
            id=str(row.get("id", "")), source=str(row.get("source", "")), text=str(row.get("text", "")),
            tunnel=str(row.get("tunnel", "sales")), expect=tuple(row.get("expect") or ()),
            allow=tuple(row.get("allow") or ()), topic=str(row.get("topic", "")), note=str(row.get("note", "")),
            prod_delivered=delivered if isinstance(delivered, int) and not isinstance(delivered, bool) else None,
        ))
    return out


def _duplicates(values: Iterable[str]) -> list[str]:
    seen, twice = set(), []
    for v in values:
        if v in seen and v not in twice:
            twice.append(v)
        seen.add(v)
    return twice


def snapshot_problems(snapshot: Snapshot) -> list[str]:
    found = []
    if not _DATE.fullmatch(snapshot.taken_at):
        found.append(f"snapshot: taken_at is not a date ({snapshot.taken_at!r})")
    if not snapshot.entries:
        found.append("snapshot: no entries")
    if snapshot.fingerprint != fingerprint(snapshot.entries):
        found.append("snapshot: its entries are not the ones its fingerprint was taken from. An entry is corrected "
                     "in the knowledge base and the file refreshed (evals/kb/snapshot.sql), never edited by hand")
    for what, values in (("id", [e.id for e in snapshot.entries]), ("title", [e.title for e in snapshot.entries])):
        for v in _duplicates(values):
            found.append(f"snapshot: the {what} {v!r} is there twice")
    for e in snapshot.entries:
        where = f"snapshot entry {e.title!r}"
        if not _UUID.fullmatch(e.id):
            found.append(f"{where}: id is not a uuid")
        if e.origin not in ORIGINS:
            found.append(f"{where}: origin {e.origin!r}")
        if e.tunnel not in TUNNELS:
            found.append(f"{where}: tunnel {e.tunnel!r}")
        if not e.title.strip() or not e.content.strip():
            found.append(f"{where}: empty title or content")
        for date in (e.updated, e.created):
            if date and not _DATE.fullmatch(date):
                found.append(f"{where}: {date!r} is not a date")
        for domain in _EMAIL.findall(e.title + " " + e.content):
            if domain.lower() != OUR_DOMAIN:
                found.append(f"{where}: holds an e-mail address that is not ours (@{domain})")
    return found


def question_problems(snapshot: Snapshot, questions: list[Question]) -> list[str]:
    found = []
    titles = set(snapshot.by_title())
    for v in _duplicates(q.id for q in questions):
        found.append(f"questions: the id {v!r} is there twice")
    for v in _duplicates(" ".join(q.text.lower().split()) for q in questions):
        found.append(f"questions: the same words are there twice ({v[:60]!r})")
    for q in questions:
        where = f"question {q.id}"
        if not q.id:
            found.append("questions: a line has no id")
        if q.source not in SOURCES:
            found.append(f"{where}: source {q.source!r}")
        if q.tunnel not in TUNNELS:
            found.append(f"{where}: tunnel {q.tunnel!r}")
        if not q.text.strip():
            found.append(f"{where}: no text")
        if not q.topic.strip():
            found.append(f"{where}: no topic")
        for title in q.expect + q.allow:
            if title not in titles:
                found.append(f"{where}: names an entry the snapshot does not have ({title!r})")
        both = set(q.expect) & set(q.allow)
        if both:
            found.append(f"{where}: {sorted(both)} is both expected and allowed")
        if q.source == "written" and not q.expect:
            found.append(f"{where}: a written question must expect an entry")
        if q.prod_delivered is not None and (q.source not in REAL_SOURCES or not 0 <= q.prod_delivered <= 3):
            found.append(f"{where}: prod_delivered is production's count for a client's words, 0 to 3")
        if q.source == "prod_hit" and not q.prod_delivered:
            found.append(f"{where}: a prod_hit question is one production answered with an entry (prod_delivered)")
        # What must never be in a client's words kept here. A name cannot be seen by a rule: it is read.
        if "@" in q.text or _EMAIL.search(q.text):
            found.append(f"{where}: holds an @ or an e-mail address")
        if _URL.search(q.text):
            found.append(f"{where}: holds a link")
        if q.source in REAL_SOURCES and _DIGIT_RUN.search(q.text):
            # A question written for this file may name an A380 or EU261; a client's message with such a number is
            # more often a phone or a booking, and is left out rather than judged.
            found.append(f"{where}: holds a number of three digits or more")
        if len(q.text) > TEXT_MAX:
            found.append(f"{where}: longer than {TEXT_MAX} characters")
    asked = {}
    for q in questions:
        if q.source == "written":
            for title in q.expect:
                asked[title] = asked.get(title, 0) + 1
    for e in snapshot.entries:
        # The database's entries only: a seeded FAQ answer carries its own question, so it is found by it.
        if e.origin == "kb" and asked.get(e.title, 0) < WRITTEN_PER_ENTRY:
            found.append(f"entry {e.title!r}: {asked.get(e.title, 0)} written question(s) expect it, "
                         f"{WRITTEN_PER_ENTRY} needed")
    return found


def problems(snapshot: Snapshot, questions: list[Question]) -> list[str]:
    """Everything wrong with the two files, in words a person can act on. Empty: the evaluation may run."""
    return snapshot_problems(snapshot) + question_problems(snapshot, questions)
