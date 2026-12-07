"""Configuration loading for the Otari gateway.

Precedence (lowest to highest):

1. built-in ``DEFAULTS``
2. ``gateway.json`` (path from ``GW_CONFIG`` or ``./gateway.json``)
3. environment variables (``GW_KEY``, ``GW_PORT``, ...)

The config file is optional: with no file the gateway runs on defaults, which
is handy for a quick local smoke test.
"""

from __future__ import annotations

import json
import logging
import os

log = logging.getLogger(__name__)

STRATEGIES = ("weighted", "round_robin", "sequential")

DEFAULTS = {
    # ---- server ----
    "api_key": "",
    "admin_password": "",
    "host": "0.0.0.0",
    "port": 8077,
    "max_body_bytes": 64 * 1024 * 1024,
    "log_level": "INFO",
    # ---- storage ----
    "accounts_path": "accounts.jsonl",
    "state_path": "gateway_state.json",
    # ---- upstream ----
    "upstream_base": "https://api.otari.ai/api/v1",
    "site_base": "https://otari.ai/api/v1",
    "upstream_ua": "OpenAI/Python 1.109.1",
    "upstream_timeout": 600,
    "models_timeout": 30,
    "max_retries": 8,
    # ---- pool risk controls ----
    "selection_strategy": "weighted",
    "top_n": 5,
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
    "max_rpm_per_key": 60,
    "cache_models_ttl": 600,
    "prompt_cache_key": True,
    # ---- proxies ----
    "proxies": [],
    "proxy_fail_threshold": 2,
    "proxy_cooldown": 300,
    # ---- balance refresh ----
    "balance_refresh_min": 30,
    "balance_refresh_limit": 60,
    "balance_refresh_workers": 2,
    "balance_timeout": 30,
    # ---- persistence ----
    "state_save_interval": 10,
}

# Old knobs that are accepted but ignored (kept for config-file compatibility).
LEGACY_KEYS = {"proxy_rotate_on_fail"}

ENV_MAP = {
    "GW_KEY": "api_key",
    "GW_ADMIN_PASSWORD": "admin_password",
    "GW_HOST": "host",
    "GW_PORT": "port",
    "GW_ACCOUNTS": "accounts_path",
    "GW_STATE": "state_path",
    "GW_LOG_LEVEL": "log_level",
    "GW_BALANCE_REFRESH_MIN": "balance_refresh_min",
}

_INT_KEYS = {
    "port",
    "max_body_bytes",
    "upstream_timeout",
    "models_timeout",
    "max_retries",
    "top_n",
    "max_in_flight_per_key",
    "max_in_flight_global",
    "breaker_threshold",
    "breaker_cooldown",
    "breaker_cooldown_max",
    "degrade_threshold",
    "degrade_cooldown",
    "degrade_cooldown_max",
    "soft_rate_cooldown",
    "sticky_ttl",
    "max_rpm_per_key",
    "cache_models_ttl",
    "proxy_fail_threshold",
    "proxy_cooldown",
    "balance_refresh_min",
    "balance_refresh_limit",
    "balance_refresh_workers",
    "balance_timeout",
    "state_save_interval",
}

_FLOAT_KEYS = {"idle_weight_per_hour", "idle_weight_max", "credit_floor"}

_BOOL_KEYS = {"prompt_cache_key"}


def _to_bool(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def _to_proxy_list(value):
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    return []


def _coerce(cfg, key, caster, fallback):
    try:
        cfg[key] = caster(cfg[key])
    except (TypeError, ValueError):
        log.warning("config: invalid value for %r (%r), using %r",
                    key, cfg.get(key), fallback)
        cfg[key] = fallback


def load_config(config_path=None, env=None):
    """Build a config dict: defaults < JSON file < environment."""
    env = os.environ if env is None else env
    cfg = dict(DEFAULTS)

    path = config_path
    if path is None:
        path = env.get("GW_CONFIG") or "gateway.json"
    cfg["_config_path"] = os.path.abspath(path) if path else ""

    if path and os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError) as exc:
            log.warning("config: cannot load %s: %s", path, exc)
        else:
            if isinstance(data, dict):
                for key, value in data.items():
                    if key in DEFAULTS:
                        cfg[key] = value
                    elif key in LEGACY_KEYS:
                        log.info("config: %r is no longer used", key)
                    else:
                        log.warning("config: unknown key %r ignored", key)
            else:
                log.warning("config: %s must contain a JSON object", path)

    for env_name, key in ENV_MAP.items():
        value = env.get(env_name)
        if value not in (None, ""):
            cfg[key] = value

    for key in _INT_KEYS:
        _coerce(cfg, key, int, DEFAULTS[key])
    for key in _FLOAT_KEYS:
        _coerce(cfg, key, float, DEFAULTS[key])
    for key in _BOOL_KEYS:
        _coerce(cfg, key, _to_bool, DEFAULTS[key])
    cfg["proxies"] = _to_proxy_list(cfg.get("proxies"))
    cfg["selection_strategy"] = str(cfg.get("selection_strategy") or "weighted")
    cfg["api_key"] = str(cfg.get("api_key") or "")
    cfg["admin_password"] = str(cfg.get("admin_password") or "")
    return cfg


def validate_config(cfg):
    """Return ``{"errors": [...], "warnings": [...]}`` for a loaded config."""
    errors = []
    warnings = []

    if cfg.get("selection_strategy") not in STRATEGIES:
        errors.append("selection_strategy must be one of: " + ", ".join(STRATEGIES))
    try:
        port = int(cfg.get("port", 0))
        if not 1 <= port <= 65535:
            errors.append("port must be between 1 and 65535")
    except (TypeError, ValueError):
        errors.append("port must be an integer")

    for key in ("max_in_flight_per_key", "max_in_flight_global", "top_n",
                "max_rpm_per_key", "max_retries"):
        try:
            if int(cfg.get(key, 0)) < 1:
                errors.append(f"{key} must be >= 1")
        except (TypeError, ValueError):
            errors.append(f"{key} must be an integer")

    for key in ("credit_floor", "idle_weight_per_hour", "idle_weight_max"):
        try:
            if float(cfg.get(key, 0)) < 0:
                errors.append(f"{key} must be >= 0")
        except (TypeError, ValueError):
            errors.append(f"{key} must be a number")

    try:
        if int(cfg.get("sticky_ttl", 0)) < 0:
            errors.append("sticky_ttl must be >= 0")
    except (TypeError, ValueError):
        errors.append("sticky_ttl must be an integer")

    try:
        if int(cfg.get("max_body_bytes", 0)) < 1024:
            warnings.append("max_body_bytes is below 1 KiB; large requests will be rejected")
    except (TypeError, ValueError):
        pass

    try:
        if int(cfg.get("balance_refresh_min", 0)) < 1:
            warnings.append("balance_refresh_min < 1 is clamped to one minute")
    except (TypeError, ValueError):
        pass

    for key in ("api_key", "admin_password"):
        value = str(cfg.get(key) or "")
        if not value:
            errors.append(
                f"{key} is required; set it in gateway.json or the matching environment variable")
        elif value in ("q", "change-me"):
            warnings.append(f"{key} uses a placeholder value; set a strong secret")

    accounts = cfg.get("accounts_path")
    if accounts and not os.path.exists(accounts):
        warnings.append(f"accounts file not found yet: {accounts}")

    return {"errors": errors, "warnings": warnings}


# Import-time config, used by the CLI entrypoints.
CONFIG = load_config()
