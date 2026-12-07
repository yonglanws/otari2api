"""Key pool: account loading, health state, selection and risk controls.

Selection (``pick``) both chooses a key and reserves one in-flight slot for it,
so callers must always pair it with ``release(key)`` once the upstream request
finishes. This makes the per-key concurrency cap race-free.

Risk controls, applied in ``report``:

* ``200/201``      reset the consecutive-failure streak
* ``429``          soft cooldown (never shortens an existing cooldown)
* ``401/402/403``  circuit breaker with exponential cooldown; a long enough
                   streak disables the key
* other failures   degrade tier after ``degrade_threshold`` consecutive errors
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import random
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor

from .upstream import fetch_balance

log = logging.getLogger(__name__)

STRATEGIES = ("weighted", "round_robin", "sequential")

_STATE_DEFAULTS = (
    ("in_flight", 0),
    ("reqs", 0),
    ("errs", 0),
    ("consec_fail", 0),
    ("cool_until", 0),
    ("breaker_until", 0),
    ("degrade_until", 0),
    ("last_used", 0),
    ("disabled", False),
)


def now():
    return time.time()


class Pool:
    def __init__(self, cfg):
        self.cfg = cfg
        self.lock = threading.RLock()
        self.accounts = []
        self.by_key = {}
        self.state = {}
        self.binds = {}          # sticky_key -> {"key": ..., "exp": ...}
        self.mtime = 0
        self.log = []
        self.series = {}         # minute -> request count
        self.total_reqs = 0
        self.total_errs = 0
        self.global_in_flight = 0
        self.started = now()
        self.rpm = {}            # key -> deque[ts] (sliding one-minute window)
        self.rr_cursor = 0
        self.seq_key = None
        self.strategy_override = None
        self.dirty = False
        self._save_lock = threading.Lock()
        self._accounts_lock = threading.Lock()

    # ---------------------------------------------------------------- loading
    def reload(self):
        """(Re)load the accounts file when its mtime changed."""
        path = self.cfg["accounts_path"]
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            return
        if mtime == self.mtime:
            return
        accounts = []
        try:
            with open(path, encoding="utf-8") as fh:
                for lineno, line in enumerate(fh, 1):
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        item = json.loads(line)
                    except json.JSONDecodeError:
                        log.warning("accounts: skip malformed line %d in %s", lineno, path)
                        continue
                    if isinstance(item, dict) and item.get("api_key"):
                        accounts.append(item)
        except OSError as exc:
            log.warning("accounts: cannot read %s: %s", path, exc)
            return
        with self.lock:
            self.mtime = mtime
            self.accounts = accounts
            self.by_key = {account["api_key"]: account for account in accounts}
            for account in accounts:
                self._init_state(account)
            self.binds = {skey: bind for skey, bind in self.binds.items()
                          if bind.get("key") in self.by_key}
            self.rpm = {key: dq for key, dq in self.rpm.items() if key in self.by_key}
        log.info("accounts: loaded %d keys from %s", len(accounts), path)

    def _init_state(self, account):
        key = account["api_key"]
        state = self.state.setdefault(key, {})
        for field, default in _STATE_DEFAULTS:
            state.setdefault(field, default)
        if state.get("balance") is None:
            state["balance"] = account.get("balance", account.get("welcome_credit"))
        state.setdefault("email", account.get("email"))

    def save_state(self):
        """Atomically persist pool state; safe to call from any thread."""
        with self.lock:
            data = {
                "state": {key: {field: value for field, value in state.items()
                                if field != "in_flight"}
                          for key, state in self.state.items()},
                "binds": self.binds,
                "stats": {"total_reqs": self.total_reqs, "total_errs": self.total_errs},
                "strategy_override": self.strategy_override,
            }
            self.dirty = False
        path = self.cfg["state_path"]
        try:
            with self._save_lock:
                parent = os.path.dirname(os.path.abspath(path))
                if parent:
                    os.makedirs(parent, exist_ok=True)
                tmp = path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump(data, fh, ensure_ascii=False)
                os.replace(tmp, path)
        except OSError as exc:
            log.warning("state: cannot save %s: %s", path, exc)

    def add_accounts(self, candidates):
        """Append account records to the JSONL file and hot-reload.

        ``candidates`` is a list of dicts (or a single dict). ``api_key`` is
        required; ``email``, ``password`` and ``balance`` are optional.
        Duplicate api_keys are skipped, never overwritten. Returns a summary
        with ``added`` / ``skipped`` / ``errors`` / ``total``.
        """
        if isinstance(candidates, dict):
            candidates = [candidates]
        result = {"added": 0, "skipped": 0, "errors": []}
        with self._accounts_lock:
            self.reload()
            with self.lock:
                existing = set(self.by_key)
            valid = []
            for index, item in enumerate(candidates):
                if not isinstance(item, dict):
                    result["errors"].append({
                        "index": index, "error": "account must be a JSON object"})
                    continue
                key = str(item.get("api_key") or "").strip()
                if not key:
                    result["errors"].append({"index": index, "error": "api_key is required"})
                    continue
                if len(key) > 512:
                    result["errors"].append({"index": index, "error": "api_key is too long"})
                    continue
                if key in existing:
                    result["skipped"] += 1
                    continue
                account = {"api_key": key}
                email = item.get("email")
                if email is not None:
                    if not isinstance(email, str):
                        result["errors"].append({"index": index, "error": "email must be a string"})
                        continue
                    if email.strip():
                        account["email"] = email.strip()
                password = item.get("password")
                if password is not None:
                    if not isinstance(password, str):
                        result["errors"].append({"index": index, "error": "password must be a string"})
                        continue
                    if password:
                        account["password"] = password
                balance = item.get("balance")
                if balance not in (None, ""):
                    try:
                        value = float(balance)
                    except (TypeError, ValueError):
                        result["errors"].append({"index": index, "error": "balance must be a number"})
                        continue
                    if not math.isfinite(value):
                        result["errors"].append({"index": index,
                                                 "error": "balance must be a finite number"})
                        continue
                    account["balance"] = value
                valid.append(account)
                existing.add(key)
            if valid:
                path = self.cfg["accounts_path"]
                written = 0
                try:
                    parent = os.path.dirname(os.path.abspath(path))
                    if parent:
                        os.makedirs(parent, exist_ok=True)
                    with open(path, "a+", encoding="utf-8") as fh:
                        fh.seek(0, os.SEEK_END)
                        size = fh.tell()
                        if size:
                            fh.seek(size - 1)
                            if fh.read(1) != "\n":
                                fh.write("\n")
                        for account in valid:
                            fh.write(json.dumps(account, ensure_ascii=False) + "\n")
                        fh.flush()
                        os.fsync(fh.fileno())
                    written = len(valid)
                except OSError as exc:
                    log.warning("accounts: cannot append to %s: %s", path, exc)
                    result["errors"].append({
                        "index": None, "error": f"cannot write accounts file: {exc}"})
                result["added"] = written
                self.mtime = 0
                self.reload()
            result["total"] = len(self.accounts)
        return result

    def load_state(self):
        path = self.cfg["state_path"]
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        except FileNotFoundError:
            return
        except (OSError, json.JSONDecodeError) as exc:
            log.warning("state: cannot load %s: %s", path, exc)
            return
        self.state = data.get("state") or {}
        self.binds = data.get("binds") or {}
        stats = data.get("stats") or {}
        self.total_reqs = stats.get("total_reqs", 0)
        self.total_errs = stats.get("total_errs", 0)
        override = data.get("strategy_override")
        if override in STRATEGIES:
            self.strategy_override = override
            self.cfg["selection_strategy"] = override
        log.info("state: restored %d key states from %s", len(self.state), path)

    # ------------------------------------------------------------ availability
    def _balance(self, key):
        state = self.state.get(key) or {}
        try:
            return float(state.get("balance") or 0)
        except (TypeError, ValueError):
            return 0.0

    def _avail(self, key, t):
        state = self.state.get(key) or {}
        if state.get("disabled"):
            return False
        if state.get("breaker_until", 0) > t or state.get("degrade_until", 0) > t:
            return False
        if state.get("cool_until", 0) > t:
            return False
        if state.get("in_flight", 0) >= self.cfg["max_in_flight_per_key"]:
            return False
        balance = state.get("balance")
        if balance is not None:
            try:
                if float(balance) <= 0.0:
                    return False
            except (TypeError, ValueError):
                pass
        return True

    def _weight(self, key, t):
        state = self.state.get(key) or {}
        idle_hours = max(0.0, t - (state.get("last_used") or t)) / 3600.0
        weight = 1.0 + min(idle_hours * self.cfg["idle_weight_per_hour"],
                           self.cfg["idle_weight_max"])
        if self._balance(key) < float(self.cfg["credit_floor"]):
            weight *= 0.15
        return weight

    # ---------------------------------------------------------------- sticky
    @staticmethod
    def sticky_key(body, headers):
        """Derive a conversation key, in order of decreasing specificity."""
        if headers:
            for name in ("X-Conversation-Id", "X-Conversation-ID", "x-conversation-id"):
                value = headers.get(name)
                if value:
                    return "h:" + value
        if isinstance(body, dict):
            metadata = body.get("metadata") or {}
            if isinstance(metadata, dict):
                for field in ("conversation_id", "conversationId"):
                    value = metadata.get(field)
                    if isinstance(value, str) and value:
                        return "c:" + value
            for field in ("conversation_id", "conversationId"):
                value = body.get(field)
                if isinstance(value, str) and value:
                    return "c:" + value
            if isinstance(metadata, dict):
                value = metadata.get("user_id")
                if isinstance(value, str) and value:
                    return "u:" + value
            messages = body.get("messages") or []
            if isinstance(messages, list) and messages:
                try:
                    digest = hashlib.sha256(
                        json.dumps(messages[:2], sort_keys=True, ensure_ascii=False)
                        .encode()).hexdigest()[:16]
                    return "d:" + digest
                except (TypeError, ValueError):
                    pass
        return None

    def bind_get(self, skey):
        if not skey:
            return None
        with self.lock:
            bind = self.binds.get(skey)
            if not bind:
                return None
            if bind.get("exp", 0) < now():
                self.binds.pop(skey, None)
                return None
            return bind.get("key")

    def bind_put(self, skey, key):
        if not skey:
            return
        with self.lock:
            self.binds[skey] = {"key": key, "exp": now() + self.cfg["sticky_ttl"]}

    # --------------------------------------------------------------- selection
    def _rate_ok(self, key, t):
        window = self.rpm.get(key)
        if not window:
            return True
        cutoff = t - 60
        while window and window[0] < cutoff:
            window.popleft()
        return len(window) < self.cfg["max_rpm_per_key"]

    def _note_request(self, key, t):
        self.rpm.setdefault(key, deque()).append(t)

    def _reserve(self, key):
        state = self.state.setdefault(key, {})
        state["in_flight"] = state.get("in_flight", 0) + 1
        self.global_in_flight += 1
        return self.by_key[key]

    def pick(self, skey=None, tried=None):
        """Choose a key and reserve one in-flight slot for it.

        Returns the account dict, or ``None`` when no key is available.
        Callers must call ``release(account["api_key"])`` afterwards.
        """
        self.reload()
        t = now()
        tried = tried or set()
        with self.lock:
            if self.global_in_flight >= self.cfg["max_in_flight_global"]:
                return None
            # 1) sticky session hit
            bound = self.bind_get(skey)
            if (bound and bound in self.by_key and bound not in tried
                    and self._avail(bound, t) and self._rate_ok(bound, t)):
                self._note_request(bound, t)
                return self._reserve(bound)
            # 2) candidates; keys at/below the credit floor are skipped while
            #    richer available keys exist, but never hard-blocked
            available = [key for key in self.by_key
                         if key not in tried and self._avail(key, t) and self._rate_ok(key, t)]
            if not available:
                return None
            floor = float(self.cfg["credit_floor"])
            rich = [key for key in available if self._balance(key) > floor]
            candidates = rich or available
            # 3) strategy
            strategy = self.cfg.get("selection_strategy") or "weighted"
            if strategy == "round_robin":
                candidates = sorted(candidates)
                key = candidates[self.rr_cursor % len(candidates)]
                self.rr_cursor = (self.rr_cursor + 1) % len(candidates)
            elif strategy == "sequential":
                key = self.seq_key if self.seq_key in candidates else None
                if not key:
                    key = max(candidates, key=lambda candidate: (self._weight(candidate, t), candidate))
                    self.seq_key = key
            else:  # weighted: top-N by weight, then weighted lottery
                scored = sorted(((self._weight(candidate, t), candidate)
                                 for candidate in candidates), reverse=True)
                top = scored[: max(1, int(self.cfg["top_n"]))]
                keys = [candidate for _, candidate in top]
                weights = [weight for weight, _ in top]
                try:
                    key = random.choices(keys, weights=weights)[0]
                except (IndexError, ValueError):
                    key = keys[0]
            if skey:
                self.binds[skey] = {"key": key, "exp": t + self.cfg["sticky_ttl"]}
            self._note_request(key, t)
            return self._reserve(key)

    def release(self, key):
        with self.lock:
            state = self.state.setdefault(key, {})
            state["in_flight"] = max(0, state.get("in_flight", 0) - 1)
            self.global_in_flight = max(0, self.global_in_flight - 1)

    # --------------------------------------------------------------- reporting
    def report(self, key, status):
        t = now()
        with self.lock:
            state = self.state.setdefault(key, {})
            state["last_used"] = int(t)
            self.total_reqs += 1
            minute = int(t // 60)
            self.series[minute] = self.series.get(minute, 0) + 1
            if len(self.series) > 180:
                for old in sorted(self.series)[:-120]:
                    self.series.pop(old, None)
            if status in (200, 201):
                state["reqs"] = state.get("reqs", 0) + 1
                state["consec_fail"] = 0
                state["cool_until"] = 0
            elif status == 429:
                self.total_errs += 1
                state["errs"] = state.get("errs", 0) + 1
                state["consec_fail"] = state.get("consec_fail", 0) + 1
                # never shorten a longer cooldown that is already active
                state["cool_until"] = max(state.get("cool_until", 0),
                                          t + self.cfg["soft_rate_cooldown"])
            elif status in (401, 402, 403):
                self.total_errs += 1
                state["errs"] = state.get("errs", 0) + 1
                state["consec_fail"] = state.get("consec_fail", 0) + 1
                exponent = max(0, state["consec_fail"] - self.cfg["breaker_threshold"])
                cooldown = self.cfg["breaker_cooldown"] * (2 ** exponent)
                until = t + min(cooldown, self.cfg["breaker_cooldown_max"])
                state["breaker_until"] = max(state.get("breaker_until", 0), until)
                if state["consec_fail"] >= self.cfg["breaker_threshold"] + 3:
                    state["disabled"] = True
            else:
                self.total_errs += 1
                state["errs"] = state.get("errs", 0) + 1
                state["consec_fail"] = state.get("consec_fail", 0) + 1
                if state["consec_fail"] >= self.cfg["degrade_threshold"]:
                    # inside an active degrade window a fresh streak does not
                    # extend it: the counter resets and needs a new streak
                    if state.get("degrade_until", 0) <= t:
                        state["degrade_until"] = t + min(self.cfg["degrade_cooldown"],
                                                         self.cfg["degrade_cooldown_max"])
                    state["consec_fail"] = 0
                else:
                    state["cool_until"] = max(state.get("cool_until", 0), t + 30)
            self.dirty = True

    def add_log(self, entry):
        with self.lock:
            self.log.insert(0, entry)
            del self.log[150:]

    def set_strategy(self, strategy):
        if strategy not in STRATEGIES:
            raise ValueError("strategy must be one of: " + ", ".join(STRATEGIES))
        with self.lock:
            self.cfg["selection_strategy"] = strategy
            self.strategy_override = strategy
            self.dirty = True

    # ---------------------------------------------------------------- balances
    def refresh_balances(self, limit=None, workers=None):
        """Refresh wallet balances for accounts that carry a password."""
        self.reload()
        limit = int(limit or self.cfg["balance_refresh_limit"])
        workers = max(1, int(workers or self.cfg["balance_refresh_workers"]))
        with self.lock:
            accounts = [account for account in self.accounts if account.get("password")][:limit]
        if not accounts:
            return 0
        site_base = self.cfg["site_base"]
        timeout = self.cfg.get("balance_timeout", 30)

        def refresh_one(account):
            try:
                balance = fetch_balance(site_base, account["email"], account["password"], timeout)
            except Exception as exc:  # network/JSON errors are per-account
                log.debug("balance: %s failed: %s", account.get("email"), exc)
                return False
            if balance is None:
                return False
            with self.lock:
                self.state.setdefault(account["api_key"], {})["balance"] = balance
                self.dirty = True
            return True

        updated = 0
        with ThreadPoolExecutor(max_workers=workers) as executor:
            for ok in executor.map(refresh_one, accounts):
                updated += 1 if ok else 0
        if updated:
            self.save_state()
        log.info("balance: refreshed %d/%d accounts", updated, len(accounts))
        return updated

    # ------------------------------------------------------------------- views
    def summary(self):
        self.reload()
        t = now()
        with self.lock:
            return {
                "total": len(self.accounts),
                "available": sum(1 for account in self.accounts
                                 if self._avail(account["api_key"], t)),
                "in_flight": self.global_in_flight,
                "uptime_s": int(t - self.started),
            }

    def stats(self):
        self.reload()
        t = now()
        with self.lock:
            for skey in [skey for skey, bind in self.binds.items()
                         if bind.get("exp", 0) < t]:
                self.binds.pop(skey, None)
            rows = []
            counts = {"ok": 0, "cooling": 0, "degraded": 0, "breaker": 0, "disabled": 0}
            balance_total = 0.0
            for account in self.accounts:
                key = account["api_key"]
                state = self.state.get(key, {})
                if state.get("disabled"):
                    status = "disabled"
                elif state.get("breaker_until", 0) > t:
                    status = "breaker"
                elif state.get("degrade_until", 0) > t:
                    status = "degraded"
                elif state.get("cool_until", 0) > t:
                    status = "cooling"
                else:
                    status = "ok"
                counts[status] += 1
                balance = state.get("balance")
                if balance is None:
                    balance = account.get("balance", account.get("welcome_credit"))
                if balance is None:
                    balance = "0"
                try:
                    balance_total += float(balance)
                except (TypeError, ValueError):
                    pass
                rows.append({
                    "email": account.get("email"),
                    "key": key[:18] + "..." + key[-4:],
                    "balance": balance,
                    "status": status,
                    "in_flight": state.get("in_flight", 0),
                    "reqs": state.get("reqs", 0),
                    "errs": state.get("errs", 0),
                    "consec_fail": state.get("consec_fail", 0),
                    "last_used": state.get("last_used", 0),
                    "weight": round(self._weight(key, t), 2),
                    "rpm": len([ts for ts in (self.rpm.get(key) or ()) if ts > t - 60]),
                })
            series = [self.series.get(int(t // 60) - i, 0) for i in range(59, -1, -1)]
            return {
                "pool": {"total": len(self.accounts), **counts,
                         "balance_total": round(balance_total, 4),
                         "in_flight": self.global_in_flight,
                         "binds": len(self.binds),
                         "strategy": self.cfg.get("selection_strategy", "weighted")},
                "stats": {"total_reqs": self.total_reqs,
                          "total_errs": self.total_errs,
                          "uptime_s": int(t - self.started)},
                "rows": rows,
                "log": self.log[:80],
                "series": series,
                "ts": int(t),
            }


# ------------------------------------------------------------------- workers
def balance_worker(pool, lock, interval_min):
    """Periodically refresh balances; ``lock`` serialises manual refreshes."""
    interval = max(60.0, float(interval_min) * 60.0)
    while True:
        time.sleep(interval)
        if lock.acquire(blocking=False):
            try:
                pool.refresh_balances()
            except Exception:
                log.exception("balance: background refresh failed")
            finally:
                lock.release()


def state_worker(pool, interval=10):
    """Persist dirty pool state every ``interval`` seconds."""
    interval = max(2.0, float(interval))
    while True:
        time.sleep(interval)
        if pool.dirty:
            pool.save_state()
