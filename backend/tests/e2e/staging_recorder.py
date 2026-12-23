"""Run the calendar-free recorder E2E against the dedicated Railway staging service."""
import argparse
import os
from pathlib import Path
import sys
import time
from uuid import UUID

import httpx
from dotenv import dotenv_values

STAGE = "https://scintillating-rebirth-staging.up.railway.app"
ENDPOINT = "/api/admin/test/recorder-e2e"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--meeting-id", type=UUID, help="Resume polling an existing run without starting another")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[3]
    key = os.getenv("STAGING_E2E_API_KEY") or dotenv_values(root / ".env.test.staging").get("TEST_API_KEY")
    if not key:
        sys.exit("Missing staging test API key")
    with httpx.Client(base_url=STAGE, headers={"X-Test-Api-Key": key}, timeout=25) as client:
        h = client.get("/health")
        h.raise_for_status()
        health = h.json()
        if health.get("environment") != "staging" or health.get("status") != "ok" or health.get("database") != "ok":
            sys.exit("Staging readiness check failed")
        mid = args.meeting_id
        if mid is None:
            response = client.post(ENDPOINT)
            response.raise_for_status()
            mid = UUID(response.json()["meeting_id"])
        print(f"Staging E2E meeting: {mid}", flush=True)
        deadline = time.monotonic() + 1200
        previous = None
        while time.monotonic() < deadline:
            response = client.get(f"{ENDPOINT}/{mid}")
            response.raise_for_status()
            result = response.json()
            state = (result["status"], result["attempts"], result["joined"])
            if state != previous:
                print(f"{state[0]}, attempts={state[1]}, joined={state[2]}", flush=True)
                previous = state
            if result["status"] in {"done", "error", "no_show"}:
                passed = result["status"] == "done" and all(
                    result[field] for field in ("joined", "audio_saved", "transcript_saved", "protocol_saved")
                )
                print(f"audio={result['audio_saved']}, transcript={result['transcript_saved']}, "
                      f"protocol={result['protocol_saved']}", flush=True)
                if result["error_message"]:
                    print(result["error_message"], flush=True)
                return 0 if passed else 1
            time.sleep(8)
        sys.exit(f"Timed out; use --meeting-id {mid} to resume monitoring without starting another run")


if __name__ == "__main__":
    sys.exit(main())
