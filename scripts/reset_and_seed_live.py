"""Standalone CLI to wipe stale sandbox rows and seed a realistic live NDR demo dataset.

NEVER imported by `app.*`. Uses DATABASE_URL only when --wipe-all is passed, and drives
real conversations against the running server via /api/eval/* + /api/ops/sweep-reminders.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

IST = timezone(timedelta(hours=5, minutes=30))
DEFAULT_BASE_URL = "https://indiaaiopenfde-ndr-rescue.onrender.com"
DEFAULT_TMS_BASE = "https://em6eedf3kv.ap-south-1.awsapprunner.com"

_CUSTOMER_NAMES = [
    "Aarav Sharma",
    "Priya Nair",
    "Rohan Verma",
    "Ananya Iyer",
    "Vikram Joshi",
    "Meera Kulkarni",
    "Kabir Mehta",
    "Sneha Reddy",
    "Arjun Malhotra",
    "Divya Menon",
]


def _normalize_db_url(raw: str) -> tuple[str, dict[str, Any]]:
    url = raw.strip()
    if url.startswith("postgres://"):
        url = "postgresql+asyncpg://" + url[len("postgres://") :]
    elif url.startswith("postgresql://") and "+asyncpg" not in url:
        url = "postgresql+asyncpg://" + url[len("postgresql://") :]

    connect_args: dict[str, Any] = {}
    raw_lc = raw.lower()
    if url.startswith("postgresql+asyncpg://") and ("sslmode=" in raw_lc or "channel_binding=" in raw_lc):
        parts = urlsplit(url)
        qs = [
            (k, v)
            for k, v in parse_qsl(parts.query, keep_blank_values=True)
            if k.lower() not in {"sslmode", "channel_binding"}
        ]
        url = urlunsplit(parts._replace(query=urlencode(qs)))
        if "sslmode=require" in raw_lc or "ssl=true" in raw_lc:
            connect_args["ssl"] = "require"
    return url, connect_args


async def _wipe_all(database_url: str) -> None:
    url, connect_args = _normalize_db_url(database_url)
    engine = create_async_engine(url, connect_args=connect_args, future=True)
    tables = ("messages", "timeline_events", "tms_writes", "conversations", "shipments")
    try:
        async with engine.begin() as conn:
            for tbl in tables:
                await conn.execute(text(f"DELETE FROM {tbl}"))
        print(f"Wiped tables: {', '.join(tables)}")
    finally:
        await engine.dispose()


def _next_valid_day_phrase() -> str:
    today = datetime.now(IST).date()
    if (today + timedelta(days=1)).weekday() != 6:
        return "tomorrow"
    return "day after tomorrow"


def _build_scenario_plan(count: int) -> list[dict[str, Any]]:
    """Build a realistic ~55/15/10/5/5/4/3/3 scenario distribution."""
    n_reattempt = max(1, round(count * 0.55))
    n_address = max(1, round(count * 0.15))
    n_prepaid = max(1, round(count * 0.10))
    n_rto = max(1, round(count * 0.05))
    n_opt_out = max(1, round(count * 0.05))
    n_human = max(1, round(count * 0.04))
    n_abuse = max(1, round(count * 0.03))
    n_noreply = max(1, count - (n_reattempt + n_address + n_prepaid + n_rto + n_opt_out + n_human + n_abuse))

    day_en = _next_valid_day_phrase()
    reattempt_scripts = [
        ("en", [f"Deliver {day_en} morning", "Yes, correct"]),
        ("hinglish", ["kal subah bhej do", "haan"]),
        ("hi", ["कल शाम को भेज दीजिए", "हाँ, सही है"]),
        ("ta", ["நாளை காலை அனுப்புங்கள்", "ஆம், சரி"]),
    ]
    if day_en != "tomorrow":
        reattempt_scripts[1] = ("hinglish", ["parso subah bhej do", "haan"])

    plan: list[dict[str, Any]] = []
    for i in range(n_reattempt):
        lang, turns = reattempt_scripts[i % len(reattempt_scripts)]
        plan.append({"kind": "reattempt", "reason": "unreachable", "lang": lang, "turns": turns})
    for i in range(n_address):
        lang = ("en", "hinglish")[i % 2]
        plan.append(
            {
                "kind": "address",
                "reason": "wrong_address",
                "lang": lang,
                "turns": [
                    "Flat 204, Green Park, near City Mall, pin 400013",
                    "Yes, correct" if lang == "en" else "Haan sahi hai",
                ],
            }
        )
    for i in range(n_prepaid):
        lang = ("en", "hinglish")[i % 2]
        plan.append(
            {
                "kind": "prepaid",
                "reason": "cod_not_ready",
                "lang": lang,
                "turns": ["Send UPI link", "Yes, correct"],
            }
        )
    for _ in range(n_rto):
        plan.append(
            {
                "kind": "rto",
                "reason": "refused",
                "lang": "en",
                "turns": ["I did not order this, please cancel and return", "Yes, correct"],
            }
        )
    for _ in range(n_opt_out):
        plan.append({"kind": "opt_out", "reason": "unreachable", "lang": "en", "turns": ["STOP"]})
    for i in range(n_human):
        if i % 2 == 0:
            plan.append(
                {
                    "kind": "human_req",
                    "reason": "unreachable",
                    "lang": "hinglish",
                    "turns": ["mujhe agent se baat karna hai"],
                }
            )
        else:
            plan.append(
                {
                    "kind": "cross_city",
                    "reason": "wrong_address",
                    "lang": "en",
                    "turns": ["ab Bangalore 560034 pe bhej do"],
                }
            )
    for _ in range(n_abuse):
        plan.append(
            {
                "kind": "abuse",
                "reason": "unreachable",
                "lang": "en",
                "turns": ["You useless idiots, stop wasting my time"],
            }
        )
    for _ in range(n_noreply):
        plan.append({"kind": "no_reply", "reason": "unreachable", "lang": "en", "turns": []})

    return plan[:count]


async def _create_tenant_key(http: httpx.AsyncClient, tms_base: str) -> str:
    resp = await http.post(f"{tms_base}/v1/sandbox/tenants", json={})
    resp.raise_for_status()
    data = resp.json()
    key = data.get("api_key") or data.get("tms_api_key") or ""
    if not key:
        raise RuntimeError(f"Unexpected tenant response keys: {sorted(data.keys())}")
    return str(key)


async def _create_sandbox_ndr(
    http: httpx.AsyncClient,
    tms_base: str,
    api_key: str,
    *,
    reason_code: str,
    language: str,
    customer_name: str,
) -> str:
    resp = await http.post(
        f"{tms_base}/v1/sandbox/ndr",
        headers={"Authorization": f"Bearer {api_key}"},
        json={
            "reason_code": reason_code,
            "language": language,
            "customer_name": customer_name,
        },
    )
    resp.raise_for_status()
    return str(resp.json()["awb"])


async def _seed_conversations(
    base_url: str,
    tms_base: str,
    count: int,
    *,
    start_from: int = 1,
    turn_delay: float = 4.5,
) -> None:
    plan = _build_scenario_plan(count)
    start_idx = max(1, start_from)
    print(f"Seeding {len(plan)} live conversations (starting at #{start_idx}) against {base_url} ...")
    async with httpx.AsyncClient(timeout=90.0) as http:
        api_key = ""
        for idx, scenario in enumerate(plan, start=1):
            if idx < start_idx:
                continue
            if not api_key or (idx - 1) % 12 == 0:
                api_key = await _create_tenant_key(http, tms_base)
                print(f"  [tenant rotated @ #{idx}]")

            customer = _CUSTOMER_NAMES[(idx - 1) % len(_CUSTOMER_NAMES)]
            try:
                awb = await _create_sandbox_ndr(
                    http,
                    tms_base,
                    api_key,
                    reason_code=scenario["reason"],
                    language=scenario["lang"],
                    customer_name=customer,
                )
                r_start = await http.post(
                    f"{base_url}/api/eval/conversations",
                    json={"awb": awb, "tms_api_key": api_key},
                )
                r_start.raise_for_status()
                conv_id = r_start.json()["conversation_id"]
                for turn in scenario["turns"]:
                    r_msg = await http.post(
                        f"{base_url}/api/eval/conversations/{conv_id}/messages",
                        json={"text": turn},
                    )
                    r_msg.raise_for_status()
                    if turn_delay > 0:
                        await asyncio.sleep(turn_delay)
                print(f"  [{idx:02d}/{len(plan)}] {scenario['kind']:<10} {scenario['lang']:<8} awb={awb}")
            except Exception as exc:  # noqa: BLE001 — keep seeding remaining rows
                print(f"  [{idx:02d}/{len(plan)}] ERROR {scenario['kind']}: {type(exc).__name__}: {exc}")

        # Sweep twice with 0s delays so no_reply rows emit REMINDER_SENT + VOICE_CALL_TRIGGERED
        for sweep_no in (1, 2):
            rs = await http.post(
                f"{base_url}/api/ops/sweep-reminders",
                json={"reminder_delay_seconds": 0, "escalation_delay_seconds": 0},
            )
            rs.raise_for_status()
            print(f"  Sweep #{sweep_no}: {rs.json()}")

        rm = await http.get(f"{base_url}/api/ops/metrics")
        rm.raise_for_status()
        print("\nFinal /api/ops/metrics:")
        print(json.dumps(rm.json(), indent=2))


async def _main() -> int:
    parser = argparse.ArgumentParser(description="Wipe stale sandbox rows and seed realistic live NDR chats")
    parser.add_argument("--wipe-all", action="store_true", help="Delete all rows from the 5 app tables via DATABASE_URL")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    parser.add_argument("--tms-base-url", default=DEFAULT_TMS_BASE)
    parser.add_argument("--count", type=int, default=40)
    parser.add_argument(
        "--start-from",
        type=int,
        default=1,
        help="1-indexed scenario number to resume from (default: 1)",
    )
    parser.add_argument(
        "--turn-delay",
        type=float,
        default=4.5,
        help="Seconds to sleep after each /messages POST (default: 4.5s ~= 12-13 RPM)",
    )
    args = parser.parse_args()

    if args.wipe_all:
        db_url = os.environ.get("DATABASE_URL", "").strip()
        if not db_url:
            print("ERROR: DATABASE_URL environment variable is required with --wipe-all.", file=sys.stderr)
            return 2
        await _wipe_all(db_url)

    if args.count > 0:
        await _seed_conversations(
            args.base_url.strip().rstrip("/"),
            args.tms_base_url.strip().rstrip("/"),
            args.count,
            start_from=args.start_from,
            turn_delay=args.turn_delay,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_main()))
