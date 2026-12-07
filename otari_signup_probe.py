#!/usr/bin/env python3
"""otari_signup_probe.py — register one otari.ai account end-to-end.

Chain: WAF token -> POST /auth/signup -> poll outlook via shim :7777 for the
verification link -> POST /auth/verify-email -> POST /auth/session (cookie)
-> POST /keys -> GET /wallet (welcome_credit).

Usage: python3 otari_signup_probe.py <email> <password> [/tmp/kami_work.txt]
Prints a single JSON line with the result.
"""
from http.cookiejar import CookieJar
import json
import re
import sys
import time
from datetime import datetime, timezone
import urllib.request

sys.path.insert(0, "/tmp")
from otari_waf import harvest  # noqa: E402

BASE = "https://otari.ai/api/v1"
SHIM = "http://127.0.0.1:7777/api/mail"


def read_rt(email, path):
    with open(path, encoding="utf-8-sig") as f:
        for line in f:
            p = line.strip().split("----")
            if len(p) >= 4 and p[0] == email:
                return p[3]
    raise SystemExit(f"email {email} not in {path}")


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
            body = r.read().decode("utf-8", "replace")
            return r.status, body
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


def fetch_mail(email, rt, top=10):
    url = ("https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages"
           "?$select=id,subject,body,from,receivedDateTime&$top=%d"
           "&$orderby=receivedDateTime%%20desc" % top)
    payload = {"email": email, "url": url, "refresh_token": rt}
    st, body = http("POST", SHIM, payload, timeout=60)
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
        if "otari" not in subj and "verif" not in subj and "confirm" not in subj:
            continue
        body = (m.get("body") or {}).get("content", "")
        for u in re.findall(r'https://otari\.ai/dashboard/verify-email[^\s"\'<>]+', body):
            u = u.replace("&amp;", "&").rstrip(".,)")
            mm = re.search(r'token=([A-Za-z0-9._~%+/=-]+)', u)
            if mm:
                return urllib.parse.unquote(mm.group(1)), u
    return None, None


def main():
    email, password = sys.argv[1], sys.argv[2]
    kami = sys.argv[3] if len(sys.argv) > 3 else "/tmp/kami_work.txt"
    out = {"email": email}

    rt = read_rt(email, kami)
    waf = harvest()
    out["ua"] = waf["ua"]
    ua = waf["ua"]

    st, body = http("POST", f"{BASE}/auth/signup", {
        "email": email, "password": password,
        "full_name": " ".join(p.capitalize() for p in email.split("@")[0].split(".")[:2]),
        "terms_accepted": True,
    }, {"x-aws-waf-token": waf["token"], "User-Agent": ua,
        "Origin": "https://otari.ai", "Referer": "https://otari.ai/dashboard/signup"})
    out["signup"] = [st, body[:300]]
    if st != 200:
        print(json.dumps(out, ensure_ascii=False))
        return 1

    signup_at = datetime.fromtimestamp(time.time() - 60, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    token = None
    waited = 0
    for phase in (0, 1):
        if phase == 1:
            http("POST", f"{BASE}/auth/resend-verification", {"email": email},
                 {"User-Agent": ua})
            out["resent"] = True
        for i in range(8):
            time.sleep(5)
            waited += 5
            token, link = extract_link(fetch_mail(email, rt), signup_at)
            if token:
                out["mail_wait_s"] = waited
                break
        if token:
            break
    if not token:
        out["mail_subjects"] = [m.get("subject") for m in fetch_mail(email, rt, 20)]
        print(json.dumps(out, ensure_ascii=False))
        return 1

    st, body = http("POST", f"{BASE}/auth/verify-email",
                    {"token": token, "password": password},
                    {"User-Agent": ua})
    out["verify"] = [st, body[:200]]
    if st != 200:
        print(json.dumps(out, ensure_ascii=False))
        return 1

    cj = CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    st, body = http("POST", f"{BASE}/auth/session",
                    {"email": email, "password": password},
                    {"User-Agent": ua}, opener=opener)
    out["session"] = [st, body[:200]]
    if st != 200:
        print(json.dumps(out, ensure_ascii=False))
        return 1
    try:
        out["user_id"] = json.loads(body).get("user_id")
    except Exception:
        pass

    st, body = http("POST", f"{BASE}/keys", {"key_name": "main"},
                    {"User-Agent": ua}, opener=opener)
    out["key"] = [st, body[:300]]
    if st == 200:
        try:
            out["api_key"] = json.loads(body).get("key")
        except Exception:
            pass

    st, body = http("GET", f"{BASE}/wallet", None, {"User-Agent": ua}, opener=opener)
    out["wallet"] = [st, body[:300]]

    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
