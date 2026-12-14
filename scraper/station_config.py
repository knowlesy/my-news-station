"""
Effective configuration for a scraper run.

Layering (lowest to highest), the same rule the web server applies:

    built-in defaults ← config.json (Settings page) ← deployment values ← runtime overrides

Deployment values come from a mounted ConfigMap file (`DEPLOY_CONFIG`, default
`/app/deploy-config.json`) and from `STATION_<FIELD>` environment variables
(env wins over the file). Runtime overrides — a deployment-set value changed in
the Settings page — live only in the web server's memory until it restarts.

So the scraper prefers asking the server, which knows all four layers:
  1. `STATION_CONFIG_FILE` — written by the server for runs it forks locally.
  2. `STATION_CONFIG_URL`  — the server's `/api/config`, for Kubernetes pods
                              (cluster-internal Service, no new inbound port).
  3. Local fallback        — config.json (or the seed) + deployment values, when
                              neither is available or the server is unreachable.
Secrets never travel this way: they come from the environment (the Secret).
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Mapping

import requests

log = logging.getLogger("news-station")

ENV_PREFIX = "STATION_"

# Fields that only exist in API responses — never configuration.
RESPONSE_ONLY_FIELDS = {
    "deployment_set", "runtime_overridden", "ntfy_env_locked", "ntfy_token_set",
    "dropbox_configured", "scheduler_mode",
}


def _read_json(path: Path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return None
    except Exception as exc:
        log.warning("Failed to read %s: %s", path, exc)
        return None


def coerce_env_value(raw: str, current):
    """
    Convert an env string to the type of the field's current value.
    Strings stay raw (so "0612" stays a string); bools accept true/false/1/0/yes/no/on/off;
    numbers parse as numbers; lists/objects parse as JSON (lists also accept a
    comma-separated string). Unknown or null fields: JSON if it parses, else the string.
    """
    value = raw.strip()
    if isinstance(current, bool):
        lowered = value.lower()
        if lowered in ("1", "true", "yes", "on"):
            return True
        if lowered in ("0", "false", "no", "off"):
            return False
        raise ValueError(f"not a boolean: {raw!r}")
    if isinstance(current, int) and not isinstance(current, bool):
        return int(value)
    if isinstance(current, float):
        return float(value)
    if isinstance(current, str):
        return raw
    if isinstance(current, list):
        if value.startswith("["):
            parsed = json.loads(value)
            if not isinstance(parsed, list):
                raise ValueError("expected a JSON list")
            return parsed
        return [part.strip() for part in value.split(",") if part.strip()]
    if isinstance(current, dict):
        parsed = json.loads(value)
        if not isinstance(parsed, dict):
            raise ValueError("expected a JSON object")
        return parsed
    try:
        return json.loads(value)
    except ValueError:
        return raw


def deployment_values(cfg: Mapping, deploy_file: Mapping | None, environ: Mapping[str, str]) -> dict:
    """The values the deployment supplies, typed against `cfg`. Env beats the file."""
    values: dict = {}
    for key, value in (deploy_file or {}).items():
        if key.startswith("_") or key in RESPONSE_ONLY_FIELDS:
            continue
        values[key] = value
    for env_key, raw in environ.items():
        if not env_key.startswith(ENV_PREFIX) or env_key in ("STATION_CONFIG_URL", "STATION_CONFIG_FILE"):
            continue
        key = env_key[len(ENV_PREFIX):].lower()
        if not raw.strip() or key in RESPONSE_ONLY_FIELDS:
            continue
        try:
            values[key] = coerce_env_value(raw, values.get(key, cfg.get(key)))
        except (ValueError, TypeError) as exc:
            log.warning("Ignoring %s: %s", env_key, exc)
    return values


def apply_deployment_overrides(cfg: dict, deploy_file: Mapping | None, environ: Mapping[str, str]) -> dict:
    """Return a copy of `cfg` with the deployment's values on top."""
    merged = dict(cfg)
    merged.update(deployment_values(cfg, deploy_file, environ))
    return merged


def load_effective_config(data_dir: Path, environ: Mapping[str, str] | None = None) -> dict | None:
    """Effective config for this run, or None if nothing is available."""
    env = os.environ if environ is None else environ

    path = env.get("STATION_CONFIG_FILE", "").strip()
    if path:
        cfg = _read_json(Path(path))
        if isinstance(cfg, dict):
            log.info("Loaded effective config from the server (file)")
            return strip_response_fields(cfg)
        log.warning("STATION_CONFIG_FILE %s unreadable — falling back", path)

    url = env.get("STATION_CONFIG_URL", "").strip()
    if url:
        try:
            resp = requests.get(url, timeout=10)
            resp.raise_for_status()
            cfg = resp.json()
            if isinstance(cfg, dict):
                log.info("Loaded effective config from the server (%s)", url)
                return strip_response_fields(cfg)
            log.warning("Config from %s was not an object — falling back", url)
        except Exception as exc:
            log.warning("Could not fetch config from the server (%s) — falling back to local layering",
                        type(exc).__name__)

    config_path = data_dir / "config.json"
    cfg = _read_json(config_path)
    if cfg is None:
        seed_path = Path(env.get("SEED_CONFIG", "/app/seed-config.json"))
        cfg = _read_json(seed_path)
        if cfg is not None:
            log.warning("config.json not found at %s — restored from seed config %s", config_path, seed_path)
            try:
                data_dir.mkdir(parents=True, exist_ok=True)
                config_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
            except OSError as exc:
                log.warning("Could not write %s: %s", config_path, exc)
    deploy_path = Path(env.get("DEPLOY_CONFIG", "/app/deploy-config.json"))
    deploy_file = _read_json(deploy_path)
    if deploy_file is not None and not isinstance(deploy_file, dict):
        log.warning("Deployment config %s is not a JSON object — ignoring it", deploy_path)
        deploy_file = None
    if cfg is None and not deploy_file and not any(k.startswith(ENV_PREFIX) for k in env):
        return None
    return strip_response_fields(apply_deployment_overrides(cfg or {}, deploy_file, env))


def strip_response_fields(cfg: dict) -> dict:
    return {k: v for k, v in cfg.items() if k not in RESPONSE_ONLY_FIELDS}
