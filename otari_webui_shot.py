#!/usr/bin/env python3
"""otari_webui_shot.py — screenshot the gateway WebUI after login."""
import base64
import json
import os
import sys
import time
import urllib.request

sys.path.insert(0, "/tmp")
from otari_waf import CDP, kill, launch  # noqa: E402

PORT = 9333
URL = "http://127.0.0.1:8077/"
PASSWORD = os.environ.get("GW_ADMIN_PASSWORD", "")


def main():
    out = sys.argv[1] if len(sys.argv) > 1 else "/tmp/webui.png"
    kill(PORT)
    launch(None, port=PORT)
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{PORT}/json/new?{URL}", method="PUT")
        tab = json.load(urllib.request.urlopen(req, timeout=10))
        cdp = CDP(tab["webSocketDebuggerUrl"])
        try:
            cdp.call("Page.enable")
            cdp.call("Emulation.setDeviceMetricsOverride",
                     {"width": 1440, "height": 950, "deviceScaleFactor": 1, "mobile": False})
            time.sleep(2.5)
            cdp.call("Runtime.evaluate", {
                "expression": "document.getElementById('pw').value="
                              + json.dumps(PASSWORD) + "; login(); 'ok'",
                "returnByValue": True})
            time.sleep(3)
            shot = cdp.call("Page.captureScreenshot", {"format": "png"})
            data = shot.get("result", {}).get("data")
            if not data:
                print("SHOT_FAIL", json.dumps(shot)[:300])
                return 1
            with open(out, "wb") as f:
                f.write(base64.b64decode(data))
            print("SAVED", out)
            return 0
        finally:
            cdp.close()
    finally:
        kill(PORT)


if __name__ == "__main__":
    sys.exit(main())
