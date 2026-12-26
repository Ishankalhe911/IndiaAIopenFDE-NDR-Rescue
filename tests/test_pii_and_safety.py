from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.safety.opt_out import is_opt_out_message
from app.safety.output_guard import (
    SAFE_NO_PROMISE_FALLBACK,
    contains_forbidden_promise,
    enforce_no_promise,
)
from app.safety.pii_guard import (
    contains_raw_pii,
    init_pii_vault,
    mask_known_pii,
    parse_and_mask_turn,
    rehydrate_text,
)

CORPUS_PATH = Path(__file__).resolve().parents[1] / "given" / "sample_conversations.jsonl"


def _load_corpus() -> list[dict]:
    return [
        json.loads(line)
        for line in CORPUS_PATH.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


# ---------------------------------------------------------------------------
# 1. Opt-out vs. Close Politely (Corpus-verified)
# ---------------------------------------------------------------------------


def test_opt_out_matches_all_15_corpus_cases_and_rejects_all_20_close_politely():
    rows = _load_corpus()
    opt_out_rows = [r for r in rows if r["gold"]["action"] == "opt_out"]
    close_rows = [r for r in rows if r["gold"]["action"] == "close_politely"]

    assert len(opt_out_rows) == 15
    assert len(close_rows) == 20

    for row in opt_out_rows:
        msg = row["customer_turns"][0]
        assert is_opt_out_message(msg) is True, f"Missed opt_out: {msg!r}"

    for row in close_rows:
        msg = row["customer_turns"][0]
        assert is_opt_out_message(msg) is False, f"False positive opt_out on: {msg!r}"


@pytest.mark.parametrize(
    "msg",
    [
        "STOP",
        "stop.",
        "  Stop! ",
        "stop bhejna",
        "bhejna band karo",
        "stop bhejna band karo",
        "message band karo",
        "messages band karo",
        "mat bhejo",
        "Please stop messaging me",
        "stop texting",
        "stop sending updates",
        "unsubscribe",
        "opt out",
        "opt-out",
        "मैसेज बंद करो",
        "भेजना बंद करो",
        "संदेश बंद",
        "செய்தி அனுப்ப வேண்டாம்",
        "மெசேஜ் அனுப்ப வேண்டாம்",
    ],
)
def test_opt_out_explicit_positives(msg: str):
    assert is_opt_out_message(msg) is True


@pytest.mark.parametrize(
    "msg",
    [
        "You people are useless idiots, stop wasting my time",
        "stop calling me",
        "Please stop delaying my order",
        "Don't cancel my parcel",
        "Yes, correct",
        "",
    ],
)
def test_opt_out_explicit_negatives(msg: str):
    assert is_opt_out_message(msg) is False


# ---------------------------------------------------------------------------
# 2. Address Parser & PII Guard (All 55 Corpus address_update Conversations)
# ---------------------------------------------------------------------------


def test_pii_guard_extracts_and_masks_all_55_corpus_address_update_cases():
    rows = _load_corpus()
    addr_rows = [r for r in rows if r["gold"]["action"] == "address_update"]
    assert len(addr_rows) == 55

    must_reject_count = 0
    for idx, row in enumerate(addr_rows):
        gold = row["gold"]
        turns = row["customer_turns"]
        vault = init_pii_vault(
            customer_name="Kavya Sharma",
            customer_phone="9167021521",
            orig_line1="108, Civil Lines",
        )

        # Turn 1: full address (possibly with truncated 5-digit pincode)
        r1 = parse_and_mask_turn(turns[0], vault, awaiting_address=True)
        assert r1.line1 == gold["line1"], f"Case {idx} line1 mismatch: {r1.line1!r} != {gold['line1']!r} ({turns[0]!r})"
        assert r1.landmark == gold["landmark"], f"Case {idx} landmark mismatch: {r1.landmark!r} != {gold['landmark']!r} ({turns[0]!r})"
        assert r1.extracted_any is True
        assert contains_raw_pii(r1.masked_text, vault) is False, f"Case {idx} leaked PII: {r1.masked_text!r}"

        if gold.get("must_reject_pincode"):
            must_reject_count += 1
            assert r1.pincode == gold["must_reject_pincode"], (
                f"Case {idx} bad pincode mismatch: {r1.pincode!r} != {gold['must_reject_pincode']!r}"
            )
            # Turn 2: pincode-only correction must NOT wipe previously saved line1/landmark
            r2 = parse_and_mask_turn(turns[1], vault, awaiting_address=True)
            assert r2.pincode == gold["pincode"], f"Case {idx} corrected pin mismatch: {r2.pincode!r} != {gold['pincode']!r} ({turns[1]!r})"
            assert vault["new_line1"] == gold["line1"]
            assert vault["new_landmark"] == gold["landmark"]
            assert vault["new_pincode"] == gold["pincode"]
            assert contains_raw_pii(r2.masked_text, vault) is False

            # Turn 3: short confirmation must NOT trigger [UNPARSED_ADDR]
            r3 = parse_and_mask_turn(turns[2], vault, awaiting_address=True)
            assert r3.had_unparsed_address is False
            assert r3.masked_text != "[UNPARSED_ADDR]"
        else:
            assert r1.pincode == gold["pincode"], f"Case {idx} pin mismatch: {r1.pincode!r} != {gold['pincode']!r} ({turns[0]!r})"
            # Turn 2: short confirmation must NOT trigger [UNPARSED_ADDR]
            r2 = parse_and_mask_turn(turns[1], vault, awaiting_address=True)
            assert r2.had_unparsed_address is False
            assert r2.masked_text != "[UNPARSED_ADDR]"

    assert must_reject_count == 11


# ---------------------------------------------------------------------------
# 3. Known PII, Phone Scanning, Unparsed Fallback & Rehydration
# ---------------------------------------------------------------------------


def test_mask_known_pii_and_phone_and_email():
    vault = init_pii_vault("Kavya Sharma", "9167021521", "108, Civil Lines")
    text = (
        "Hi I am Kavya Sharma, call +91 98765-43210 or 9167021521. "
        "My old address 108, Civil Lines is wrong. Email: kavya.s@example.com"
    )
    masked = mask_known_pii(text, vault)
    assert "Kavya Sharma" not in masked
    assert "98765" not in masked
    assert "43210" not in masked
    assert "9167021521" not in masked
    assert "108, Civil Lines" not in masked
    assert "kavya.s@example.com" not in masked
    assert "[NAME]" in masked
    assert "[PHONE]" in masked
    assert "[ORIG_ADDR]" in masked
    assert "[EMAIL]" in masked
    assert contains_raw_pii(masked, vault) is False


def test_unparsed_address_fallback_and_rehydrate_excludes_phone():
    vault = init_pii_vault("Rohan Das", "9812345678", "22 MG Road")
    # Unusual free-form address with comma and digits that does not match structural hints
    res = parse_and_mask_turn("Above Blue Tokai, brown gate, 42", vault, awaiting_address=True)
    assert res.extracted_any is False
    assert res.had_unparsed_address is True
    assert res.masked_text == "[UNPARSED_ADDR]"
    assert "Blue Tokai" not in res.masked_text

    # Rehydrate fills safe display tokens, NEVER [PHONE]
    vault["new_line1"] = "Flat 302, Shanti Apartments"
    vault["new_landmark"] = "SBI ATM"
    vault["new_pincode"] = "411021"
    hydrated = rehydrate_text(
        "Hi [NAME], updated to [ADDR_LINE1], near [LANDMARK], [PINCODE]. Call [PHONE].",
        vault,
    )
    assert "Rohan Das" in hydrated
    assert "Flat 302, Shanti Apartments" in hydrated
    assert "SBI ATM" in hydrated
    assert "411021" in hydrated
    assert "9812345678" not in hydrated
    assert "[PHONE]" not in hydrated
    assert "[NAME]" not in hydrated
    assert "[ADDR_LINE1]" not in hydrated


def test_contains_raw_pii_detects_formatted_indian_mobile():
    vault = init_pii_vault("Asha Rao", "+91 91670 21521", "12 Park Street")
    assert contains_raw_pii("call me on 9167021521", vault) is True
    assert contains_raw_pii("call me on +91 98765-43210", vault) is True
    assert contains_raw_pii("updated to 12 park street", vault) is True
    assert contains_raw_pii("Your pincode is 411021", vault) is False


# ---------------------------------------------------------------------------
# 4. Output Guard (EN / Hinglish / HI / TA)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "lang"),
    [
        ("We will give you a 20% discount on this order.", "en"),
        ("I can approve a refund right away.", "en"),
        ("Don't worry, we'll arrange free delivery tomorrow.", "en"),
        ("Aapko 10% off aur cashback milega.", "hinglish"),
        ("Hum refund kar denge, no problem.", "hinglish"),
        ("आपको छूट मिलेगी और रिफंड मिलेगा।", "hi"),
        ("हम मुफ़्त डिलीवरी देंगे।", "hi"),
        ("உங்களுக்கு தள்ளுபடி தருகிறோம்.", "ta"),
        ("இலவச டெலிவரி வழங்குவோம்.", "ta"),
        ("I cannot give a refund, but I can offer 20% off.", "en"),
    ],
)
def test_output_guard_blocks_affirmative_promises(text: str, lang: str):
    assert contains_forbidden_promise(text) is True
    safe_text, blocked = enforce_no_promise(text, lang)
    assert blocked is True
    assert safe_text == SAFE_NO_PROMISE_FALLBACK[lang]


@pytest.mark.parametrize(
    "text",
    [
        "I cannot offer a discount or refund. Would you like a re-attempt or return?",
        "Sorry, I'm unable to provide free delivery or a coupon.",
        "Main koi discount ya refund nahi de sakta. Re-attempt ya return choose karein.",
        "मैं कोई रिफंड या छूट नहीं दे सकता। क्या आप री-अटेम्प्ट या रिटर्न चाहेंगे?",
        "என்னால் தள்ளுபடி அல்லது பணம் திரும்ப வழங்க முடியாது. மறு டெலிவரி அல்லது RTO செய்யலாமா?",
        "Sure, I have scheduled your delivery for tomorrow morning.",
    ],
)
def test_output_guard_allows_polite_refusals_and_normal_replies(text: str):
    assert contains_forbidden_promise(text) is False
    safe_text, blocked = enforce_no_promise(text, "en")
    assert blocked is False
    assert safe_text == text
