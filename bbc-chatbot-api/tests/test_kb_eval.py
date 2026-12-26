"""The KB search evaluation (evals/kb): its two files keep their rules, a ranking is read the way the search works,
and the report says what was counted. The model itself is not run here (it is a 90 MB download): a small embedder
that counts shared words stands in for it, which is enough to test everything around the model.
"""

import hashlib
import json
import os
import re
import sys
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app.db import qdrant  # noqa: E402
from evals.kb import dataset, engine, metrics, report, run  # noqa: E402
from evals.kb.dataset import Entry, Question, Snapshot  # noqa: E402
from evals.kb.metrics import Setting  # noqa: E402


def _id(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


BAGS = Entry(_id(1), "support", "Baggage", "Two checked bags of 32 kg each in business class.")
REFUND = Entry(_id(2), "support", "Refunds", "A full refund within a day of booking, then by the fare rules.")
BOOK = Entry(_id(3), "sales", "How to Book", "Book in the chat, by phone or by e-mail.")
PRICING = Entry(_id(4), "sales", "How Pricing Works", "Fares change with demand, season and the booking window.")
LONDON = Entry(_id(5), "sales", "NYC to London", "JFK to LHR business class with three airlines, seven hours.")
_ENTRIES = (BAGS, REFUND, BOOK, PRICING, LONDON)
SNAP = Snapshot("2026-12-26", _ENTRIES, dataset.fingerprint(_ENTRIES))


def _q(qid, text, expect=(), allow=(), source="chat", tunnel="sales", topic="t", delivered=None):
    return Question(qid, source, text, tunnel, tuple(expect), tuple(allow), topic, prod_delivered=delivered)


def _ranking(**scores):
    """A ranking from short names: _ranking(book=0.7, pricing=0.4)."""
    ids = {"bags": BAGS.id, "refund": REFUND.id, "book": BOOK.id, "pricing": PRICING.id, "london": LONDON.id}
    return sorted(((ids[k], v) for k, v in scores.items()), key=lambda p: (-p[1], p[0]))


PROD = Setting(filter_tunnel=True, threshold=0.6)


def _judge(q, ranking, setting=PROD, searched=True):
    return metrics.judge(q, ranking, SNAP.by_id(), setting, searched)


class WordsEmbedder:
    """Counts words into 128 buckets: two texts are close when they share words. Stands in for the model."""
    name = "test:words"

    def embed(self, texts):
        out = []
        for text in texts:
            vector = [0.0] * 128
            for word in re.findall(r"[a-z0-9]+", text.lower()):
                vector[int(hashlib.md5(word.encode()).hexdigest(), 16) % 128] += 1.0
            out.append(vector)
        return out


# ── the two files ────────────────────────────────────────────────


class TestTheFilesKeepTheirRules:
    def test_the_snapshot_and_the_questions_in_the_repository_are_clean(self):
        assert dataset.problems(dataset.load_corpus(), dataset.load_questions()) == []
        assert dataset.snapshot_problems(dataset.load_snapshot()) == []

    def test_every_source_is_there_and_ids_say_which(self):
        questions = dataset.load_questions()
        by_source = {s: [q for q in questions if q.source == s] for s in dataset.SOURCES}
        assert all(by_source.values())
        assert all(q.id.startswith({"chat": "c", "prod_hit": "p", "written": "w"}[q.source]) for q in questions)

    def test_the_snapshot_holds_only_our_own_addresses(self):
        snapshot = dataset.load_snapshot()
        for e in snapshot.entries:
            for domain in re.findall(r"@([A-Za-z0-9.-]+)", e.content):
                assert domain.rstrip(".").lower() == dataset.OUR_DOMAIN, e.title

    @pytest.mark.parametrize("text, said", [
        ("write to me at dana@example.org please", "e-mail"),
        ("my handle is @dana", "@"),
        ("see https://example.org/fare", "link"),
        ("call 202 555 0143 after five", "three digits"),
        ("my booking is ABX4471", "three digits"),
        ("x" * 241, "longer than"),
    ])
    def test_a_clients_message_with_a_contact_a_link_or_a_long_number_is_refused(self, text, said):
        found = dataset.question_problems(SNAP, [_q("c001", text)])
        assert any(said in line for line in found), found

    def test_a_written_question_may_name_an_a380_a_clients_may_not(self):
        written = _q("w001", "what is the A380 like", expect=["How to Book"], source="written")
        assert not any("three digits" in line for line in dataset.question_problems(SNAP, [written]))
        assert any("three digits" in line
                   for line in dataset.question_problems(SNAP, [_q("c001", "what is the A380 like")]))

    def test_a_short_number_is_not_a_contact(self):
        found = dataset.question_problems(SNAP, [_q("c001", "price for 2 kids and 2 adults on June 12")])
        assert not any("digits" in line for line in found)

    def test_labels_must_name_entries_the_snapshot_has(self):
        found = dataset.question_problems(SNAP, [_q("c001", "can I bring a dog", expect=["Pets"], allow=["Cats"])])
        assert sum("does not have" in line for line in found) == 2

    def test_an_entry_cannot_be_both_expected_and_allowed(self):
        found = dataset.question_problems(SNAP, [_q("c001", "how do I book", expect=["How to Book"],
                                                    allow=["How to Book"])])
        assert any("both expected and allowed" in line for line in found)

    def test_ids_and_words_are_there_once(self):
        found = dataset.question_problems(SNAP, [_q("c001", "How do I book?"), _q("c001", "how do  i book?")])
        assert any("id 'c001' is there twice" in line for line in found)
        assert any("same words are there twice" in line for line in found)

    def test_a_written_question_expects_an_entry_and_every_entry_has_two(self):
        written = [_q("w001", "how do I book", expect=["How to Book"], source="written"),
                   _q("w002", "anything else", source="written")]
        found = dataset.question_problems(SNAP, written)
        assert any("w002: a written question must expect an entry" in line for line in found)
        assert any("entry 'How to Book': 1 written question(s) expect it, 2 needed" in line for line in found)
        assert any("entry 'Baggage': 0 written question(s)" in line for line in found)

    def test_productions_own_count_belongs_to_a_clients_words_and_is_0_to_3(self):
        found = dataset.question_problems(SNAP, [
            _q("w001", "how do I book", expect=["How to Book"], source="written", delivered=1),
            _q("c001", "what is the price", delivered=4),
            _q("c002", "what are the fares", delivered=0),
            _q("p001", "nyc to london", source="prod_hit"),
            _q("p002", "jfk to paris", source="prod_hit", delivered=0),
            _q("p003", "lax tokyo", source="prod_hit", delivered=2),
        ])
        said = [line for line in found if "prod_delivered" in line]
        assert sorted(line.split(":")[0] for line in said) == ["question c001", "question p001", "question p002",
                                                               "question w001"]

    def test_the_count_is_read_as_a_number_or_not_at_all(self, tmp_path):
        f = tmp_path / "q.jsonl"
        f.write_text('{"id": "c001", "source": "chat", "text": "a b c", "prod_delivered": 2}\n'
                     '{"id": "c002", "source": "chat", "text": "d e f", "prod_delivered": "2"}\n'
                     '{"id": "c003", "source": "chat", "text": "g h i", "prod_delivered": true}\n'
                     '{"id": "c004", "source": "chat", "text": "j k l", "prod_delivered": 0}\n'
                     '{"id": "c005", "source": "chat", "text": "m n o"}\n', encoding="utf-8")
        assert [q.prod_delivered for q in dataset.load_questions(f)] == [2, None, None, 0, None]

    def test_a_source_a_tunnel_or_a_topic_that_is_not_one(self):
        bad = Question("x1", "forum", "how do I book", "vip", (), (), "")
        found = dataset.question_problems(SNAP, [bad])
        for said in ("source 'forum'", "tunnel 'vip'", "no topic"):
            assert any(said in line for line in found), said

    def test_the_snapshot_is_checked_too(self):
        bad = Snapshot("yesterday", (
            Entry("not-a-uuid", "vip", "A", "write to someone@example.org"),
            Entry(_id(9), "sales", "A", ""),
        ))
        found = dataset.snapshot_problems(bad)
        for said in ("taken_at is not a date", "id is not a uuid", "tunnel 'vip'", "the title 'A' is there twice",
                     "empty title or content", "not ours (@example.org)", "never edited by hand"):
            assert any(said in line for line in found), said

    def test_a_snapshot_edited_by_hand_does_not_pass(self):
        """A typo in an entry is fixed in the knowledge base, where clients are answered from, not in the copy."""
        assert dataset.snapshot_problems(SNAP) == []
        for change in (dict(content=BOOK.content + " Also by fax."), dict(title="How To Book"),
                       dict(tunnel="support"), dict(updated="2026-12-01")):
            edited = Snapshot(SNAP.taken_at, tuple(replace(e, **change) if e is BOOK else e for e in SNAP.entries),
                              SNAP.fingerprint)
            assert any("never edited by hand" in line for line in dataset.snapshot_problems(edited)), change
        fewer = Snapshot(SNAP.taken_at, SNAP.entries[:-1], SNAP.fingerprint)
        assert any("never edited by hand" in line for line in dataset.snapshot_problems(fewer))

    def test_the_fingerprint_does_not_depend_on_the_order_of_the_entries(self):
        assert dataset.fingerprint(reversed(_ENTRIES)) == dataset.fingerprint(_ENTRIES)

    def test_the_file_is_what_the_query_returns(self):
        """snapshot.sql prints the file: the same seven fields for each entry, and the fingerprint the file carries
        (the database computes it over the same fields, joined the same way)."""
        sql = (dataset.HERE / "snapshot.sql").read_text(encoding="utf-8")
        assert "concat_ws('|', id, tunnel, title, content, category, updated, created)" in sql
        assert 'order by id collate "C"' in sql and "where e.is_active" in sql
        doc = json.loads(dataset.SNAPSHOT.read_text(encoding="utf-8"))
        assert set(doc) == {"taken_at", "source", "fingerprint", "entries"}
        assert all(set(e) == set(dataset._FILE_FIELDS) for e in doc["entries"])
        assert doc["fingerprint"] == dataset.fingerprint(dataset.load_snapshot().entries)
        # The FAQ seeded beside the database's entries is no part of the file, nor of its fingerprint.
        assert dataset.fingerprint(dataset.load_corpus().entries) == doc["fingerprint"]

    def test_the_faq_a_script_wrote_into_the_index_is_part_of_what_is_searched(self):
        """scripts/seed_faq.py put 29 answers straight into Qdrant (4 May 2026): in production's index, in no table.
        The evaluation reads them out of the script (it is parsed, never run) and gives them the ids it gave them."""
        faq = dataset.seeded_faq()
        corpus = dataset.load_corpus()
        assert len(faq) == 29 and all(e.origin == "seed_faq" and e.tunnel == "sales" for e in faq)
        assert len(corpus.entries) == len(dataset.load_snapshot().entries) + 29
        assert {e.origin for e in corpus.entries} == {"kb", "seed_faq"}
        assert "FAQ: What is business class?" in corpus.by_title()
        assert len({e.id for e in corpus.entries}) == len(corpus.entries)

    def test_a_seeded_answer_has_the_id_the_script_gives_it(self, monkeypatch):
        """The id is what ties an answer here to its point in the live index. The script's own function is the
        reference: it is run here once, with its .env loading switched off."""
        import importlib.util

        import dotenv

        monkeypatch.setattr(dotenv, "load_dotenv", lambda *a, **k: False)
        spec = importlib.util.spec_from_file_location("_seed_faq_under_test", dataset.SEED_FAQ)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        assert [(e.id, e.title, e.content) for e in dataset.seeded_faq()] == [
            (module.generate_id(row["title"]), row["title"], row["content"]) for row in module.FAQ_ENTRIES]

    def test_a_script_without_its_list_is_said_not_guessed(self, tmp_path):
        other = tmp_path / "seed_faq.py"
        other.write_text("ENTRIES = []\n", encoding="utf-8")
        with pytest.raises(ValueError, match="no longer defines FAQ_ENTRIES"):
            dataset.seeded_faq(other)

    def test_only_the_databases_entries_need_their_two_written_questions(self):
        seeded = Entry(_id(50), "sales", "FAQ: Service fee?", "Q: Do you have a service fee?\nA: No.",
                       origin="seed_faq")
        corpus = Snapshot(SNAP.taken_at, SNAP.entries + (seeded,), SNAP.fingerprint)
        found = dataset.question_problems(corpus, [])
        assert not any("FAQ: Service fee?" in line for line in found)
        assert any("entry 'How to Book': 0 written question(s)" in line for line in found)
        assert dataset.snapshot_problems(corpus) == []            # and the fingerprint is the database's alone

    def test_an_origin_that_is_not_one(self):
        bad = Snapshot(SNAP.taken_at, SNAP.entries + (Entry(_id(51), "sales", "X", "y", origin="forum"),),
                       SNAP.fingerprint)
        assert any("origin 'forum'" in line for line in dataset.snapshot_problems(bad))

    def test_a_line_that_is_not_json_names_its_place(self, tmp_path):
        f = tmp_path / "q.jsonl"
        f.write_text('{"id": "c001", "source": "chat", "text": "hi there you"}\n{not json\n', encoding="utf-8")
        with pytest.raises(ValueError, match="line 2"):
            dataset.load_questions(f)


# ── a ranking, read the way the search works ─────────────────────


class TestAQuestionAnEntryAnswers:
    def test_found_when_an_entry_that_answers_it_is_delivered(self):
        o = _judge(_q("c1", "how do I book", expect=["How to Book"]), _ranking(book=0.71, pricing=0.4, london=0.2))
        assert (o.kind, o.result) == ("answerable", "found")
        assert o.delivered == [{"title": "How to Book", "score": 0.71, "role": "expected"}]
        assert o.best_expected == {"title": "How to Book", "score": 0.71, "rank": 1}

    def test_a_score_exactly_at_the_threshold_is_delivered_as_in_production(self):
        assert _judge(_q("c1", "how do I book", expect=["How to Book"]), _ranking(book=0.6)).result == "found"
        assert _judge(_q("c1", "how do I book", expect=["How to Book"]),
                      _ranking(book=0.5999)).result == "below_threshold"

    def test_under_the_threshold_says_so_with_the_score_it_had(self):
        o = _judge(_q("c1", "how do I book", expect=["How to Book"]), _ranking(pricing=0.58, book=0.52, london=0.1))
        assert o.result == "below_threshold" and o.delivered == []
        assert o.best_expected == {"title": "How to Book", "score": 0.52, "rank": 2}

    def test_outranked_when_three_others_are_closer(self):
        setting = Setting(filter_tunnel=False, threshold=0.6)
        o = _judge(_q("c1", "bags", expect=["Baggage"]),
                   _ranking(book=0.9, pricing=0.8, london=0.7, bags=0.65, refund=0.1), setting)
        assert o.result == "outranked" and o.best_expected["rank"] == 4
        assert [d["role"] for d in o.delivered] == ["wrong", "wrong", "wrong"]

    def test_hidden_by_the_tunnel_filter_and_found_without_it(self):
        q = _q("c1", "what is the refund policy", expect=["Refunds"])                 # a sales chat, a support entry
        ranking = _ranking(refund=0.82, pricing=0.3, book=0.2)
        hidden = _judge(q, ranking)
        assert hidden.result == "unreachable" and hidden.best_expected is None and hidden.delivered == []
        assert _judge(q, ranking, Setting(False, 0.6)).result == "found"

    def test_a_support_chat_reaches_the_support_entry(self):
        q = _q("c1", "what is the refund policy", expect=["Refunds"], tunnel="support")
        assert _judge(q, _ranking(refund=0.82, pricing=0.9)).result == "found"

    def test_any_one_of_several_entries_that_answer_it_is_enough(self):
        q = _q("c1", "bags and refunds", expect=["Baggage", "Refunds"], tunnel="support")
        assert _judge(q, _ranking(refund=0.7, bags=0.2)).result == "found"

    def test_a_message_the_search_never_runs_on_is_not_searched(self):
        o = _judge(_q("c1", "ok thanks", expect=["How to Book"]), _ranking(book=0.99), searched=False)
        assert o.result == "not_searched" and o.delivered == []

    def test_an_allowed_entry_delivered_is_not_a_find(self):
        o = _judge(_q("c1", "how do I book", expect=["How to Book"], allow=["How Pricing Works"]),
                   _ranking(pricing=0.7, book=0.3))
        assert o.result == "below_threshold" and [d["role"] for d in o.delivered] == ["allowed"]


class TestAQuestionNoEntryAnswers:
    def test_clean_when_nothing_reaches_the_reply(self):
        o = _judge(_q("c1", "are you a person"), _ranking(book=0.4, pricing=0.3))
        assert (o.kind, o.result, o.delivered) == ("unanswerable", "clean", [])

    def test_clean_when_only_an_entry_on_the_same_subject_does(self):
        o = _judge(_q("c1", "what is the price", allow=["How Pricing Works"]), _ranking(pricing=0.66, book=0.1))
        assert o.result == "clean" and [d["role"] for d in o.delivered] == ["allowed"]

    def test_a_false_hit_when_an_unrelated_entry_does(self):
        o = _judge(_q("c1", "Business class"), _ranking(london=0.63, pricing=0.2))
        assert o.result == "false_hit" and o.delivered == [{"title": "NYC to London", "score": 0.63, "role": "wrong"}]

    def test_only_the_top_three_can_reach_a_reply(self):
        setting = Setting(False, 0.1)
        o = _judge(_q("c1", "anything"), _ranking(book=0.9, pricing=0.8, london=0.7, bags=0.6, refund=0.5), setting)
        assert len(o.delivered) == 3
        assert len(_judge(_q("c1", "anything"), _ranking(book=0.9, pricing=0.8, london=0.7, bags=0.6),
                          Setting(False, 0.1, limit=1)).delivered) == 1


class TestCounting:
    QUESTIONS = [
        _q("c1", "how do I book", expect=["How to Book"]),
        _q("c2", "what is the refund policy", expect=["Refunds"]),
        _q("c3", "Business class"),
        _q("c4", "ok thanks", expect=["How to Book"]),
        _q("p1", "nyc to london", expect=["NYC to London"], source="prod_hit"),
        _q("w1", "how are fares set", expect=["How Pricing Works"], source="written"),
    ]
    RANKINGS = {
        "c1": _ranking(book=0.7, pricing=0.61, london=0.2, refund=0.1, bags=0.1),
        "c2": _ranking(refund=0.8, pricing=0.3, book=0.2, london=0.1, bags=0.1),
        "c3": _ranking(london=0.62, pricing=0.2, book=0.1, refund=0.1, bags=0.1),
        "c4": _ranking(book=0.9, pricing=0.2, london=0.1, refund=0.1, bags=0.1),
        "p1": _ranking(london=0.75, pricing=0.2, book=0.1, refund=0.1, bags=0.1),
        "w1": _ranking(pricing=0.5, book=0.4, london=0.1, refund=0.1, bags=0.1),
    }

    def test_each_source_is_counted_apart_and_the_real_ones_together(self):
        result = metrics.evaluate(self.QUESTIONS, self.RANKINGS, SNAP, PROD)
        chat = result["by_source"]["chat"]
        assert (chat["questions"], chat["answerable"], chat["unanswerable"]) == (4, 3, 1)
        assert (chat["found"], chat["unreachable"], chat["not_searched"], chat["false_hit"]) == (1, 1, 1, 1)
        assert (chat["delivered"], chat["delivered_expected"], chat["delivered_wrong"]) == (3, 1, 2)
        assert result["by_source"]["prod_hit"]["found"] == 1
        assert result["by_source"]["written"]["below_threshold"] == 1
        assert result["by_source"]["real"]["questions"] == 5 and result["by_source"]["real"]["found"] == 2

    def test_the_counts_of_a_source_add_up(self):
        result = metrics.evaluate(self.QUESTIONS, self.RANKINGS, SNAP, PROD)
        for counts in result["by_source"].values():
            assert counts["answerable"] + counts["unanswerable"] == counts["questions"]
            assert sum(counts[k] for k in metrics.ANSWERABLE) == counts["answerable"]
            assert sum(counts[k] for k in metrics.UNANSWERABLE) == counts["unanswerable"]
            assert (counts["delivered_expected"] + counts["delivered_allowed"] + counts["delivered_wrong"]
                    == counts["delivered"])

    def test_the_search_is_the_one_production_runs_unless_told_otherwise(self):
        assert metrics.production_setting() == Setting(True, qdrant.SCORE_THRESHOLD, 3)
        result = metrics.evaluate(self.QUESTIONS, self.RANKINGS, SNAP, PROD)     # worth_searching is production's
        by_id = {o.question: o.result for o in result["outcomes"]}
        assert by_id["c4"] == "not_searched" and by_id["c1"] == "found"

    def test_a_higher_threshold_never_finds_more_and_never_adds_a_false_hit(self):
        rows = metrics.sweep(self.QUESTIONS, self.RANKINGS, SNAP, [0.3, 0.5, 0.6, 0.7, 0.9])
        for filtered in (True, False):
            mine = [r for r in rows if r["filter_tunnel"] is filtered]
            assert [r["threshold"] for r in mine] == [0.3, 0.5, 0.6, 0.7, 0.9]
            for source in ("chat", "prod_hit", "written", "real"):
                found = [r["by_source"][source]["found"] for r in mine]
                false_hits = [r["by_source"][source]["false_hit"] for r in mine]
                assert found == sorted(found, reverse=True) and false_hits == sorted(false_hits, reverse=True)

    def test_without_the_filter_the_hidden_entry_is_found(self):
        rows = metrics.sweep(self.QUESTIONS, self.RANKINGS, SNAP, [0.6])
        with_filter, without = rows
        assert with_filter["by_source"]["chat"]["unreachable"] == 1
        assert without["by_source"]["chat"]["unreachable"] == 0 and without["by_source"]["chat"]["found"] == 2

    def test_the_noisiest_entries_come_first(self):
        result = metrics.evaluate(self.QUESTIONS, self.RANKINGS, SNAP, PROD)
        assert metrics.noisy_entries(result["outcomes"]) == [{"title": "How Pricing Works", "times": 1},
                                                             {"title": "NYC to London", "times": 1}]


class TestAgainstWhatProductionDelivered:
    """Question.prod_delivered is production's own count for a client's words: an engine that searches as
    production does delivers as many."""
    QUESTIONS = [
        _q("c1", "what are the fares", delivered=1),                 # production: 1, the engine: 1
        _q("c2", "Business class", delivered=2),                      # production: 2, the engine: 1
        _q("c3", "are you a person", delivered=0),                    # production: 0, the engine: 0
        _q("c4", "nyc to london", delivered=1),                       # production: 1, the engine: 0
        _q("c5", "nobody knows what production did"),
        _q("c6", "refund", delivered=0, tunnel="support"),            # production: 0, the engine: 1 (support entry)
    ]
    RANKINGS = {
        "c1": _ranking(pricing=0.7, book=0.2, london=0.1, refund=0.9, bags=0.9),
        "c2": _ranking(london=0.62, pricing=0.59, book=0.1, refund=0.1, bags=0.1),
        "c3": _ranking(london=0.2, pricing=0.1, book=0.1, refund=0.1, bags=0.1),
        "c4": _ranking(london=0.58, pricing=0.1, book=0.1, refund=0.1, bags=0.1),
        "c5": _ranking(london=0.9, pricing=0.9, book=0.9, refund=0.1, bags=0.1),
        "c6": _ranking(refund=0.8, bags=0.3, london=0.95, pricing=0.9, book=0.9),
    }

    def _agreement(self):
        result = metrics.evaluate(self.QUESTIONS, self.RANKINGS, SNAP, PROD)
        return metrics.agreement(self.QUESTIONS, result["outcomes"], self.RANKINGS, SNAP)

    def test_only_the_messages_production_is_known_for_are_compared(self):
        agreed = self._agreement()
        assert agreed["known"] == 5
        assert (agreed["same_count"], agreed["same_side"]) == (2, 3)

    def test_a_difference_is_listed_with_the_scores_the_chats_tunnel_gave(self):
        different = {row["question"]: row for row in self._agreement()["different"]}
        assert set(different) == {"c2", "c4", "c6"}
        assert different["c2"] == {"question": "c2", "production": 2, "engine": 1, "best": [0.62, 0.59, 0.1]}
        assert different["c4"]["best"][0] == 0.58
        assert different["c6"] == {"question": "c6", "production": 0, "engine": 1, "best": [0.8, 0.3]}

    def test_no_known_count_is_nothing_to_compare(self):
        questions = [_q("c1", "what are the fares")]
        result = metrics.evaluate(questions, {"c1": self.RANKINGS["c1"]}, SNAP, PROD)
        assert metrics.agreement(questions, result["outcomes"], self.RANKINGS, SNAP) == {
            "known": 0, "same_count": 0, "same_side": 0, "different": [], "nothing_near": []}

    def test_an_entry_production_delivered_that_nothing_known_is_near(self):
        """"amman jordan" got an entry in production and the best score here is 0.27: no entry in any file is about
        Amman, so the index holds one that is. A near miss (0.58) says nothing of the kind."""
        questions = [_q("c1", "amman jordan", delivered=1), _q("c2", "what are the fares", delivered=1),
                     _q("c3", "see salzburg", delivered=0)]
        rankings = {"c1": _ranking(london=0.27, pricing=0.2, book=0.1),
                    "c2": _ranking(pricing=0.58, book=0.3, london=0.1),
                    "c3": _ranking(london=0.24, pricing=0.2, book=0.1)}
        result = metrics.evaluate(questions, rankings, SNAP, PROD)
        agreed = metrics.agreement(questions, result["outcomes"], rankings, SNAP)
        assert agreed["nothing_near"] == ["c1"] and len(agreed["different"]) == 2
        page = "\n".join(report._agreement_lines(agreed, {q.id: q for q in questions}))
        assert "For 1 of the others production delivered an entry although nothing known here" in page
        assert "scripts/auto_learn.py" in page and "--dump-index" in page

    def test_the_page_says_how_many_agree_and_lists_the_rest(self):
        result = {"engine": "test", "content": metrics.content_report(SNAP, self.QUESTIONS), "sweep": [],
                  "noisy": [], "agreement": self._agreement()}
        for name, setting in (("production", PROD), ("no_filter", Setting(False, 0.6))):
            evaluated = metrics.evaluate(self.QUESTIONS, self.RANKINGS, SNAP, setting)
            evaluated["outcomes"] = [o.__dict__ for o in evaluated["outcomes"]]
            result[name] = evaluated
        page = report.render(result, self.QUESTIONS)
        assert "### Does this engine search as production does" in page
        assert "exactly as many for 2 of 5 (40%)" in page and "at all for 3 of 5 (60%)" in page
        assert "| Business class | 2 | 1 | 0.62, 0.59, 0.10 |" in page

    def test_the_repositorys_real_messages_carry_productions_count(self):
        questions = dataset.load_questions()
        known = [q for q in questions if q.prod_delivered is not None]
        assert len(known) >= 60 and {q.prod_delivered for q in known} == {0, 1, 2, 3}
        assert all(q.prod_delivered for q in questions if q.source == "prod_hit")


class TestWhatIsAskedAgainstWhatTheKbHolds:
    QUESTIONS = TestCounting.QUESTIONS + [_q("c5", "are you a person", topic="ai_or_human"),
                                          _q("c6", "is this a bot", topic="ai_or_human"),
                                          _q("c7", "and then", topic="fragment")]

    def test_the_share_with_an_entry_and_the_ones_hidden_in_another_tunnel(self):
        content = metrics.content_report(SNAP, self.QUESTIONS)
        assert content["entries"] == {"all": 5, "sales": 3, "support": 2} and content["index_only"] == {}
        assert (content["chat_questions"], content["chat_with_an_entry"]) == (7, 3)
        assert content["chat_answered_by_the_database"] == 2
        assert content["chat_answered_only_by_index_only"] == 0
        assert content["chat_with_an_entry_only_in_another_tunnel"] == 1
        assert content["chat_tunnels"] == {"sales": 7}

    def test_where_the_answer_is_the_database_a_scripts_faq_or_another_tunnel(self):
        fee = Entry(_id(60), "sales", "FAQ: Service fee?", "Q: Is there a fee?\nA: No.", origin="seed_faq")
        corpus = Snapshot(SNAP.taken_at, SNAP.entries + (fee,), SNAP.fingerprint)
        questions = [
            _q("c1", "is there a fee", expect=["FAQ: Service fee?"]),                       # only the script's FAQ
            _q("c2", "how do I book and is there a fee", expect=["How to Book", "FAQ: Service fee?"]),   # database
            _q("c3", "refund policy", expect=["Refunds"]),                                  # another tunnel
            _q("c4", "refunds and fees", expect=["Refunds", "FAQ: Service fee?"]),          # the FAQ is reachable
        ]
        content = metrics.content_report(corpus, questions)
        assert content["entries"]["all"] == 5 and content["index_only"] == {"seed_faq": 1}
        assert (content["chat_answered_by_the_database"], content["chat_answered_only_by_index_only"],
                content["chat_with_an_entry_only_in_another_tunnel"]) == (1, 2, 1)
        page = "\n".join(report._content_lines(content, None))
        assert "1 FAQ answers that `scripts/seed_faq.py` wrote straight into the index" in page
        assert "1 from the database's entries, 2 only from the script's FAQ, and 1 only from entries of another" in page

    def test_topics_nobody_wrote_an_entry_for_most_asked_first(self):
        content = metrics.content_report(SNAP, self.QUESTIONS)
        assert content["topics_without_an_entry"][0] == {"topic": "ai_or_human", "questions": 2}

    def test_entries_real_questions_never_ask_for_written_ones_do_not_count(self):
        content = metrics.content_report(SNAP, self.QUESTIONS)
        assert content["entries_no_real_question_asks_for"] == ["Baggage", "How Pricing Works"]

    def test_age_tests_and_amounts_are_said_of_the_databases_entries_only(self):
        seeded = Entry(_id(61), "sales", "TEST seeded", "Costs $50.", origin="seed_faq")
        corpus = Snapshot(SNAP.taken_at, SNAP.entries + (seeded,), SNAP.fingerprint)
        content = metrics.content_report(corpus, [])
        assert content["test_entries"] == [] and content["entries_stating_an_amount"] == []
        assert "TEST seeded" not in content["entries_no_real_question_asks_for"]

    def test_age_test_entries_and_amounts(self):
        snapshot = Snapshot("2026-12-26", (
            replace(BOOK, updated="2026-05-19"), replace(PRICING, updated="2026-03-06"),
            Entry(_id(7), "sales", "TEST - do not use", "A test."),
            Entry(_id(8), "sales", "Route", "Fares $2,800-$4,500 round trip."),
            Entry(_id(9), "support", "Delays", "Up to €600 under EC 261."),
        ))
        content = metrics.content_report(snapshot, [])
        assert (content["newest_edit"], content["days_since_newest_edit"]) == ("2026-05-19", 221)
        assert content["test_entries"] == ["TEST - do not use"]
        assert content["entries_stating_an_amount"] == ["Delays", "Route"]


# ── the engines ──────────────────────────────────────────────────


class TestTheModelRunHere:
    def test_the_entry_that_shares_the_questions_words_comes_first(self):
        rankings = engine.local_rankings(list(SNAP.entries), ["refund within a day of booking"], WordsEmbedder())
        assert rankings[0][0][0] == REFUND.id
        assert len(rankings[0]) == len(SNAP.entries)
        assert all(-1.0001 <= score <= 1.0001 for _, score in rankings[0])
        assert [s for _, s in rankings[0]] == sorted((s for _, s in rankings[0]), reverse=True)

    def test_an_entry_is_embedded_as_production_embeds_it(self, monkeypatch):
        seen = []

        class Spy(WordsEmbedder):
            def embed(self, texts):
                seen.append(list(texts))
                return super().embed(texts)

        engine.local_rankings([BOOK], ["how do I book"], Spy())
        assert seen[0] == [qdrant.embedded_text(BOOK.title, BOOK.content)] == ["How to Book — " + BOOK.content]
        assert seen[1] == ["how do I book"]                       # the client's words, unchanged

    def test_the_model_is_the_one_production_names(self):
        assert engine.MODEL == qdrant._EMBEDDING_MODEL == "sentence-transformers/all-MiniLM-L6-v2"

    def test_equal_scores_are_ordered_by_id_so_a_run_repeats(self):
        twin = [Entry(_id(2), "sales", "B", "same words"), Entry(_id(1), "sales", "A", "same words")]

        class Flat:
            name = "test:flat"

            def embed(self, texts):
                return [[1.0, 0.0] for _ in texts]

        assert [i for i, _ in engine.local_rankings(twin, ["x"], Flat())[0]] == [_id(1), _id(2)]

    def test_a_text_with_no_words_scores_zero_not_an_error(self):
        assert all(score == 0.0 for _, score in engine.local_rankings([BOOK], ["???"], WordsEmbedder())[0])

    def test_entries_that_say_the_same_thing_are_paired(self):
        entries = [Entry(_id(1), "support", "Lounge Access", "lounge access at the airport with your ticket"),
                   Entry(_id(2), "support", "Airport Lounge Access", "lounge access at the airport with your ticket"),
                   BAGS]
        vectors = engine.entry_vectors(entries, WordsEmbedder())
        pairs = engine.near_duplicates(entries, vectors, at_least=0.8)
        assert [(p["a"], p["b"]) for p in pairs] == [("Lounge Access", "Airport Lounge Access")]

    def test_without_the_package_it_says_what_to_install(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "fastembed", None)       # the import fails, as on a machine without it
        with pytest.raises(engine.EngineUnavailable, match="pip install -r evals/kb/requirements.txt"):
            engine.FastEmbedder()

    def test_a_model_that_cannot_be_loaded_is_said_not_raised_raw(self, monkeypatch):
        fake = MagicMock()
        fake.TextEmbedding.side_effect = OSError("no route to the model host")
        monkeypatch.setitem(sys.modules, "fastembed", fake)
        with pytest.raises(engine.EngineUnavailable, match="could not be loaded .OSError"):
            engine.FastEmbedder(cache_dir="/nowhere", local_files_only=True)
        assert fake.TextEmbedding.call_args.kwargs == {"model_name": engine.MODEL, "cache_dir": "/nowhere",
                                                       "local_files_only": True}

    def test_the_models_vectors_become_plain_lists(self, monkeypatch):
        fake = MagicMock()
        fake.TextEmbedding.return_value.embed.return_value = iter([(0.5, 0.25), (1, 0)])
        monkeypatch.setitem(sys.modules, "fastembed", fake)
        embedder = engine.FastEmbedder()
        assert embedder.embed(("a", "b")) == [[0.5, 0.25], [1.0, 0.0]]
        assert embedder.name == f"fastembed:{engine.MODEL}"
        assert fake.TextEmbedding.return_value.embed.call_args.args == (["a", "b"],)


def _answer(payload):
    resp = MagicMock()
    resp.json.return_value = payload
    resp.raise_for_status.return_value = None
    return resp


def _collection(points: int):
    """A client whose collection says it holds `points` points."""
    client = MagicMock()
    client.get.return_value = _answer({"result": {"points_count": points}})
    return client


class TestProductionsOwnIndex:
    def test_it_sends_the_request_production_sends_without_the_tunnel_filter(self):
        client = _collection(3)
        client.post.return_value = _answer({"result": {"points": [{"id": BOOK.id, "score": 0.7},
                                                                  {"id": REFUND.id, "score": 0.9},
                                                                  {"id": "gone", "score": 0.95}]}})
        rankings = engine.QdrantEngine(client).rankings(list(SNAP.entries), ["how do I book"])
        url, body = client.post.call_args.args[0], client.post.call_args.kwargs["json"]
        assert url.endswith("/points/query")
        # Production's own request, but for the points' words: an id and a score are all a ranking needs.
        assert body == {**qdrant.query_body("how do I book", None, 64), "with_payload": False}
        assert "filter" not in body and body["query"] == qdrant.query_body("how do I book", "sales", 3)["query"]
        assert rankings[0][:2] == [(REFUND.id, 0.9), (BOOK.id, 0.7)]
        # An entry the index does not hold cannot be found; a point the snapshot does not know is not an entry.
        assert dict(rankings[0])[BAGS.id] == -1.0 and "gone" not in dict(rankings[0])

    def test_every_point_of_the_collection_is_asked_for_so_no_known_entry_falls_off_the_list(self):
        """The index holds more than the entries known here (the site's pages). Asking for as many points as there
        are known entries let 64 of those push a known entry off the answer, and it read as "not indexed" whatever
        it scored (CodeRabbit #343)."""
        client = _collection(412)
        client.post.return_value = _answer({"result": {"points": []}})
        live = engine.QdrantEngine(client)
        live.rankings(list(SNAP.entries), ["a", "b"])
        assert [c.kwargs["json"]["limit"] for c in client.post.call_args_list] == [412, 412]
        assert client.get.call_count == 1 and client.get.call_args.args[0].endswith("/collections/kb_entries")
        assert live.point_count() == 412 and client.get.call_count == 1          # asked once

    def test_a_collection_that_will_not_say_its_size_is_an_index_that_cannot_be_read(self):
        client = MagicMock()
        client.get.return_value.raise_for_status.side_effect = ConnectionError("refused")
        with pytest.raises(ConnectionError):
            engine.QdrantEngine(client).rankings([BOOK], ["how do I book"])
        client.post.assert_not_called()

    def test_an_entry_that_is_not_indexed_is_never_delivered(self):
        client = _collection(0)
        client.post.return_value = _answer({"result": {"points": []}})
        ranking = engine.QdrantEngine(client).rankings([BOOK], ["how do I book"])[0]
        assert _judge(_q("c1", "how do I book", expect=["How to Book"]), ranking,
                      Setting(True, 0.0)).result == "below_threshold"

    def test_every_page_of_the_collection_is_read(self):
        client = MagicMock()
        client.post.side_effect = [
            _answer({"result": {"points": [{"id": BOOK.id, "payload": {"title": "How to Book"}}],
                                "next_page_offset": "next"}}),
            _answer({"result": {"points": [{"id": "x9", "payload": {}}], "next_page_offset": None}}),
        ]
        indexed = engine.QdrantEngine(client).indexed()
        assert set(indexed) == {BOOK.id, "x9"} and indexed[BOOK.id] == {"title": "How to Book"}
        assert client.post.call_args_list[1].kwargs["json"]["offset"] == "next"
        assert all(c.kwargs["json"]["with_vector"] is False for c in client.post.call_args_list)

    def test_without_credentials_it_says_so(self, monkeypatch):
        monkeypatch.setattr(qdrant, "_get_client", lambda: None)
        with pytest.raises(engine.EngineUnavailable, match="QDRANT_URL and QDRANT_API_KEY"):
            engine.QdrantEngine()


class TestTheStandInForTheQdrantAddress:
    """LocalQdrant answers the request production sends, so production's own search code can run on it."""

    def _stand_in(self):
        return engine.LocalQdrant(list(SNAP.entries), WordsEmbedder())

    def test_productions_search_runs_on_it_unchanged(self, monkeypatch):
        stand_in = self._stand_in()
        monkeypatch.setattr(qdrant, "_get_client", lambda: stand_in)
        monkeypatch.setattr(qdrant, "SCORE_THRESHOLD", 0.2)
        before = dict(qdrant.QDRANT_HEALTH)
        try:
            found = qdrant._search_sync("book in the chat, by phone or by e-mail", tunnel="sales", limit=3)
        finally:
            qdrant.QDRANT_HEALTH.clear()
            qdrant.QDRANT_HEALTH.update(before)
        assert found[0]["id"] == BOOK.id and found[0]["title"] == "How to Book"
        assert found[0]["content"] == BOOK.content and 0.2 <= found[0]["score"] <= 1.0001
        assert stand_in.searches == 1

    def test_the_tunnel_filter_and_the_limit_are_honoured(self):
        stand_in = self._stand_in()
        everything = stand_in.post("/collections/kb/points/query", json=qdrant.query_body("bags", None, 64)).json()
        sales = stand_in.post("/collections/kb/points/query", json=qdrant.query_body("bags", "sales", 2)).json()
        assert len(everything["result"]["points"]) == len(SNAP.entries)
        assert [p["payload"]["tunnel"] for p in sales["result"]["points"]] == ["sales", "sales"]
        scores = [p["score"] for p in everything["result"]["points"]]
        assert scores == sorted(scores, reverse=True)

    def test_it_ranks_as_the_evaluation_does(self):
        """One model, one text for an entry, one cosine: the suite's search and the evaluation's cannot disagree."""
        text = "a full refund within a day"
        answer = self._stand_in().post("/x/points/query", json=qdrant.query_body(text, None, 64)).json()
        ranking = engine.local_rankings(list(SNAP.entries), [text], WordsEmbedder())[0]
        assert [(p["id"], round(p["score"], 9)) for p in answer["result"]["points"]] == [
            (i, round(s, 9)) for i, s in ranking]

    def test_a_threshold_in_the_request_is_honoured_too(self):
        body = {**qdrant.query_body("refund", None, 64), "score_threshold": 0.99}
        assert self._stand_in().post("/x/points/query", json=body).json() == {"result": {"points": []}}

    def test_a_point_a_script_wrote_says_so_as_it_does_in_productions_index(self, monkeypatch):
        """The trace of a turn names each candidate's source (pipeline_runs.steps): the stand-in gives the payload
        the real index gives, so a FAQ answer is told apart from a database entry in the suite too."""
        faq = Entry(_id(9), "sales", "FAQ: Do you price match?", "Send us the quote you found.", origin="seed_faq")
        stand_in = engine.LocalQdrant([BOOK, faq], WordsEmbedder())
        points = stand_in.post("/x/points/query", json=qdrant.query_body("price match quote", None, 8)).json()
        by_id = {p["id"]: p["payload"] for p in points["result"]["points"]}
        assert by_id[faq.id]["source"] == "jivo_faq" and "source" not in by_id[BOOK.id]
        # The word is the script's own, not one made up here.
        assert '"source": "jivo_faq"' in dataset.SEED_FAQ.read_text(encoding="utf-8")
        assert set(engine.PAYLOAD_SOURCE) <= set(dataset.ORIGINS) and "kb" not in engine.PAYLOAD_SOURCE

        monkeypatch.setattr(qdrant, "_get_client", lambda: stand_in)
        monkeypatch.setattr(qdrant, "SCORE_THRESHOLD", 0.0)
        before = dict(qdrant.QDRANT_HEALTH)
        token = qdrant.turn_trace.begin()
        try:
            qdrant._search_sync("price match quote", tunnel="sales", limit=3)
            top = qdrant.turn_trace.snapshot()["kb"]["top"]
        finally:
            qdrant.turn_trace.end(token)
            qdrant.QDRANT_HEALTH.clear()
            qdrant.QDRANT_HEALTH.update(before)
        assert {c["id"]: c.get("source") for c in top} == {faq.id: "jivo_faq", BOOK.id: None}

    def test_an_entry_is_found_again_by_the_id_the_search_returned(self):
        stand_in = self._stand_in()
        assert stand_in.entry(BOOK.id) is BOOK and stand_in.entry("no-such-id") is None

    def test_any_other_request_is_answered_with_nothing(self):
        stand_in = self._stand_in()
        for answer in (stand_in.post("/collections/kb/index", json={"field_name": "tunnel"}),
                       stand_in.put("/collections/kb/points", json={}), stand_in.get("/collections/kb"),
                       stand_in.delete("/collections/kb")):
            answer.raise_for_status()
            assert answer.json() == {"result": {}} and answer.status_code == 200
        assert stand_in.searches == 0


# ── the report and the run ───────────────────────────────────────


@pytest.fixture
def real_files():
    return dataset.load_corpus(), dataset.load_questions()


class TestTheReport:
    def test_the_whole_run_on_the_repositorys_files_with_the_stand_in_model(self, real_files):
        snapshot, questions = real_files
        result = run.build(snapshot, questions, [0.3, 0.6, 0.8], embedder=WordsEmbedder(), label="t")
        assert result["engine"] == "test:words"
        assert result["production"]["setting"] == {"filter_tunnel": True, "threshold": qdrant.SCORE_THRESHOLD,
                                                   "limit": 3}
        assert result["no_filter"]["setting"]["filter_tunnel"] is False
        assert len(result["production"]["outcomes"]) == len(questions) == len(result["scores"])
        assert len(result["sweep"]) == 6 and all(len(row) == len(snapshot.entries)
                                                 for row in result["scores"].values())
        json.dumps(result)                                        # the report is plain JSON
        page = report.render(result, questions)
        for heading in ("## KB search evaluation", "### What clients ask and what the KB holds",
                        "### The search as production runs it", "### The same search over every entry",
                        "### Thresholds", "### Does this engine search as production does"):
            assert heading in page
        assert result["agreement"]["known"] == sum(1 for q in questions if q.prod_delivered is not None)
        assert "| **0.60** | **chat's tunnel** |" in page          # production's row is marked

    def test_with_the_tunnel_filter_a_sales_chat_is_never_given_a_support_entry(self, real_files):
        snapshot, questions = real_files
        result = run.build(snapshot, questions, [0.0], embedder=WordsEmbedder())
        support = {e.title for e in snapshot.entries if e.tunnel == "support"}
        row = next(r for r in result["sweep"] if r["filter_tunnel"] and r["threshold"] == 0.0)
        assert row["by_source"]["written"]["unreachable"] > 0
        for o in result["production"]["outcomes"]:
            assert not support & {d["title"] for d in o["delivered"]}

    def test_without_an_engine_only_the_part_that_needs_no_search(self, real_files):
        snapshot, questions = real_files
        result = run.build(snapshot, questions, [0.6])
        assert result["engine"] is None and "production" not in result and "sweep" not in result
        page = report.render(result, questions)
        assert "Engine: none (content only)" in page and "### Thresholds" not in page
        assert "have an entry that answers them" in page

    def test_the_live_engine_adds_what_the_index_holds_against_the_snapshot(self):
        live = MagicMock()
        live.name = "qdrant:test"
        live.rankings.return_value = [_ranking(book=0.7, pricing=0.2, london=0.1, refund=0.1, bags=-1.0)]
        same = lambda e: {"title": e.title, "content": e.content, "tunnel": e.tunnel, "category_id": None}
        live.indexed.return_value = {BOOK.id: same(BOOK), PRICING.id: {**same(PRICING), "content": "Old words."},
                                     LONDON.id: {**same(LONDON), "tunnel": "support"}, REFUND.id: same(REFUND),
                                     "stray": {}}
        result = run.build(SNAP, [_q("c1", "how do I book", expect=["How to Book"])], [0.6], live=live)
        assert result["index"] == {"points": 5, "entries": 5, "not_indexed": ["Baggage"], "not_in_snapshot": 1,
                                   "differ": ["How Pricing Works", "NYC to London"]}
        assert "duplicates" not in result
        page = report.render(result, [_q("c1", "how do I book", expect=["How to Book"])])
        assert "In the snapshot and not in the index: Baggage." in page
        assert "Indexed with other words than the snapshot's: How Pricing Works, NYC to London." in page

    def test_a_miss_is_listed_with_its_reason_and_its_score(self):
        questions = [_q("c1", "what is the refund | policy", expect=["Refunds"]),
                     _q("c2", "how do I book", expect=["How to Book"])]

        class Fixed:
            name = "test:fixed"

        rankings = {"c1": _ranking(refund=0.82, pricing=0.3, book=0.2, london=0.1, bags=0.1),
                    "c2": _ranking(book=0.41, pricing=0.3, refund=0.2, london=0.1, bags=0.1)}
        result = {"engine": "test", "content": metrics.content_report(SNAP, questions), "sweep": [], "noisy": []}
        for name, setting in (("production", PROD), ("no_filter", Setting(False, 0.6))):
            evaluated = metrics.evaluate(questions, rankings, SNAP, setting)
            evaluated["outcomes"] = [o.__dict__ for o in evaluated["outcomes"]]
            result[name] = evaluated
        page = report.render(result, questions)
        # The hidden entry is shown with the score and the place it has once every entry is searched.
        assert ("| what is the refund \\| policy | hidden by the tunnel filter | Refunds | 0.82 | "
                "1 (every entry searched) |") in page
        assert "| how do I book | under the threshold | How to Book | 0.41 | 1 |" in page


class TestTheBaseline:
    def _report(self, found, false_hit):
        counts = {"found": found, "false_hit": false_hit}
        by_source = {key: dict(counts) for key, _ in report.STRATA}
        return {"engine": "e", "production": {"setting": {"threshold": 0.6, "limit": 3}, "by_source": by_source},
                "no_filter": {"by_source": by_source}}

    def test_the_same_numbers_are_no_difference(self):
        base = report.baseline_of(self._report(5, 2))
        assert report.compare(base, report.baseline_of(self._report(5, 2))) == ([], [])

    def test_fewer_found_or_more_false_hits_is_worse(self):
        base = report.baseline_of(self._report(5, 2))
        lines, worse = report.compare(base, report.baseline_of(self._report(4, 3)))
        assert len(lines) == len(worse) == 12                     # 3 kinds x 2 searches x 2 numbers
        assert "from chats (random sample), as production searches: found 5 -> 4" in worse

    def test_more_found_and_fewer_false_hits_is_said_and_is_not_worse(self):
        base = report.baseline_of(self._report(5, 2))
        lines, worse = report.compare(base, report.baseline_of(self._report(6, 1)))
        assert len(lines) == 12 and worse == []

    def test_a_difference_is_excused_only_where_a_question_hangs_on_the_threshold(self):
        """A score of 0.5999 on one processor can be 0.6001 on another: the one number it can move may differ by
        one. Every other number is held to the baseline exactly."""
        base = report.baseline_of(self._report(5, 2))
        slack = {"production": {"chat": {"found": 1, "false_hit": 0}}}
        lines, worse = report.compare(base, report.baseline_of(self._report(4, 3)), slack=slack)
        excused = [line for line in lines if "not counted as worse" in line]
        assert len(lines) == 12 and len(worse) == 11 and len(excused) == 1
        assert excused[0].startswith("from chats (random sample), as production searches: found 5 -> 4")
        assert "1 question(s) of this kind hang on a score within 0.002 of the threshold" in excused[0]
        # One question on the threshold excuses one, not two.
        lines, worse = report.compare(base, report.baseline_of(self._report(3, 4)), slack=slack)
        assert len(worse) == 12

    def test_a_score_on_the_threshold_among_the_written_questions_excuses_nothing_among_the_chats(self):
        """CodeRabbit #343: with one count for the whole run, a written question's candidate at 0.6001 let the
        chats' found go from 2 to 1 unremarked."""
        base = report.baseline_of(self._report(5, 2))
        slack = {"production": {"written": {"found": 3, "false_hit": 3}},
                 "no_filter": {"written": {"found": 3, "false_hit": 3}}}
        _lines, worse = report.compare(base, report.baseline_of(self._report(4, 3)), slack=slack)
        assert len(worse) == 8 and not any(line.startswith("written") for line in worse)
        assert "from chats (random sample), as production searches: found 5 -> 4" in worse

    def test_a_better_number_needs_no_excuse(self):
        base = report.baseline_of(self._report(5, 2))
        slack = {"production": {"chat": {"found": 1, "false_hit": 1}}}
        lines, worse = report.compare(base, report.baseline_of(self._report(6, 1)), slack=slack)
        assert worse == [] and not any("not counted as worse" in line for line in lines)

    def test_what_may_flip_is_counted_for_its_own_kind_of_question_and_its_own_number(self):
        questions = [
            # answerable, its entry on the threshold: found may flip
            _q("c1", "how do I book", expect=["How to Book"]),
            # answerable, one entry on the threshold and another clear above it: found either way
            _q("c2", "how do I book now", expect=["How to Book", "How Pricing Works"]),
            # nothing answers it, an unrelated entry on the threshold: a false hit may flip
            _q("c3", "what is your favourite colour"),
            # nothing answers it, the entry on the threshold is on its subject: clean either way
            _q("c4", "what are the fares", allow=["How Pricing Works"]),
            # a written question: counted under its own source
            _q("w1", "book in the chat", expect=["How to Book"], source="written"),
            # a button tap is never searched: nothing hangs on its scores
            _q("c5", "ok thanks", expect=["How to Book"]),
        ]
        near = _ranking(book=0.6005, pricing=0.3, london=0.2)
        rankings = {"c1": near, "c2": _ranking(book=0.5995, pricing=0.9, london=0.2),
                    "c3": _ranking(london=0.601, book=0.2, pricing=0.1),
                    "c4": _ranking(pricing=0.5999, book=0.2, london=0.1), "w1": near, "c5": near}
        assert metrics.may_flip(questions, rankings, SNAP, PROD) == {
            "chat": {"found": 1, "false_hit": 1}, "prod_hit": {"found": 0, "false_hit": 0},
            "written": {"found": 1, "false_hit": 0}}
        # A narrower margin, or a threshold nowhere near: nothing hangs.
        assert sum(sum(row.values()) for row in metrics.may_flip(questions, rankings, SNAP, PROD,
                                                                 margin=0.0001).values()) == 0
        far = Setting(filter_tunnel=True, threshold=0.8)
        assert sum(sum(row.values()) for row in metrics.may_flip(questions, rankings, SNAP, far).values()) == 0

    def test_an_entry_a_hair_behind_the_third_place_hangs_on_the_threshold_too(self):
        """CodeRabbit #343: unrelated 0.9, 0.8 and 0.5998, the entry that answers at 0.6001: found. At 0.5997 it is
        fourth, a hair behind, and a count that looked only at the best three excused nothing: a regression was
        reported for a change of 0.0004. Both runs must call the question one that may flip."""
        q = _q("c1", "how do I book", expect=["How to Book"])
        everything = Setting(filter_tunnel=False, threshold=0.6)
        found = {"c1": _ranking(pricing=0.9, london=0.8, refund=0.5998, book=0.6001)}
        fourth = {"c1": _ranking(pricing=0.9, london=0.8, refund=0.5998, book=0.5997)}
        assert _judge(q, found["c1"], everything).result == "found"
        assert _judge(q, fourth["c1"], everything).result == "outranked"
        for rankings in (found, fourth):
            assert metrics.may_flip([q], rankings, SNAP, everything)["chat"] == {"found": 1, "false_hit": 0}

    def test_a_place_among_the_three_that_hangs_on_a_tie_may_flip_whatever_the_threshold(self):
        q = _q("c1", "how do I book", expect=["How to Book"])
        everything = Setting(filter_tunnel=False, threshold=0.6)
        tied = {"c1": _ranking(pricing=0.9, london=0.8, refund=0.7005, book=0.7)}       # fourth by 0.0005
        assert metrics.may_flip([q], tied, SNAP, everything)["chat"]["found"] == 1
        clear = {"c1": _ranking(pricing=0.9, london=0.8, refund=0.5, book=0.7)}         # third, nothing near
        assert metrics.may_flip([q], clear, SNAP, everything)["chat"]["found"] == 0

    def test_a_false_hit_that_hangs_on_a_neighbour_is_counted_under_false_hits(self):
        nothing = _q("c1", "what is your favourite colour")
        everything = Setting(filter_tunnel=False, threshold=0.6)
        rankings = {"c1": _ranking(book=0.6001, pricing=0.4, london=0.3)}
        assert metrics.may_flip([nothing], rankings, SNAP, everything)["chat"] == {"found": 0, "false_hit": 1}
        sure = {"c1": _ranking(book=0.75, pricing=0.6001, london=0.3)}                  # one false hit is certain
        assert metrics.may_flip([nothing], sure, SNAP, everything)["chat"] == {"found": 0, "false_hit": 0}

    def test_entries_that_decide_alike_changing_places_excuse_nothing(self):
        """CodeRabbit #343: four unrelated entries tied at 0.7. Whichever three are picked, a wrong entry is
        delivered: a certain false hit, and no change of 0.002 makes it clean. Counted entry by entry, each had
        three neighbours within the margin and none was "sure"."""
        nothing = _q("c1", "what is your favourite colour")
        everything = Setting(filter_tunnel=False, threshold=0.6)
        tied = {"c1": _ranking(book=0.7, pricing=0.7, london=0.7, refund=0.7, bags=0.2)}
        assert _judge(nothing, tied["c1"], everything).result == "false_hit"
        assert metrics.may_flip([nothing], tied, SNAP, everything)["chat"] == {"found": 0, "false_hit": 0}
        # The same for a question with several entries that answer it: one of them is always delivered.
        several = _q("c2", "how do I book", expect=["How to Book", "How Pricing Works", "NYC to London", "Refunds"])
        assert _judge(several, tied["c1"], everything).result == "found"
        assert metrics.may_flip([several], {"c2": tied["c1"]}, SNAP, everything)["chat"] == {
            "found": 0, "false_hit": 0}

    def test_an_unrelated_entry_that_can_take_the_place_keeps_the_tolerance(self):
        """What must not be lost with the fix above: an entry of the other kind a hair away can still change the
        outcome, and then the question does hang."""
        q = _q("c1", "how do I book", expect=["How to Book"])
        everything = Setting(filter_tunnel=False, threshold=0.6)
        rankings = {"c1": _ranking(pricing=0.9, london=0.8, refund=0.7005, book=0.7)}
        assert metrics.may_flip([q], rankings, SNAP, everything)["chat"]["found"] == 1
        # A question nothing answers: the one unrelated entry sits on the threshold, the others are allowed.
        allowed = _q("c2", "what are the fares", allow=["How Pricing Works", "NYC to London"])
        rankings = {"c2": _ranking(pricing=0.9, london=0.8, book=0.6005, refund=0.2)}
        assert metrics.may_flip([allowed], rankings, SNAP, everything)["chat"] == {"found": 0, "false_hit": 1}

    def test_an_entry_on_the_threshold_outside_the_best_three_or_hidden_by_the_filter_decides_nothing(self):
        refund = _q("c1", "refund policy", expect=["Refunds"])                   # a support entry, a sales chat
        rankings = {"c1": _ranking(refund=0.6, book=0.9, pricing=0.9, london=0.9, bags=0.1)}
        assert metrics.may_flip([refund], rankings, SNAP, PROD)["chat"] == {"found": 0, "false_hit": 0}
        # Without the filter it is searched, and three entries are ahead of it: it cannot reach a reply.
        everything = Setting(filter_tunnel=False, threshold=0.6)
        assert metrics.may_flip([refund], rankings, SNAP, everything)["chat"] == {"found": 0, "false_hit": 0}
        # Among the best three, it decides.
        rankings = {"c1": _ranking(refund=0.6, book=0.9, pricing=0.9, london=0.3, bags=0.1)}
        assert metrics.may_flip([refund], rankings, SNAP, everything)["chat"] == {"found": 1, "false_hit": 0}

    def test_another_engine_or_another_threshold_is_said(self):
        base = report.baseline_of(self._report(5, 2))
        now = {**report.baseline_of(self._report(5, 2)), "engine": "other", "threshold": 0.5}
        lines, worse = report.compare(base, now)
        assert worse == [] and any("made with e, this run with other" in line for line in lines)
        assert any("threshold 0.6 -> 0.5" in line for line in lines)


class TestTheCommand:
    @pytest.fixture
    def out(self, tmp_path, monkeypatch):
        monkeypatch.setattr(run, "OUT", tmp_path / "out")
        return tmp_path / "out"

    def test_the_content_run_needs_no_model_and_writes_its_report(self, out, capsys, tmp_path):
        summary = tmp_path / "summary.md"
        assert run.main(["--engine", "none", "--label", "we/ird label", "--summary", str(summary)]) == 0
        written = json.loads((out / "kb_eval_we_ird_label.json").read_text(encoding="utf-8"))
        assert written["engine"] is None and written["content"]["chat_questions"] > 0
        assert "## KB search evaluation" in capsys.readouterr().out
        assert "## KB search evaluation" in summary.read_text(encoding="utf-8")

    @pytest.mark.parametrize("options, named", [
        (["--engine", "none", "--baseline", "evals/kb/baseline.json"], "--baseline"),
        (["--engine", "none", "--write-baseline", "new.json"], "--write-baseline"),
        (["--engine", "none", "--compare", "other.json", "--baseline", "b.json"], "--baseline, --compare"),
        (["--dump-index", "index.json"], "--dump-index"),
        (["--engine", "none", "--dump-index", "index.json"], "--dump-index"),
    ])
    def test_an_option_the_run_cannot_honour_is_refused_not_skipped(self, out, capsys, monkeypatch, tmp_path,
                                                                     options, named):
        """A comparison asked of a run that searches nothing compared nothing and ended with 0: the gate off,
        and no word of it. The same for an index dump asked of a run that never reads the index."""
        monkeypatch.chdir(tmp_path)                       # whatever would be written would land here
        monkeypatch.setattr(engine, "FastEmbedder", lambda **kwargs: pytest.fail("the run went on"))
        assert run.main(options) == 2
        said = capsys.readouterr().out
        assert said.startswith(named + ":") or said.startswith(named + " ")
        assert "Nothing run." in said and not out.exists() and list(tmp_path.iterdir()) == []

    def test_a_file_that_breaks_a_rule_stops_the_run(self, out, capsys, monkeypatch):
        monkeypatch.setattr(dataset, "load_questions", lambda: [_q("c001", "mail me at dana@example.org")])
        assert run.main(["--engine", "none"]) == 2
        said = capsys.readouterr().out
        assert "break a rule" in said and "e-mail" in said and not out.exists()

    def test_an_engine_that_cannot_run_is_exit_2_with_the_reason(self, out, capsys, monkeypatch):
        def no_model(**kwargs):
            raise engine.EngineUnavailable("fastembed is not installed: pip install -r evals/kb/requirements.txt")

        monkeypatch.setattr(engine, "FastEmbedder", no_model)
        assert run.main([]) == 2
        assert "The engine could not run: fastembed is not installed" in capsys.readouterr().out

    def test_a_live_index_that_cannot_be_read_is_exit_2_not_a_half_report(self, out, capsys, monkeypatch):
        broken = MagicMock()
        broken.name = "qdrant:test"
        broken.rankings.side_effect = ConnectionError("refused")
        monkeypatch.setattr(engine, "QdrantEngine", lambda: broken)
        assert run.main(["--engine", "qdrant"]) == 2
        assert "could not be read (ConnectionError)" in capsys.readouterr().out and not out.exists()

    def test_the_live_index_can_be_written_out_whole(self, out, capsys, monkeypatch, tmp_path):
        """What no file knows (the site's pages a script crawled into the index) can only be read from the index."""
        corpus = dataset.load_corpus()
        live = MagicMock()
        live.name = "qdrant:test"
        live.rankings.side_effect = lambda entries, texts: [[(e.id, 0.1) for e in entries] for _ in texts]
        live.indexed.return_value = {
            "b-chunk": {"title": "Amman", "content": "Flights to Amman.", "tunnel": "sales",
                        "source": "website_crawl", "source_url": "https://buybusinessclass.com/amman",
                        "crawled_at": "2026-05-04", "category_id": "routes"},
            corpus.entries[0].id: {"title": corpus.entries[0].title, "content": corpus.entries[0].content,
                                   "tunnel": corpus.entries[0].tunnel},
        }
        monkeypatch.setattr(engine, "QdrantEngine", lambda: live)
        dump = tmp_path / "index.json"
        assert run.main(["--engine", "qdrant", "--dump-index", str(dump)]) == 0
        points = json.loads(dump.read_text(encoding="utf-8"))
        assert [p["id"] for p in points] == sorted(p["id"] for p in points) and len(points) == 2
        chunk = next(p for p in points if p["id"] == "b-chunk")
        assert chunk == {"id": "b-chunk", "title": "Amman", "content": "Flights to Amman.", "tunnel": "sales",
                         "source": "website_crawl", "source_url": "https://buybusinessclass.com/amman",
                         "crawled_at": "2026-05-04"}
        said = capsys.readouterr().out
        assert "Index: 2 points written" in said and "In the index and not in the snapshot: 1." in said
        # The live page says what its rows are: the known entries' scores, not what production delivered.
        assert "Over the entries known here only. The index holds 1 more point(s) that are in no file" in said

    def test_the_dump_goes_into_a_folder_that_is_not_there_yet(self, out, capsys, monkeypatch, tmp_path):
        """`--dump-index out/kb_index.json` on a fresh checkout: out/ does not exist until the report is written,
        and the failed write was said to be an index that could not be read (CodeRabbit #343)."""
        live = MagicMock()
        live.name = "qdrant:test"
        live.rankings.side_effect = lambda entries, texts: [[(e.id, 0.1) for e in entries] for _ in texts]
        live.indexed.return_value = {"x1": {"title": "T", "content": "C", "tunnel": "sales"}}
        monkeypatch.setattr(engine, "QdrantEngine", lambda: live)
        dump = tmp_path / "not" / "there" / "yet" / "index.json"
        assert run.main(["--engine", "qdrant", "--dump-index", str(dump)]) == 0
        assert json.loads(dump.read_text(encoding="utf-8"))[0]["id"] == "x1"

    def test_a_dump_that_cannot_be_written_is_said_as_that_not_as_an_index_that_cannot_be_read(
            self, out, capsys, monkeypatch, tmp_path):
        live = MagicMock()
        live.name = "qdrant:test"
        live.rankings.side_effect = lambda entries, texts: [[(e.id, 0.1) for e in entries] for _ in texts]
        live.indexed.return_value = {"x1": {"title": "T"}}
        monkeypatch.setattr(engine, "QdrantEngine", lambda: live)
        in_the_way = tmp_path / "a-file"
        in_the_way.write_text("x", encoding="utf-8")
        assert run.main(["--engine", "qdrant", "--dump-index", str(in_the_way / "index.json")]) == 2
        said = capsys.readouterr().out
        assert "The index was read, but" in said and "could not be written" in said
        assert "could not be read (" not in said

    @pytest.mark.parametrize("error", [
        ValueError("questions.jsonl line 7: not JSON (Expecting value)"), FileNotFoundError("kb_snapshot.json"),
        KeyError("entries"), AttributeError("'list' object has no attribute 'get'"),
    ])
    def test_a_file_that_cannot_be_read_is_exit_2_not_the_1_of_a_worse_run(self, out, capsys, monkeypatch, error):
        """Exit 1 means "worse than the baseline": a broken input must not read as a regression of the search
        (CodeRabbit #343)."""
        def broken():
            raise error

        monkeypatch.setattr(dataset, "load_questions", broken)
        assert run.main(["--engine", "none"]) == 2
        said = capsys.readouterr().out
        assert "could not be read" in said and type(error).__name__ in said and not out.exists()

    def test_the_baseline_is_written_then_held_to(self, out, capsys, monkeypatch, tmp_path):
        monkeypatch.setattr(engine, "FastEmbedder", lambda **kwargs: WordsEmbedder())
        base = tmp_path / "baseline.json"
        assert run.main(["--write-baseline", str(base), "--baseline", str(base)]) == 0
        kept = json.loads(base.read_text(encoding="utf-8"))
        assert kept["engine"] == "test:words" and set(kept["strata"]) == {"chat", "prod_hit", "written"}
        # The same numbers are printed and kept in the report, so a baseline can be written from a run's log.
        printed = next(line for line in capsys.readouterr().out.splitlines() if line.startswith("This run's numbers"))
        assert json.loads(printed.split(": ", 1)[1]) == kept
        assert json.loads((out / "kb_eval_local.json").read_text(encoding="utf-8"))["numbers"] == kept
        assert run.main(["--baseline", str(base)]) == 0            # the same run again: no difference
        kept["strata"]["written"]["no_filter"]["found"] += 5       # a past that found more than this run does
        base.write_text(json.dumps(kept), encoding="utf-8")
        assert run.main(["--baseline", str(base)]) == 1
        said = capsys.readouterr().out
        assert "WORSE THAN THE BASELINE" in said and "without the tunnel filter: found" in said

    def test_a_worse_run_never_replaces_the_file_it_is_held_to(self, out, capsys, monkeypatch, tmp_path):
        """CodeRabbit #343: with --baseline and --write-baseline on one file, a worse run ended with 1 and left
        its own numbers in the file, so the next run was held to the worse numbers and passed."""
        monkeypatch.setattr(engine, "FastEmbedder", lambda **kwargs: WordsEmbedder())
        base, other = tmp_path / "baseline.json", tmp_path / "other.json"
        assert run.main(["--write-baseline", str(base)]) == 0
        mine = json.loads(base.read_text(encoding="utf-8"))
        better = json.loads(base.read_text(encoding="utf-8"))
        better["strata"]["written"]["no_filter"]["found"] += 5     # a past that found more than this run does
        base.write_text(json.dumps(better), encoding="utf-8")
        capsys.readouterr()
        assert run.main(["--baseline", str(base), "--write-baseline", str(base)]) == 1
        said = capsys.readouterr().out
        assert "WORSE THAN THE BASELINE" in said and "is left as it was: this run is worse than it" in said
        assert json.loads(base.read_text(encoding="utf-8")) == better
        assert run.main(["--baseline", str(base)]) == 1            # and the next run is still held to it
        # Another file is no reference of this run: written, whatever the comparison said.
        assert run.main(["--baseline", str(base), "--write-baseline", str(other)]) == 1
        assert json.loads(other.read_text(encoding="utf-8")) == mine
        # Accepting the numbers is a decision: the baseline written without comparing.
        assert run.main(["--write-baseline", str(base)]) == 0
        assert json.loads(base.read_text(encoding="utf-8")) == mine
        # A run that is no worse rewrites the file it is held to, as before.
        assert run.main(["--baseline", str(base), "--write-baseline", str(base)]) == 0
        assert json.loads(base.read_text(encoding="utf-8")) == mine
        # And one that is better moves it up.
        fewer = json.loads(base.read_text(encoding="utf-8"))
        fewer["strata"]["written"]["no_filter"]["found"] -= 1      # a past that found less than this run does
        base.write_text(json.dumps(fewer), encoding="utf-8")
        assert run.main(["--baseline", str(base), "--write-baseline", str(base)]) == 0
        assert json.loads(base.read_text(encoding="utf-8")) == mine

    def test_a_difference_the_tolerance_excuses_does_not_move_the_reference_either(self, out, capsys, monkeypatch,
                                                                                    tmp_path):
        """Not worse (the questions hang on the threshold), so the run ends with 0. Written back each time, the
        excused step would become the new reference, and the next excused step would start from there."""
        monkeypatch.setattr(engine, "FastEmbedder", lambda **kwargs: WordsEmbedder())
        monkeypatch.setattr(metrics, "may_flip", lambda *a, **k: {
            source: {"found": 5, "false_hit": 0} for source in metrics.SOURCES})
        base = tmp_path / "baseline.json"
        assert run.main(["--write-baseline", str(base)]) == 0
        better = json.loads(base.read_text(encoding="utf-8"))
        better["strata"]["written"]["no_filter"]["found"] += 3     # three more than this run finds; five may flip
        base.write_text(json.dumps(better), encoding="utf-8")
        capsys.readouterr()
        assert run.main(["--baseline", str(base), "--write-baseline", str(base)]) == 0
        said = capsys.readouterr().out
        assert "not counted as worse" in said and "WORSE THAN THE BASELINE" not in said
        assert "is left as it was: a number of this run is under its own" in said
        assert json.loads(base.read_text(encoding="utf-8")) == better

    def test_the_baseline_is_written_last_so_a_run_that_ends_with_2_has_replaced_nothing(self, out, capsys,
                                                                                         monkeypatch, tmp_path):
        """CodeRabbit #343: the baseline was replaced first, and a report that then could not be written ended
        the run with 2 over a baseline already new."""
        monkeypatch.setattr(engine, "FastEmbedder", lambda **kwargs: WordsEmbedder())
        in_the_way = tmp_path / "a-file"
        in_the_way.write_text("x", encoding="utf-8")
        base = tmp_path / "baseline.json"
        assert run.main(["--write-baseline", str(base), "--summary", str(in_the_way / "summary.md")]) == 2
        assert "could not be written (NotADirectoryError" in capsys.readouterr().out and not base.exists()
        base.write_text("kept", encoding="utf-8")
        monkeypatch.setattr(run, "OUT", in_the_way / "out")
        assert run.main(["--write-baseline", str(base)]) == 2
        assert base.read_text(encoding="utf-8") == "kept"

    def test_the_model_failing_halfway_is_exit_2_with_its_traceback_never_the_1_of_a_worse_run(
            self, out, capsys, monkeypatch, tmp_path):
        """CodeRabbit #343: an error out of the local run went up as it was, Python ended the process with 1,
        and 1 is what the workflow reads as "worse than the baseline"."""
        class Halfway(WordsEmbedder):
            def embed(self, texts):
                raise RuntimeError("the ONNX session was lost")

        monkeypatch.setattr(engine, "FastEmbedder", lambda **kwargs: Halfway())
        base = tmp_path / "baseline.json"
        assert run.main(["--write-baseline", str(base)]) == 2
        said = capsys.readouterr()
        assert "did not foresee (RuntimeError: the ONNX session was lost): nothing reported." in said.out
        assert "Traceback" in said.err and "the ONNX session was lost" in said.err
        assert "WORSE THAN THE BASELINE" not in said.out and not out.exists() and not base.exists()

    def test_a_bug_in_the_evaluation_itself_is_a_2_as_well(self, out, capsys, monkeypatch):
        """Whatever it is: no error may leave with the exit code that means the search got worse."""
        monkeypatch.setattr(report, "render", lambda result, questions: {}["no such key"])
        assert run.main(["--engine", "none"]) == 2
        said = capsys.readouterr()
        assert "did not foresee (KeyError" in said.out and "Traceback" in said.err and not out.exists()

    def test_two_runs_scores_can_be_set_side_by_side(self, out, capsys, monkeypatch, tmp_path):
        monkeypatch.setattr(engine, "FastEmbedder", lambda **kwargs: WordsEmbedder())
        assert run.main(["--label", "a"]) == 0
        assert run.main(["--label", "b", "--compare", str(out / "kb_eval_a.json")]) == 0
        said = capsys.readouterr().out
        assert "### The two engines" in said and "the largest gap 0.0" in said

    @pytest.mark.parametrize("content, says", [
        ("[]", "not an object"), ('"a string"', "not an object"), ("{not json", "not JSON"),
    ])
    def test_a_line_of_the_questions_file_that_is_no_object_is_said_in_words(self, tmp_path, content, says):
        path = tmp_path / "questions.jsonl"
        path.write_text('{"id": "c001", "source": "chat", "text": "hi"}\n' + content + "\n", encoding="utf-8")
        with pytest.raises(ValueError, match=f"questions.jsonl line 2: {says}"):
            dataset.load_questions(path)

    @pytest.mark.parametrize("content", ["[]", '{"entries": {}}', '{"entries": ["x"]}', '{"taken_at": "2026"}'])
    def test_a_snapshot_of_another_shape_is_said_in_words(self, tmp_path, content):
        path = tmp_path / "kb_snapshot.json"
        path.write_text(content, encoding="utf-8")
        with pytest.raises(ValueError, match="kb_snapshot.json: not an object with a list of entries"):
            dataset.load_snapshot(path)

    @pytest.mark.parametrize("content", ["{not json", "[1, 2]", '"text"'])
    def test_a_baseline_that_is_not_a_json_object_stops_the_run_before_it_starts(self, out, capsys, monkeypatch,
                                                                                tmp_path, content):
        """Read before anything is computed: a traceback at the end of a finished run exits 1, which CI reads as
        "worse than the baseline" (CodeRabbit #343)."""
        embedded = []
        monkeypatch.setattr(engine, "FastEmbedder", lambda **kwargs: embedded.append(1) or WordsEmbedder())
        base = tmp_path / "baseline.json"
        base.write_text(content, encoding="utf-8")
        assert run.main(["--baseline", str(base)]) == 2
        assert "could not be read" in capsys.readouterr().out and embedded == [] and not out.exists()

    def test_a_baseline_that_is_named_and_not_there_is_an_error_not_a_gate_switched_off(self, out, capsys,
                                                                                        monkeypatch, tmp_path):
        """CodeRabbit #343: a mistyped --baseline path skipped the comparison and the run ended with 0."""
        embedded = []
        monkeypatch.setattr(engine, "FastEmbedder", lambda **kwargs: embedded.append(1) or WordsEmbedder())
        missing = tmp_path / "basline.json"
        assert run.main(["--baseline", str(missing)]) == 2
        assert "could not be read (FileNotFoundError" in capsys.readouterr().out and embedded == []
        # Writing another file does not excuse it either.
        assert run.main(["--baseline", str(missing), "--write-baseline", str(tmp_path / "other.json")]) == 2
        assert not (tmp_path / "other.json").exists()

    def test_the_run_that_writes_the_baseline_may_name_it_before_it_exists(self, out, capsys, monkeypatch,
                                                                         tmp_path):
        monkeypatch.setattr(engine, "FastEmbedder", lambda **kwargs: WordsEmbedder())
        (tmp_path / "sub").mkdir()
        base = tmp_path / "sub" / ".." / "baseline.json"            # the same file, spelled another way
        assert run.main(["--baseline", str(tmp_path / "baseline.json"), "--write-baseline", str(base)]) == 0
        assert "does not exist yet: nothing to compare with" in capsys.readouterr().out
        assert report.baseline_problems(json.loads((tmp_path / "baseline.json").read_text(encoding="utf-8"))) == []

    def test_a_baseline_that_cannot_be_written_is_exit_2_with_the_reason(self, out, capsys, monkeypatch, tmp_path):
        monkeypatch.setattr(engine, "FastEmbedder", lambda **kwargs: WordsEmbedder())
        in_the_way = tmp_path / "a-file"
        in_the_way.write_text("x", encoding="utf-8")
        assert run.main(["--write-baseline", str(in_the_way / "baseline.json")]) == 2
        assert "could not be written" in capsys.readouterr().out

    def test_a_report_or_a_summary_that_cannot_be_written_is_exit_2_not_a_worse_run(self, out, capsys, tmp_path):
        in_the_way = tmp_path / "a-file"
        in_the_way.write_text("x", encoding="utf-8")
        assert run.main(["--engine", "none", "--summary", str(in_the_way / "summary.md")]) == 2
        said = capsys.readouterr().out
        assert "## KB search evaluation" in said and "could not be written (NotADirectoryError" in said

    def test_a_compare_file_that_cannot_be_read_stops_the_run_too(self, out, capsys, monkeypatch, tmp_path):
        monkeypatch.setattr(engine, "FastEmbedder", lambda **kwargs: WordsEmbedder())
        assert run.main(["--compare", str(tmp_path / "no-such-run.json")]) == 2
        assert "could not be read (FileNotFoundError" in capsys.readouterr().out

    @pytest.mark.parametrize("content", [
        '{"strata": []}', '{"strata": {"chat": []}}', '{"strata": 7}', "{}",
        '{"strata": {"chat": {"production": {"found": "2", "false_hit": 1}}}}',
    ])
    def test_a_baseline_without_its_numbers_is_refused_not_read_as_no_difference(self, out, capsys, monkeypatch,
                                                                                tmp_path, content):
        """An object, but no baseline: with a number missing, that number could get worse and the run would still
        say "no difference"."""
        embedded = []
        monkeypatch.setattr(engine, "FastEmbedder", lambda **kwargs: embedded.append(1) or WordsEmbedder())
        base = tmp_path / "baseline.json"
        base.write_text(content, encoding="utf-8")
        assert run.main(["--baseline", str(base)]) == 2
        said = capsys.readouterr().out
        assert "is not a baseline" in said and "WORSE THAN THE BASELINE" not in said and embedded == []

    def test_the_repositorys_baseline_has_every_number(self):
        kept = json.loads((Path(dataset.HERE) / "baseline.json").read_text(encoding="utf-8"))
        assert report.baseline_problems(kept) == []
        assert report.baseline_problems({"strata": {}})[0] == "strata.chat.production.found is not a whole number"
        assert len(report.baseline_problems({"strata": {}})) == 12
        assert report.baseline_problems([]) == ["no 'strata' object"]

    @pytest.mark.parametrize("bad", ["0.5,1.5", "-0.1", "abc", "nan", "0.3,NaN", "inf"])
    def test_a_threshold_that_is_not_a_similarity_is_refused(self, out, capsys, bad):
        assert run.main(["--engine", "none", "--thresholds", bad]) == 2
        assert "--thresholds" in capsys.readouterr().out

    def test_productions_threshold_is_always_in_the_sweep(self):
        assert run._thresholds("0.3,0.8", 0.6) == [0.3, 0.6, 0.8]
        assert qdrant.SCORE_THRESHOLD in run.THRESHOLDS
