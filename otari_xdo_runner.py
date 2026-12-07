#!/usr/bin/env python3
"""otari_xdo_runner.py — Turnstile-era otari.ai signup on Xvfb + real Chrome.

Root cause of the 12-08 outage: otari (Cloudflare Turnstile) rejects tokens
minted from mainland-China egress IPs server-side. Every lane therefore runs
Chrome through a foreign clash exit (--proxy-server) and drives the page with
REAL X11 input via xdotool (no CDP — closer to a human browser).

One lane = one Xvfb display + one long-lived Chrome + one proxy exit.
Signup only; verification is handled by otari_xdo_verify.py.
Success rows go to xdo_signups.jsonl.
"""
import argparse
import json
import os
import random
import subprocess
import sys
import threading
import time

OUT = "/vol1/1000/santai/otari"
KAMI = os.path.join(OUT, "kami_pool.txt")
SIGNOUT = os.path.join(OUT, "xdo_signups.jsonl")
ACCOUNTS = os.path.join(OUT, "accounts.jsonl")
LOGF = os.path.join(OUT, "xdo_runner.log")

SIGNUP_URL = "https://otari.ai/dashboard/signup"
CHROME = "/usr/bin/google-chrome"
PASSWORD = "Ota2026Aa1x"

# fixed layout, 1440x950 viewport (verified 2026-12-08 via screenshots)
C_TURNSTILE = (590, 410)
C_EMAIL_BTN = (717, 623)
C_EMAIL = (717, 588)
C_PW = (717, 663)
C_CREATE = (717, 738)
GREEN_BOX = (575, 398, 605, 422)
ORANGE_BOX = (780, 395, 860, 425)  # cloudflare logo inside the turnstile widget

_print_lock = threading.Lock()


def log(*a):
    line = f"[{time.strftime('%H:%M:%S')}] " + " ".join(str(x) for x in a)
    with _print_lock:
        print(line, flush=True)
        try:
            with open(LOGF, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass


def env(display):
    e = dict(os.environ)
    e["DISPLAY"] = display
    return e


def sh(cmd, display=None, timeout=30):
    return subprocess.run(cmd, env=env(display) if display else None,
                          capture_output=True, text=True, timeout=timeout)


def win_name(display):
    r = sh(["xdotool", "getactivewindow", "getwindowname"], display)
    if r.returncode == 0 and r.stdout.strip():
        return r.stdout.strip()
    r = sh(["xdotool", "search", "--name", "Otari", "getwindowname"], display)
    lines = [x for x in r.stdout.strip().splitlines() if x]
    return lines[0] if lines else ""


def click(display, xy, double=False):
    x, y = xy
    sh(["xdotool", "mousemove", str(x), str(y), "click", "1"], display)


def type_text(display, text):
    sh(["xdotool", "type", "--clearmodifiers", "--delay", "45", text], display)


def navigate(display, url):
    sh(["xdotool", "key", "ctrl+l"], display)
    time.sleep(0.4)
    type_text(display, url)
    time.sleep(0.3)
    sh(["xdotool", "key", "Return"], display)


def turnstile_green(display, lane):
    path = f"/tmp/xdo_shot_{lane}.png"
    sh(["import", "-window", "root", path], display)
    try:
        from PIL import Image
        im = Image.open(path).convert("RGB")
        box = im.crop(GREEN_BOX)
        green = 0
        for r, g, b in box.getdata():
            if g > 120 and g > r + 40 and g > b + 20:
                green += 1
        return green >= 8
    except Exception:
        return False


def widget_visible(display, lane):
    """True once the Turnstile widget (orange CF logo) has rendered."""
    path = f"/tmp/xdo_shot_{lane}.png"
    sh(["import", "-window", "root", path], display)
    try:
        from PIL import Image
        im = Image.open(path).convert("RGB")
        box = im.crop(ORANGE_BOX)
        orange = 0
        for r, g, b in box.getdata():
            if r > 200 and 90 < g < 180 and b < 80:
                orange += 1
        return orange >= 6
    except Exception:
        return False


class Lane(threading.Thread):
    def __init__(self, idx, display, proxy, queue, qlock, done_set, limit):
        super().__init__(daemon=True)
        self.idx = idx
        self.display = display
        self.proxy = proxy
        self.queue = queue
        self.qlock = qlock
        self.done_set = done_set
        self.limit = limit
        self.profile = f"/tmp/xdo_prof_l{idx}"
        self.ok = 0
        self.fail = 0
        self.stop = threading.Event()

    # ---------- browser lifecycle ----------
    def start_xvfb(self):
        r = sh(["pgrep", "-f", f"Xvfb {self.display}"])
        if r.returncode != 0:
            subprocess.Popen(["Xvfb", self.display, "-screen", "0", "1440x950x24"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            time.sleep(1.2)

    def start_chrome(self):
        subprocess.Popen([
            CHROME, f"--proxy-server={self.proxy}",
            f"--user-data-dir={self.profile}",
            "--window-size=1440,950", "--window-position=0,0",
            "--no-first-run", "--no-default-browser-check",
            "--disable-session-crashed-bubble", "--disable-infobars",
            SIGNUP_URL], env=env(self.display),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(40):
            time.sleep(1)
            name = win_name(self.display)
            if "Otari" in name:
                log(f"L{self.idx} chrome ready: {name!r}")
                return True
        return False

    # ---------- one signup ----------
    def next_email(self):
        with self.qlock:
            while self.queue:
                row = self.queue.pop(0)
                if row["email"] not in self.done_set:
                    return row
        return None

    def signup_once(self, row):
        email = row["email"]
        # clear any leftover chrome bubbles (save-password popup covers the
        # turnstile logo and breaks widget detection)
        sh(["xdotool", "key", "Escape"], self.display)
        click(self.display, (1110, 383))   # "never" on save-password bubble
        click(self.display, (300, 700))    # neutral page area
        navigate(self.display, SIGNUP_URL)
        # wait until the Turnstile widget actually rendered (page title lies
        # after an in-tab navigation, and clicking early hits the GitHub button)
        rendered = False
        for _ in range(45):
            time.sleep(0.6)
            name = win_name(self.display).lower()
            if "github" in name or "accounts.google" in name:
                log(f"L{self.idx} misclicked -> {name!r}, reloading")
                navigate(self.display, SIGNUP_URL)
                continue
            if widget_visible(self.display, self.idx):
                rendered = True
                break
        if not rendered:
            return "widget_timeout"
        time.sleep(random.uniform(0.5, 1.0))
        # 1. turnstile
        click(self.display, C_TURNSTILE)
        green = False
        for i in range(44):
            time.sleep(0.5)
            if turnstile_green(self.display, self.idx):
                green = True
                break
            if i in (12, 24):  # ~6s / ~12s: nudge once more
                click(self.display, C_TURNSTILE)
        if not green:
            return "turnstile_timeout"
        # 2. open email form
        click(self.display, C_EMAIL_BTN)
        time.sleep(random.uniform(1.0, 1.6))
        # 3. fill
        click(self.display, C_EMAIL)
        time.sleep(0.3)
        type_text(self.display, email)
        time.sleep(random.uniform(0.4, 0.8))
        click(self.display, C_PW)
        time.sleep(0.3)
        type_text(self.display, PASSWORD)
        time.sleep(random.uniform(0.4, 0.8))
        # 4. submit
        click(self.display, C_CREATE)
        for _ in range(36):
            time.sleep(0.5)
            name = win_name(self.display)
            if "Check your email" in name:
                return "ok"
            if "Create account" in name and _ > 24:
                break
        return "rejected"

    def run(self):
        self.start_xvfb()
        if not self.start_chrome():
            log(f"L{self.idx} chrome failed to start")
            return
        attempts = {}
        while not self.stop.is_set() and self.ok < self.limit:
            row = self.next_email()
            if row is None:
                break
            email = row["email"]
            attempts[email] = attempts.get(email, 0) + 1
            try:
                res = self.signup_once(row)
            except Exception as e:
                res = f"exc:{str(e)[:60]}"
            if res == "ok":
                self.ok += 1
                rec = {"email": email, "pw": PASSWORD, "cid": row.get("cid", ""),
                       "rt": row["rt"], "proxy": self.proxy, "ts": int(time.time()),
                       "signup_at": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                                  time.gmtime(time.time() - 60))}
                with self.qlock:
                    with open(SIGNOUT, "a", encoding="utf-8") as f:
                        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                    self.done_set.add(email)
                log(f"L{self.idx} SIGNUP {email} OK  ok={self.ok}")
                # dismiss save-password bubble before next round
                sh(["xdotool", "key", "Escape"], self.display)
                time.sleep(random.uniform(1.2, 2.2))
            else:
                self.fail += 1
                shot = f"/vol1/1000/santai/otari/xdo_fail_{email.split('@')[0]}.png"
                sh(["import", "-window", "root", shot], self.display)
                log(f"L{self.idx} SIGNUP {email} FAIL {res} (attempt {attempts[email]})")
                if attempts.get(email, 0) < 2:
                    with self.qlock:
                        self.queue.append(row)  # retry later in this lane
                time.sleep(random.uniform(2.0, 4.0))


def load_pool():
    rows = []
    seen = set()
    with open(KAMI, encoding="utf-8-sig") as f:
        for line in f:
            p = line.strip().split("----")
            if len(p) >= 4 and ("@outlook.com" in p[0] or "@hotmail.com" in p[0]):
                if p[0] not in seen:
                    seen.add(p[0])
                    rows.append({"email": p[0], "pw": p[1], "cid": p[2], "rt": p[3]})
    return rows


def load_done():
    done = set()
    for path in (ACCOUNTS, SIGNOUT):
        if not os.path.exists(path):
            continue
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    done.add(json.loads(line)["email"])
                except Exception:
                    pass
    return done


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=10000, help="per-lane signup cap")
    ap.add_argument("--lanes", type=int, default=5)
    ap.add_argument("--displays", default=":81,:82,:83,:84,:85")
    ap.add_argument("--proxies", default="http://127.0.0.1:31281,http://127.0.0.1:31282,"
                                        "http://127.0.0.1:31283,http://127.0.0.1:31284,"
                                        "http://127.0.0.1:31285")
    a = ap.parse_args()
    displays = a.displays.split(",")
    proxies = a.proxies.split(",")
    n = min(a.lanes, len(displays), len(proxies))
    done = load_done()
    queue = [r for r in load_pool() if r["email"] not in done]
    random.shuffle(queue)
    log(f"start lanes={n} queue={len(queue)} done={len(done)}")
    qlock = threading.Lock()
    lanes = [Lane(i, displays[i], proxies[i], queue, qlock, done, a.limit)
             for i in range(n)]
    for ln in lanes:
        ln.start()
        time.sleep(1.5)  # stagger
    last = 0
    while any(ln.is_alive() for ln in lanes):
        time.sleep(10)
        if time.time() - last > 120:
            last = time.time()
            ok = sum(ln.ok for ln in lanes)
            fail = sum(ln.fail for ln in lanes)
            with qlock:
                q = len(queue)
            log(f"STATUS ok={ok} fail={fail} queue={q}")
            if q == 0:
                break
    for ln in lanes:
        ln.stop.set()
    ok = sum(ln.ok for ln in lanes)
    fail = sum(ln.fail for ln in lanes)
    log(f"DONE ok={ok} fail={fail}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
