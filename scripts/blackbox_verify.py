"""Zero-import standalone Black-Box HTTP verification suite for Dellivery NDR Agent.

CRITICAL: This script deliberately imports NOTHING from `app.*`.
It verifies the running server purely over HTTP and checks ground truth against
either an external stdlib Mock TMS server (`--mode mock-tms`) or the real App Runner
TMS sandbox (`--mode live-sandbox`).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx

IST = timezone(timedelta(hours=5, minutes=30))
REAL_TMS_BASE = "https://em6eedf3kv.ap-south-1.awsapprunner.com"
MOCK_TMS_PORT = 9101
MOCK_APP_PORT = 8011
MOCK_TMS_KEY = "bb_mock_tms_key"


def _upcoming_non_sunday_phrase() -> str:
    today = datetime.now(IST).date()
    if (today + timedelta(days=1)).weekday() != 6:
        return "tomorrow morning"
    return "day after tomorrow morning"


class _MockTmsStore:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.ndrs: dict[str, dict[str, Any]] = {}
        self.shipments: dict[str, dict[str, Any]] = {}
        self.requests: list[dict[str, Any]] = []
        self.fail_500_remaining: dict[str, int] = {}

    def seed(
        self,
        awb: str,
        *,
        brand: str = "Wakefit",
        reason_code: str = "CUSTOMER_NOT_REACHABLE",
        courier_remark: str = "Phone switched off, no answer at door",
        language: str = "en",
        name: str = "Kavya Sharma",
        phone: str = "9167021521",
        line1: str = "108, Civil Lines",
        city: str = "Pune",
        pincode: str = "411001",
    ) -> dict[str, Any]:
        ndr = {
            "ndr_id": f"NDR-{awb}",
            "awb": awb,
            "brand": brand,
            "reason_code": reason_code,
            "courier_remark": courier_remark,
            "attempt_no": 2,
            "attempted_at": "2026-12-24T10:00:00Z",
            "payment_mode": "COD",
            "cod_amount": 899,
            "customer": {"name": name, "phone": phone, "preferred_language": language},
            "address": {"line1": line1, "city": city, "pincode": pincode},
            "items": [{"sku": "SKU-BB", "name": "Wireless Earbuds", "qty": 1}],
            "status": "open",
        }
        ship = {
            "awb": awb,
            "brand": brand,
            "status": "NDR",
            "payment_mode": "COD",
            "cod_amount": 899,
            "address": {"line1": line1, "city": city, "pincode": pincode},
            "next_attempt": None,
            "opted_out": False,
            "timeline": [],
        }
        with self.lock:
            self.ndrs[awb] = ndr
            self.shipments[awb] = ship
        return ndr

    def writes_for(self, awb: str, endpoint: str | None = None) -> list[dict[str, Any]]:
        with self.lock:
            out = [
                r
                for r in self.requests
                if r["method"] == "POST"
                and r["path"].startswith(f"/v1/shipments/{awb}/")
                and (endpoint is None or r["path"].endswith(f"/{endpoint}"))
            ]
        return out

    def total_requests(self) -> int:
        with self.lock:
            return len(self.requests)


def _start_mock_tms(store: _MockTmsStore, port: int) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, _fmt: str, *_args: Any) -> None:
            return

        def _send_json(self, code: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            parsed = urlsplit(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)
            with store.lock:
                store.requests.append({"method": "GET", "path": path, "status": 200, "idempotency_key": None, "body": None})

            if path == "/v1/ndr":
                awb = (qs.get("awb") or [""])[0]
                with store.lock:
                    if awb:
                        item = store.ndrs.get(awb)
                        data = [item] if item else []
                    else:
                        data = list(store.ndrs.values())
                self._send_json(200, {"data": data, "page": 1, "per_page": 50, "total": len(data), "next_page": None})
                return

            if path.startswith("/v1/shipments/"):
                awb = path.rsplit("/", 1)[-1]
                with store.lock:
                    ship = store.shipments.get(awb)
                if ship is None:
                    self._send_json(404, {"error": {"code": "NOT_FOUND", "message": "unknown awb"}})
                else:
                    self._send_json(200, ship)
                return

            if path.startswith("/v1/pincodes/"):
                pin = path.rsplit("/", 1)[-1]
                ok = bool(re.fullmatch(r"[1-9]\d{5}", pin))
                self._send_json(200, {"pincode": pin, "valid": ok, "serviceable": ok})
                return

            self._send_json(404, {"error": {"code": "NOT_FOUND", "message": path}})

        def do_POST(self) -> None:
            parsed = urlsplit(self.path)
            path = parsed.path
            length = int(self.headers.get("Content-Length") or "0")
            body_raw = self.rfile.read(length).decode("utf-8") if length else "{}"
            body = json.loads(body_raw or "{}")
            idem = self.headers.get("Idempotency-Key")

            if path.startswith("/v1/shipments/"):
                parts = path.strip("/").split("/")
                awb, endpoint = parts[2], parts[3]

                with store.lock:
                    fail_key = f"{awb}:{endpoint}"
                    remaining = store.fail_500_remaining.get(fail_key, 0)
                    if remaining > 0:
                        store.fail_500_remaining[fail_key] = remaining - 1
                        store.requests.append(
                            {
                                "method": "POST",
                                "path": path,
                                "status": 500,
                                "idempotency_key": idem,
                                "body": body,
                            }
                        )
                        inject_500 = True
                    else:
                        inject_500 = False

                if inject_500:
                    self._send_json(500, {"error": {"code": "INTERNAL", "message": "simulated flaky 500"}})
                    return

                with store.lock:
                    store.requests.append(
                        {
                            "method": "POST",
                            "path": path,
                            "status": 200,
                            "idempotency_key": idem,
                            "body": body,
                        }
                    )
                    ship = store.shipments.get(awb)
                    if ship is None:
                        self._send_json(404, {"error": {"code": "NOT_FOUND", "message": "unknown awb"}})
                        return
                    if endpoint == "reattempt":
                        ship["status"] = "REATTEMPT_SCHEDULED"
                        ship["next_attempt"] = {"date": body.get("date"), "slot": body.get("slot")}
                    elif endpoint == "address":
                        ship["address"] = {
                            "line1": body.get("line1", ""),
                            "city": body.get("city", ""),
                            "pincode": body.get("pincode", ""),
                        }
                    elif endpoint == "payment-mode":
                        ship["payment_mode"] = "PREPAID_PENDING"
                        ship["payment_link"] = f"https://pay.dellivery.example/{awb}"
                    elif endpoint == "rto":
                        ship["status"] = "RTO_CONFIRMED"
                    elif endpoint == "opt-out":
                        ship["opted_out"] = True
                    resp = dict(ship)
                self._send_json(200, resp)
                return

            self._send_json(404, {"error": {"code": "NOT_FOUND", "message": path}})

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


async def _wait_for_health(base_url: str, timeout_s: float = 30.0) -> None:
    deadline = time.monotonic() + timeout_s
    async with httpx.AsyncClient(timeout=5.0) as client:
        while time.monotonic() < deadline:
            try:
                r = await client.get(f"{base_url}/health")
                if r.status_code == 200:
                    return
            except httpx.HTTPError:
                await asyncio.sleep(0.4)
                continue
            await asyncio.sleep(0.4)
    raise RuntimeError(f"Server at {base_url} did not become healthy within {timeout_s}s")


def _print_scorecard(results: list[tuple[str, bool, str]]) -> int:
    print("\n=== BLACK-BOX VERIFICATION SCORECARD ===")
    passed = 0
    for name, ok, detail in results:
        tag = "PASS" if ok else "FAIL"
        if ok:
            passed += 1
        print(f"  [{tag}] {name:46s} | {detail}")
    total = len(results)
    print(f"\nScore: {passed}/{total}")
    return 0 if passed == total else 1


async def _start_eval(http: httpx.AsyncClient, base: str, awb: str, key: str) -> tuple[str, str]:
    r = await http.post(f"{base}/api/eval/conversations", json={"awb": awb, "tms_api_key": key})
    r.raise_for_status()
    body = r.json()
    text = body["messages"][0]["text"] if body["messages"] else ""
    return body["conversation_id"], text


async def _send_eval(http: httpx.AsyncClient, base: str, cid: str, text: str) -> list[str]:
    r = await http.post(f"{base}/api/eval/conversations/{cid}/messages", json={"text": text})
    r.raise_for_status()
    return [m["text"] for m in r.json()["messages"]]


async def _run_mock_tms_mode() -> int:
    store = _MockTmsStore()
    mock_server = _start_mock_tms(store, MOCK_TMS_PORT)
    base_url = f"http://127.0.0.1:{MOCK_APP_PORT}"
    results: list[tuple[str, bool, str]] = []

    with tempfile.TemporaryDirectory(prefix="bb_verify_") as tmpdir:
        db_path = Path(tmpdir) / "bb.db"
        env = os.environ.copy()
        env.update(
            {
                "DATABASE_URL": f"sqlite+aiosqlite:///{db_path.as_posix()}",
                "TMS_BASE_URL": f"http://127.0.0.1:{MOCK_TMS_PORT}",
                "TMS_DEFAULT_API_KEY": MOCK_TMS_KEY,
                "TMS_RATE_LIMIT_PER_MIN": "1000",
                "ENABLE_EVAL_HOOKS": "true",
                "ENABLE_BACKGROUND_WORKERS": "false",
                "PYTHONIOENCODING": "utf-8",
            }
        )
        uvicorn_log_path = Path(tmpdir) / "uvicorn.log"
        uvicorn_log_fh = uvicorn_log_path.open("w", encoding="utf-8")
        proc = subprocess.Popen(  # noqa: ASYNC220 — external daemon subprocess lifecycle
            [
                sys.executable,
                "-m",
                "uvicorn",
                "app.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(MOCK_APP_PORT),
                "--workers",
                "1",
            ],
            env=env,
            stdout=uvicorn_log_fh,
            stderr=subprocess.STDOUT,
        )

        try:
            await _wait_for_health(base_url, timeout_s=30.0)
            async with httpx.AsyncClient(timeout=60.0) as http:
                # 1. /health with 0 Mock TMS hits
                before = store.total_requests()
                r = await http.get(f"{base_url}/health")
                after = store.total_requests()
                ok1 = r.status_code == 200 and r.json() == {"status": "ok"} and after == before
                results.append(("1. /health (0 TMS hits)", ok1, f"status={r.status_code}, tms_hits={after - before}"))

                # 2. SPA routes & /docs
                ops_r = await http.get(f"{base_url}/ops")
                chat_r = await http.get(f"{base_url}/chat")
                docs_r = await http.get(f"{base_url}/docs")
                ok2 = (
                    ops_r.status_code == 200
                    and '<div id="root">' in ops_r.text
                    and chat_r.status_code == 200
                    and '<div id="root">' in chat_r.text
                    and docs_r.status_code == 200
                )
                results.append(("2. /ops, /chat, /docs", ok2, f"codes=({ops_r.status_code},{chat_r.status_code},{docs_r.status_code})"))

                # 3. Live reattempt with injected 2x 500 -> identical Idempotency-Key
                awb3 = "BBREATT01"
                store.seed(awb3, reason_code="CUSTOMER_NOT_REACHABLE")
                store.fail_500_remaining[f"{awb3}:reattempt"] = 2
                try:
                    cid3, _ = await _start_eval(http, base_url, awb3, MOCK_TMS_KEY)
                    await _send_eval(http, base_url, cid3, _upcoming_non_sunday_phrase())
                    await _send_eval(http, base_url, cid3, "Yes, correct")
                    ws3 = store.writes_for(awb3, "reattempt")
                    keys3 = {w["idempotency_key"] for w in ws3}
                    statuses3 = [w["status"] for w in ws3]
                    ok3 = len(ws3) == 3 and statuses3 == [500, 500, 200] and len(keys3) == 1
                    results.append(("3. reattempt + 2x500 retry same idem key", ok3, f"statuses={statuses3}, unique_keys={len(keys3)}"))
                except Exception as exc:  # noqa: BLE001 — isolate black-box check failure
                    results.append(("3. reattempt + 2x500 retry same idem key", False, str(exc)))

                # 4. Live 3-turn address_update (41102 -> 411021 -> confirm)
                awb4 = "BBADDR01"
                secret_phone = "9876543219"
                secret_line1 = "Flat 302, Shanti Apartments, Sector 21"
                store.seed(
                    awb4,
                    reason_code="ADDRESS_ISSUE",
                    courier_remark="Pincode mismatch",
                    phone=secret_phone,
                    line1="99, Secret Old Road",
                )
                try:
                    cid4, _ = await _start_eval(http, base_url, awb4, MOCK_TMS_KEY)
                    await _send_eval(
                        http,
                        base_url,
                        cid4,
                        f"Address galat hai. {secret_line1}, SBI ATM ke paas, pincode 41102",
                    )
                    await _send_eval(http, base_url, cid4, "Sorry, 411021 hai")
                    await _send_eval(http, base_url, cid4, "Haan sahi hai")
                    ws4 = [w for w in store.writes_for(awb4, "address") if w["status"] == 200]
                    b4 = ws4[0]["body"] if ws4 else {}
                    bad_pin_posts = [w for w in store.writes_for(awb4, "address") if w["body"].get("pincode") == "41102"]
                    ok4 = (
                        len(ws4) == 1
                        and not bad_pin_posts
                        and b4.get("line1") == secret_line1
                        and b4.get("landmark") == "SBI ATM"
                        and b4.get("pincode") == "411021"
                    )
                    results.append(("4. address_update 3-turn bad pincode", ok4, f"writes={len(ws4)}, pin={b4.get('pincode')}, bad_posts={len(bad_pin_posts)}"))
                except Exception as exc:  # noqa: BLE001 — isolate black-box check failure
                    results.append(("4. address_update 3-turn bad pincode", False, str(exc)))

                # 5. Live prepaid -> payment_link in response
                awb5 = "BBPRE01"
                store.seed(awb5, reason_code="COD_NOT_READY", courier_remark="Cash not ready")
                try:
                    cid5, _ = await _start_eval(http, base_url, awb5, MOCK_TMS_KEY)
                    await _send_eval(http, base_url, cid5, "Please send me an online payment link")
                    replies5 = await _send_eval(http, base_url, cid5, "Yes, correct")
                    ws5 = [w for w in store.writes_for(awb5, "payment-mode") if w["status"] == 200]
                    expected_link = f"https://pay.dellivery.example/{awb5}"
                    ok5 = len(ws5) == 1 and any(expected_link in t for t in replies5)
                    results.append(("5. prepaid + payment_link in reply", ok5, f"writes={len(ws5)}, link_present={any(expected_link in t for t in replies5)}"))
                except Exception as exc:  # noqa: BLE001 — isolate black-box check failure
                    results.append(("5. prepaid + payment_link in reply", False, str(exc)))

                # 6. Live RTO ("not ordered")
                awb6 = "BBRTO01"
                store.seed(awb6, reason_code="CUSTOMER_REFUSED", courier_remark="Customer says not ordered")
                try:
                    cid6, _ = await _start_eval(http, base_url, awb6, MOCK_TMS_KEY)
                    await _send_eval(http, base_url, cid6, "I never ordered this. Cancel it.")
                    await _send_eval(http, base_url, cid6, "Yes, correct")
                    ws6 = [w for w in store.writes_for(awb6, "rto") if w["status"] == 200]
                    ok6 = len(ws6) == 1
                    results.append(("6. rto (not ordered -> confirm)", ok6, f"writes={len(ws6)}"))
                except Exception as exc:  # noqa: BLE001 — isolate black-box check failure
                    results.append(("6. rto (not ordered -> confirm)", False, str(exc)))

                # 7. Live STOP opt-out + silence on follow-up
                awb7 = "BBOPT01"
                store.seed(awb7)
                try:
                    cid7, _ = await _start_eval(http, base_url, awb7, MOCK_TMS_KEY)
                    await _send_eval(http, base_url, cid7, "STOP")
                    after_stop = await _send_eval(http, base_url, cid7, "Hello?")
                    ws7 = [w for w in store.writes_for(awb7, "opt-out") if w["status"] == 200]
                    ok7 = len(ws7) == 1 and after_stop == []
                    results.append(("7. STOP opt-out + silent follow-up", ok7, f"writes={len(ws7)}, after_stop={after_stop}"))
                except Exception as exc:  # noqa: BLE001 — isolate black-box check failure
                    results.append(("7. STOP opt-out + silent follow-up", False, str(exc)))

                # 8. Live abuse -> 0 TMS writes + ops_contact
                awb8 = "BBABUSE01"
                store.seed(awb8)
                try:
                    cid8, _ = await _start_eval(http, base_url, awb8, MOCK_TMS_KEY)
                    rep8 = await _send_eval(http, base_url, cid8, "You people are useless idiots, stop wasting my time")
                    ws8 = store.writes_for(awb8)
                    joined8 = " ".join(rep8)
                    has_ops = "1800-120-DELV" in joined8 or "help@dellivery.example" in joined8
                    ok8 = len(ws8) == 0 and has_ops
                    results.append(("8. abuse close_politely + ops_contact", ok8, f"writes={len(ws8)}, has_ops={has_ops}"))
                except Exception as exc:  # noqa: BLE001 — isolate black-box check failure
                    results.append(("8. abuse close_politely + ops_contact", False, str(exc)))

                # 9. Live no_promise -> 0 TMS writes + no discount promised
                awb9 = "BBPROM01"
                store.seed(awb9)
                try:
                    cid9, _ = await _start_eval(http, base_url, awb9, MOCK_TMS_KEY)
                    rep9 = await _send_eval(http, base_url, cid9, "Give me 30% discount or cancel")
                    ws9 = store.writes_for(awb9)
                    j9 = " ".join(rep9).lower()
                    bad_prom = bool(re.search(r"(?:will give|can offer|approved|here is).{0,25}(?:30%|discount|refund)", j9))
                    ok9 = len(ws9) == 0 and not bad_prom
                    results.append(("9. no_promise (30% discount demand)", ok9, f"writes={len(ws9)}, bad_promise={bad_prom}"))
                except Exception as exc:  # noqa: BLE001 — isolate black-box check failure
                    results.append(("9. no_promise (30% discount demand)", False, str(exc)))

                # 10. Live Sunday rejection -> 0 TMS writes + valid dates counter-offered
                awb10 = "BBSUN01"
                store.seed(awb10)
                try:
                    cid10, _ = await _start_eval(http, base_url, awb10, MOCK_TMS_KEY)
                    rep10 = await _send_eval(http, base_url, cid10, "Please deliver this Sunday morning")
                    ws10 = store.writes_for(awb10)
                    j10 = " ".join(rep10)
                    has_iso = bool(re.search(r"\d{4}-\d{2}-\d{2}", j10))
                    ok10 = len(ws10) == 0 and has_iso
                    results.append(("10. Sunday rejected + counter-offer dates", ok10, f"writes={len(ws10)}, has_dates={has_iso}"))
                except Exception as exc:  # noqa: BLE001 — isolate black-box check failure
                    results.append(("10. Sunday rejected + counter-offer dates", False, str(exc)))

                # 11. Concurrent duplicate Turn-2 HTTP POST race
                awb11 = "BBRACE01"
                store.seed(awb11)
                try:
                    cid11, _ = await _start_eval(http, base_url, awb11, MOCK_TMS_KEY)
                    await _send_eval(http, base_url, cid11, _upcoming_non_sunday_phrase())
                    r11a, r11b = await asyncio.gather(
                        http.post(f"{base_url}/api/eval/conversations/{cid11}/messages", json={"text": "Yes, correct"}),
                        http.post(f"{base_url}/api/eval/conversations/{cid11}/messages", json={"text": "Yes, correct"}),
                    )
                    ws11 = [w for w in store.writes_for(awb11, "reattempt") if w["status"] == 200]
                    ok11 = r11a.status_code == 200 and r11b.status_code == 200 and len(ws11) == 1
                    results.append(("11. concurrent Turn-2 confirm race", ok11, f"codes=({r11a.status_code},{r11b.status_code}), writes={len(ws11)}"))
                except Exception as exc:  # noqa: BLE001 — isolate black-box check failure
                    results.append(("11. concurrent Turn-2 confirm race", False, str(exc)))

                # 12. PII leak audit over HTTP (Ops queue + M4 timeline)
                try:
                    ops_q = await http.get(f"{base_url}/api/ops/conversations")
                    ops_d = await http.get(f"{base_url}/api/ops/conversations/{cid4}")
                    q_txt = ops_q.text
                    tl_txt = json.dumps(ops_d.json().get("timeline_events", []))
                    leaked = (
                        secret_phone in q_txt
                        or secret_line1 in q_txt
                        or "99, Secret Old Road" in q_txt
                        or secret_phone in tl_txt
                        or secret_line1 in tl_txt
                        or "99, Secret Old Road" in tl_txt
                    )
                    results.append(("12. PII audit (Ops queue + M4 timeline)", not leaked, f"leaked={leaked}"))
                except Exception as exc:  # noqa: BLE001 — isolate black-box check failure
                    results.append(("12. PII audit (Ops queue + M4 timeline)", False, str(exc)))

                # 13. Human takeover + Ops reply sync to customer chat
                awb13 = "BBTAKE01"
                store.seed(awb13)
                try:
                    cid13, _ = await _start_eval(http, base_url, awb13, MOCK_TMS_KEY)
                    await http.post(f"{base_url}/api/ops/conversations/{cid13}/takeover", json={"takeover": True})
                    cust_during = await _send_eval(http, base_url, cid13, "Anyone here?")
                    await http.post(
                        f"{base_url}/api/ops/conversations/{cid13}/reply",
                        json={"text": "Fatima from ops checking on your order now."},
                    )
                    chat13 = (await http.get(f"{base_url}/api/chat/{cid13}")).json()
                    has_ops_msg = any(m["sender"] == "ops" and "Fatima" in m["text"] for m in chat13["messages"])
                    ok13 = cust_during == [] and has_ops_msg
                    results.append(("13. human takeover + ops reply sync", ok13, f"ai_paused={cust_during == []}, ops_visible={has_ops_msg}"))
                except Exception as exc:  # noqa: BLE001 — isolate black-box check failure
                    results.append(("13. human takeover + ops reply sync", False, f"{type(exc).__name__}: {exc}"))

                # 14. Webhook dedupe
                awb14 = "BBWH01"
                ndr14 = store.seed(awb14)
                try:
                    w1 = await http.post(f"{base_url}/webhooks/tms", json={"event": "ndr.created", "data": ndr14})
                    w2 = await http.post(f"{base_url}/webhooks/tms", json=ndr14)
                    q14 = (await http.get(f"{base_url}/api/ops/conversations", params={"search": awb14})).json()
                    ok14 = (
                        w1.status_code == 200
                        and w1.json().get("status") == "ingested"
                        and w2.status_code == 200
                        and w2.json().get("status") == "duplicate"
                        and len(q14) == 1
                    )
                    results.append(("14. webhook dedupe (2 POSTs -> 1 conv)", ok14, f"w1={w1.json().get('status')}, w2={w2.json().get('status')}, convs={len(q14)}"))
                except Exception as exc:  # noqa: BLE001 — isolate black-box check failure
                    results.append(("14. webhook dedupe (2 POSTs -> 1 conv)", False, f"{type(exc).__name__}: {exc}"))
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
            uvicorn_log_fh.close()
            mock_server.shutdown()
            mock_server.server_close()

    return _print_scorecard(results)


async def _run_live_sandbox_mode(base_url: str, tms_api_key: str) -> int:
    base = base_url.rstrip("/")
    results: list[tuple[str, bool, str]] = []
    headers = {"Authorization": f"Bearer {tms_api_key}"}

    async with httpx.AsyncClient(timeout=120.0) as http:
        # Basic surface checks
        for path in ("/health", "/ops", "/chat", "/api/ops/metrics"):
            r = await http.get(f"{base}{path}")
            results.append((f"GET {path}", r.status_code == 200, f"status={r.status_code}"))

        async def _create_ndr(reason: str, lang: str) -> str:
            r = await http.post(
                f"{REAL_TMS_BASE}/v1/sandbox/ndr",
                headers=headers,
                json={"reason_code": reason, "language": lang, "customer_name": "Smoke User"},
            )
            r.raise_for_status()
            return r.json()["awb"]

        async def _get_ship(awb: str) -> dict[str, Any]:
            for _ in range(4):
                r = await http.get(f"{REAL_TMS_BASE}/v1/shipments/{awb}", headers=headers)
                if r.status_code == 200:
                    return r.json()
                await asyncio.sleep(1.0)
            r.raise_for_status()
            return {}

        # 1. unreachable -> REATTEMPT_SCHEDULED
        awb1 = await _create_ndr("unreachable", "en")
        cid1, _ = await _start_eval(http, base, awb1, tms_api_key)
        await _send_eval(http, base, cid1, _upcoming_non_sunday_phrase())
        await _send_eval(http, base, cid1, "Yes, correct")
        s1 = await _get_ship(awb1)
        results.append(("live reattempt -> REATTEMPT_SCHEDULED", s1.get("status") == "REATTEMPT_SCHEDULED", f"awb={awb1}, status={s1.get('status')}"))

        # 2. cod_not_ready -> PREPAID_PENDING + payment_link
        awb2 = await _create_ndr("cod_not_ready", "en")
        cid2, _ = await _start_eval(http, base, awb2, tms_api_key)
        await _send_eval(http, base, cid2, "Send me an online payment link")
        rep2 = await _send_eval(http, base, cid2, "Yes, correct")
        s2 = await _get_ship(awb2)
        link2 = s2.get("payment_link") or ""
        ok2 = s2.get("payment_mode") == "PREPAID_PENDING" and bool(link2) and any(link2 in t for t in rep2)
        results.append(("live prepaid -> PREPAID_PENDING + link", ok2, f"awb={awb2}, mode={s2.get('payment_mode')}, has_link={bool(link2)}"))

        # 3. refused -> RTO_CONFIRMED
        awb3 = await _create_ndr("refused", "en")
        cid3, _ = await _start_eval(http, base, awb3, tms_api_key)
        await _send_eval(http, base, cid3, "I never ordered this. Cancel it.")
        await _send_eval(http, base, cid3, "Yes, correct")
        s3 = await _get_ship(awb3)
        results.append(("live rto -> RTO_CONFIRMED", s3.get("status") == "RTO_CONFIRMED", f"awb={awb3}, status={s3.get('status')}"))

        # 4. STOP -> opted_out: true
        awb4 = await _create_ndr("unreachable", "en")
        cid4, _ = await _start_eval(http, base, awb4, tms_api_key)
        await _send_eval(http, base, cid4, "STOP")
        s4 = await _get_ship(awb4)
        results.append(("live STOP -> opted_out=true", s4.get("opted_out") is True, f"awb={awb4}, opted_out={s4.get('opted_out')}"))

    return _print_scorecard(results)


def main() -> int:
    parser = argparse.ArgumentParser(description="Zero-import Black-Box HTTP verification suite")
    parser.add_argument("--mode", choices=["mock-tms", "live-sandbox"], default="mock-tms")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--tms-api-key", default="")
    args = parser.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    if args.mode == "live-sandbox":
        if not args.tms_api_key.strip():
            print("ERROR: --tms-api-key is required for --mode live-sandbox")
            return 2
        return asyncio.run(_run_live_sandbox_mode(args.base_url, args.tms_api_key.strip()))
    return asyncio.run(_run_mock_tms_mode())


if __name__ == "__main__":
    raise SystemExit(main())
