#!/usr/bin/env python3
"""otari_batch_fast.py — pipelined otari.ai registration.

Signup and verification run in parallel:
  - SignupWorker: mint WAF token -> POST signup -> push to pending queue -> pace
  - VerifyWorker: poll pending inboxes -> verify-email -> session -> key -> wallet
Mail waits overlap with the next signups, cutting per-account time from
~110s to ~25-30s. Resumable via progress.json; failures auto-retried later.

Usage:
  python3 otari_batch_fast.py --limit 1000 --pace 25
  python3 otari_batch_fast.py --limit 20 --pace 25 --probe   # watch fail rate
"""
import argparse
import json
import os
import random
import re
import sys
import threading
import time
import urllib.request
from datetime import datetime, timezone
from http.cookiejar import CookieJar

sys.path.insert(0, "/tmp")
from otari_waf import CDP, kill, launch, JSAPI, CHALLENGE  # noqa: E402

BASE = "https://otari.ai/api/v1"
KAMI = "/tmp/kami_4col.txt"
OUT_DIR = "/vol1/1000/santai/otari"
ACCOUNTS = os.path.join(OUT_DIR, "accounts.jsonl")
PROGRESS = os.path.join(OUT_DIR, "progress.json")
SHIM = "http://127.0.0.1:7777/api/mail"
PORT = 9333
PROXY = None  # e.g. http://127.0.0.1:17890 — chrome + HTTP share it
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) HeadlessChrome/147.0.0.0 Safari/537.36")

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

_print_lock = threading.Lock()


def log(*a):
    with _print_lock:
        print(f"[{time.strftime('%H:%M:%S')}]", *a, flush=True)


def http(method, url, payload=None, headers=None, opener=None, timeout=40):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    if opener is not None:
        op = opener
    elif PROXY:
        op = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": PROXY, "https": PROXY}))
    else:
        op = urllib.request.build_opener()
    try:
        with op.open(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
    except Exception as e:
        return 0, f"net:{e}"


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
            d = json.load(f)
            d.setdefault("done", [])
            d.setdefault("failed", {})
            return d
    return {"done": [], "failed": {}}


def save_progress(p):
    tmp = PROGRESS + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(p, f, ensure_ascii=False, indent=1)
    os.replace(tmp, PROGRESS)


class WafMinter:
    def __init__(self, port=None, proxy=None):
        self.port = port or PORT
        self.proxy = proxy
        self.kill()
        launch(self.proxy, port=self.port)
        self.tabs = 0

    def kill(self):
        import subprocess
        subprocess.run(["pkill", "-f", f"remote-debugging-port={self.port}"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(0.4)

    def _alive(self):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{self.port}/json/version", timeout=2)
            return True
        except Exception:
            return False

    def _restart(self):
        self.kill()
        launch(self.proxy, port=self.port)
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
        for _ in range(3):
            try:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{self.port}/json/new?https://otari.ai/", method="PUT")
                tab = json.load(urllib.request.urlopen(req, timeout=10))
                cdp = CDP(tab["webSocketDebuggerUrl"])
                try:
                    cdp.call("Page.enable")
                    time.sleep(1.6)
                    res = cdp.call("Runtime.evaluate", {
                        "expression": MINT_JS, "awaitPromise": True,
                        "returnByValue": True, "timeout": 30000})
                    tok = (res.get("result", {}).get("result", {}) or {}).get("value") or ""
                finally:
                    cdp.close()
                    try:
                        urllib.request.urlopen(
                            f"http://127.0.0.1:{self.port}/json/close/{tab['id']}", timeout=5)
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


def fetch_mail(email, rt, top=6):
    url = ("https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages"
           "?$select=subject,body,receivedDateTime&$top=%d"
           "&$orderby=receivedDateTime%%20desc" % top)
    st, body = http("POST", SHIM, {"email": email, "url": url, "refresh_token": rt}, timeout=50)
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
            mm = re.search(r"token=([A-Za-z0-9._~%+/=-]+)", u)
            if mm:
                return urllib.parse.unquote(mm.group(1))
    return None


class Pipeline:
    def __init__(self, pace, workers=1, proxies=None):
        self.pace = pace
        self.workers = max(1, workers)
        self.proxies = proxies or [None] * self.workers
        self.prog = load_progress()
        self.done = set(self.prog["done"])
        self.lock = threading.Lock()
        self.pending = []          # [{email,pw,rt,signup_at,resent,deadline}]
        self.pending_lock = threading.Lock()
        self.stop = threading.Event()
        self.ok = 0
        self.fail = 0
        self.fail_streak = 0
        self.rows = load_kami()
        self.queue = [r for r in self.rows if r["email"] not in self.done]
        random.shuffle(self.queue)  # mix the pool instead of a fixed prefix

    # ---------- persistence ----------
    def record_ok(self, res):
        with self.lock:
            self.prog["done"].append(res["email"])
            self.done.add(res["email"])
            with open(ACCOUNTS, "a", encoding="utf-8") as f:
                f.write(json.dumps(res, ensure_ascii=False) + "\n")
            save_progress(self.prog)
            self.ok += 1
            self.fail_streak = 0

    def record_fail(self, email, err):
        with self.lock:
            self.prog["failed"][email] = err
            save_progress(self.prog)
            self.fail += 1
            self.fail_streak += 1

    # ---------- signup thread ----------
    def signup_worker(self, limit, widx=0):
        proxy = self.proxies[widx % len(self.proxies)]
        minter = WafMinter(port=PORT + widx, proxy=proxy)
        sent = 0
        while not self.stop.is_set() and sent < limit:
            if not self.queue:
                break
            row = self.queue.pop(0)
            email, pw, rt = row["email"], row["pw"], row["rt"]
            if email in self.done:
                continue
            token = minter.mint()
            if not token:
                log(f"SIGNUP {email} FAIL waf_mint")
                self.record_fail(email, "waf_mint_failed")
                time.sleep(5)
                continue
            st, body = http("POST", f"{BASE}/auth/signup", {
                "email": email, "password": pw,
                "full_name": " ".join(p.capitalize() for p in email.split("@")[0].split(".")[:2]),
                "terms_accepted": True,
            }, {"x-aws-waf-token": token, "User-Agent": UA,
                "Origin": "https://otari.ai", "Referer": "https://otari.ai/dashboard/signup"})
            if st != 200:
                log(f"SIGNUP {email} FAIL http={st} {body[:120]}")
                self.record_fail(email, f"signup_{st}")
                time.sleep(8)
                continue
            sent += 1
            now_ts = time.time()
            item = {"email": email, "pw": pw, "rt": rt,
                    "signup_at": datetime.fromtimestamp(now_ts - 60, timezone.utc)
                                 .strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "resend_at": now_ts + 240, "resent": 0, "deadline": now_ts + 1200}
            with self.pending_lock:
                self.pending.append(item)
            log(f"SIGNUP[{widx}] {email} OK  pending={len(self.pending)}")

            # adaptive pacing: slow down if failures pile up
            pace = self.pace
            if self.fail_streak >= 3:
                pace = self.pace * 2
                log(f"  slowdown: fail_streak={self.fail_streak}, pace={pace:.0f}s")
            time.sleep(max(8, pace + random.uniform(-6, 12)))

    # ---------- verify thread ----------
    def verify_worker(self):
        while not self.stop.is_set():
            with self.pending_lock:
                snapshot = list(self.pending)
            if not snapshot:
                time.sleep(3)
                continue
            # rotate: check up to 10 pending per round, oldest first
            snapshot.sort(key=lambda x: x["signup_at"])
            for item in snapshot[:10]:
                if self.stop.is_set():
                    return
                try:
                    self._check_one(item)
                except Exception as e:
                    log(f"VERIFY exc {item['email']}: {e}")
                time.sleep(0.4)
            time.sleep(3)

    def _check_one(self, item):
        if True:
            if True:
                email = item["email"]
                vtok = extract_link(fetch_mail(email, item["rt"]), item["signup_at"])
                if not vtok:
                    if item["resent"] < 2 and time.time() > item["resend_at"]:
                        http("POST", f"{BASE}/auth/resend-verification",
                             {"email": email}, {"User-Agent": UA})
                        item["resent"] += 1
                        item["resend_at"] = time.time() + 420
                        log(f"RESEND {email} (#{item['resent']})")
                    elif time.time() > item["deadline"]:
                        with self.pending_lock:
                            if item in self.pending:
                                self.pending.remove(item)
                        log(f"VERIFY {email} FAIL no_mail")
                        self.record_fail(email, "no_mail")
                    return
                res = {"email": email, "password": item["pw"], "ts": int(time.time())}
                st, body = http("POST", f"{BASE}/auth/verify-email",
                                {"token": vtok, "password": item["pw"]}, {"User-Agent": UA})
                if st != 200:
                    log(f"VERIFY {email} FAIL http={st} {body[:100]}")
                    with self.pending_lock:
                        if item in self.pending:
                            self.pending.remove(item)
                    self.record_fail(email, f"verify_{st}")
                    return
                cj = CookieJar()
                op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
                st, body = http("POST", f"{BASE}/auth/session",
                                {"email": email, "password": item["pw"]},
                                {"User-Agent": UA}, opener=op)
                if st != 200:
                    log(f"SESSION {email} FAIL http={st}")
                    with self.pending_lock:
                        if item in self.pending:
                            self.pending.remove(item)
                    self.record_fail(email, f"session_{st}")
                    return
                try:
                    res["user_id"] = json.loads(body).get("user_id")
                except Exception:
                    pass
                st, body = http("POST", f"{BASE}/organizations/me/keys",
                                {"key_name": "main",
                                 "scopes": ["inference:run", "usage:read"]},
                                {"User-Agent": UA}, opener=op)
                if st == 200:
                    try:
                        res["api_key"] = json.loads(body).get("key")
                    except Exception:
                        pass
                else:
                    log(f"KEY {email} FAIL http={st} {body[:100]}")
                    with self.pending_lock:
                        if item in self.pending:
                            self.pending.remove(item)
                    self.record_fail(email, f"key_{st}")
                    return
                st, body = http("GET", f"{BASE}/wallet", None, {"User-Agent": UA}, opener=op)
                if st == 200:
                    try:
                        w = json.loads(body)
                        res["welcome_credit"] = w.get("welcome_credit")
                        res["balance"] = w.get("balance")
                    except Exception:
                        pass
                with self.pending_lock:
                    if item in self.pending:
                        self.pending.remove(item)
                self.record_ok(res)
                log(f"VERIFY {email} OK key={res.get('api_key','')[:14]} "
                    f"credit={res.get('welcome_credit')} done={self.ok} fail={self.fail}")

    def run(self, limit):
        per = max(1, limit // self.workers)
        ts = []
        for i in range(self.workers):
            t = threading.Thread(target=self.signup_worker, args=(per, i), daemon=True)
            ts.append(t)
            t.start()
        t2 = threading.Thread(target=self.verify_worker, daemon=True)
        t2.start()
        last_report = 0
        while any(t.is_alive() for t in ts) or t2.is_alive():
            if self.stop.is_set():
                break
            time.sleep(5)
            now_ts = time.time()
            if now_ts - last_report >= 120:
                last_report = now_ts
                with self.pending_lock:
                    np = len(self.pending)
                log(f"STATUS ok={self.ok} fail={self.fail} pending={np} "
                    f"queue={len(self.queue)}")
            # stop condition: signups done and pending drained
            if not any(t.is_alive() for t in ts):
                with self.pending_lock:
                    if not self.pending:
                        self.stop.set()
                        break
        self.stop.set()
        for i in range(self.workers):
            kill(port=PORT + i)
        log(f"DONE ok={self.ok} fail={self.fail}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=10)
    ap.add_argument("--pace", type=float, default=50.0)
    ap.add_argument("--proxy", action="append", default=[])
    ap.add_argument("--workers", type=int, default=1)
    ap.add_argument("--recover", default="", help="comma-separated emails already signed up")
    a = ap.parse_args()
    global PROXY
    PROXY = a.proxy[0] if a.proxy else None
    proxies = a.proxy or [None]
    p = Pipeline(a.pace, workers=a.workers, proxies=proxies)
    if a.recover:
        for e in [x.strip() for x in a.recover.split(",") if x.strip()]:
            row = next((r for r in p.rows if r["email"] == e), None)
            if row and e not in p.done:
                p.pending.append({"email": e, "pw": row["pw"], "rt": row["rt"],
                                  "signup_at": datetime.fromtimestamp(
                                      time.time() - 3600, timezone.utc
                                  ).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                  "resend_at": time.time() + 120, "resent": 0, "deadline": time.time() + 1800})
                if e in p.queue:
                    p.queue.remove(row)
        log(f"recovering {len(p.pending)} pending emails")
    log(f"start limit={a.limit} pace={a.pace} "
        f"done={len(p.done)} queue={len(p.queue)}")
    p.run(a.limit)
    return 0


if __name__ == "__main__":
    sys.exit(main())
