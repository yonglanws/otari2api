"""HTTP server: OpenAI-compatible /v1 API, admin API and the WebUI."""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import logging
import signal
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

from . import __version__
from .config import CONFIG, STRATEGIES, validate_config
from .pool import Pool, balance_worker, now, state_worker
from .upstream import ProxyRotator, up_headers, up_open
from .webui import INDEX_HTML

log = logging.getLogger(__name__)

# Upstream statuses worth retrying on another key.
RETRYABLE = {401, 402, 403, 408, 429, 500, 502, 503, 504}

# Serialises manual and scheduled balance refreshes.
BALANCE_LOCK = threading.Lock()


class GatewayServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, cfg, pool, proxies):
        self.cfg = cfg
        self.pool = pool
        self.proxies = proxies
        self.models_cache = {"ts": 0.0, "body": None}
        self.models_lock = threading.Lock()
        super().__init__(addr, Handler)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    # ------------------------------------------------------------- properties
    @property
    def cfg(self):
        return self.server.cfg

    @property
    def pool(self):
        return self.server.pool

    @property
    def proxies(self):
        return self.server.proxies

    # ------------------------------------------------------------------ utils
    def log_message(self, fmt, *args):
        log.debug("%s - %s", self.address_string(), fmt % args)

    def _send(self, code, body, ctype="application/json", extra=None):
        if isinstance(body, bytes):
            data = body
        elif isinstance(body, str):
            data = body.encode("utf-8")
        else:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def _check_secret(self, value):
        if not value:
            return False
        candidate = str(value).encode()
        for secret in (self.cfg.get("api_key"), self.cfg.get("admin_password")):
            if secret and hmac.compare_digest(candidate, str(secret).encode()):
                return True
        return False

    def _auth_ok(self):
        header = self.headers.get("Authorization", "")
        if not header.startswith("Bearer "):
            return False
        return self._check_secret(header[7:].strip())

    def _read_body(self):
        """Read the request body; sends an error response and returns None on failure."""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self.close_connection = True
            self._send(400, {"error": {"message": "invalid Content-Length"}})
            return None
        limit = int(self.cfg.get("max_body_bytes") or 0)
        if length < 0 or (limit and length > limit):
            self.close_connection = True
            self._send(413, {"error": {"message": "request body too large"}})
            return None
        if length == 0:
            return b""
        data = self.rfile.read(length)
        if len(data) != length:
            self.close_connection = True
            self._send(400, {"error": {"message": "truncated request body"}})
            return None
        return data

    def _read_json(self):
        raw = self._read_body()
        if raw is None:
            return None
        try:
            return json.loads(raw) if raw else {}
        except (ValueError, UnicodeDecodeError):
            self._send(400, {"error": {"message": "invalid JSON body"}})
            return None

    def _upstream_base(self):
        return str(self.cfg.get("upstream_base") or "").rstrip("/")

    # -------------------------------------------------------------------- GET
    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            return self._send(200, INDEX_HTML, "text/html; charset=utf-8")
        if path == "/healthz":
            return self._send(200, {"status": "ok", **self.pool.summary(),
                                    "ts": int(now())})
        if not self._auth_ok():
            return self._send(401, {"error": {"message": "unauthorized"}})
        if path == "/admin/stats":
            stats = self.pool.stats()
            stats["pool"]["proxies"] = self.proxies.total
            stats["pool"]["proxy_cooling"] = self.proxies.cooling()
            return self._send(200, stats)
        if path.startswith("/v1/models"):
            return self._handle_models()
        return self._send(404, {"error": {"message": "not found"}})

    def _handle_models(self):
        cfg = self.cfg
        t = now()
        with self.server.models_lock:
            cache = self.server.models_cache
            if cache["body"] and t - cache["ts"] < cfg["cache_models_ttl"]:
                return self._send(200, cache["body"])
        for _ in range(5):
            account = self.pool.pick()
            if not account:
                break
            key = account["api_key"]
            proxy = self.proxies.pick()
            try:
                req = urllib.request.Request(self._upstream_base() + "/models",
                                             headers=up_headers(key, cfg))
                with up_open(req, cfg.get("models_timeout", 30), proxy) as resp:
                    self.proxies.report(proxy, True)
                    body = resp.read()
                    ctype = resp.headers.get("Content-Type", "application/json")
                    self.pool.report(key, resp.status)
                    with self.server.models_lock:
                        self.server.models_cache.update(ts=t, body=body)
                    return self._send(200, body, ctype)
            except urllib.error.HTTPError as exc:
                self.proxies.report(proxy, True)
                self.pool.report(key, exc.code)
            except Exception as exc:
                self.proxies.report(proxy, False)
                self.pool.report(key, 500)
                log.warning("models: upstream failed via %s: %s", proxy or "direct", exc)
            finally:
                self.pool.release(key)
        return self._send(503, {"error": {"message": "no available key"}})

    # ------------------------------------------------------------------- POST
    def do_POST(self):
        path = urlparse(self.path).path
        if path == "/admin/login":
            return self._handle_login()
        if not self._auth_ok():
            # The body was not consumed; do not reuse this connection.
            self.close_connection = True
            return self._send(401, {"error": {"message": "unauthorized"}})
        if path == "/admin/strategy":
            return self._handle_strategy()
        if path == "/admin/refresh-balance":
            return self._handle_refresh_balance()
        if path == "/admin/accounts":
            return self._handle_add_accounts()
        if path.startswith("/v1/"):
            return self._handle_v1(path)
        self.close_connection = True
        return self._send(404, {"error": {"message": "not found"}})

    def _handle_login(self):
        body = self._read_json()
        if body is None:
            return
        if self._check_secret(str(body.get("password") or "")):
            return self._send(200, {"ok": True})
        return self._send(401, {"error": {"message": "bad password"}})

    def _handle_strategy(self):
        body = self._read_json()
        if body is None:
            return
        strategy = str(body.get("strategy") or "").strip()
        if strategy not in STRATEGIES:
            return self._send(400, {"error": {
                "message": "strategy must be one of: " + ", ".join(STRATEGIES)}})
        self.pool.set_strategy(strategy)
        self.pool.save_state()
        return self._send(200, {"ok": True, "strategy": strategy})

    def _handle_refresh_balance(self):
        started = BALANCE_LOCK.acquire(blocking=False)
        if started:
            def run():
                try:
                    self.pool.refresh_balances()
                except Exception:
                    log.exception("balance: manual refresh failed")
                finally:
                    BALANCE_LOCK.release()
            threading.Thread(target=run, daemon=True, name="balance-refresh").start()
        return self._send(200, {"started": started})

    def _handle_add_accounts(self):
        body = self._read_json()
        if body is None:
            return
        if isinstance(body, dict) and isinstance(body.get("accounts"), list):
            candidates = body["accounts"]
        elif isinstance(body, list):
            candidates = body
        elif isinstance(body, dict):
            candidates = [body]
        else:
            return self._send(400, {"error": {"message": "expected a JSON object or array"}})
        if not candidates:
            return self._send(400, {"error": {"message": "no accounts provided"}})
        result = self.pool.add_accounts(candidates)
        return self._send(200, {"ok": True, **result})

    def _handle_v1(self, path):
        cfg = self.cfg
        raw = self._read_body()
        if raw is None:
            return
        ctype = (self.headers.get("Content-Type") or "application/json").strip()
        body = None
        if "json" in ctype.lower():
            try:
                body = json.loads(raw) if raw else {}
            except (ValueError, UnicodeDecodeError):
                return self._send(400, {"error": {"message": "invalid JSON body"}})

        is_chat = path == "/v1/chat/completions"
        is_stream = bool(isinstance(body, dict) and body.get("stream"))
        model = body.get("model", "") if isinstance(body, dict) else ""
        skey = Pool.sticky_key(body, self.headers) if isinstance(body, dict) else None

        # Per-conversation prompt cache key (cost optimisation, isolated per key).
        if (is_chat and isinstance(body, dict) and cfg.get("prompt_cache_key")
                and not body.get("prompt_cache_key")):
            conversation = skey or "anon"
            body["prompt_cache_key"] = "ot-" + hashlib.sha256(
                conversation.encode()).hexdigest()[:10]
            raw = json.dumps(body, ensure_ascii=False).encode()
            ctype = "application/json"

        accept = self.headers.get("Accept")
        extra = {"Content-Type": ctype}
        if accept:
            extra["Accept"] = accept

        started = now()
        tried = set()
        last_error = None
        attempts = max(1, int(cfg.get("max_retries", 8)))
        for _ in range(attempts):
            account = self.pool.pick(skey, tried)
            if not account:
                break
            key = account["api_key"]
            tried.add(key)
            proxy = self.proxies.pick()
            # path is "/v1/..." while upstream_base already ends with "/api/v1"
            upstream_path = path[3:] if path.startswith("/v1") else path
            req = urllib.request.Request(
                self._upstream_base() + upstream_path, data=raw, method="POST",
                headers=up_headers(key, cfg, extra))
            try:
                try:
                    upstream = up_open(req, cfg.get("upstream_timeout", 600), proxy)
                except urllib.error.HTTPError as exc:
                    self.proxies.report(proxy, True)
                    self.pool.report(key, exc.code)
                    last_error = (exc.code, exc.read()[:65536],
                                  exc.headers.get("Content-Type", "application/json"))
                    self.pool.add_log({"ts": int(started), "model": model, "key": key,
                                       "status": exc.code,
                                       "ms": int((now() - started) * 1000)})
                    if exc.code not in RETRYABLE:
                        return self._send(*last_error)
                    continue
                except Exception as exc:
                    self.proxies.report(proxy, False)
                    self.pool.report(key, 500)
                    last_error = (502, json.dumps(
                        {"error": {"message": "upstream unreachable"}}).encode(),
                        "application/json")
                    self.pool.add_log({"ts": int(started), "model": model, "key": key,
                                       "status": 502,
                                       "ms": int((now() - started) * 1000)})
                    log.warning("upstream %s failed via %s: %s", path, proxy or "direct", exc)
                    continue

                self.proxies.report(proxy, True)
                self.pool.report(key, getattr(upstream, "status", 200))
                if is_stream:
                    ok = self._relay_stream(upstream)
                    self.pool.add_log({"ts": int(started), "model": model, "key": key,
                                       "status": 200 if ok else 499,
                                       "ms": int((now() - started) * 1000)})
                    return
                resp_ctype = upstream.headers.get("Content-Type", "application/json")
                try:
                    data = upstream.read()
                finally:
                    upstream.close()
                self.pool.add_log({"ts": int(started), "model": model, "key": key,
                                   "status": 200, "ms": int((now() - started) * 1000)})
                return self._send(200, data, resp_ctype)
            finally:
                self.pool.release(key)
        if last_error:
            return self._send(*last_error)
        return self._send(503, {"error": {"message": "no available key",
                                          "type": "pool_exhausted"}})

    def _relay_stream(self, upstream):
        """Relay an SSE stream; returns False if the client disconnected."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()
        ok = True
        try:
            while True:
                chunk = upstream.read(16384)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            ok = False
        finally:
            upstream.close()
            self.close_connection = True
        return ok


def setup_logging(cfg):
    level_name = str(cfg.get("log_level") or "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)
    logging.basicConfig(level=level,
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="otari-gateway",
        description="OpenAI-compatible aggregation gateway for a pool of otari.ai keys.")
    parser.add_argument("--check", action="store_true",
                        help="validate config and accounts file, then exit")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    args = parser.parse_args(argv)

    cfg = CONFIG
    setup_logging(cfg)
    report = validate_config(cfg)
    for warning in report["warnings"]:
        log.warning("%s", warning)
    for error in report["errors"]:
        log.error("%s", error)

    pool = Pool(cfg)
    pool.load_state()
    pool.reload()
    proxies = ProxyRotator(cfg.get("proxies") or [],
                           cfg.get("proxy_fail_threshold", 2),
                           cfg.get("proxy_cooldown", 300))

    if args.check:
        print(json.dumps({
            "version": __version__,
            "config": cfg.get("_config_path") or "(defaults)",
            "accounts_file": cfg.get("accounts_path"),
            "accounts": len(pool.accounts),
            "strategy": cfg.get("selection_strategy"),
            "errors": report["errors"],
            "warnings": report["warnings"],
        }, indent=2, ensure_ascii=False))
        return 1 if report["errors"] else 0
    if report["errors"]:
        return 2

    threading.Thread(target=balance_worker,
                     args=(pool, BALANCE_LOCK, cfg.get("balance_refresh_min", 30)),
                     daemon=True, name="balance-worker").start()
    threading.Thread(target=state_worker,
                     args=(pool, cfg.get("state_save_interval", 10)),
                     daemon=True, name="state-worker").start()

    try:
        server = GatewayServer((cfg["host"], cfg["port"]), cfg, pool, proxies)
    except OSError as exc:
        log.error("cannot listen on %s:%s: %s", cfg["host"], cfg["port"], exc)
        return 1
    stopping = threading.Event()

    def stop(signum, _frame):
        if not stopping.is_set():
            stopping.set()
            log.info("received signal %s, shutting down", signum)
            threading.Thread(target=server.shutdown, daemon=True).start()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, stop)
        except (ValueError, OSError):
            pass

    log.info("otari gateway %s listening on http://%s:%s | pool=%d keys strategy=%s",
             __version__, cfg["host"], cfg["port"], len(pool.accounts),
             cfg.get("selection_strategy"))
    log.info("webui: http://127.0.0.1:%s/   api: http://127.0.0.1:%s/v1",
             cfg["port"], cfg["port"])
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        pool.save_state()
        log.info("state saved; bye")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
