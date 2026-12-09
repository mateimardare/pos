"""Console client for the notification stream (demo of the WebSocket flow).

    python -m tools.ws_client ana PASSWORD [--base http://localhost:8001]

1. logs in to the Identity service (gRPC) and gets a token,
2. POST /api/jobs/notifications (Job Status Service)  -> one-time WebSocket URI,
3. opens the WebSocket and prints every state change (task.pending / task.active / task.finished).
"""
import argparse
import asyncio
import json
import os
import sys
import urllib.request

import websockets

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tools.mint_token import login  # noqa: E402


async def main(user: str, password: str, base: str) -> None:
    req = urllib.request.Request(f"{base}/api/jobs/notifications", method="POST",
                                 headers={"Authorization": f"Bearer {login(user, password)}"})
    session = json.load(urllib.request.urlopen(req))
    print("session:", session["uri"])
    async with websockets.connect(session["uri"]) as ws:
        print("connected, waiting for notifications (Ctrl+C to stop)...")
        async for message in ws:
            msg = json.loads(message)
            t = msg["task"]
            status = f": {t['status']}" if t["status"] else ""
            print(f"[{t['date']}] {msg['event']}  job {t['id']}  {t['username']} -> {t['target']['type']} "
                  f"{t['target']['name']}{status}  ({t['_links']['self']['href']})")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("user")
    ap.add_argument("password")
    ap.add_argument("--base", default="http://localhost:8001", help="Job Status Service")
    a = ap.parse_args()
    try:
        asyncio.run(main(a.user, a.password, a.base))
    except KeyboardInterrupt:
        pass
