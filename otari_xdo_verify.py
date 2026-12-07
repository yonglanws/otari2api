#!/usr/bin/env python3
"""otari_xdo_verify.py — verify signups produced by otari_xdo_runner.py.

Tails xdo_signups.jsonl, fetches the verification mail straight from Graph
(direct refresh_token mint, bypasses the shim), verifies, logs in, mints an
API key and appends the account to accounts.jsonl (same schema as the
WAF-era batch, so the gateway picks it up unchanged).

Mail flow is plain HTTP — no captcha, safe from the CN IP on .54.
"""
import json
import os
import re
import threading
import time
import urllib.parse
import urllib.request
from http.cookiejar import CookieJar

BASE = "https://otari.ai/api/v1"
OUT = "/vol1/1000/santai/otari"
SIGNOUT = os.path.join(OUT, "xdo_signups.jsonl")
ACCOUNTS = os.path.join(OUT, "accounts.jsonl")
PROGRESS = os.path.join(OUT, "progress.json")
VERIFY_STATE = os.path.join(OUT, "xdo_verify_state.json")
LOGF = os.path.join(OUT, "xdo_verify.log")
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36")

RESEND_AFTER = 240      # first resend attempt after 4 min
RESEND_COOLDOWN = 420   # 7 min between resends
DEADLINE = 1800         # give up after 30 min
ROUND_GAP = 20          # seconds between verify rounds

_print_lock = threading.Lock()
_TOKEN_CACHE = {}
_TOKEN_LOCK = threading.Lock()


def log(*a):
    line = f"[{time.strftime('%H:%M:%S')}] " + " ".join(str(x) for x in a)
    with _print_lock:
        print(line, flush=True)
        try:
            with open(LOGF, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass


def http(method, url, payload=None, headers=None, opener=None, timeout=40):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    op = opener or urllib.request.build_opener(
        urllib.request.ProxyHandler({}))
    try:
        with op.open(req, timeout=timeout) as r:
            return r.status, r.read().decode(errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace")
    except Exception as e:
        return 0, f"net:{e}"


def graph_token(email, cid, rt):
    with _TOKEN_LOCK:
        hit = _TOKEN_CACHE.get(email)
        if hit and hit[1] > time.time() + 120:
            return hit[0]
    form = urllib.parse.urlencode({
        "grant_type": "refresh_token", "client_id": cid, "refresh_token": rt,
        "scope": "https://graph.microsoft.com/.default"}).encode()
    req = urllib.request.Request(
        "https://login.microsoftonline.com/common/oauth2/v2.0/token", data=form)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            d = json.loads(r.read())
        at = d.get("access_token")
        if not at:
            return None
        with _TOKEN_LOCK:
            _TOKEN_CACHE[email] = (at, time.time() + int(d.get("expires_in") or 3600))
        return at
    except Exception:
        return None


def fetch_mail(email, cid, rt, top=6):
    at = graph_token(email, cid, rt)
    if not at:
        return []
    url = ("https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages"
           "?$select=subject,body,receivedDateTime&$top=%d"
           "&$orderby=receivedDateTime%%20desc" % top)
    req = urllib.request.Request(url, headers={"Authorization": "Bearer " + at})
    try:
        with urllib.request.urlopen(req, timeout=40) as r:
            return json.loads(r.read()).get("value") or []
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


# ---------- state ----------
def load_state():
    if os.path.exists(VERIFY_STATE):
        with open(VERIFY_STATE, encoding="utf-8") as f:
            d = json.load(f)
            d.setdefault("verified", [])
            d.setdefault("failed", {})
            return d
    return {"verified": [], "failed": {}}


def save_state(st):
    tmp = VERIFY_STATE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)
    os.replace(tmp, VERIFY_STATE)


def mark_progress_done(email):
    """Keep progress.json in sync so other tooling sees the account."""
    try:
        prog = {"done": [], "failed": {}}
        if os.path.exists(PROGRESS):
            with open(PROGRESS, encoding="utf-8") as f:
                prog = json.load(f)
        if email not in prog.get("done", []):
            prog.setdefault("done", []).append(email)
            tmp = PROGRESS + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(prog, f, ensure_ascii=False, indent=1)
            os.replace(tmp, PROGRESS)
    except Exception:
        pass


def load_signups():
    rows = []
    if not os.path.exists(SIGNOUT):
        return rows
    with open(SIGNOUT, encoding="utf-8") as f:
        for line in f:
            try:
                rows.append(json.loads(line))
            except Exception:
                pass
    return rows


class Pending:
    __slots__ = ("email", "pw", "cid", "rt", "signup_at", "resent", "resend_at", "deadline")

    def __init__(self, rec):
        self.email = rec["email"]
        self.pw = rec["pw"]
        self.cid = rec.get("cid", "")
        self.rt = rec["rt"]
        self.signup_at = rec.get("signup_at", "")
        now = time.time()
        self.resent = 0
        self.resend_at = now + RESEND_AFTER
        self.deadline = now + DEADLINE


def check_one(item, st, stlock):
    email = item.email
    vtok = extract_link(fetch_mail(email, item.cid, item.rt), item.signup_at)
    if not vtok:
        now = time.time()
        if item.resent < 2 and now > item.resend_at:
            http("POST", f"{BASE}/auth/resend-verification",
                 {"email": email}, {"User-Agent": UA})
            item.resent += 1
            item.resend_at = now + RESEND_COOLDOWN
            log(f"RESEND {email} (#{item.resent})")
        elif now > item.deadline:
            with stlock:
                st["failed"][email] = "no_mail"
                save_state(st)
            log(f"VERIFY {email} FAIL no_mail")
            return "drop"
        return "wait"
    res = {"email": email, "password": item.pw, "ts": int(time.time())}
    s, body = http("POST", f"{BASE}/auth/verify-email",
                   {"token": vtok, "password": item.pw}, {"User-Agent": UA})
    if s != 200:
        log(f"VERIFY {email} FAIL verify http={s} {body[:100]}")
        with stlock:
            st["failed"][email] = f"verify_{s}"
            save_state(st)
        return "drop"
    cj = CookieJar()
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    s, body = http("POST", f"{BASE}/auth/session",
                   {"email": email, "password": item.pw},
                   {"User-Agent": UA}, opener=op)
    if s != 200:
        log(f"SESSION {email} FAIL http={s}")
        with stlock:
            st["failed"][email] = f"session_{s}"
            save_state(st)
        return "drop"
    try:
        res["user_id"] = json.loads(body).get("user_id")
    except Exception:
        pass
    s, body = http("POST", f"{BASE}/organizations/me/keys",
                   {"key_name": "main",
                    "scopes": ["inference:run", "usage:read"]},
                   {"User-Agent": UA}, opener=op)
    if s != 200:
        log(f"KEY {email} FAIL http={s} {body[:100]}")
        with stlock:
            st["failed"][email] = f"key_{s}"
            save_state(st)
        return "drop"
    try:
        res["api_key"] = json.loads(body).get("key")
    except Exception:
        pass
    s, body = http("GET", f"{BASE}/wallet", None, {"User-Agent": UA}, opener=op)
    if s == 200:
        try:
            w = json.loads(body)
            res["welcome_credit"] = w.get("welcome_credit")
            res["balance"] = w.get("balance")
        except Exception:
            pass
    with stlock:
        with open(ACCOUNTS, "a", encoding="utf-8") as f:
            f.write(json.dumps(res, ensure_ascii=False) + "\n")
        st["verified"].append(email)
        save_state(st)
    mark_progress_done(email)
    log(f"VERIFY {email} OK key={str(res.get('api_key'))[:14]} "
        f"credit={res.get('welcome_credit')}")
    return "done"


def main():
    st = load_state()
    stlock = threading.Lock()
    verified = set(st["verified"])
    failed = set(st["failed"].keys())
    pending = []
    seen = set()
    for rec in load_signups():
        e = rec.get("email")
        if not e or e in verified or e in failed or e in seen:
            continue
        seen.add(e)
        pending.append(Pending(rec))
    log(f"start pending={len(pending)} verified={len(verified)} failed={len(failed)}")
    while True:
        # pick up new signups
        for rec in load_signups():
            e = rec.get("email")
            if not e or e in verified or e in failed or e in seen:
                continue
            seen.add(e)
            pending.append(Pending(rec))
            log(f"NEW pending {e} (queue={len(pending)})")
        if not pending:
            time.sleep(ROUND_GAP)
            continue
        pending.sort(key=lambda x: x.signup_at)
        drop = []
        for item in pending[:12]:
            try:
                r = check_one(item, st, stlock)
            except Exception as e:
                log(f"VERIFY exc {item.email}: {str(e)[:80]}")
                r = "wait"
            if r in ("drop", "done"):
                drop.append(item)
                if r == "done":
                    verified.add(item.email)
                else:
                    failed.add(item.email)
            time.sleep(0.4)
        for item in drop:
            pending.remove(item)
        time.sleep(ROUND_GAP)


if __name__ == "__main__":
    main()
