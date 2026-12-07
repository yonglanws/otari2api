"""Upstream HTTP helpers: request headers, proxied opens and proxy rotation."""

from __future__ import annotations

import json
import logging
import threading
import time
import urllib.request
from http.cookiejar import CookieJar

log = logging.getLogger(__name__)


def now():
    return time.time()


def up_open(req, timeout, proxy=None):
    """Open an upstream request, optionally through an HTTP(S) proxy."""
    if proxy:
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
        return opener.open(req, timeout=timeout)
    return urllib.request.urlopen(req, timeout=timeout)


def up_headers(key, cfg, extra=None):
    headers = {
        "Authorization": "Bearer " + key,
        "Accept": "application/json",
        "Accept-Encoding": "identity",
        "User-Agent": cfg.get("upstream_ua") or "OpenAI/Python",
    }
    if extra:
        headers.update(extra)
    return headers


class ProxyRotator:
    """Round-robin proxy picker with per-proxy failure cooldowns.

    ``pick()`` returns ``None`` when no proxy is configured or every proxy is
    cooling down, in which case callers go out directly.
    """

    def __init__(self, proxies, fail_threshold=2, cooldown=300):
        self.proxies = list(proxies or [])
        self.fail_threshold = max(1, int(fail_threshold))
        self.cooldown = max(1, int(cooldown))
        self.lock = threading.Lock()
        self.idx = 0
        self.state = {proxy: {"fails": 0, "cool_until": 0.0} for proxy in self.proxies}

    @property
    def total(self):
        return len(self.proxies)

    def pick(self):
        if not self.proxies:
            return None
        t = now()
        with self.lock:
            n = len(self.proxies)
            for _ in range(n):
                proxy = self.proxies[self.idx % n]
                self.idx = (self.idx + 1) % n
                if self.state[proxy]["cool_until"] <= t:
                    return proxy
        return None

    def report(self, proxy, ok):
        if not proxy:
            return
        with self.lock:
            state = self.state.setdefault(proxy, {"fails": 0, "cool_until": 0.0})
            if ok:
                state["fails"] = 0
                state["cool_until"] = 0.0
            else:
                state["fails"] += 1
                if state["fails"] >= self.fail_threshold:
                    state["cool_until"] = now() + self.cooldown
                    log.warning("proxy %s cooling down for %ss after %d failures",
                                proxy, self.cooldown, state["fails"])

    def cooling(self):
        t = now()
        with self.lock:
            return sum(1 for state in self.state.values() if state["cool_until"] > t)


def fetch_balance(site_base, email, password, timeout=30):
    """Log into the dashboard and read the wallet balance for one account."""
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()))
    base = str(site_base or "").rstrip("/")

    def call(method, path, payload=None):
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(base + path, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read())

    status, _ = call("POST", "/auth/session", {"email": email, "password": password})
    if status != 200:
        return None
    status, wallet = call("GET", "/wallet")
    if status != 200:
        return None
    return wallet.get("available") or wallet.get("balance")
