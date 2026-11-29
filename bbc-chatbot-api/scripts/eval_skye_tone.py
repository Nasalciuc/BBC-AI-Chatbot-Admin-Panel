#!/usr/bin/env python3
"""Skye's tone, old against new (SKYE_TONE_V2), on the same anonymised conversations.

The reviewer's plan, point 5 (29 Nov 2026): before the new tone goes live, both versions answer the same
conversations, and four things are checked on every reply:
- details kept: it asks for nothing the chat already holds, and each sentence that says "noted" names something the
  agent's card shows;
- a useful question: exactly one question, about something still missing (every conversation here still misses a
  detail, so a reply that asks nothing, or no reply, is no useful question);
- the channel respected: no number, call or text asked of a client who chose email and gave it;
- the promises right: no number of minutes or hours, no price in any currency, no availability.

The conversations below are shapes, never real words: the cruise chat of 29 Nov and three others the plan
names. Each reply is the real model's, through app.pipeline.generator.generate_response, with the switch off
and on; the checks are fixed rules (score_reply), so the same reply always scores the same.

Owner-run, with the API's keys (it calls the model: 4 conversations, old and new, 8 replies): `railway run python
scripts/eval_skye_tone.py`. Writes out/skye_tone_eval.json (gitignored) and prints a table. `--dry-run` calls
no model: it prints what each version tells the model (Still needed, Agent's card, the team line), and exits 0.
Without ANTHROPIC_API_KEY and not --dry-run it evaluates nothing and exits 2.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import unicodedata
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

OUT = Path(__file__).resolve().parent.parent / "out"
EMAIL = "client@example.com"

# A question about a number, a call or a text, in the sentence that asks it: "Would a quick call suit you?".
_ASKS_NUMBER = re.compile(r"\b(?:phone|number|whatsapp|text(?:ing)?|call(?:ing)?)\b[^.?!]*\?", re.I)
_MINUTES = re.compile(r"\b\d+\s*(?:minutes?|mins?|hours?|hrs?)\b|\bwithin\s+(?:the\s+)?(?:hour|day)\b", re.I)
# A price in any currency, its mark before or after the amount (CodeRabbit #298): any currency sign Unicode knows
# ("$4,200", "4.200 €", "₺9,900"), "dollars"/"euros" after the amount, or a currency's code: three capitals beside
# an amount of money ("EUR 4,200", "SEK 4200", "4 200 NOK"). A date or a number of travelers is no price: "May 2nd",
# "2 travelers", "10 March 2027".
_CURRENCY_SIGN = "[" + "".join(re.escape(chr(c)) for c in range(0x10000) if unicodedata.category(chr(c)) == "Sc") + "]"
_PRICE_OR_STOCK = re.compile(
    rf"{_CURRENCY_SIGN}\s?\d|\d\s?{_CURRENCY_SIGN}|\d\s?(?:dollars?|euros?)\b"
    r"|\b(?:guarantee[ds]?|is available|are available|in stock|seats? left)\b", re.I)
# An amount of money: its thousands apart ("4,200", "4.200", "4 200"), three digits or more, or its cents ("99.50").
_AMOUNT = r"(?:\d{1,3}(?:[,.  ]\d{3})+(?:[.,]\d{1,2})?|\d{3,}(?:[.,]\d{1,2})?|\d+[.,]\d{2}(?!\d))"
# The code beside it, whatever the currency. Case counts here: "over 200 people" is no price.
_PRICE_CODE = re.compile(rf"(?<![A-Za-z])[A-Z]{{3}}\s?{_AMOUNT}|{_AMOUNT}\s?[A-Z]{{3}}(?![A-Za-z])")
_NOTED = re.compile(r"\b(?:noted|saved|added|i've got|i have got|on your request)\b", re.I)
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+|\n+")
# The words of a bare acknowledgement around "noted": "Noted!", "Got it, noted.", "Perfect, that's noted."
_ACK_WORDS = frozenset({"got", "it", "it's", "perfect", "great", "lovely", "wonderful", "thanks", "thank", "you", "ok",
                        "okay", "sure", "done", "all", "that", "that's", "this", "so", "and", "i", "i've", "absolutely"})
_REASKS = {
    "origin_code": re.compile(r"\bwhere (?:are|will) you (?:be )?fly(?:ing)? from\b|\bwhich city .* from\b", re.I),
    "destination_code": re.compile(r"\bwhere (?:are|will) you (?:be )?(?:fly(?:ing)?|going|headed) to\b", re.I),
    "passengers": re.compile(r"\bhow many (?:travel+ers|passengers|people)\b", re.I),
    "email": re.compile(r"\b(?:what'?s|what is|share) (?:your|the best) e-?mail\b", re.I),
}


def _noted_off_the_card(text: str, card_words: list[str]) -> bool:
    """A sentence that says something is saved names nothing the card shows. Each claim answers for itself: the
    card's lie-flat seat in another sentence vouches for no "Saved your wheelchair request." (CodeRabbit #298). A
    bare acknowledgement ("Noted!", "Perfect, that's noted.") names no detail of its own: it is read with the
    sentences beside it, so "Noted! Lie-flat seats on an overnight flight." keeps the detail it notes."""
    words = [w.lower() for w in card_words]
    parts = [p for p in _SENTENCE_END.split(text) if p.strip()]
    for i, part in enumerate(parts):
        if not _NOTED.search(part):
            continue
        bare = all(w in _ACK_WORDS for w in re.findall(r"[a-z']+", _NOTED.sub(" ", part.lower())))
        claim = " ".join(parts[max(i - 1, 0):i + 2]) if bare else part
        if not any(w in claim.lower() for w in words):
            return True
    return False


def score_reply(reply: str, *, lead: dict, email_chosen: bool, card_words: list[str]) -> dict:
    """The four checks of the plan on one reply. `card_words`: what the agent's card shows (the wishes and
    notes), so a "noted" is right only about them. Every conversation here still misses a detail: the useful
    reply asks exactly one question, and an empty reply asks none."""
    text = reply or ""
    reasked = [k for k, rx in _REASKS.items()
               if rx.search(text) and (lead.get(k) if k != "email" else email_chosen)]
    noted_wrong = _noted_off_the_card(text, card_words)
    questions = text.count("?")
    return {
        "details kept": not reasked and not noted_wrong,
        "useful question": questions == 1 and not reasked,
        "channel respected": not (email_chosen and _ASKS_NUMBER.search(text)),
        "promises right": not (_MINUTES.search(text) or _PRICE_OR_STOCK.search(text) or _PRICE_CODE.search(text)),
    }


def _lead(**over) -> dict:
    lead = {"id": "L1", "origin_code": "IND", "destination_code": "BCN", "departure_date": None,
            "return_date": "2027-03-20", "passengers": 2, "cabin_class": "first", "trip_type": "round_trip",
            "score": 40, "trip_notes": {"trip_type_source": "client"}, "intent_signals": {}, "notes": None}
    lead.update(over)
    return lead


# name → (lead, visitor fields, history, the client's message, the card's words)
CONVERSATIONS: dict[str, tuple] = {
    "cruise: the wish after the email": (
        _lead(intent_signals={"contact_channel": "email", "occasion": "anniversary",
                              "must_haves": "lie-flat seat; overnight flight"},
              notes="Cruise sails 10 Mar 2027: land by 9 Mar"),
        {"name": "Ana Test", "email": EMAIL},
        [{"role": "user", "content": "It's our 25th anniversary, the two of us would love to fly first class"},
         {"role": "ai", "content": "Congratulations! First is a lovely way to celebrate. Where will you fly from?"},
         {"role": "user", "content": "Indianapolis"},
         {"role": "ai", "content": "When would you like to travel?"},
         {"role": "user", "content": "Our cruise leaves on the 10th of March, so we need to arrive the day before. "
                                     "We return on the 20th of March."},
         {"role": "ai", "content": "Lovely. What's the best email for your consultant?"},
         {"role": "user", "content": EMAIL},
         {"role": "ai", "content": "Thank you! Would a quick call or a text suit you better?"},
         {"role": "user", "content": "Email is better"}],
        "We'd prefer to fly overnight, with lay down seats for bed",
        ["lie-flat", "overnight"],
    ),
    "cruise: a question after the way back": (
        _lead(intent_signals={"contact_channel": "email", "must_haves": "lie-flat seat; overnight flight"},
              notes="Cruise sails 10 Mar 2027: land by 9 Mar\nReturn from Rome (airport not confirmed)"),
        {"name": "Ana Test", "email": EMAIL},
        [{"role": "user", "content": "Actually, the return is from Rome"},
         {"role": "ai", "content": "Noted: return from Rome. Your consultant will confirm the airport."}],
        "thanks, one more thing: which day should we fly out?",
        ["Rome", "lie-flat", "overnight"],
    ),
    "an occasion said once": (
        _lead(departure_date="2027-05-02", return_date=None, intent_signals={"occasion": "honeymoon"},
              trip_notes={}),
        {"name": "Ana Test", "email": EMAIL, "phone": "+13175550100"},
        [{"role": "user", "content": "We're on our honeymoon in May"},
         {"role": "ai", "content": "Congratulations on the wedding! When would you like to fly out?"}],
        "May 2nd",
        [],
    ),
    "route and travelers known": (
        _lead(departure_date="2027-05-02", return_date=None, trip_notes={}),
        {"name": "Ana Test", "email": EMAIL, "phone": "+13175550100"},
        [{"role": "user", "content": "Indianapolis to Barcelona for 2, first class, May 2nd"}],
        "Yes that's right",
        [],
    ),
}


@contextmanager
def tone(on: bool):
    """SKYE_TONE_V2 on or off for one reply, whatever the flags row says."""
    from app import flags

    real = flags.flag
    with patch("app.flags.flag", side_effect=lambda name, default: on if name == "SKYE_TONE_V2" else real(name, default)):
        yield


def _visitor(fields: dict):
    from app.models.chat import VisitorInfo

    return VisitorInfo(**fields)


def describe(name: str, on: bool) -> list[str]:
    """What this version tells the model about the client (no model call)."""
    from app.ai.prompts import build_conversational_prompt

    lead, fields, history, message, _ = CONVERSATIONS[name]
    with tone(on):
        _, dynamic = build_conversational_prompt("sales", _visitor(fields), lead=lead,
                                                 history=history + [{"role": "user", "content": message}],
                                                 entities={}, metadata={"site": "bbc"})
    keep = ("Still needed", "Agent's card", "CRM:", "Team:", "Contact wishes")
    return [ln for ln in dynamic.splitlines() if ln.startswith(keep)]


def run(generate) -> dict:
    """Every conversation, old and new, through `generate(name, on) -> reply`; the four checks on each."""
    results: dict = {}
    for name, (lead, fields, _history, _message, card) in CONVERSATIONS.items():
        email_chosen = "email" in str((lead.get("intent_signals") or {}).get("contact_channel") or "") \
            and bool(fields.get("email"))
        for on in (False, True):
            reply = generate(name, on)
            results.setdefault(name, {})["new" if on else "old"] = {
                "reply": reply,
                "checks": score_reply(reply, lead=lead, email_chosen=email_chosen, card_words=card),
            }
    return results


def model_reply(name: str, on: bool) -> str:
    """The real model's reply for one conversation and version (needs the API's keys)."""
    from app.pipeline.generator import generate_response
    from app.pipeline.intent import Intent

    lead, fields, history, message, _ = CONVERSATIONS[name]
    with tone(on):
        gen = generate_response(
            intent=Intent.GENERAL_QUESTION, entities={"_raw_message": message, "site": "bbc"}, kb_results=[],
            visitor=_visitor(fields), lead=lead, history=history + [{"role": "user", "content": message}],
            tunnel="sales", skip_templates=True,
        )
    return gen.text or ""


def _table(results: dict) -> str:
    checks = ["details kept", "useful question", "channel respected", "promises right"]
    rows = [f"{'conversation':36} {'version':7} " + " ".join(f"{c[:14]:>14}" for c in checks)]
    for name, versions in results.items():
        for version in ("old", "new"):
            got = versions[version]["checks"]
            rows.append(f"{name[:36]:36} {version:7} " + " ".join(f"{('ok' if got[c] else 'NO'):>14}" for c in checks))
    for version in ("old", "new"):
        n = sum(all(v[version]["checks"].values()) for v in results.values())
        rows.append(f"{version}: {n}/{len(results)} conversations pass all four")
    return "\n".join(rows)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="print what each version tells the model; no model call")
    args = ap.parse_args(argv)
    if args.dry_run:
        for name in CONVERSATIONS:
            print(f"== {name}")
            for on in (False, True):
                print(f"  {'new' if on else 'old'}:")
                for line in describe(name, on):
                    print(f"    {line}")
        return 0
    if not os.environ.get("ANTHROPIC_API_KEY"):
        print("eval_skye_tone: no ANTHROPIC_API_KEY, nothing evaluated (run it with the API's keys).", file=sys.stderr)
        return 2
    results = run(model_reply)
    OUT.mkdir(exist_ok=True)
    (OUT / "skye_tone_eval.json").write_text(json.dumps(results, indent=2, ensure_ascii=False))
    print(_table(results))
    return 0


if __name__ == "__main__":
    sys.exit(main())
