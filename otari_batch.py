#!/usr/bin/env python3
"""otari_batch.py — batch-register otari.ai accounts from the outlook pool.

Chain per account: WAF token (headless Chrome, reused) -> same-origin signup ->
poll outlook via shim -> verify-email -> session -> create key -> wallet.
Results append to accounts.jsonl; progress in progress.json (resumable).

Usage:
  python3 otari_batch.py --limit 10            # register up to 10 new accounts
  python3 otari_batch.py --limit 10 --pace 90  # avg seconds between accounts
  python3 otari_batch.py --dry-run --limit 3   # show which emails would be used
"""
import argparse
from http.cookiejar import CookieJar
import json
import os
import random
import re
import sys
import time
from datetime import datetime, timezone
import urllib.request

sys.path.insert(0, "/tmp")
from otari_waf import CDP, kill, launch, JSAPI, CHALLENGE  # noqa: E402

BASE = "https://otari.ai/api/v1"
KAMI = "/tmp/kami_4col.txt"
OUT_DIR = "/vol1/1000/santai/otari"
ACCOUNTS = os.path.join(OUT_DIR, "accounts.jsonl")
PROGRESS = os.path.join(OUT_DIR, "progress.json")
SHIM = "http://127.0.0.1:7777/api/mail"
PORT = 9333

MINT_JS = """
(async () => {
  const load = (src) => new Promise((res) => {
    const s = document.createElement('script');
    s.src = src; s.onload = () => res(true); s.onerror = () => res(false);
    document.head.appendChild(s);
  });
  if (typeof (window.AwsWafIntegration || {}).getToken !== 'function') await load(%(challenge)s);
  if (typeof (window.AwsWafIntegration || {}).getToken !== 'function') await load(%(jsapi)s);
  if (typeof (window.AwsWafIntegration || {}).getToken !== 'function') return '';
  try {
    return await Promise.race([
      window.AwsWafIntegration.getToken(),
      new Promise((_, rej) => setTimeout(() => rej(new Error('timeout')), 20000)),
    ]) || '';
  } catch (e) { return ''; }
})()
""" % {"challenge": json.dumps(CHALLENGE), "jsapi": json.dumps(JSAPI)}


def log(*a):
    print(f"[{time.strftime('%H:%M:%S')}]", *a, flush=True)


def load_kami():
    rows = []
    with open(KAMI, encoding="utf-8-sig") as f:
        for line in f:
            p = line.strip().split("----")
            if len(p) >= 4 and "@outlook.com" in p[0]:
                rows.append({"email": p[0], "pw": p[1], "rt": p[3]})
    return rows


def load_progress():
    if os.path.exists(PROGRESS):
        with open(PROGRESS, encoding="utf-8") as f:
            return json.load(f)
    return {"done": [], "failed": {}}


def save_progress(p):
    os.makedirs(OUT_DIR, exist_ok=True)
    tmp = PROGRESS + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(p, f, ensure_ascii=False, indent=1)
    os.replace(tmp, PROGRESS)


def http(method, url, payload=None, headers=None, opener=None, timeout=40):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    op = opener or urllib.request.build_opener()
    try:
        with op.open(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


def fetch_mail(email, rt, top=10):
    url = ("https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages"
           "?$select=subject,body,receivedDateTime&$top=%d"
           "&$orderby=receivedDateTime%%20desc" % top)
    st, body = http("POST", SHIM, {"email": email, "url": url, "refresh_token": rt}, timeout=60)
    if st != 200:
        return []
    try:
        return json.loads(body).get("value") or []
    except Exception:
        return []


def extract_link(msgs, after=""):
    for m in msgs:
        rdt = m.get("receivedDateTime") or ""
        if after and rdt and rdt < after:
            continue
        subj = (m.get("subject") or "").lower()
        if "otari" not in subj:
            continue
        body = (m.get("body") or {}).get("content", "")
        for u in re.findall(r'https://otari\.ai/[^\s"\'<>]*verify-email[^\s"\'<>]*', body):
            u = u.replace("&amp;", "&").rstrip(".,)")
            mm = re.search(r'token=([A-Za-z0-9._~%+/=-]+)', u)
            if mm:
                return urllib.parse.unquote(mm.group(1))
    return None


class WafMinter:
    """One headless Chrome kept alive; new tab per token mint."""

    def __init__(self):
        kill()
        launch()
        self.tabs = 0

    def _alive(self):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{PORT}/json/version", timeout=2)
            return True
        except Exception:
            return False

    def _restart(self):
        kill()
        launch()
        for _ in range(10):
            if self._alive():
                return True
            time.sleep(1)
        return False

    def mint(self):
        self.tabs += 1
        if self.tabs % 12 == 0 or not self._alive():
            if not self._restart():
                return ""
        for attempt in range(3):
            try:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{PORT}/json/new?https://otari.ai/", method="PUT")
                tab = json.load(urllib.request.urlopen(req, timeout=10))
                cdp = CDP(tab["webSocketDebuggerUrl"])
                try:
                    cdp.call("Page.enable")
                    time.sleep(1.8)
                    res = cdp.call("Runtime.evaluate", {
                        "expression": MINT_JS, "awaitPromise": True,
                        "returnByValue": True, "timeout": 30000,
                    })
                    tok = (res.get("result", {}).get("result", {}) or {}).get("value") or ""
                finally:
                    cdp.close()
                    try:
                        urllib.request.urlopen(f"http://127.0.0.1:{PORT}/json/close/{tab['id']}", timeout=5)
                    except Exception:
                        pass
                if tok:
                    return tok
            except Exception:
                pass
            if not self._restart():
                return ""
            time.sleep(2)
        return ""


def register_one(minter, row, ua):
    email, pw, rt = row["email"], row["pw"], row["rt"]
    out = {"email": email, "password": pw, "ts": int(time.time())}

    token = minter.mint()
    if not token:
        out["error"] = "waf_mint_failed"
        return out

    st, body = http("POST", f"{BASE}/auth/signup", {
        "email": email, "password": pw,
        "full_name": " ".join(p.capitalize() for p in email.split("@")[0].split(".")[:2]),
        "terms_accepted": True,
    }, {"x-aws-waf-token": token, "User-Agent": ua,
        "Origin": "https://otari.ai", "Referer": "https://otari.ai/dashboard/signup"})
    out["signup"] = st
    if st != 200:
        out["error"] = f"signup_{st}"
        out["body"] = body[:300]
        return out

    signup_at = datetime.fromtimestamp(time.time() - 60, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    vtok = None
    for phase in (0, 1):
        if phase == 1:
            http("POST", f"{BASE}/auth/resend-verification", {"email": email},
                 {"User-Agent": ua})
            out["resent"] = True
        for i in range(8):
            time.sleep(5)
            vtok = extract_link(fetch_mail(email, rt), signup_at)
            if vtok:
                break
        if vtok:
            break
    if not vtok:
        out["error"] = "no_mail"
        return out

    st, body = http("POST", f"{BASE}/auth/verify-email",
                    {"token": vtok, "password": pw}, {"User-Agent": ua})
    out["verify"] = st
    if st != 200:
        out["error"] = f"verify_{st}"
        out["body"] = body[:300]
        return out

    cj = CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    st, body = http("POST", f"{BASE}/auth/session",
                    {"email": email, "password": pw}, {"User-Agent": ua}, opener=opener)
    out["session"] = st
    if st != 200:
        out["error"] = f"session_{st}"
        out["body"] = body[:300]
        return out
    try:
        out["user_id"] = json.loads(body).get("user_id")
    except Exception:
        pass

    st, body = http("POST", f"{BASE}/organizations/me/keys", {"key_name": "main", "scopes": ["inference:run", "usage:read"]},
                    {"User-Agent": ua}, opener=opener)
    out["keys"] = st
    if st == 200:
        try:
            out["api_key"] = json.loads(body).get("key")
        except Exception:
            pass

    st, body = http("GET", f"{BASE}/wallet", None, {"User-Agent": ua}, opener=opener)
    out["wallet"] = st
    if st == 200:
        try:
            w = json.loads(body)
            out["welcome_credit"] = w.get("welcome_credit")
            out["balance"] = w.get("balance")
        except Exception:
            pass
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=1)
    ap.add_argument("--pace", type=float, default=90.0)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    os.makedirs(OUT_DIR, exist_ok=True)
    rows = load_kami()
    prog = load_progress()
    done = set(prog["done"])
    todo = [r for r in rows if r["email"] not in done][: a.limit]
    log(f"pool={len(rows)} done={len(done)} todo={len(todo)}")
    if a.dry_run:
        for r in todo:
            log("would register", r["email"])
        return 0

    ua = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) HeadlessChrome/147.0.0.0 Safari/537.36"
    minter = WafMinter()
    ok = fail = 0
    try:
        for i, row in enumerate(todo):
            log(f"[{i+1}/{len(todo)}] {row['email']}")
            try:
                res = register_one(minter, row, ua)
            except Exception as e:
                res = {"email": row["email"], "error": f"exc:{e}"}
            if "error" in res:
                fail += 1
                prog["failed"][row["email"]] = res.get("error")
                log("  FAIL", res.get("error"), res.get("body", ""))
            else:
                ok += 1
                prog["done"].append(row["email"])
                with open(ACCOUNTS, "a", encoding="utf-8") as f:
                    f.write(json.dumps(res, ensure_ascii=False) + "\n")
                log("  OK key=", (res.get("api_key") or "")[:12],
                    "credit=", res.get("welcome_credit"))
            save_progress(prog)
            if i < len(todo) - 1:
                wait = a.pace + random.uniform(-25, 45)
                log(f"  sleep {wait:.0f}s")
                time.sleep(max(15, wait))
    finally:
        kill()
    log(f"done ok={ok} fail={fail}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
