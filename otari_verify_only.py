#!/usr/bin/env python3
"""otari_verify_only.py — verify + session + key + wallet for one account.

Assumes signup already happened; grabs the newest otari mail, extracts the
token, then runs the post-verify chain. Prints step results.
"""
import json
import re
import sys
import urllib.request
from http.cookiejar import CookieJar

BASE = "https://otari.ai/api/v1"
SHIM = "http://127.0.0.1:7777/api/mail"
EMAIL = sys.argv[1] if len(sys.argv) > 1 else ""
PW = sys.argv[2] if len(sys.argv) > 2 else ""
if not EMAIL or not PW:
    raise SystemExit("usage: otari_verify_only.py <email> <password>")


def read_rt(email, path="/tmp/kami_4col.txt"):
    with open(path, encoding="utf-8-sig") as f:
        for line in f:
            p = line.strip().split("----")
            if len(p) >= 4 and p[0] == email:
                return p[3]
    raise SystemExit("no refresh token")


def http(method, url, payload=None, headers=None, opener=None, timeout=40):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    op = opener or urllib.request.build_opener()
    try:
        with op.open(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


def main():
    rt = read_rt(EMAIL)
    url = ("https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages"
           "?$select=subject,body,receivedDateTime&$top=6"
           "&$orderby=receivedDateTime%20desc")
    st, body = http("POST", SHIM, {"email": EMAIL, "url": url, "refresh_token": rt}, timeout=60)
    msgs = json.loads(body).get("value") or []
    tok = None
    for m in msgs:
        subj = (m.get("subject") or "")
        if "otari" not in subj.lower():
            continue
        print("mail:", subj, m.get("receivedDateTime"))
        b = (m.get("body") or {}).get("content", "")
        for u in re.findall(r'https://otari\.ai/[^\s"\'<>]*verify-email[^\s"\'<>]*', b):
            mm = re.search(r"token=([A-Za-z0-9._~%+/=-]+)", u)
            if mm:
                tok = urllib.parse.unquote(mm.group(1))
                break
        if tok:
            break
    print("token:", (tok or "")[:24])
    if not tok:
        print("NO_TOKEN")
        return 1

    st, body = http("POST", f"{BASE}/auth/verify-email", {"token": tok, "password": PW})
    print("verify:", st, body[:200])
    if st != 200:
        return 1

    cj = CookieJar()
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    st, body = http("POST", f"{BASE}/auth/session", {"email": EMAIL, "password": PW}, opener=op)
    print("session:", st, body[:200])
    if st != 200:
        return 1

    st, body = http("POST", f"{BASE}/keys", {"key_name": "main"}, opener=op)
    print("keys:", st, body[:300])
    st, body = http("GET", f"{BASE}/wallet", None, opener=op)
    print("wallet:", st, body[:300])
    return 0


if __name__ == "__main__":
    sys.exit(main())
