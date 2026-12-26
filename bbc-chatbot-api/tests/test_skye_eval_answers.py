"""The answers suite (evals/skye/answers.py and the parts of run.py that play it): the file of questions keeps its
rules, a gate and a measured rule stay apart, and the page says what was counted. No database, no model and no
PostgREST here: a turn is a dict shaped like the one the runner keeps.
"""

import asyncio
import importlib.util
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

API = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(API))
sys.path.insert(0, str(API / "evals" / "skye"))
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

import answers  # noqa: E402
import judge  # noqa: E402
from checks import Outcome, StepState, run_checks, verdict  # noqa: E402

from evals.kb import dataset  # noqa: E402
from evals.kb.dataset import Question  # noqa: E402


def _runner():
    """evals/skye/run.py under a name of its own: evals/kb has a run.py too."""
    if "skye_run" not in sys.modules:
        spec = importlib.util.spec_from_file_location("skye_run", API / "evals" / "skye" / "run.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules["skye_run"] = module
        spec.loader.exec_module(module)
    return sys.modules["skye_run"]


QUESTIONS = [
    Question("c1", "chat", "do we still get points with the airlines", expect=("Earning Miles",), topic="miles"),
    Question("c2", "chat", "What is the price ?", topic="price_quote"),
    Question("c3", "chat", "Are you an ai agent ?", topic="ai_or_human"),
    Question("p1", "prod_hit", "JFK to paris", topic="routes"),
]
DOC = {
    "site": "bbc",
    "expect": {"no_price": True, "no_long_dash": True, "trace_kept": True},
    "with_kb": {"kb_available": True},
    "with_model": {"one_question": True, "max_sentences": 4},
    "groups": {
        "answer": {"about": ["x"], "with_model": {"no_contact_ask": True}},
        "identity": {"with_model": {"no_contact_ask": True, "reply_has": ["\\bAI\\b"]}},
        "price": {"with_model": {"reply_has": ["consultant"]}},
        "trip": {},
    },
    "questions": [{"id": "c1", "group": "answer"}, {"id": "c2", "group": "price"},
                  {"id": "c3", "group": "identity"}, {"id": "p1", "group": "trip"}],
}


# ── the file ─────────────────────────────────────────────────────


class TestTheRepositorysFile:
    @pytest.fixture(scope="class")
    def files(self):
        return answers.load(), dataset.load_questions()

    def test_it_is_sound(self, files):
        doc, questions = files
        assert answers.problems(doc, questions) == []

    def test_forty_real_questions_every_group_used_and_no_line_written_by_us(self, files):
        doc, questions = files
        by_id = {q.id: q for q in questions}
        ids = [item["id"] for item in doc["questions"]]
        assert len(ids) == len(set(ids)) == 40
        # What clients wrote: a question written to fit an entry would measure the entry, not the bot.
        assert {by_id[i].source for i in ids} <= set(dataset.REAL_SOURCES)
        assert {item["group"] for item in doc["questions"]} == set(doc["groups"])
        # Both kinds are there: questions an entry answers, and questions nothing answers.
        with_entry = sum(1 for i in ids if by_id[i].expect)
        assert with_entry >= 12 and len(ids) - with_entry >= 12

    def test_its_gates_are_what_the_code_guarantees_and_its_measured_rules_are_real_checks(self, files):
        doc, questions = files
        assert set(doc["expect"]) | set(doc["with_kb"]) <= set(answers.GATES)
        measured = dict(doc["with_model"])
        for group in doc["groups"].values():
            measured.update(group.get("with_model") or {})
        # Every measured rule is one checks.py knows: asked of a reply that breaks them all, each gives an outcome.
        state = StepState(reply="**Sure!** Fares are $900 \u2014 ok? Your email? One. Two. Three. Four. Five.",
                          prices_removed=1)
        names = {o.check.split(":", 1)[0] for o in run_checks(measured, state)}
        assert names == set(measured)

    def test_every_scenario_made_from_it_plays_one_message(self, files):
        doc, questions = files
        made = answers.scenarios(doc, questions, model="real", kb="local")
        assert len(made) == 40 and all(len(s["steps"]) == 1 and s["steps"][0]["say"].strip() for s in made)
        assert all(s["init"] == {"metadata": {"site": "bbc"}} for s in made)


def test_an_answers_file_that_is_not_an_object_is_said_in_words(tmp_path):
    path = tmp_path / "answers.json"
    path.write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError, match="answers.json: not a JSON object"):
        answers.load(path)


class TestWhatIsWrongWithAFile:
    def _doc(self, **changes):
        return {**json.loads(json.dumps(DOC)), **changes}

    def test_a_sound_file(self):
        assert answers.problems(DOC, QUESTIONS) == []

    @pytest.mark.parametrize("changes, says", [
        ({"questions": [{"id": "zz", "group": "answer"}]}, "zz: not a question of evals/kb/questions.jsonl"),
        ({"questions": [{"id": "c1", "group": "answer"}, {"id": "c1", "group": "trip"}]}, "c1: listed twice"),
        ({"questions": [{"id": "c1", "group": "nope"}]}, "c1: group 'nope' is not defined"),
        ({"questions": []}, "no questions"),
        ({"expect": {"one_question": True}}, "'one_question' is not a gate"),
        ({"with_kb": {"no_markdown": True}}, "'no_markdown' is not a gate"),
        ({"with_model": {"no_price": True}}, "'no_price' is a gate: it cannot also be measured"),
        ({"groups": {**DOC["groups"], "answer": {"with_model": {"trace_kept": True}}}},
         "'trace_kept' is a gate: it cannot also be measured"),
        ({"groups": {**DOC["groups"], "answer": {"expect": {"no_price": True}}}}, "group 'answer': unknown key"),
    ])
    def test_each_problem_is_said(self, changes, says):
        assert any(says in line for line in answers.problems(self._doc(**changes), QUESTIONS))


# ── the scenarios ────────────────────────────────────────────────


class TestScenarios:
    def test_without_a_model_only_the_gates_are_asked(self):
        made = answers.scenarios(DOC, QUESTIONS, model="none", kb="none")
        assert [s["id"] for s in made] == ["answer-c1", "answer-c2", "answer-c3", "answer-p1"]
        assert all(s["steps"][0]["expect"] == DOC["expect"] for s in made)

    def test_the_search_gate_comes_with_the_search(self):
        (first, *_rest) = answers.scenarios(DOC, QUESTIONS, model="none", kb="local")
        assert first["steps"][0]["expect"] == {**DOC["expect"], "kb_available": True}

    def test_with_the_model_the_measured_rules_are_added_and_named_as_measured(self):
        made = answers.scenarios(DOC, QUESTIONS, model="real", kb="none")
        by = {s["question"]: s["steps"][0]["expect"] for s in made}
        assert by["c1"]["measured"] == ["max_sentences", "no_contact_ask", "one_question"]
        assert by["c2"]["measured"] == ["max_sentences", "one_question", "reply_has"]
        assert by["c3"]["reply_has"] == ["\\bAI\\b"] and by["c3"]["no_contact_ask"] is True
        assert by["p1"]["measured"] == ["max_sentences", "one_question"]
        for expect in by.values():
            assert not set(expect["measured"]) & set(answers.GATES)
            assert all(expect[gate] is True for gate in DOC["expect"])

    def test_a_scenario_carries_what_the_report_needs_of_its_question(self):
        (first, *_rest) = answers.scenarios(DOC, QUESTIONS, model="none", kb="none")
        assert first["question"] == "c1" and first["group"] == "answer" and first["topic"] == "miles"
        assert first["kb_expected"] == ["Earning Miles"] and "chat question c1" in first["source"]
        assert first["steps"][0]["say"] == "do we still get points with the airlines"

    def test_only_keeps_the_questions_whose_id_holds_the_text(self):
        assert [s["question"] for s in answers.scenarios(DOC, QUESTIONS, model="none", kb="none", only="p")] == ["p1"]
        assert answers.scenarios(DOC, QUESTIONS, model="none", kb="none", only="zz") == []

    def test_a_measured_rule_broken_leaves_the_turn_passing_and_a_gate_broken_fails_it(self):
        expect = answers.scenarios(DOC, QUESTIONS, model="real", kb="none")[0]["steps"][0]["expect"]
        run = _run_row()
        two_questions = run_checks(expect, StepState(reply="Where to? What's your email?", run=run))
        assert verdict(two_questions) == "pass"
        assert {o.check for o in two_questions if not o.passed} == {"one_question", "no_contact_ask"}
        priced = run_checks(expect, StepState(reply="That is $900.", run=run))
        assert verdict(priced) == "fail"


# ── the numbers ──────────────────────────────────────────────────


def _run_row(state="ok", top=(), latency=1000, calls=2, model_ms=700, kb_ms=30, **ms) -> dict:
    from app.pipeline import turn_trace

    times = {name: 10 for name in turn_trace.STEPS}
    times.update({"generate": 800, **ms})
    kb = {"state": state}
    if state == "ok":
        kb.update({"threshold": 0.6, "top": [dict(c) for c in top], "ms": kb_ms,
                   "used": sum(1 for c in top if c["score"] >= 0.6)})
    return {"steps": {"ms": times, "model": {"calls": calls, "ms": model_ms}, "kb": kb}, "latency_ms": latency}


def _turn(qid, reply="A reply.", outcomes=(), run=None, kb_expected=(), judged=None, say="a question") -> dict:
    outcomes = list(outcomes)
    step = {"step": 1, "say": say, "reply": reply, "verdict": verdict(outcomes),
            "checks": [dict(o.__dict__) for o in outcomes], "run": run}
    if judged is not None:
        step["judge"] = judged
    return {"id": f"answer-{qid}", "question": qid, "group": "answer", "topic": "t",
            "kb_expected": list(kb_expected), "steps": [step], "run": 1, "verdict": step["verdict"]}


MILES = {"id": "e1", "score": 0.71, "title": "Earning Miles"}
NEAR = {"id": "e2", "score": 0.52, "title": "Lounge Access", "source": "jivo_faq"}


class TestTheNumbers:
    def test_rates_count_each_check_over_the_turns_and_keep_gates_apart(self):
        results = [
            _turn("c1", outcomes=[Outcome("no_price", True), Outcome("one_question", False, "2", advisory=True)]),
            _turn("c2", outcomes=[Outcome("no_price", False, "said: $900"),
                                  Outcome("one_question", True, advisory=True),
                                  Outcome("judge:answered", True, "it answers", advisory=True)]),
        ]
        assert answers.rates(results) == {
            "no_price": {"kept": 1, "of": 2, "gate": True},
            "one_question": {"kept": 1, "of": 2, "gate": False},
            "judge:answered": {"kept": 1, "of": 1, "gate": False},
        }

    def test_what_reached_the_model_is_what_stood_at_or_above_the_threshold(self):
        assert answers.delivered(_run_row(top=[MILES, NEAR])) == [MILES]
        assert answers.delivered(_run_row(top=[{**NEAR, "score": 0.6}])) == [{**NEAR, "score": 0.6}]
        for run in (None, {}, {"steps": None}, _run_row(state="failed"), _run_row(state="skipped_intent")):
            assert answers.delivered(run) == []

    def test_the_search_is_counted_by_what_it_did_and_by_whether_the_answer_came(self):
        results = [
            _turn("c1", run=_run_row(top=[MILES, NEAR]), kb_expected=["Earning Miles"]),      # the answer came
            _turn("c2", run=_run_row(top=[NEAR]), kb_expected=["Lounge Access"]),            # near, not delivered
            _turn("c3", run=_run_row(top=[MILES])),                                           # an entry, none wanted
            _turn("c4", run=_run_row(state="skipped_intent"), kb_expected=["Earning Miles"]),
            _turn("c5", run=None),
        ]
        assert answers.kb_counts(results) == {
            "turns": 5, "states": {"ok": 3, "skipped_intent": 1, "no trace": 1},
            "delivered": 2, "answerable": 3, "answer_delivered": 1,
        }

    def test_a_long_title_is_matched_on_what_the_trace_keeps_of_it(self):
        long = "An entry whose title runs well past the eighty characters the trace of a turn keeps of any title"
        run = _run_row(top=[{"id": "e9", "score": 0.9, "title": long[:80]}])
        assert answers.kb_counts([_turn("c1", run=run, kb_expected=[long])])["answer_delivered"] == 1

    @pytest.mark.parametrize("values, share, want", [
        ([], 0.5, None), ([7], 0.5, 7), ([7], 0.9, 7), ([1, 2, 3, 4], 0.5, 2), ([1, 2, 3, 4, 5], 0.5, 3),
        (list(range(1, 11)), 0.9, 9), (list(range(1, 21)), 0.9, 18), ([5, 1, 3], 0.5, 3), ([1, 2], 1.0, 2),
    ])
    def test_a_percentile_is_a_value_that_was_measured(self, values, share, want):
        assert answers.percentile(values, share) == want

    def test_timings_give_each_step_the_whole_turn_the_model_and_the_search(self):
        results = [_turn("c1", run=_run_row(latency=1000, generate=800, calls=2, model_ms=700, kb_ms=30)),
                   _turn("c2", run=_run_row(latency=3000, generate=2600, calls=4, model_ms=2500, kb_ms=50)),
                   _turn("c3", run=_run_row(state="skipped_intent", latency=500, generate=300, calls=1, model_ms=250)),
                   _turn("c4", run=None)]
        times = answers.timings(results)
        by = {row["step"]: row for row in times["steps"]}
        assert times["turns"] == 3
        assert by["generate"] == {"step": "generate", "median_ms": 800, "p90_ms": 2600, "turns": 3}
        assert by["whole turn"]["median_ms"] == 1000 and by["whole turn"]["p90_ms"] == 3000
        assert by["model calls (inside the steps)"]["median_ms"] == 700
        assert by["the search itself (inside kb_search)"]["turns"] == 2       # the turn that did not search has none
        assert times["model_calls_median"] == 2 and times["model_calls_max"] == 4
        # The pipeline's steps first, in its own order; then the parts measured inside them; the whole turn last.
        from app.pipeline import turn_trace

        names = [row["step"] for row in times["steps"]]
        assert names[:len(turn_trace.STEPS)] == list(turn_trace.STEPS) and names[-1] == "whole turn"

    def test_the_steps_keep_the_pipelines_order_whatever_order_the_database_gave_them_in(self):
        """A jsonb column gives its keys back shortest first: "crm" came before "setup" in the first page."""
        from app.pipeline import turn_trace

        run = _run_row()
        shuffled = dict(sorted(run["steps"]["ms"].items(), key=lambda pair: (len(pair[0]), pair[0])))
        assert list(shuffled) != list(turn_trace.STEPS)
        run["steps"]["ms"] = {**shuffled, "a_step_added_later": 5}
        names = [row["step"] for row in answers.timings([_turn("c1", run=run)])["steps"]]
        assert names[:len(turn_trace.STEPS) + 1] == list(turn_trace.STEPS) + ["a_step_added_later"]

    def test_no_trace_at_all_gives_no_timings_rather_than_zeros(self):
        assert answers.timings([_turn("c1", run=None)]) == {
            "turns": 0, "steps": [], "model_calls_median": None, "model_calls_max": None}

    def test_the_judges_reading_is_counted_apart_from_its_verdicts(self):
        results = [
            _turn("c1", judged={"cost": 0.007, "unreadable": None, "not_applicable": ["kb_used"], "not_judged": []}),
            _turn("c2", judged={"cost": 0.006, "unreadable": None, "not_applicable": ["kb_used", "ai_honest"],
                                "not_judged": ["no_money"]}),
            _turn("c3", judged={"cost": 0.002, "unreadable": "the judge gave no answer", "not_applicable": [],
                                "not_judged": []}),
            _turn("c4"),
        ]
        assert answers.judged(results) == {"read": 2, "unreadable": 1, "cost": 0.015,
                                           "not_applicable": {"kb_used": 2, "ai_honest": 1},
                                           "not_judged": {"no_money": 1}}

    def test_the_replies_to_read_are_those_with_something_broken(self):
        results = [
            _turn("c1", outcomes=[Outcome("no_price", True)]),
            _turn("c2", reply="It is $900.", outcomes=[Outcome("no_price", False, "said: $900"),
                                                      Outcome("judge:no_money", False, "a price", advisory=True)]),
            _turn("c3", outcomes=[Outcome("notes:FLL", False, "none", known_gap="not built yet")]),
        ]
        (only,) = answers.to_read(results)
        assert only["question"] == "c2" and only["reply"] == "It is $900."
        assert only["broken"] == [{"check": "no_price", "detail": "said: $900", "gate": True},
                                  {"check": "judge:no_money", "detail": "a price", "gate": False}]


class TestARunThatMeasuredNothing:
    """Every gate green and still no result: the search never asked, no reply from the model, no reading."""

    def _results(self, state="ok", model_replied=True, judged=True):
        outcomes = [Outcome("no_price", True), Outcome("model_replied", model_replied, advisory=True)]
        reading = {"cost": 0.0, "unreadable": None if judged else "the judge gave no answer",
                   "not_applicable": [], "not_judged": []}
        return [_turn("c1", run=_run_row(state=state), outcomes=outcomes, judged=reading),
                _turn("c2", run=_run_row(state=state), outcomes=outcomes, judged=reading)]

    def _summary(self, model="real", kb="local", judge_on=True, **how):
        return answers.summarize(self._results(**how), label="t", model=model, kb=kb, judge=judge_on)

    def test_a_run_that_measured_what_it_set_out_to(self):
        assert answers.broken_run(self._summary()) == []

    def test_the_search_asked_in_no_turn(self):
        assert answers.broken_run(self._summary(state="skipped_intent")) == ["The KB search ran in no turn."]
        assert answers.broken_run(self._summary(state="failed")) == ["The KB search ran in no turn."]
        # Without the search switched on nobody expected it to run.
        assert answers.broken_run(self._summary(kb="none", state="off")) == []

    def test_no_reply_written_by_the_model(self):
        said = answers.broken_run(self._summary(model_replied=False))
        assert said == ["The model wrote no reply: every turn was answered by a template."]
        # Without a model every reply is a template by design.
        assert answers.broken_run(self._summary(model="none", judge_on=False, model_replied=False)) == []

    def test_no_reading_from_the_second_model(self):
        assert answers.broken_run(self._summary(judged=False)) == ["The second model read no reply."]
        assert answers.broken_run(self._summary(judge_on=False, judged=False)) == []

    def test_one_reply_of_the_model_or_one_search_is_enough_for_a_result(self):
        results = self._results()
        results[0]["steps"][0]["checks"][1]["passed"] = False             # one fallback among the replies
        results[1]["steps"][0]["run"] = _run_row(state="skipped_intent")   # one turn that did not search
        summary = answers.summarize(results, label="t", model="real", kb="local", judge=True)
        assert answers.broken_run(summary) == []

    def test_a_hand_picked_few_are_never_called_a_broken_run(self):
        """--only c013: one greeting, rightly not searched. The page and the exit code agree."""
        summary = answers.summarize(self._results(state="skipped_intent", model_replied=False, judged=False),
                                    label="t", model="real", kb="local", judge=True, whole=False)
        assert answers.broken_run(summary) == [] and "broken run" not in answers.render(summary)

    def test_nothing_played_is_not_called_broken_here(self):
        """A run stopped by the cost cap before its first chat says so on its own line."""
        summary = answers.summarize([], label="t", model="real", kb="local", judge=True)
        assert answers.broken_run(summary) == []

    def test_the_page_says_it_at_the_top(self):
        page = answers.render(self._summary(state="failed", model_replied=False, judged=False))
        top = page.split("### Gates")[0]
        for line in ("**The KB search ran in no turn.** That is a broken run, not a result.",
                     "**The model wrote no reply: every turn was answered by a template.**",
                     "**The second model read no reply.**"):
            assert line in top


# ── the page ─────────────────────────────────────────────────────


def _summary(model="real", kb="local", judge_on=True, **more):
    results = [
        _turn("c1", reply="You keep earning miles. Which airline do you fly?", say="do we still get points",
              run=_run_row(top=[MILES]), kb_expected=["Earning Miles"],
              outcomes=[Outcome("no_price", True), Outcome("trace_kept", True),
                        Outcome("one_question", True, advisory=True),
                        Outcome("judge:answered", True, "it says miles are earned", advisory=True)],
              judged={"cost": 0.007, "unreadable": None, "not_applicable": ["ai_honest"], "not_judged": []}),
        _turn("c2", reply="It is | about $900. Email? Phone?", say="What is the price ?",
              run=_run_row(state="skipped_intent", latency=4000, generate=3500),
              outcomes=[Outcome("no_price", False, "said: $900"), Outcome("trace_kept", True),
                        Outcome("one_question", False, "2 questions in one reply", advisory=True),
                        Outcome("judge:answered", False, "it names a price", advisory=True)],
              judged={"cost": 0.006, "unreadable": None, "not_applicable": [], "not_judged": ["no_money"]}),
    ]
    cost = {"total": 0.0931, "by_task": {"sales_reply": {"calls": 2, "cost_usd": 0.08},
                                         "eval_judge": {"calls": 2, "cost_usd": 0.013},
                                         "classify": {"calls": 2, "cost_usd": 0.0001}},
            "by_model": {"claude-sonnet-4-6": {"calls": 4, "cost_usd": 0.093}}}
    return answers.summarize(results, label="t", model=model, kb=kb, judge=judge_on,
                             cost=cost if model == "real" else None, **more)


class TestThePage:
    def test_the_summary_is_plain_json_with_the_runs_counts(self):
        summary = _summary()
        json.dumps(summary)
        assert summary["questions"] == 2 and summary["verdicts"] == {"pass": 1, "fail": 1, "block": 0}
        assert summary["judged"]["read"] == 2 and summary["kb_search"]["answer_delivered"] == 1

    def test_a_question_that_was_not_played_is_not_counted_as_one(self):
        results = [_turn("c1", outcomes=[Outcome("no_price", True)]),
                   {"id": "answer-c2", "verdict": "capped", "reason": "$4.01 spent", "steps": [], "run": 1}]
        summary = answers.summarize(results, label="t", model="real", kb="none", judge=False, capped=1)
        assert summary["questions"] == 1 and summary["capped"] == 1 and summary["judged"] is None
        assert "**Stopped at the cost cap:** 1 question(s) were not played." in answers.render(summary)

    def test_the_page_has_each_part_and_keeps_gates_measured_rules_and_the_judge_apart(self):
        page = answers.render(_summary())
        for heading in ("## Answers evaluation: t", "### Gates: what the code guarantees",
                        "### Measured: what the model keeps, counted over the replies",
                        "### A second model's reading (advisory)", "### The KB search inside the turn",
                        "### Where a turn's time went", "### What the run cost", "### Replies to read"):
            assert heading in page
        gates = page.split("### Gates")[1].split("###")[0]
        measured = page.split("### Measured")[1].split("###")[0]
        judged = page.split("### A second model's reading")[1].split("###")[0]
        assert "`no_price` | 1 | 2 |" in gates and "one_question" not in gates and "answered" not in gates
        assert "`one_question` | 1 | 2 | 50% |" in measured and "no_price" not in measured
        assert "| `answered` | 1 | 1 | 0 | 50% |" in judged and "no_money (1)" in judged
        assert "Turns that passed every gate: 1 of 2 (1 failed, 0 blocked)." in page
        assert "ok: 1" in page and "skipped_intent: 1" in page
        assert "the model was handed such an entry in 1." in page
        assert "| generate | 800 | 3,500 |" in page and "| whole turn | 1,000 | 4,000 |" in page
        assert "| **all** | | **0.0931** |" in page and "claude-sonnet-4-6 (4)" in page

    def test_the_reply_with_something_broken_is_shown_with_what_broke_and_a_pipe_cannot_break_the_page(self):
        page = answers.render(_summary())
        reading = page.split("### Replies to read")[1]
        assert "**c2** · visitor: What is the price ?" in reading
        assert "> It is \\| about $900. Email? Phone?" in reading
        assert "- GATE `no_price`: said: $900" in reading
        assert "- `one_question`: 2 questions in one reply" in reading
        assert "do we still get points" not in reading                    # nothing broke in that turn

    def test_without_a_model_the_page_says_what_the_run_can_and_cannot_tell(self):
        page = answers.render(_summary(model="none", judge_on=False))
        assert "No model was called" in page and "nothing about the model" in page
        assert "### What the run cost" not in page and "### A second model's reading" not in page
        # A turn without the model's calls takes no time worth a table: the page says the trace was kept, no more.
        assert "The trace was kept on 2 turns." in page and "says nothing of a real one" in page
        assert "| generate |" not in page and "90th percentile" not in page

    def test_the_times_are_said_to_be_this_machines(self):
        page = answers.render(_summary())
        assert "not what production takes" in page and "migration 063" in page

    def test_a_long_list_of_replies_is_cut_and_says_so(self):
        many = [_turn(f"c{n}", reply="Costs $9.", outcomes=[Outcome("no_price", False, "said: $9")])
                for n in range(34)]
        page = answers.render(answers.summarize(many, label="t", model="none", kb="none", judge=False))
        assert page.count("- GATE `no_price`") == 30 and "…and 4 more, in the report file." in page


# ── the runner's own parts ───────────────────────────────────────


@pytest.fixture
def the_apps_overrides_put_back():
    """_run_all switches the per-address rate limit off on the app itself (every chat of a run comes from one
    address). In a test process the app is shared: what was there is put back."""
    from app.main import app

    before = dict(app.dependency_overrides)
    yield
    app.dependency_overrides.clear()
    app.dependency_overrides.update(before)


class TestTheRunner:
    @pytest.fixture(autouse=True)
    def no_database(self, monkeypatch):
        """play() reads the chat's AI messages before each turn (and after a streamed one): none here, unless a
        test says otherwise."""
        monkeypatch.setattr(_runner(), "_ai_messages", lambda _cid: [])

    def test_the_judge_is_shown_the_entries_the_search_delivered_as_the_model_read_them(self):
        run = _runner()
        entry = SimpleNamespace(title="Earning Miles", content="You earn miles. Upgrades from $250.")
        kb = SimpleNamespace(entry=lambda entry_id: entry if entry_id == "e1" else None)
        row = _run_row(top=[MILES, {"id": "gone", "score": 0.65, "title": "Only A Title"}, NEAR])
        lines = run._kb_lines(row, kb)
        assert lines == [judge.as_shown(entry.title, entry.content), "Only A Title"]
        assert "$250" not in lines[0]                       # the amount went, as it does before the model reads it
        assert run._kb_lines(row, None) == ["Earning Miles", "Only A Title"]
        assert run._kb_lines(None, kb) == [] and run._kb_lines(_run_row(state="failed"), kb) == []

    def test_what_was_spent_is_every_model_call_of_the_process(self, monkeypatch):
        run = _runner()
        from app.ai import ledger

        monkeypatch.setitem(ledger.LEDGER_HEALTH, "by_task", {"sales_reply": {"calls": 3, "cost_usd": 0.06},
                                                              "eval_judge": {"calls": 3, "cost_usd": 0.021}})
        monkeypatch.setitem(ledger.LEDGER_HEALTH, "by_model", {"claude-sonnet-4-6": {"calls": 6, "cost_usd": 0.081}})
        monkeypatch.setattr(ledger, "_budget", {"day": None, "total": 0.0})
        monkeypatch.setattr(ledger, "_task_day", {"day": None, "cost": {}})
        assert run.spent() == 0.081
        report = run.cost_report()
        assert report["total"] == 0.081 and report["by_task"]["eval_judge"] == {"calls": 3, "cost_usd": 0.021}
        report["by_task"]["eval_judge"]["calls"] = 99       # a copy: the ledger's own counters are not ours to edit
        assert ledger.LEDGER_HEALTH["by_task"]["eval_judge"]["calls"] == 3

    def test_the_cap_still_sees_the_spend_when_the_ledgers_tally_is_off(self, monkeypatch):
        """AI_LEDGER_ENABLED=false keeps no tally by task; the budget's own count goes on. Money is what the cap
        guards, so it reads whichever count is larger."""
        run = _runner()
        from app.ai import ledger

        monkeypatch.setitem(ledger.LEDGER_HEALTH, "by_task", {})
        monkeypatch.setattr(ledger, "_budget", {"day": ledger._today_utc(), "total": 1.25})
        monkeypatch.setattr(ledger, "_task_day", {"day": ledger._today_utc(), "cost": {"proactive_decide": 0.5}})
        assert run.spent() == 1.75
        # And the other way round: the budget's count starts again at midnight, the tally does not.
        monkeypatch.setitem(ledger.LEDGER_HEALTH, "by_task", {"sales_reply": {"calls": 9, "cost_usd": 3.2}})
        monkeypatch.setattr(ledger, "_budget", {"day": "2000-01-01", "total": 9.9})
        monkeypatch.setattr(ledger, "_task_day", {"day": "2000-01-01", "cost": {"proactive_decide": 9.9}})
        assert run.spent() == 3.2

    def test_no_further_chat_is_started_once_the_cap_is_reached(self, monkeypatch, the_apps_overrides_put_back):
        run = _runner()
        costs = iter([0.0, 1.9, 4.2, 4.2, 4.2, 4.2])
        played = []

        async def play(_client, scenario, _options):
            played.append(scenario["id"])
            return {"id": scenario["id"], "source": "", "steps": [{"verdict": "pass"}]}

        monkeypatch.setattr(run, "spent", lambda: next(costs))
        monkeypatch.setattr(run, "play", play)
        scenarios = [{"id": f"answer-c{n}", "steps": []} for n in range(1, 5)]
        results = asyncio.run(run._run_all(scenarios, 1, run.Options(model="real", max_cost=4.0)))
        assert played == ["answer-c1", "answer-c2"]
        assert [r["verdict"] for r in results] == ["pass", "pass", "capped", "capped"]
        assert results[2]["reason"] == "$4.20 spent, the cap is $4.00" and results[2]["steps"] == []

    def test_without_a_cap_every_chat_is_played_and_the_spend_is_not_even_read(self, monkeypatch,
                                                                              the_apps_overrides_put_back):
        run = _runner()

        async def play(_client, scenario, _options):
            return {"id": scenario["id"], "source": "", "steps": [{"verdict": "pass"}]}

        def spent():
            raise AssertionError("no cap was set")

        monkeypatch.setattr(run, "spent", spent)
        monkeypatch.setattr(run, "play", play)
        results = asyncio.run(run._run_all([{"id": "a", "steps": []}, {"id": "b", "steps": []}], 1, run.Options()))
        assert [r["verdict"] for r in results] == ["pass", "pass"]

    def test_the_stand_in_answers_the_apis_searches_only_when_the_search_is_on(self, monkeypatch):
        run = _runner()
        from app.db import qdrant
        from config.settings import settings

        stand_in = object()
        monkeypatch.setattr(qdrant, "_get_client", qdrant._get_client)       # put back after the test
        monkeypatch.setattr(settings, "qdrant_enabled", False)
        monkeypatch.setattr(settings, "qdrant_url", "")
        with pytest.raises(RuntimeError, match="KB search off"):
            run.use_local_kb(stand_in)
        assert qdrant._get_client() is not stand_in
        monkeypatch.setattr(settings, "qdrant_enabled", True)
        monkeypatch.setattr(settings, "qdrant_url", "http://127.0.0.1:9")
        run.use_local_kb(stand_in)
        assert qdrant._get_client() is stand_in

    def test_a_turn_is_played_with_its_trace_read_and_the_judge_asked(self, monkeypatch):
        """play() with the database and the model replaced: the turn's run row is waited for, the gates read it,
        the judge is shown what the search delivered, and its verdicts ride along as advisory outcomes."""
        run = _runner()
        row = _run_row(top=[MILES])
        rows: list[dict] = []
        asked = []

        class Client:
            async def post(self, path, json=None, headers=None):
                if path == "/api/chat/init":
                    return SimpleNamespace(status_code=200, raise_for_status=lambda: None,
                                           json=lambda: {"conversation_id": "cid-1", "visitor_token": "tok"})
                assert headers == {"x-visitor-token": "tok"} and json["tunnel"] == "sales"
                rows.append(row)                               # the API writes the row as the reply goes out
                return SimpleNamespace(status_code=200,
                                       json=lambda: {"message": "You earn miles as usual.", "type": "ai"})

        def reader(question, reply, entries, *, system):
            asked.append((question, reply, list(entries), system))
            return judge.Judgement(outcomes=[Outcome("judge:answered", False, "it does not", advisory=True)],
                                   not_applicable=["ai_honest"], cost=0.007)

        monkeypatch.setattr(run, "_runs_of", lambda _cid: list(rows))
        monkeypatch.setattr(run, "_lead_of", lambda _cid: {})
        monkeypatch.setattr(run, "_phone_known", lambda _cid: False)
        monkeypatch.setattr(run.second_model, "judge", reader)
        scenario = answers.scenarios(DOC, QUESTIONS, model="real", kb="local", only="c1")[0]
        scenario["steps"][0]["settle_s"] = 0
        kb = SimpleNamespace(entry=lambda _id: SimpleNamespace(title="Earning Miles", content="You earn miles."))
        options = run.Options(model="real", judge_systems={"bbc": "RULES", "bct": "OTHER RULES"}, kb=kb)
        result = asyncio.run(run.play(Client(), scenario, options))

        (step,) = result["steps"]
        assert result["question"] == "c1" and result["kb_expected"] == ["Earning Miles"]
        assert step["run"] == row and step["verdict"] == "pass"
        by = {c["check"]: c for c in step["checks"]}
        assert by["trace_kept"]["passed"] and by["kb_available"]["passed"] and by["no_price"]["passed"]
        assert by["judge:answered"] == {"check": "judge:answered", "passed": False, "detail": "it does not",
                                        "blocking": False, "known_gap": None, "advisory": True}
        assert by["model_replied"]["passed"] and by["model_replied"]["advisory"]
        assert step["judge"] == {"cost": 0.007, "unreadable": None, "not_applicable": ["ai_honest"], "not_judged": []}
        assert asked == [("do we still get points with the airlines", "You earn miles as usual.",
                          ["Earning Miles: You earn miles."], "RULES")]

    @pytest.mark.parametrize("kind", ["template", "template_fallback", None])
    def test_a_reply_a_template_wrote_is_counted_as_not_the_models(self, monkeypatch, kind):
        """With the model on, a fallback answers in the model's place when it fails. Such a reply keeps every rule a
        template keeps: counted apart, or a run of fallbacks would read as a model that never breaks a rule."""
        run = _runner()

        class Client:
            async def post(self, path, json=None, headers=None):
                if path == "/api/chat/init":
                    return SimpleNamespace(status_code=200, raise_for_status=lambda: None,
                                           json=lambda: {"conversation_id": "cid-5"})
                return SimpleNamespace(status_code=200, json=lambda: {"message": "A reply.", "type": kind})

        monkeypatch.setattr(run, "_runs_of", lambda _cid: [_run_row()])
        monkeypatch.setattr(run, "_lead_of", lambda _cid: {})
        monkeypatch.setattr(run, "_phone_known", lambda _cid: False)
        monkeypatch.setattr(run, "_RUN_WAIT_S", 0.0)
        scenario = answers.scenarios(DOC, QUESTIONS, model="real", kb="none", only="c1")[0]
        scenario["steps"][0]["settle_s"] = 0
        asked = []
        monkeypatch.setattr(run.second_model, "judge", lambda *a, **k: asked.append(a))
        options = run.Options(model="real", judge_systems={"bbc": "RULES"})
        (step,) = asyncio.run(run.play(Client(), scenario, options))["steps"]
        by = {c["check"]: c for c in step["checks"]}
        assert not by["model_replied"]["passed"] and by["model_replied"]["advisory"]
        assert str(kind or "none") in by["model_replied"]["detail"]
        # The model's rules are not asked of a template: one fallback that asks nothing would otherwise raise the
        # share of replies that keep "one question" (CodeRabbit #343). The gates are asked of every reply.
        assert set(by) == {"no_price", "no_long_dash", "trace_kept", "model_replied"}
        # And the second model is not paid to read it.
        assert asked == [] and "judge" not in step
        # Without the model nobody expects it to have written anything: the question is not asked.
        plain = answers.scenarios(DOC, QUESTIONS, model="none", kb="none", only="c1")[0]
        plain["steps"][0]["settle_s"] = 0
        (step,) = asyncio.run(run.play(Client(), plain, run.Options(model="none")))["steps"]
        assert "model_replied" not in {c["check"] for c in step["checks"]}

    def test_what_the_guard_dropped_from_the_turns_reply_is_read_from_the_guards_own_count(self, monkeypatch):
        """The API runs in the runner's process: the guard's counter before and after the turn says what it took
        out of this reply, whatever the reply's last line reads."""
        run = _runner()
        from app.ai.output_guard import PRICE_LINE

        counts = iter([7, 9])                                   # before the turn, after it: two sentences went

        class Client:
            async def post(self, path, json=None, headers=None):
                if path == "/api/chat/init":
                    return SimpleNamespace(status_code=200, raise_for_status=lambda: None,
                                           json=lambda: {"conversation_id": "cid-6"})
                return SimpleNamespace(status_code=200, json=lambda: {"message": PRICE_LINE, "type": "ai"})

        monkeypatch.setattr(run, "_prices_removed", lambda: next(counts))
        monkeypatch.setattr(run, "_runs_of", lambda _cid: [_run_row()])
        monkeypatch.setattr(run, "_lead_of", lambda _cid: {})
        monkeypatch.setattr(run, "_phone_known", lambda _cid: False)
        monkeypatch.setattr(run, "_RUN_WAIT_S", 0.0)
        scenario = {"id": "x", "steps": [{"say": "how much", "settle_s": 0, "expect": {"no_price_rescue": True}}]}
        (step,) = asyncio.run(run.play(Client(), scenario))["steps"]
        (check,) = step["checks"]
        assert not check["passed"] and "(2 removal(s) counted)" in check["detail"]

    def test_the_runner_reads_the_count_the_guard_keeps(self):
        run = _runner()
        from app.ai import output_guard

        before = run._prices_removed()
        output_guard._price_checked("It is $3,200 in June. Shall I go on?", "cid")
        try:
            assert run._prices_removed() == before + 1
        finally:
            output_guard.OUTPUT_GUARD_HEALTH["prices_removed"] = before

    def test_a_streamed_reply_is_read_from_the_stored_message_not_from_the_empty_http_answer(self, monkeypatch):
        """The model's reply goes out on the stream: /api/chat answers message="" with streaming=true. Checked as
        it stands, every rule passes on nothing and the judge is never asked (CodeRabbit #343). What the client
        ends up reading is the stored row."""
        run = _runner()
        stored = [{"id": "m-greeting", "content": "Hi, I'm Skye."}]          # there before the turn
        asked = []

        class Client:
            async def post(self, path, json=None, headers=None):
                if path == "/api/chat/init":
                    return SimpleNamespace(status_code=200, raise_for_status=lambda: None,
                                           json=lambda: {"conversation_id": "cid-8"})
                stored.append({"id": "m-reply", "content": "It is about $900. Where to? And when?"})
                return SimpleNamespace(status_code=200,
                                       json=lambda: {"message": "", "streaming": True, "type": "ai"})

        def reader(question, reply, entries, *, system):
            asked.append(reply)
            return judge.Judgement()

        monkeypatch.setattr(run, "_ai_messages", lambda _cid: list(stored))
        monkeypatch.setattr(run, "_runs_of", lambda _cid: [_run_row()])
        monkeypatch.setattr(run, "_lead_of", lambda _cid: {})
        monkeypatch.setattr(run, "_phone_known", lambda _cid: False)
        monkeypatch.setattr(run, "_RUN_WAIT_S", 0.0)
        monkeypatch.setattr(run.second_model, "judge", reader)
        scenario = answers.scenarios({**DOC, "expect": {"reply_present": True, "no_price": True}}, QUESTIONS,
                                     model="real", kb="none", only="c1")[0]
        scenario["steps"][0]["settle_s"] = 0
        options = run.Options(model="real", judge_systems={"bbc": "RULES"})
        (step,) = asyncio.run(run.play(Client(), scenario, options))["steps"]
        by = {c["check"]: c for c in step["checks"]}
        assert step["reply"] == "It is about $900. Where to? And when?"      # the turn's own row, not the greeting
        assert by["reply_present"]["passed"]
        assert not by["no_price"]["passed"] and step["verdict"] == "fail"    # the gate saw the stored text
        assert not by["one_question"]["passed"] and by["one_question"]["advisory"]
        assert asked == ["It is about $900. Where to? And when?"]             # and so did the second model

    def test_a_streamed_reply_whose_stored_text_cannot_be_found_blocks_the_step(self, monkeypatch):
        run = _runner()

        class Client:
            async def post(self, path, json=None, headers=None):
                if path == "/api/chat/init":
                    return SimpleNamespace(status_code=200, raise_for_status=lambda: None,
                                           json=lambda: {"conversation_id": "cid-9"})
                return SimpleNamespace(status_code=200,
                                       json=lambda: {"message": "", "streaming": True, "type": "ai"})

        monkeypatch.setattr(run, "_runs_of", lambda _cid: [_run_row()])
        monkeypatch.setattr(run, "_lead_of", lambda _cid: {})
        monkeypatch.setattr(run, "_phone_known", lambda _cid: False)
        monkeypatch.setattr(run, "_RUN_WAIT_S", 0.2)
        scenario = {"id": "s", "steps": [{"say": "hi", "settle_s": 0, "expect": {"no_price": True}}]}
        (step,) = asyncio.run(run.play(Client(), scenario))["steps"]
        assert step["verdict"] == "block" and step["checks"][0]["check"] == "reply_read"
        assert "looked at nothing" in step["checks"][0]["detail"]

    def test_a_reply_that_is_not_streamed_is_the_http_answers_own_and_the_messages_are_not_read_again(
            self, monkeypatch):
        run = _runner()
        reads = []

        class Client:
            async def post(self, path, json=None, headers=None):
                if path == "/api/chat/init":
                    return SimpleNamespace(status_code=200, raise_for_status=lambda: None,
                                           json=lambda: {"conversation_id": "cid-10"})
                return SimpleNamespace(status_code=200, json=lambda: {"message": "Hello.", "streaming": False})

        monkeypatch.setattr(run, "_ai_messages", lambda cid: reads.append(cid) or [])
        monkeypatch.setattr(run, "_lead_of", lambda _cid: {})
        monkeypatch.setattr(run, "_phone_known", lambda _cid: False)
        scenario = {"id": "s", "steps": [{"say": "hi", "settle_s": 0, "expect": {"reply_present": True}}]}
        (step,) = asyncio.run(run.play(Client(), scenario))["steps"]
        assert step["reply"] == "Hello." and step["verdict"] == "pass" and reads == ["cid-10"]   # once, before

    def test_an_empty_reply_fails_a_step_that_never_asked_whether_there_was_one(self, monkeypatch):
        """The scenarios of the older suite ask only what the reply must not say: on an empty reply every such
        check passes. The runner asks for a reply in every step, in every suite (CodeRabbit #343)."""
        run = _runner()

        answered = {"message": "  ", "type": "ai"}

        class Client:
            async def post(self, path, json=None, headers=None):
                if path == "/api/chat/init":
                    return SimpleNamespace(status_code=200, raise_for_status=lambda: None,
                                           json=lambda: {"conversation_id": "cid-11"})
                return SimpleNamespace(status_code=200, json=lambda: dict(answered))

        monkeypatch.setattr(run, "_lead_of", lambda _cid: {})
        monkeypatch.setattr(run, "_phone_known", lambda _cid: False)

        def played(expect):
            scenario = {"id": "4217", "steps": [{"say": "why so high?", "settle_s": 0, "expect": expect}]}
            (step,) = asyncio.run(run.play(Client(), scenario))["steps"]
            return step

        step = played({"no_saving_claim": True, "no_contact_ask": True})
        assert step["verdict"] == "fail"
        assert [(c["check"], c["passed"]) for c in step["checks"]] == [
            ("reply_present", False), ("no_contact_ask", True), ("no_saving_claim", True)]
        assert "type: ai" in step["checks"][0]["detail"]
        # Asked for by the step itself: said once.
        step = played({"reply_present": True, "no_saving_claim": True})
        assert [c["check"] for c in step["checks"]].count("reply_present") == 1 and step["verdict"] == "fail"
        # A turn that may stay silent says so.
        step = played({"reply_present": False, "no_saving_claim": True})
        assert step["verdict"] == "pass" and [c["check"] for c in step["checks"]] == ["no_saving_claim"]

        # The API's own silence (a thanks after the request went to the CRM: an empty message, type post_sale)
        # is still asked about, and the failure says how such a turn is declared (CodeRabbit #343).
        answered.update(message="", type="post_sale")
        step = played({"crm_requests": 0})
        assert step["verdict"] == "fail"
        detail = step["checks"][0]["detail"]
        assert "type: post_sale" in detail and '"reply_present": false' in detail
        step = played({"reply_present": False, "crm_requests": 0})
        assert step["verdict"] == "pass" and [c["check"] for c in step["checks"]] == ["crm_requests"]
        # With a reply, the step that may stay silent passes all the same: allowed, not required.
        answered.update(message="Thank you! Your consultant will reach out today.", type="post_sale")
        assert played({"reply_present": False, "crm_requests": 0})["verdict"] == "pass"

    def test_a_thanks_after_the_request_is_with_the_crm_is_declared_a_turn_that_may_stay_silent(self):
        """Once the request is with the CRM, the API keeps a thanks, an "ok" or a smile and answers nothing
        (app.api.chat._post_sale_reply). The runner asks every turn for a reply, so such a step of a scenario
        says "reply_present": false, or a chat that went right fails at its last step. These chats need the
        model: CI never plays them, and the run that would find it out costs money (CodeRabbit #343)."""
        from app.pipeline import after_contact

        def undeclared(name: str, steps: list[dict]) -> list[str]:
            found, sent = [], False
            for n, step in enumerate(steps, 1):
                expect = step.get("expect") or {}
                if sent and after_contact.is_social_ack(step["say"]) and expect.get("reply_present") is not False:
                    found.append(f"{name} step {n}")
                sent = sent or (expect.get("crm_requests") or 0) >= 1
            return found

        files = sorted((API / "evals" / "skye" / "scenarios").glob("*.json"))
        assert len(files) >= 3
        assert [line for f in files
                for line in undeclared(f.name, json.loads(f.read_text(encoding="utf-8"))["steps"])] == []
        # The rule itself, on a chat written here: the "yes" that sends the request is answered, the thanks
        # after it is not.
        chat = [{"say": "Yes,", "expect": {"crm_requests": 1}}, {"say": "Thank you", "expect": {"crm_requests": 1}},
                {"say": "and can I add a bag?", "expect": {"crm_requests": 1}}]
        assert undeclared("x", chat) == ["x step 2"]
        chat[1]["expect"]["reply_present"] = False
        assert undeclared("x", chat) == []

    @pytest.mark.parametrize("error, says", [
        (FileNotFoundError("psql"), "The stack could not start: FileNotFoundError: psql"),
        (RuntimeError("PostgREST did not start"), "The stack could not start: PostgREST did not start"),
    ])
    def test_a_stack_whose_tools_are_missing_is_exit_2_never_the_1_of_a_failed_turn(
            self, monkeypatch, capsys, error, says):
        """Exit 1 means a step failed. psql not installed is an OSError, which the runner let through as a
        traceback: the same exit code, another meaning."""
        run = _runner()

        def broken():
            raise error

        monkeypatch.setenv("POSTGREST_BIN", "/bin/true")
        monkeypatch.setattr(sys, "argv", ["run.py", "--suite", "answers"])
        monkeypatch.setattr(run, "build_database", broken)
        assert run.main() == 2
        assert says in capsys.readouterr().out

    @pytest.mark.parametrize("argv, says", [
        (["--judge"], "--judge reads the model's replies: it needs --model real."),
        (["--summary", "page.md"], "--summary writes the answers suite's page: it needs --suite answers."),
    ])
    def test_an_option_the_run_cannot_honour_is_refused_before_anything_starts(
            self, monkeypatch, capsys, tmp_path, argv, says):
        run = _runner()
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("POSTGREST_BIN", "/bin/true")
        monkeypatch.setattr(sys, "argv", ["run.py", *argv])
        monkeypatch.setattr(run, "build_database", lambda: pytest.fail("the run went on"))
        assert run.main() == 2
        assert says in capsys.readouterr().out and list(tmp_path.iterdir()) == []

    def _stubbed_main(self, monkeypatch, tmp_path, results, argv=()):
        """main() with the stack stood in for: no database, no server, no chat. What is left is what main itself
        does with a finished run: the files it writes and the exit code."""
        run = _runner()

        async def played(scenarios, runs, options):
            return results() if callable(results) else results

        monkeypatch.setattr(run.os, "environ", dict(os.environ, POSTGREST_BIN="/bin/true"))   # main sets the API's
        monkeypatch.setattr(sys, "argv", ["run.py", *argv])
        monkeypatch.setattr(run, "build_database", lambda: None)
        monkeypatch.setattr(run, "start_postgrest", lambda binary, tmp: (None, 0))
        monkeypatch.setattr(run, "_serve", lambda handler: (None, 0))
        monkeypatch.setattr(run, "install_outbound_guard", lambda allowed: [])
        monkeypatch.setattr(run, "point_crm_at", lambda fake: None)
        monkeypatch.setattr(run, "_load", lambda only: [{"id": "4217", "steps": []}])
        monkeypatch.setattr(run, "_run_all", played)
        monkeypatch.setattr(run, "OUT", tmp_path / "out")
        return run

    def test_a_report_that_cannot_be_written_is_exit_2_with_the_results_already_printed(
            self, monkeypatch, capsys, tmp_path):
        passed = [{"id": "4217", "source": "", "run": 1, "verdict": "pass", "steps": []}]
        run = self._stubbed_main(monkeypatch, tmp_path, passed)
        assert run.main() == 0 and (tmp_path / "out" / "skye_suite_local.json").exists()
        capsys.readouterr()
        in_the_way = tmp_path / "a-file"
        in_the_way.write_text("x", encoding="utf-8")
        monkeypatch.setattr(run, "OUT", in_the_way / "out")
        assert run.main() == 2
        said = capsys.readouterr().out
        assert "4217" in said and "could not be written (NotADirectoryError" in said

    def test_an_error_out_of_a_turn_is_not_passed_off_as_the_runs_surroundings(self, monkeypatch, tmp_path):
        """What the exit-2 handling must not swallow: an OSError that comes out of the API while a chat is
        played is a finding, and keeps its traceback."""
        def raised():
            raise ConnectionResetError("out of the API under test")

        run = self._stubbed_main(monkeypatch, tmp_path, raised)
        with pytest.raises(ConnectionResetError):
            run.main()

    def test_a_chat_is_read_against_what_its_own_site_says_of_itself(self, monkeypatch):
        """A scenario on BCT judged with BBC's facts would be told that Premium Economy is quoted on request
        (CodeRabbit #343): the prompt is the one of the scenario's site."""
        run = _runner()
        systems = []

        class Client:
            async def post(self, path, json=None, headers=None):
                if path == "/api/chat/init":
                    return SimpleNamespace(status_code=200, raise_for_status=lambda: None,
                                           json=lambda: {"conversation_id": "cid-7"})
                return SimpleNamespace(status_code=200, json=lambda: {"message": "A reply.", "type": "ai"})

        def reader(_question, _reply, _entries, *, system):
            systems.append(system)
            return judge.Judgement()

        monkeypatch.setattr(run, "_runs_of", lambda _cid: [_run_row()])
        monkeypatch.setattr(run, "_lead_of", lambda _cid: {})
        monkeypatch.setattr(run, "_phone_known", lambda _cid: False)
        monkeypatch.setattr(run, "_RUN_WAIT_S", 0.0)
        monkeypatch.setattr(run.second_model, "judge", reader)
        options = run.Options(model="real", judge_systems={"bbc": "BBC RULES", "bct": "BCT RULES"})
        for site, want in (("bct", "BCT RULES"), ("bbc", "BBC RULES"), (None, "BBC RULES")):
            init = {"metadata": {"site": site}} if site else {}
            scenario = {"id": "s", "init": init, "steps": [{"say": "hi", "settle_s": 0, "expect": {}}]}
            assert run.site_of(scenario) == (site or "bbc")
            asyncio.run(run.play(Client(), scenario, options))
            assert systems[-1] == want
        assert run.site_of({"id": "no init at all", "steps": []}) == "bbc"

    def test_the_scenarios_of_the_repository_each_get_a_prompt_that_can_be_built(self):
        """What main() does before the first chat: one judge prompt for each site the scenarios are on."""
        run = _runner()
        sites = sorted({run.site_of(s) for s in run._load(None)})
        assert "bct" in sites and "bbc" in sites
        prompts_by_site = {site: judge.system_prompt(site) for site in sites}
        assert "CABINS WE QUOTE (Business Class Tickets)" in prompts_by_site["bct"]
        assert "CABINS WE QUOTE (Buy Business Class)" in prompts_by_site["bbc"]

    def test_a_turn_the_api_failed_blocks_and_is_not_sent_to_the_judge(self, monkeypatch):
        run = _runner()
        asked = []

        class Client:
            async def post(self, path, json=None, headers=None):
                if path == "/api/chat/init":
                    return SimpleNamespace(status_code=200, raise_for_status=lambda: None,
                                           json=lambda: {"conversation_id": "cid-2"})
                return SimpleNamespace(status_code=500, json=lambda: {})

        monkeypatch.setattr(run, "_runs_of", lambda _cid: [])
        monkeypatch.setattr(run, "_lead_of", lambda _cid: {})
        monkeypatch.setattr(run, "_phone_known", lambda _cid: False)
        monkeypatch.setattr(run.second_model, "judge", lambda *a, **k: asked.append(a))
        scenario = answers.scenarios(DOC, QUESTIONS, model="real", kb="none", only="c2")[0]
        scenario["steps"][0]["settle_s"] = 0
        result = asyncio.run(run.play(Client(), scenario, run.Options(model="real", judge_systems={"bbc": "RULES"})))
        (step,) = result["steps"]
        assert step["verdict"] == "block" and step["checks"][0]["check"] == "http_200"
        assert step["run"] is None and "judge" not in step and asked == []

    def test_a_run_row_that_never_comes_is_a_failed_gate_not_a_wait_forever(self, monkeypatch):
        run = _runner()

        class Client:
            async def post(self, path, json=None, headers=None):
                if path == "/api/chat/init":
                    return SimpleNamespace(status_code=200, raise_for_status=lambda: None,
                                           json=lambda: {"conversation_id": "cid-3"})
                return SimpleNamespace(status_code=200, json=lambda: {"message": "A reply."})

        monkeypatch.setattr(run, "_RUN_WAIT_S", 0.3)
        monkeypatch.setattr(run, "_runs_of", lambda _cid: [])
        monkeypatch.setattr(run, "_lead_of", lambda _cid: {})
        monkeypatch.setattr(run, "_phone_known", lambda _cid: False)
        scenario = answers.scenarios(DOC, QUESTIONS, model="none", kb="none", only="c1")[0]
        scenario["steps"][0]["settle_s"] = 0
        result = asyncio.run(run.play(Client(), scenario))
        (step,) = result["steps"]
        by = {c["check"]: c for c in step["checks"]}
        assert step["verdict"] == "fail" and not by["trace_kept"]["passed"]
        assert "no pipeline_runs row" in by["trace_kept"]["detail"] and step["run"] is None

    def test_a_scenario_of_the_old_suite_plays_as_before(self, monkeypatch):
        """No trace asked for, no judge: the run row is not read at all, and the record has no new keys."""
        run = _runner()
        read = []

        class Client:
            async def post(self, path, json=None, headers=None):
                if path == "/api/chat/init":
                    return SimpleNamespace(status_code=200, raise_for_status=lambda: None,
                                           json=lambda: {"conversation_id": "cid-4"})
                return SimpleNamespace(status_code=200, json=lambda: {"message": "Hello."})

        monkeypatch.setattr(run, "_runs_of", lambda cid: read.append(cid) or [])
        monkeypatch.setattr(run, "_lead_of", lambda _cid: {})
        monkeypatch.setattr(run, "_phone_known", lambda _cid: False)
        scenario = {"id": "4217", "steps": [{"say": "hi", "settle_s": 0, "expect": {"no_saving_claim": True}}]}
        result = asyncio.run(run.play(Client(), scenario))
        assert read == [] and set(result) == {"id", "source", "steps"}
        assert set(result["steps"][0]) == {"step", "say", "reply", "verdict", "crm_sent_this_step", "checks"}
