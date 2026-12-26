"""Register the deployed /webhooks/tms callback URL with the Dellivery TMS API."""

from __future__ import annotations

import argparse
import os

import httpx


def main() -> int:
    parser = argparse.ArgumentParser(description="Register webhook URL with Dellivery TMS")
    parser.add_argument(
        "--base-url",
        default=os.environ.get("APP_BASE_URL", ""),
        help="Deployed app base URL (e.g. https://dellivery-ndr-agent.onrender.com)",
    )
    parser.add_argument(
        "--api-key",
        default=os.environ.get("TMS_DEFAULT_API_KEY", ""),
        help="TMS tenant API key (defaults to TMS_DEFAULT_API_KEY)",
    )
    parser.add_argument(
        "--tms-base-url",
        default=os.environ.get("TMS_BASE_URL", "https://em6eedf3kv.ap-south-1.awsapprunner.com"),
    )
    args = parser.parse_args()

    base_url = args.base_url.strip().rstrip("/")
    api_key = args.api_key.strip()
    tms_base = args.tms_base_url.strip().rstrip("/")

    if not base_url or not api_key:
        print("ERROR: Both --base-url (or APP_BASE_URL) and --api-key (or TMS_DEFAULT_API_KEY) are required.")
        return 2

    webhook_url = f"{base_url}/webhooks/tms"
    resp = httpx.post(
        f"{tms_base}/v1/webhooks",
        headers={"Authorization": f"Bearer {api_key}"},
        json={"url": webhook_url},
        timeout=20.0,
    )
    if resp.status_code >= 300:
        print(f"FAILED: HTTP {resp.status_code} while registering {webhook_url}")
        return 1

    data = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
    wh_id = data.get("id") or data.get("webhook_id")
    if wh_id:
        print(f"Registered webhook id={wh_id} url={data.get('url', webhook_url)}")
    else:
        print(f"Registered webhook url={data.get('url', webhook_url)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
