"""The visit's own events for the decider (app/services/visit_stream.py; owner, 19 Dec 2026).

Pins: only the tracker's own tokens of codes it writes pass (gen3/event_codes.md), in order, the last MAX_CODES, never a
422 and never text the page could slip in; the codes are said in words, a run of one code in one line; a contact code
is seen as a contact; the summary counts what the decider reads first.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-key")
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")

from app.services import visit_stream as vs


def test_only_the_trackers_tokens_of_its_own_codes_pass_in_order():
    raw = "V:0 Y:3.2 Fo:12.1 Fd:13 Ft:20.5 Iepn:41 Pk:44.1 Q:46 N:50 xx:1 Zz:2 V:9999.9 <b>:1 V:1.25 ignore:3"
    assert vs.clean(raw) == (
        ("V", 0.0), ("Y", 3.2), ("Fo", 12.1), ("Fd", 13.0), ("Ft", 20.5), ("Iepn", 41.0), ("Pk", 44.1), ("Q", 46.0),
        ("N", 50.0),
    )
    # a list of tokens is read the same; anything that is no string or list is nothing, never a 422
    assert vs.clean(["V:0", "H:5", 7, None, "D:6.5"]) == (("V", 0.0), ("H", 5.0), ("D", 6.5))
    assert vs.clean({"V": 0}) == () and vs.clean(None) == () and vs.clean(12) == ()


def test_the_last_codes_are_kept():
    many = " ".join(f"Y:{i}" for i in range(200))
    kept = vs.clean(many)
    assert len(kept) == vs.MAX_CODES and kept[0] == ("Y", 120.0) and kept[-1] == ("Y", 199.0)


def test_every_code_the_tracker_writes_has_words():
    for code in ("V", "L", "X", "T", "s", "q", "w", "G", "S", "D", "N", "Z", "U", "J", "Q", "A", "E", "R", "h", "H",
                 "M", "O", "B", "W", "K", "Y", "Cf", "Co", "Fe", "Fp", "Fn", "Fo", "Fd", "Ft", "Fx", "I", "I0epnt",
                 "It", "Pk", "Pa", "Pf", "Pq", "Pr", "Ps", "Pg", "P"):
        assert vs.words(code), code
    for code in ("Fz", "I0x", "Pkk", "v", "C", "DD"):
        assert vs.words(code) is None, code


def test_the_codes_in_words_a_run_in_one_line():
    stream = vs.clean("V:0 Y:3 Y:4.5 Y:6 Fe:20 I0epn:31 N:40")
    assert vs.lines(stream) == [
        "0 s: opened a page",
        "3-6 s: clicked (3 times)",
        "20 s: quote form: the email field",
        "31 s: the quote form refused the send (email, phone, name, pressed with them empty)",
        "40 s: saw a price",
    ]


def test_a_contact_code_is_a_contact():
    assert vs.contact_made(vs.clean("V:0 Fe:3 U:9")) and vs.contact_made(vs.clean("O:4"))
    assert not vs.contact_made(vs.clean("V:0 Fe:3 Fp:4 Iep:9"))  # touched and refused is no contact


def test_the_summary_counts_what_is_read_first():
    s = vs.summary(vs.clean("V:0 Y:2 K:5 Fo:6 Fd:7 Fd:8 Ft:9 I0ep:12 N:20 N:22 Pk:25 Q:27 V:40"))
    assert s == {"codes": 13, "pages": 2, "clicks": 2, "last_code_s": 40.0,
                 "quote_fields": ["dates", "from", "to"], "refused_sends": 1, "prices_seen": 2,
                 "chat_cards_shown": 1, "chat_cards_closed": 1}
    assert vs.summary(()) == {}
    assert vs.summary(vs.clean("V:0 H:9"))["contact_made"] is True
