#!/usr/bin/env python3
"""Harvest x-aws-waf-token for otari.ai signup via headless Chrome CDP.

The token is minted by AWS WAF's official jsapi.js (silent challenge + PoW).
We load a real otari.ai page in headless Chrome, inject jsapi.js, call
AwsWafIntegration.getToken(), and print the token. Tokens are short-lived
and IP-bound, so the HTTP calls that use them must leave from the same IP
as this browser.

Usage:
  python3 otari_waf.py                 # print token
  python3 otari_waf.py --proxy http://127.0.0.1:17890
  python3 otari_waf.py --json          # print {token, ua}
"""
import argparse
import json
import subprocess
import sys
import time
import urllib.request

CHROME = "/usr/bin/google-chrome"
PORT = 9333
PROFILE = "/tmp/otari_waf_profile"
JSAPI = "https://bd987daadeda.edge.captcha-sdk.awswaf.com/bd987daadeda/jsapi.js"
CHALLENGE = "https://bd987daadeda.edge.sdk.awswaf.com/bd987daadeda/challenge.js"
ORIGIN = "https://otari.ai/"

EVAL_JS = """
(async () => {
  const load = (src) => new Promise((res) => {
    const s = document.createElement('script');
    s.src = src;
    s.onload = () => res(true);
    s.onerror = () => res(false);
    document.head.appendChild(s);
  });
  const diag = {};
  try {
    if (typeof window.AwsWafIntegration === 'undefined' || typeof window.AwsWafIntegration.getToken !== 'function') {
      diag.challenge = await load(%(challenge)s);
    }
    if (typeof window.AwsWafIntegration === 'undefined' || typeof window.AwsWafIntegration.getToken !== 'function') {
      diag.jsapi = await load(%(jsapi)s);
    }
    diag.integration = typeof window.AwsWafIntegration;
    diag.hasGetToken = typeof (window.AwsWafIntegration || {}).getToken;
    if (typeof (window.AwsWafIntegration || {}).getToken !== 'function') {
      return JSON.stringify({token: '', diag});
    }
    const t = await Promise.race([
      window.AwsWafIntegration.getToken(),
      new Promise((_, rej) => setTimeout(() => rej(new Error('getToken timeout')), 20000)),
    ]);
    return JSON.stringify({token: t || '', ua: navigator.userAgent, diag});
  } catch (e) {
    return JSON.stringify({token: '', error: String(e), diag});
  }
})()
""" % {"challenge": json.dumps(CHALLENGE), "jsapi": json.dumps(JSAPI)}


class CDP:
    def __init__(self, ws_url):
        import websocket
        self.ws = websocket.create_connection(ws_url, timeout=40)
        self.mid = 0

    def call(self, method, params=None):
        self.mid += 1
        self.ws.send(json.dumps({"id": self.mid, "method": method, "params": params or {}}))
        while True:
            msg = json.loads(self.ws.recv())
            if msg.get("id") == self.mid:
                return msg

    def close(self):
        try:
            self.ws.close()
        except Exception:
            pass


def launch(proxy=None, port=None):
    port = port or PORT
    profile = PROFILE if port == PORT else f"{PROFILE}_{port}"
    args = [CHROME, "--headless=new", "--no-sandbox", "--disable-gpu",
            "--disable-dev-shm-usage", f"--remote-debugging-port={port}",
            "--remote-allow-origins=*",
            f"--user-data-dir={profile}", "--no-first-run", "about:blank"]
    if proxy:
        args.insert(1, f"--proxy-server={proxy}")
    subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(80):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=1)
            return
        except Exception:
            time.sleep(0.25)
    raise RuntimeError("chrome did not start")


def kill(port=None):
    port = port or PORT
    subprocess.run(["pkill", "-f", f"remote-debugging-port={port}"],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(0.5)


def harvest(proxy=None, keep_open=False):
    kill()
    launch(proxy)
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{PORT}/json/new?{ORIGIN}", method="PUT")
        tab = json.load(urllib.request.urlopen(req, timeout=10))
        cdp = CDP(tab["webSocketDebuggerUrl"])
        try:
            cdp.call("Page.enable")
            time.sleep(2.0)  # let the landing page settle
            res = cdp.call("Runtime.evaluate", {
                "expression": EVAL_JS, "awaitPromise": True,
                "returnByValue": True, "timeout": 30000,
            })
            raw = (res.get("result", {}).get("result", {}) or {}).get("value")
            if not raw:
                raise RuntimeError(f"empty eval result: {json.dumps(res)[:300]}")
            data = json.loads(raw)
            if not data.get("token"):
                raise RuntimeError(f"no token: {data}")
            return data
        finally:
            cdp.close()
            if not keep_open:
                kill()
    except Exception:
        if not keep_open:
            kill()
        raise


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--proxy", default=None)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    data = harvest(a.proxy)
    if a.json:
        print(json.dumps(data))
    else:
        print(data["token"])


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"WAF_FAIL {e}", file=sys.stderr)
        sys.exit(1)
