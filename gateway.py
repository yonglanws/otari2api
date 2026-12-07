#!/usr/bin/env python3
"""otari_gateway_v3.py — production OpenAI-compatible aggregator for otari.ai key pools.

Modeled on the workbuddy2api panel's pool/risk design:
  - sticky sessions: a conversation binds to one upstream key (prefix-cache hits,
    fewer key switches => less upstream risk)
  - weighted selection: idle keys get more weight (idle_weight_per_hour, capped)
  - breaker (consecutive failures), degrade tier, soft-rate cooldown on 429
  - per-key and global in-flight caps
  - prompt_cache_key injection (per-key isolated, cost optimisation)
  - models cache; balance refresh via dashboard session; request log + series
  - WebUI: glass cards, sparkline, pool table, chat-style test panel

Env / gateway.json keys:
  api_key, admin_password, port, host, accounts_path, state_path,
  max_in_flight_per_key, max_in_flight_global, breaker_threshold,
  breaker_cooldown, breaker_cooldown_max, degrade_threshold, degrade_cooldown,
  degrade_cooldown_max, soft_rate_cooldown, idle_weight_per_hour,
  idle_weight_max, credit_floor, sticky_ttl, cache_models_ttl, prompt_cache_key
"""
import hashlib
import json
import os
import random
import threading
from collections import deque
import time
import urllib.error
import urllib.request
from http.cookiejar import CookieJar
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

UPSTREAM = "https://api.otari.ai/api/v1"


def pick_proxy():
    """Round-robin over configured proxies; skip cooling ones. None => direct."""
    pl = CONFIG.get("proxies") or []
    if not pl:
        return None
    t = now()
    with POOL.lock:
        n = len(pl)
        for _ in range(n):
            p = pl[POOL.proxy_idx % n]
            POOL.proxy_idx += 1
            st = POOL.proxy_state.setdefault(p, {"fails": 0, "cool_until": 0})
            if st.get("cool_until", 0) <= t:
                return p
    return None


def report_proxy(proxy, ok):
    if not proxy:
        return
    with POOL.lock:
        st = POOL.proxy_state.setdefault(proxy, {"fails": 0, "cool_until": 0})
        if ok:
            st["fails"] = 0
            st["cool_until"] = 0
        else:
            st["fails"] = st.get("fails", 0) + 1
            if st["fails"] >= 2:
                st["cool_until"] = now() + 300


def up_open(req, timeout, proxy=None):
    if proxy:
        op = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
        return op.open(req, timeout=timeout)
    return urllib.request.urlopen(req, timeout=timeout)


def up_headers(key, extra=None):
    h = {"Authorization": "Bearer " + key,
         "Accept": "application/json",
         "Accept-Encoding": "identity",
         "User-Agent": CONFIG.get("upstream_ua") or "OpenAI/Python 1.109.1"}
    if extra:
        h.update(extra)
    return h
SITE_API = "https://otari.ai/api/v1"

CONFIG = {
    "api_key": os.environ.get("GW_KEY", "q"),
    "admin_password": os.environ.get("GW_ADMIN_PASSWORD", "q"),
    "port": int(os.environ.get("GW_PORT", "8077")),
    "host": os.environ.get("GW_HOST", "0.0.0.0"),
    "accounts_path": os.environ.get("GW_ACCOUNTS", "/vol1/1000/santai/otari/accounts.jsonl"),
    "state_path": os.environ.get("GW_STATE", "/vol1/1000/santai/otari/gateway_state.json"),
    "balance_refresh_min": int(os.environ.get("GW_BALANCE_REFRESH_MIN", "30")),
    # pool risk parameters (workbuddy2api-style)
    "max_in_flight_per_key": 3,
    "max_in_flight_global": 16,
    "breaker_threshold": 3,
    "breaker_cooldown": 1800,
    "breaker_cooldown_max": 21600,
    "degrade_threshold": 5,
    "degrade_cooldown": 600,
    "degrade_cooldown_max": 7200,
    "soft_rate_cooldown": 600,
    "idle_weight_per_hour": 0.5,
    "idle_weight_max": 5.0,
    "credit_floor": 0.2,
    "sticky_ttl": 1800,
    "cache_models_ttl": 600,
    "prompt_cache_key": True,
    "upstream_ua": "OpenAI/Python 1.109.1",
    # v4 (workbuddy2api-style)
    "selection_strategy": "weighted",   # weighted | round_robin | sequential
    "top_n": 5,
    "max_rpm_per_key": 60,
    "proxies": [],                       # e.g. ["http://127.0.0.1:17890"]
    "proxy_rotate_on_fail": True,
}
_cfg_file = os.environ.get("GW_CONFIG", "/vol1/1000/santai/otari/gateway.json")
if os.path.exists(_cfg_file):
    try:
        CONFIG.update(json.load(open(_cfg_file, encoding="utf-8")))
    except Exception:
        pass


def now():
    return time.time()


class Pool:
    def __init__(self):
        self.lock = threading.RLock()
        self.accounts = []
        self.by_key = {}
        self.state = {}
        self.binds = {}          # sticky_key -> {"key":..., "exp":...}
        self.mtime = 0
        self.log = []
        self.series = {}         # minute -> count
        self.total_reqs = 0
        self.total_errs = 0
        self.global_in_flight = 0
        self.started = now()
        self.rpm = {}          # key -> deque[ts] (sliding window)
        self.rr_cursor = 0
        self.seq_key = None
        self.proxy_idx = 0
        self.proxy_state = {}  # proxy -> {"fails": n, "cool_until": ts}

    # ---------- loading ----------
    def reload(self):
        p = CONFIG["accounts_path"]
        try:
            mt = os.path.getmtime(p)
        except OSError:
            return
        if mt == self.mtime:
            return
        accs = []
        try:
            with open(p, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        d = json.loads(line)
                    except Exception:
                        continue
                    if d.get("api_key"):
                        accs.append(d)
        except OSError:
            return
        with self.lock:
            self.mtime = mt
            self.accounts = accs
            self.by_key = {a["api_key"]: a for a in accs}
            for a in accs:
                k = a["api_key"]
                st = self.state.setdefault(k, {})
                for f, v in (("in_flight", 0), ("reqs", 0), ("errs", 0),
                             ("consec_fail", 0), ("cool_until", 0),
                             ("breaker_until", 0), ("degrade_until", 0),
                             ("last_used", 0), ("disabled", False)):
                    st.setdefault(f, v)
                if st.get("balance") is None:
                    st["balance"] = a.get("balance") or a.get("welcome_credit")
                st.setdefault("email", a.get("email"))

    def save_state(self):
        try:
            with self.lock:
                data = {
                    "state": {k: {f: v for f, v in s.items() if f != "in_flight"}
                              for k, s in self.state.items()},
                    "binds": self.binds,
                    "stats": {"total_reqs": self.total_reqs, "total_errs": self.total_errs},
                }
            tmp = CONFIG["state_path"] + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            os.replace(tmp, CONFIG["state_path"])
        except Exception:
            pass

    def load_state(self):
        try:
            d = json.load(open(CONFIG["state_path"], encoding="utf-8"))
            self.state = d.get("state") or {}
            self.binds = d.get("binds") or {}
            s = d.get("stats") or {}
            self.total_reqs = s.get("total_reqs", 0)
            self.total_errs = s.get("total_errs", 0)
        except Exception:
            pass

    # ---------- availability ----------
    def _avail(self, k, t):
        st = self.state.get(k) or {}
        if st.get("disabled"):
            return False
        if st.get("breaker_until", 0) > t or st.get("degrade_until", 0) > t:
            return False
        if st.get("cool_until", 0) > t:
            return False
        if st.get("in_flight", 0) >= CONFIG["max_in_flight_per_key"]:
            return False
        bal = st.get("balance")
        try:
            if bal is not None and float(bal) <= 0.0:
                return False
        except Exception:
            pass
        return True

    def _weight(self, k, t):
        st = self.state.get(k) or {}
        idle_h = max(0.0, t - (st.get("last_used") or t)) / 3600.0
        w = 1.0 + min(idle_h * CONFIG["idle_weight_per_hour"], CONFIG["idle_weight_max"])
        try:
            bal = float(st.get("balance") or 0)
            if bal < CONFIG["credit_floor"]:
                w *= 0.15
        except Exception:
            pass
        return w

    # ---------- sticky ----------
    @staticmethod
    def sticky_key(body, headers):
        # workbuddy2api order: explicit header > metadata.conversation_id >
        # top-level conversation_id > metadata.user_id > content-derived
        if headers:
            v = headers.get("X-Conversation-Id") or headers.get("X-Conversation-ID")
            if v:
                return "h:" + v
        if isinstance(body, dict):
            md = body.get("metadata") or {}
            if isinstance(md, dict):
                for f in ("conversation_id", "conversationId"):
                    v = md.get(f)
                    if isinstance(v, str) and v:
                        return "c:" + v
            for f in ("conversation_id", "conversationId"):
                v = body.get(f)
                if isinstance(v, str) and v:
                    return "c:" + v
            if isinstance(md, dict):
                v = md.get("user_id")
                if isinstance(v, str) and v:
                    return "u:" + v
            msgs = body.get("messages") or []
            if isinstance(msgs, list) and msgs:
                try:
                    h = hashlib.sha256(
                        json.dumps(msgs[:2], sort_keys=True, ensure_ascii=False)
                        .encode()).hexdigest()[:16]
                    return "d:" + h
                except Exception:
                    pass
        return None

    def bind_get(self, skey):
        if not skey:
            return None
        with self.lock:
            b = self.binds.get(skey)
            if not b:
                return None
            if b.get("exp", 0) < now():
                self.binds.pop(skey, None)
                return None
            return b.get("key")

    def bind_put(self, skey, key):
        if not skey:
            return
        with self.lock:
            self.binds[skey] = {"key": key, "exp": now() + CONFIG["sticky_ttl"]}

    # ---------- selection (workbuddy2api-style) ----------
    def _floor_blocked(self, k, t):
        """credit floor: keys at/below floor don't take traffic while richer keys exist."""
        st = self.state.get(k) or {}
        try:
            bal = float(st.get("balance") or 0)
        except Exception:
            bal = 0.0
        if bal > CONFIG["credit_floor"]:
            return False
        for k2 in self.by_key:
            if k2 == k:
                continue
            st2 = self.state.get(k2) or {}
            try:
                if float(st2.get("balance") or 0) > CONFIG["credit_floor"] and self._avail(k2, t):
                    return True
            except Exception:
                pass
        return False

    def _rate_ok(self, k, t):
        dq = self.rpm.get(k)
        if not dq:
            return True
        cutoff = t - 60
        while dq and dq[0] < cutoff:
            dq.popleft()
        return len(dq) < CONFIG["max_rpm_per_key"]

    def _note_request(self, k, t):
        self.rpm.setdefault(k, deque()).append(t)

    def pick(self, skey=None, tried=None):
        self.reload()
        t = now()
        tried = tried or set()
        with self.lock:
            if self.global_in_flight >= CONFIG["max_in_flight_global"]:
                return None
            # 1) sticky hit
            bk = self.bind_get(skey)
            if (bk and bk in self.by_key and bk not in tried
                    and self._avail(bk, t) and self._rate_ok(bk, t)):
                self._note_request(bk, t)
                return self.by_key[bk]
            # 2) candidates (floor-blocked excluded; relax if none left)
            cands = [k for k in self.by_key
                     if k not in tried and self._avail(k, t) and self._rate_ok(k, t)
                     and not self._floor_blocked(k, t)]
            if not cands:
                cands = [k for k in self.by_key
                         if k not in tried and self._avail(k, t) and self._rate_ok(k, t)]
            if not cands:
                return None
            # 3) strategy
            strat = CONFIG.get("selection_strategy") or "weighted"
            if strat == "round_robin":
                cands.sort()
                cur = self.rr_cursor % len(cands)
                self.rr_cursor = (cur + 1) % max(1, len(cands))
                k = cands[cur]
            elif strat == "sequential":
                k = self.seq_key if self.seq_key in cands else None
                if not k:
                    scored = sorted(((self._weight(c, t), c) for c in cands), reverse=True)
                    k = scored[0][1]
                    self.seq_key = k
            else:  # weighted: top-N by weight, then weighted lottery inside
                scored = sorted(((self._weight(c, t), c) for c in cands), reverse=True)
                top = scored[: max(1, CONFIG["top_n"])]
                ks = [c for _, c in top]
                ws = [w for w, _ in top]
                try:
                    k = random.choices(ks, weights=ws)[0]
                except Exception:
                    k = ks[0]
            if skey:
                self.binds[skey] = {"key": k, "exp": t + CONFIG["sticky_ttl"]}
            self._note_request(k, t)
            return self.by_key[k]

    def acquire(self, key):
        with self.lock:
            st = self.state.setdefault(key, {})
            st["in_flight"] = st.get("in_flight", 0) + 1
            self.global_in_flight += 1

    def release(self, key):
        with self.lock:
            st = self.state.setdefault(key, {})
            st["in_flight"] = max(0, st.get("in_flight", 0) - 1)
            self.global_in_flight = max(0, self.global_in_flight - 1)

    # ---------- reporting ----------
    def report(self, key, status):
        t = now()
        with self.lock:
            st = self.state.setdefault(key, {})
            st["last_used"] = int(t)
            self.total_reqs += 1
            m = int(t // 60)
            self.series[m] = self.series.get(m, 0) + 1
            if len(self.series) > 180:
                for k in sorted(self.series)[:-120]:
                    self.series.pop(k, None)
            if status in (200, 201):
                st["reqs"] = st.get("reqs", 0) + 1
                st["consec_fail"] = 0
                st["cool_until"] = 0
            elif status == 429:
                self.total_errs += 1
                st["errs"] = st.get("errs", 0) + 1
                st["consec_fail"] = st.get("consec_fail", 0) + 1
                st["cool_until"] = t + CONFIG["soft_rate_cooldown"]
            elif status in (401, 402, 403):
                self.total_errs += 1
                st["errs"] = st.get("errs", 0) + 1
                st["consec_fail"] = st.get("consec_fail", 0) + 1
                cd = CONFIG["breaker_cooldown"] * (2 ** max(0, st["consec_fail"] - CONFIG["breaker_threshold"]))
                until = t + min(cd, CONFIG["breaker_cooldown_max"])
                # coexisting cooldowns: take the longer deadline, never stack
                st["breaker_until"] = max(st.get("breaker_until", 0), until)
                if st["consec_fail"] >= CONFIG["breaker_threshold"] + 3:
                    st["disabled"] = True
            else:
                self.total_errs += 1
                st["errs"] = st.get("errs", 0) + 1
                st["consec_fail"] = st.get("consec_fail", 0) + 1
                if st["consec_fail"] >= CONFIG["degrade_threshold"]:
                    # workbuddy rule: inside an active degrade window, re-hitting the
                    # threshold does NOT extend it (count resets, needs a fresh streak)
                    if st.get("degrade_until", 0) <= t:
                        st["degrade_until"] = t + CONFIG["degrade_cooldown"]
                    st["consec_fail"] = 0
                else:
                    st["cool_until"] = max(st.get("cool_until", 0), t + 30)
            if self.total_reqs % 25 == 0:
                self.save_state()

    def add_log(self, e):
        with self.lock:
            self.log.insert(0, e)
            del self.log[150:]

    # ---------- balances ----------
    def refresh_balances(self, limit=60):
        self.reload()
        with self.lock:
            accs = [a for a in self.accounts if a.get("password")][:limit]
        updated = 0
        for a in accs:
            try:
                bal = self._fetch_balance(a["email"], a["password"])
                if bal is not None:
                    with self.lock:
                        self.state.setdefault(a["api_key"], {})["balance"] = bal
                    updated += 1
            except Exception:
                pass
            time.sleep(0.6)
        if updated:
            self.save_state()
        return updated

    @staticmethod
    def _fetch_balance(email, password):
        cj = CookieJar()
        op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))

        def call(method, url, payload=None):
            data = json.dumps(payload).encode() if payload is not None else None
            req = urllib.request.Request(url, data=data, method=method)
            req.add_header("Content-Type", "application/json")
            with op.open(req, timeout=30) as r:
                return r.status, json.loads(r.read())

        st, _ = call("POST", SITE_API + "/auth/session", {"email": email, "password": password})
        if st != 200:
            return None
        st, w = call("GET", SITE_API + "/wallet")
        if st != 200:
            return None
        return w.get("available") or w.get("balance")

    # ---------- stats ----------
    def stats(self):
        self.reload()
        t = now()
        with self.lock:
            rows = []
            counts = {"ok": 0, "cooling": 0, "degraded": 0, "breaker": 0, "disabled": 0}
            bal_sum = 0.0
            for a in self.accounts:
                k = a["api_key"]
                st = self.state.get(k, {})
                if st.get("disabled"):
                    status = "disabled"
                elif st.get("breaker_until", 0) > t:
                    status = "breaker"
                elif st.get("degrade_until", 0) > t:
                    status = "degraded"
                elif st.get("cool_until", 0) > t:
                    status = "cooling"
                else:
                    status = "ok"
                counts[status] += 1
                bal = st.get("balance") or a.get("balance") or a.get("welcome_credit") or "0"
                try:
                    bal_sum += float(bal)
                except Exception:
                    pass
                rows.append({
                    "email": a.get("email"),
                    "key": k[:18] + "..." + k[-4:],
                    "balance": bal,
                    "status": status,
                    "in_flight": st.get("in_flight", 0),
                    "reqs": st.get("reqs", 0),
                    "errs": st.get("errs", 0),
                    "consec_fail": st.get("consec_fail", 0),
                    "last_used": st.get("last_used", 0),
                    "weight": round(self._weight(k, t), 2),
                    "rpm": len([x for x in (self.rpm.get(k) or []) if x > t - 60]),
                })
            series = []
            m0 = int(t // 60)
            for i in range(59, -1, -1):
                series.append(self.series.get(m0 - i, 0))
            return {
                "pool": {"total": len(self.accounts), **counts,
                         "balance_total": round(bal_sum, 4),
                         "in_flight": self.global_in_flight,
                         "binds": len(self.binds),
                         "strategy": CONFIG.get("selection_strategy", "weighted"),
                         "proxies": len(CONFIG.get("proxies") or []),
                         "proxy_cooling": sum(1 for p in (CONFIG.get("proxies") or [])
                                              if self.proxy_state.get(p, {}).get("cool_until", 0) > t)},
                "stats": {"total_reqs": self.total_reqs, "total_errs": self.total_errs,
                          "uptime_s": int(t - self.started)},
                "rows": rows, "log": self.log[:80], "series": series, "ts": int(t),
            }


POOL = Pool()
MODELS_CACHE = {"ts": 0, "body": None}
BALANCE_LOCK = threading.Lock()


def balance_worker():
    while True:
        time.sleep(CONFIG["balance_refresh_min"] * 60)
        if BALANCE_LOCK.acquire(blocking=False):
            try:
                POOL.refresh_balances()
            finally:
                BALANCE_LOCK.release()


# ---------------------------------------------------------------- webui
INDEX_HTML = r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Otari 聚合网关</title>
<style>
:root{--bg:#080b12;--bg2:#0d1220;--panel:rgba(22,28,44,.72);--line:rgba(120,150,220,.14);
--txt:#e8edf7;--dim:#8794ad;--ok:#34d399;--warn:#fbbf24;--err:#f87171;--acc:#60a5fa;
--acc2:#a78bfa;--glass:blur(14px)}
*{box-sizing:border-box}
html,body{height:100%}
body{margin:0;color:var(--txt);font:14px/1.55 -apple-system,"Segoe UI",Roboto,"Noto Sans SC",sans-serif;
background:radial-gradient(1200px 600px at 15% -10%,#13224a 0%,transparent 60%),
radial-gradient(900px 500px at 90% 0%,#2a1450 0%,transparent 55%),var(--bg);
background-attachment:fixed}
header{position:sticky;top:0;z-index:5;display:flex;align-items:center;gap:12px;
padding:14px 26px;border-bottom:1px solid var(--line);
background:rgba(8,11,18,.72);backdrop-filter:var(--glass)}
.logo{width:26px;height:26px;border-radius:8px;
background:linear-gradient(135deg,var(--acc),var(--acc2));display:grid;place-items:center;
font-weight:800;font-size:13px;color:#0b1020}
header h1{font-size:16px;margin:0;font-weight:650;letter-spacing:.3px}
.dot{width:8px;height:8px;border-radius:50%;background:var(--ok);
box-shadow:0 0 10px var(--ok);animation:pulse 2.4s infinite}
@keyframes pulse{50%{opacity:.45}}
.meta{margin-left:auto;color:var(--dim);font-size:12px}
main{max-width:1220px;margin:0 auto;padding:22px 26px 60px}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(165px,1fr));gap:14px;margin-bottom:18px}
.card{position:relative;background:var(--panel);border:1px solid var(--line);border-radius:14px;
padding:15px 16px;backdrop-filter:var(--glass);overflow:hidden;transition:.2s}
.card:hover{transform:translateY(-2px);border-color:rgba(120,150,220,.3)}
.card .ico{position:absolute;right:12px;top:12px;opacity:.5}
.card .k{color:var(--dim);font-size:12px;margin-bottom:6px}
.card .v{font-size:24px;font-weight:700;letter-spacing:.5px}
.card .v small{font-size:12px;color:var(--dim);font-weight:400;margin-left:4px}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:14px;
margin-bottom:18px;backdrop-filter:var(--glass);overflow:hidden}
.panel h2{display:flex;align-items:center;gap:8px;font-size:13.5px;margin:0;
padding:13px 18px;border-bottom:1px solid var(--line);font-weight:600;color:#cdd8ee}
.panel h2 .sub{color:var(--dim);font-weight:400;font-size:12px;margin-left:auto}
.panel .body{padding:16px 18px}
.scroll{max-height:420px;overflow:auto}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{text-align:left;padding:9px 12px;border-bottom:1px solid rgba(120,150,220,.08);white-space:nowrap}
th{color:var(--dim);font-weight:500;font-size:11.5px;text-transform:uppercase;letter-spacing:.6px}
tbody tr{transition:.15s}
tbody tr:hover td{background:rgba(96,165,250,.05)}
.badge{display:inline-flex;align-items:center;gap:5px;padding:2px 9px;border-radius:99px;
font-size:11px;border:1px solid}
.badge::before{content:"";width:5px;height:5px;border-radius:50%;background:currentColor}
.b-ok{color:var(--ok);border-color:rgba(52,211,153,.4);background:rgba(52,211,153,.08)}
.b-cool{color:var(--warn);border-color:rgba(251,191,36,.4);background:rgba(251,191,36,.08)}
.b-deg{color:#fb923c;border-color:rgba(251,146,60,.4);background:rgba(251,146,60,.08)}
.b-dis{color:var(--err);border-color:rgba(248,113,113,.4);background:rgba(248,113,113,.08)}
.mono{font-family:ui-monospace,SFMono-Regular,Consolas,monospace;font-size:12px;color:#b9c6e2}
.bar{height:4px;border-radius:99px;background:rgba(120,150,220,.12);overflow:hidden;width:86px}
.bar i{display:block;height:100%;border-radius:99px;
background:linear-gradient(90deg,var(--ok),#22d3ee)}
button{background:rgba(96,165,250,.1);color:#cfe0ff;border:1px solid rgba(96,165,250,.35);
border-radius:9px;padding:7px 15px;cursor:pointer;font-size:13px;transition:.18s}
button:hover{background:rgba(96,165,250,.2);border-color:var(--acc);box-shadow:0 0 14px rgba(96,165,250,.25)}
button.primary{background:linear-gradient(135deg,#2563eb,#7c3aed);border:none;color:#fff;font-weight:600}
button.primary:hover{filter:brightness(1.12);box-shadow:0 0 18px rgba(124,58,237,.45)}
input,select,textarea{background:rgba(8,11,18,.7);border:1px solid var(--line);border-radius:9px;
color:var(--txt);padding:9px 12px;font-size:13px;width:100%;outline:none;transition:.18s}
input:focus,select:focus,textarea:focus{border-color:var(--acc);box-shadow:0 0 0 3px rgba(96,165,250,.12)}
.row{display:flex;gap:10px;margin-bottom:10px;flex-wrap:wrap}
.row>*{flex:1;min-width:130px}
.chat{display:flex;flex-direction:column;gap:10px;min-height:120px;max-height:340px;overflow:auto;
padding:4px 2px}
.msg{max-width:82%;padding:10px 14px;border-radius:14px;font-size:13.5px;line-height:1.6;
white-space:pre-wrap;word-break:break-word}
.msg.u{align-self:flex-end;background:linear-gradient(135deg,#1d4ed8,#6d28d9);border-bottom-right-radius:4px}
.msg.a{align-self:flex-start;background:rgba(120,150,220,.1);border:1px solid var(--line);
border-bottom-left-radius:4px}
.msg.sys{align-self:center;color:var(--dim);font-size:12px;background:none}
.dim{color:var(--dim)}
.spark{width:100%;height:56px;display:block}
#login{position:fixed;inset:0;background:rgba(5,8,14,.85);backdrop-filter:blur(8px);
display:flex;align-items:center;justify-content:center;z-index:9}
#login .box{background:var(--panel);border:1px solid var(--line);border-radius:18px;
padding:30px;width:320px;backdrop-filter:var(--glass);box-shadow:0 30px 80px rgba(0,0,0,.5)}
#login h3{margin:0 0 6px;font-size:17px}
#login p{margin:0 0 16px;color:var(--dim);font-size:12.5px}
::-webkit-scrollbar{width:9px;height:9px}
::-webkit-scrollbar-thumb{background:rgba(120,150,220,.2);border-radius:99px}
::-webkit-scrollbar-track{background:transparent}
</style></head><body>

<div id="login"><div class="box">
<h3>Otari 聚合网关</h3><p>输入管理密码进入控制台</p>
<input id="pw" type="password" placeholder="管理密码" style="margin-bottom:12px">
<button class="primary" style="width:100%" onclick="login()">进入</button>
<div id="lerr" style="color:var(--err);font-size:12px;margin-top:8px;height:14px"></div>
</div></div>

<header>
<span class="logo">O</span><h1>Otari 聚合网关</h1><span class="dot" id="health"></span>
<span class="meta" id="sub">连接中…</span>
</header>
<main>
<div class="cards">
<div class="card"><svg class="ico" width="18" height="18" fill="none" stroke="#60a5fa" stroke-width="1.7" viewBox="0 0 24 24"><circle cx="9" cy="8" r="3.4"/><path d="M2.8 20c.8-3.4 3.2-5 6.2-5s5.4 1.6 6.2 5"/><circle cx="17.5" cy="9.5" r="2.6"/><path d="M15.5 15.5c2.8.2 4.8 1.7 5.6 4.5"/></svg>
<div class="k">账号总数</div><div class="v" id="c_total">-</div></div>
<div class="card"><svg class="ico" width="18" height="18" fill="none" stroke="#34d399" stroke-width="1.7" viewBox="0 0 24 24"><path d="M12 3v3M12 18v3M3 12h3M18 12h3"/><circle cx="12" cy="12" r="4.2"/></svg>
<div class="k">可用 Key</div><div class="v" id="c_avail" style="color:var(--ok)">-</div></div>
<div class="card"><svg class="ico" width="18" height="18" fill="none" stroke="#fbbf24" stroke-width="1.7" viewBox="0 0 24 24"><path d="M12 8v5l3 2"/><circle cx="12" cy="12" r="8.4"/></svg>
<div class="k">冷却 / 熔断 / 禁用</div><div class="v" id="c_cool" style="color:var(--warn)">-</div></div>
<div class="card"><svg class="ico" width="18" height="18" fill="none" stroke="#a78bfa" stroke-width="1.7" viewBox="0 0 24 24"><rect x="3" y="6" width="18" height="13" rx="2.5"/><path d="M3 10h18M7 15h4"/></svg>
<div class="k">总余额 (USD)</div><div class="v" id="c_bal">-</div></div>
<div class="card"><svg class="ico" width="18" height="18" fill="none" stroke="#22d3ee" stroke-width="1.7" viewBox="0 0 24 24"><path d="M4 17l4-6 3.5 3L16 8l4 5"/><path d="M4 20h16"/></svg>
<div class="k">请求总数</div><div class="v" id="c_req">-</div></div>
<div class="card"><svg class="ico" width="18" height="18" fill="none" stroke="#f87171" stroke-width="1.7" viewBox="0 0 24 24"><path d="M12 8v5"/><circle cx="12" cy="16.5" r=".8" fill="#f87171"/><path d="M10.3 4.3 2.8 17.6A2 2 0 0 0 4.5 20.6h15a2 2 0 0 0 1.7-3L13.7 4.3a2 2 0 0 0-3.4 0Z"/></svg>
<div class="k">错误数</div><div class="v" id="c_err" style="color:var(--err)">-</div></div>
</div>

<div class="panel"><h2>请求趋势<span class="sub">最近 60 分钟</span></h2>
<div class="body" style="padding:8px 14px"><svg class="spark" id="spark" preserveAspectRatio="none"></svg></div></div>

<div class="panel"><h2>Key 池<span class="sub" id="pool_sub"></span>
<select id="strategy" style="width:auto;margin-left:12px;padding:4px 10px;font-size:12px"
 onchange="setStrategy()">
<option value="weighted">加权抽签</option>
<option value="round_robin">轮询</option>
<option value="sequential">顺序耗尽</option>
</select>
<button style="margin-left:8px;padding:4px 12px;font-size:12px" onclick="refreshBalances()">刷新余额</button></h2>
<div class="scroll"><table><thead><tr><th>#</th><th>邮箱</th><th>Key</th><th>余额</th><th>状态</th>
<th>并发</th><th>权重</th><th>请求</th><th>错误</th><th>最后使用</th></tr></thead>
<tbody id="pool"></tbody></table></div></div>

<div class="panel"><h2>在线测试<span class="sub">会话粘性已启用，同一会话固定同一账号</span></h2>
<div class="body">
<div class="row"><select id="t_model"></select>
<input id="t_conv" placeholder="conversation id（可选，测试粘性用）" style="max-width:260px"></div>
<div class="chat" id="chat"><div class="msg sys">输入消息开始测试</div></div>
<div class="row" style="margin-top:10px"><textarea id="t_prompt" rows="2" placeholder="输入消息，Enter 发送">用一句话介绍你自己</textarea></div>
<div class="row" style="justify-content:flex-end;margin-bottom:0">
<button class="primary" onclick="testChat()">发送</button></div>
</div></div>

<div class="panel"><h2>请求日志<span class="sub">最近 80 条</span></h2>
<div class="scroll" style="max-height:300px"><table><thead><tr><th>时间</th><th>模型</th>
<th>Key</th><th>状态</th><th>耗时</th></tr></thead><tbody id="log"></tbody></table></div></div>
</main>

<script>
let GW='';
function hdr(extra){return Object.assign({'Content-Type':'application/json','Authorization':'Bearer '+GW},extra||{});}
async function login(){
  const pw=document.getElementById('pw').value;
  const r=await fetch('/admin/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({password:pw})});
  if(r.ok){GW=pw;document.getElementById('login').style.display='none';tick();loadModels();}
  else document.getElementById('lerr').textContent='密码错误';
}
document.getElementById('pw').addEventListener('keydown',e=>{if(e.key==='Enter')login();});
function fmtTs(t){if(!t)return '-';const d=new Date(t*1000);return d.toLocaleTimeString('zh-CN',{hour12:false});}
const badgeMap={ok:'b-ok',cooling:'b-cool',degraded:'b-deg',breaker:'b-dis',disabled:'b-dis'};
const labelMap={ok:'正常',cooling:'冷却',degraded:'降级',breaker:'熔断',disabled:'禁用'};
function spark(data){
  const svg=document.getElementById('spark');const W=svg.clientWidth||800,H=56;
  const max=Math.max(1,...data);const n=data.length;
  let pts=[];
  for(let i=0;i<n;i++){const x=(i/(n-1))*W;const y=H-4-(data[i]/max)*(H-10);pts.push(x.toFixed(1)+','+y.toFixed(1));}
  svg.setAttribute('viewBox','0 0 '+W+' '+H);
  svg.innerHTML='<defs><linearGradient id="g" x1="0" y1="0" x2="0" y2="1">'
    +'<stop offset="0" stop-color="#60a5fa" stop-opacity=".35"/><stop offset="1" stop-color="#60a5fa" stop-opacity="0"/></linearGradient></defs>'
    +'<polygon points="0,'+H+' '+pts.join(' ')+' '+W+','+H+'" fill="url(#g)"/>'
    +'<polyline points="'+pts.join(' ')+'" fill="none" stroke="#60a5fa" stroke-width="1.8" stroke-linejoin="round"/>';
}
async function tick(){
  try{
    const r=await fetch('/admin/stats',{headers:hdr()});
    if(!r.ok)throw 0;
    const d=await r.json();
    document.getElementById('health').style.background='var(--ok)';
    document.getElementById('c_total').textContent=d.pool.total;
    document.getElementById('c_avail').textContent=d.pool.ok;
    document.getElementById('c_cool').textContent=d.pool.cooling+' / '+d.pool.breaker+' / '+d.pool.disabled;
    document.getElementById('c_bal').textContent=d.pool.balance_total.toFixed(2);
    document.getElementById('c_req').textContent=d.stats.total_reqs;
    document.getElementById('c_err').textContent=d.stats.total_errs;
    document.getElementById('pool_sub').textContent='并发 '+d.pool.in_flight+' · 粘性 '+d.pool.binds
      +(d.pool.proxies?(' · 代理 '+d.pool.proxies+(d.pool.proxy_cooling?'（冷却'+d.pool.proxy_cooling+'）':'')):'');
    const sel=document.getElementById('strategy');
    if(sel && document.activeElement!==sel) sel.value=d.pool.strategy;
    const up=d.stats.uptime_s;
    document.getElementById('sub').textContent='运行 '+Math.floor(up/3600)+'h'+Math.floor(up%3600/60)+'m · 更新于 '+new Date().toLocaleTimeString('zh-CN',{hour12:false});
    document.getElementById('pool').innerHTML=d.rows.map((r,i)=>{
      const bal=parseFloat(r.balance||0);const pct=Math.min(100,bal/2*100);
      return `<tr><td class="dim">${i+1}</td><td>${r.email||'-'}</td>
      <td class="mono">${r.key}</td>
      <td><div style="display:flex;align-items:center;gap:8px">$${bal.toFixed(4)}
      <div class="bar"><i style="width:${pct}%"></i></div></div></td>
      <td><span class="badge ${badgeMap[r.status]||'b-ok'}">${labelMap[r.status]||r.status}</span></td>
      <td>${r.in_flight||0}</td><td class="mono">${r.weight??'-'}</td>
      <td>${r.reqs}</td><td>${r.errs}</td>
      <td class="dim">${fmtTs(r.last_used)}</td></tr>`;}).join('');
    document.getElementById('log').innerHTML=(d.log||[]).map(e=>`<tr>
      <td class="dim">${fmtTs(e.ts)}</td><td>${e.model||'-'}</td>
      <td class="mono">${(e.key||'').slice(0,16)}…</td>
      <td style="color:${e.status===200?'var(--ok)':'var(--err)'}">${e.status}</td>
      <td class="dim">${e.ms?e.ms+'ms':'-'}</td></tr>`).join('');
    spark(d.series||[]);
  }catch(e){document.getElementById('health').style.background='var(--err)';}
}
setInterval(()=>{if(GW)tick();},5000);
window.addEventListener('resize',()=>{if(GW)tick();});
async function loadModels(){
  try{
    const r=await fetch('/v1/models',{headers:hdr()});
    if(!r.ok)return;
    const d=await r.json();
    const ids=(d.data||[]).map(m=>m.id);
    const prefer=['google/gemini-2.5-flash','mistralai/mistral-small-latest','alibaba/qwen3-30b-a3b'];
    const list=[...new Set([...prefer.filter(p=>ids.includes(p)),...ids])].slice(0,200);
    document.getElementById('t_model').innerHTML=list.map(id=>`<option>${id}</option>`).join('');
  }catch(e){}
}
function addMsg(cls,text){
  const c=document.getElementById('chat');
  const div=document.createElement('div');
  div.className='msg '+cls;div.textContent=text;
  c.appendChild(div);c.scrollTop=c.scrollHeight;return div;
}
async function testChat(){
  const model=document.getElementById('t_model').value;
  const prompt=document.getElementById('t_prompt').value.trim();
  const conv=document.getElementById('t_conv').value.trim();
  if(!prompt)return;
  addMsg('u',prompt);
  const ai=addMsg('a','…');
  const t0=Date.now();
  const headers=hdr(conv?{'X-Conversation-ID':conv}:{});
  try{
    const r=await fetch('/v1/chat/completions',{method:'POST',headers,
      body:JSON.stringify({model,messages:[{role:'user',content:prompt}],max_tokens:512})});
    const d=await r.json();
    const txt=(d.choices&&d.choices[0]&&d.choices[0].message&&d.choices[0].message.content)
      ||d.error&&JSON.stringify(d.error)||JSON.stringify(d,null,1);
    ai.textContent=txt+'\n\n['+(Date.now()-t0)+'ms · HTTP '+r.status+']';
  }catch(e){ai.textContent='失败: '+e;}
}
async function setStrategy(){
  const st=document.getElementById('strategy').value;
  await fetch('/admin/strategy',{method:'POST',headers:hdr(),body:JSON.stringify({strategy:st})});
  tick();
}
async function refreshBalances(){
  await fetch('/admin/refresh-balance',{method:'POST',headers:hdr()});
  setTimeout(tick,1500);
}
</script></body></html>
"""


# ---------------------------------------------------------------- http
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="application/json", extra=None):
        if isinstance(body, bytes):
            data = body
        elif isinstance(body, str):
            data = body.encode("utf-8")
        else:
            data = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _auth(self):
        return self.headers.get("Authorization", "") == "Bearer " + CONFIG["api_key"]

    def _read_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        try:
            return json.loads(self.rfile.read(n)) if n else {}
        except Exception:
            return {}

    def do_GET(self):
        u = urlparse(self.path)
        if u.path in ("/", "/index.html"):
            return self._send(200, INDEX_HTML, "text/html; charset=utf-8")
        if u.path == "/admin/stats":
            if not self._auth():
                return self._send(401, {"error": "unauthorized"})
            return self._send(200, POOL.stats())
        if not self._auth():
            return self._send(401, {"error": "unauthorized"})
        if u.path.startswith("/v1/models"):
            t = now()
            if MODELS_CACHE["body"] and t - MODELS_CACHE["ts"] < CONFIG["cache_models_ttl"]:
                return self._send(200, MODELS_CACHE["body"])
            for _ in range(5):
                a = POOL.pick()
                if not a:
                    break
                key = a["api_key"]
                POOL.acquire(key)
                proxy = pick_proxy()
                try:
                    req = urllib.request.Request(
                        UPSTREAM + "/models", headers=up_headers(key))
                    with up_open(req, 30, proxy) as r:
                        report_proxy(proxy, True)
                        body = r.read()
                        POOL.report(key, r.status)
                        MODELS_CACHE.update(ts=t, body=body)
                        return self._send(200, body)
                except urllib.error.HTTPError as e:
                    POOL.report(key, e.code)
                except Exception:
                    POOL.report(key, 500)
                finally:
                    POOL.release(key)
            return self._send(503, {"error": "no available key"})
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        u = urlparse(self.path)
        if u.path == "/admin/login":
            d = self._read_json()
            if d.get("password") == CONFIG["admin_password"]:
                return self._send(200, {"ok": True})
            return self._send(401, {"error": "bad password"})
        if not self._auth():
            return self._send(401, {"error": "unauthorized"})
        if u.path == "/admin/strategy":
            d = self._read_json()
            st = (d.get("strategy") or "").strip()
            if st in ("weighted", "round_robin", "sequential"):
                CONFIG["selection_strategy"] = st
                POOL.save_state()
                return self._send(200, {"ok": True, "strategy": st})
            return self._send(400, {"error": "bad strategy"})
        if u.path == "/admin/refresh-balance":
            def run():
                if BALANCE_LOCK.acquire(blocking=False):
                    try:
                        POOL.refresh_balances()
                    finally:
                        BALANCE_LOCK.release()
            threading.Thread(target=run, daemon=True).start()
            return self._send(200, {"started": True})
        if not u.path.startswith("/v1/chat/completions"):
            return self._send(404, {"error": "not found"})

        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}"
        try:
            body = json.loads(raw)
        except Exception:
            return self._send(400, {"error": "bad json"})
        is_stream = bool(body.get("stream"))
        model = body.get("model", "")
        skey = Pool.sticky_key(body, self.headers)
        t0 = now()

        # prompt_cache_key injection (per-key isolated) for upstream prefix cache
        if CONFIG["prompt_cache_key"] and not body.get("prompt_cache_key"):
            conv = skey or "anon"
            conv_hash = hashlib.sha256(conv.encode()).hexdigest()[:10]
            body["prompt_cache_key"] = "ot-" + conv_hash
            raw = json.dumps(body, ensure_ascii=False).encode()

        tried = set()
        for _ in range(8):
            a = POOL.pick(skey, tried)
            if not a:
                break
            key = a["api_key"]
            tried.add(key)
            POOL.acquire(key)
            proxy = pick_proxy()
            try:
                req = urllib.request.Request(
                    UPSTREAM + "/chat/completions", data=raw, method="POST",
                    headers=up_headers(key, {"Content-Type": "application/json"}))
                r = up_open(req, 600, proxy)
                report_proxy(proxy, True)
                POOL.report(key, r.status)
                if is_stream:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    try:
                        while True:
                            chunk = r.read(4096)
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                            self.wfile.flush()
                    except Exception:
                        pass
                    self.close_connection = True
                    POOL.add_log({"ts": int(t0), "model": model, "key": key,
                                  "status": 200, "ms": int((now() - t0) * 1000)})
                    return
                data = r.read()
                POOL.add_log({"ts": int(t0), "model": model, "key": key,
                              "status": 200, "ms": int((now() - t0) * 1000)})
                return self._send(200, data)
            except urllib.error.HTTPError as e:
                report_proxy(proxy, True)
                POOL.report(key, e.code)
                POOL.add_log({"ts": int(t0), "model": model, "key": key,
                              "status": e.code, "ms": int((now() - t0) * 1000)})
                if e.code not in (401, 402, 403, 429, 500, 502, 503, 504):
                    return self._send(e.code, e.read()[:2000])
            except Exception:
                report_proxy(proxy, False)
                POOL.report(key, 500)
                POOL.add_log({"ts": int(t0), "model": model, "key": key,
                              "status": 500, "ms": int((now() - t0) * 1000)})
            finally:
                POOL.release(key)
        return self._send(503, {"error": "no available key"})


def main():
    POOL.load_state()
    POOL.reload()
    threading.Thread(target=balance_worker, daemon=True).start()
    srv = ThreadingHTTPServer((CONFIG["host"], CONFIG["port"]), Handler)
    print(f"otari gateway v3 on {CONFIG['host']}:{CONFIG['port']} "
          f"pool={len(POOL.accounts)} keys sticky_ttl={CONFIG['sticky_ttl']}s", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
