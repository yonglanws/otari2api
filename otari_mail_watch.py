#!/usr/bin/env python3
"""otari_mail_watch.py — wait for otari's verification-email delivery to recover.

Every CYCLE seconds: pick the next pending email, POST resend-verification,
wait 90s, check inbox. Two consecutive arrivals => delivery recovered =>
auto-start the batch pipeline and exit.

Pending list: /vol1/1000/santai/otari/pending_recover.txt (one email/line).
Log: /vol1/1000/santai/otari/mail_watch.log
"""
import json
import os
import re
import subprocess
import sys
import time
import urllib.request

BASE = "https://otari.ai/api/v1"
SHIM = "http://127.0.0.1:7777/api/mail"
KAMI = "/tmp/kami_4col.txt"
PENDING = "/vol1/1000/santai/otari/pending_recover.txt"
OUT = "/vol1/1000/santai/otari"
LOG = os.path.join(OUT, "mail_watch.log")
CYCLE = 720          # 12 min between probes
ARRIVAL_WAIT = 120   # wait after resend before checking


def log(*a):
    line = f"[{time.strftime('%H:%M:%S')}] " + " ".join(str(x) for x in a)
    print(line, flush=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def read_rt(email):
    with open(KAMI, encoding="utf-8-sig") as f:
        for line in f:
            p = line.strip().split("----")
            if len(p) >= 4 and p[0] == email:
                return p[3]
    return None


def http(method, url, payload=None, timeout=40):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
    except Exception as e:
        return 0, f"net:{e}"


def inbox_has_otari(email, rt):
    url = ("https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages"
           "?$select=subject,receivedDateTime&$top=4&$orderby=receivedDateTime%20desc")
    st, body = http("POST", SHIM, {"email": email, "url": url, "refresh_token": rt}, timeout=50)
    if st != 200:
        return None
    try:
        msgs = json.loads(body).get("value") or []
    except Exception:
        return None
    return any("otari" in (m.get("subject") or "").lower() for m in msgs)


def load_pending():
    if not os.path.exists(PENDING):
        return []
    with open(PENDING, encoding="utf-8") as f:
        return [l.strip() for l in f if "@" in l]


def batch_running():
    try:
        out = subprocess.run(["pgrep", "-f", "otari_batch_fast.py"],
                             capture_output=True, text=True).stdout
        return bool(out.strip())
    except Exception:
        return False


def main():
    pending = load_pending()
    if not pending:
        log("no pending emails, nothing to watch")
        return 1
    idx = 0
    hits = 0
    log(f"watch start, pending={len(pending)} cycle={CYCLE}s")
    while True:
        email = pending[idx % len(pending)]
        idx += 1
        rt = read_rt(email)
        if not rt:
            log(f"{email}: no refresh token, skip")
            time.sleep(CYCLE)
            continue
        st, body = http("POST", f"{BASE}/auth/resend-verification", {"email": email})
        log(f"probe {email}: resend http={st}")
        time.sleep(ARRIVAL_WAIT)
        got = inbox_has_otari(email, rt)
        if got:
            hits += 1
            log(f"probe {email}: MAIL ARRIVED (hit {hits}/2)")
            if hits >= 2:
                log("delivery recovered -> starting batch")
                if batch_running():
                    log("batch already running, exit")
                    return 0
                subprocess.run(
                    ["setsid", "nohup", "python3", "-u", "otari_batch_fast.py",
                     "--limit", "1000", "--pace", "50",
                     "--recover", ",".join(pending)],
                    cwd="/tmp", stdout=open(os.path.join(OUT, "batch_fast.log"), "a"),
                    stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                    start_new_session=True)
                log("batch restarted with recover list")
                return 0
        else:
            hits = 0
            log(f"probe {email}: still no mail")
        time.sleep(CYCLE)


if __name__ == "__main__":
    sys.exit(main())
