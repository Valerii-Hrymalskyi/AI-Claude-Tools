"""Kimi Code quota from the same public endpoint as the official Kimi CLI.

The managed-usage client in MoonshotAI/kimi-code uses GET /coding/v1/usages with
Bearer authentication. The api.kimi.ai model endpoint currently answers 403 for
this path, so quota always comes from the official api.kimi.com endpoint.
"""

from __future__ import annotations

import json
import math
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any

from . import limits

USAGE_URL = "https://api.kimi.com/coding/v1/usages"
TIMEOUT_SEC = 8.0
_KIMI_HOSTS = {"api.kimi.ai", "api.kimi.com"}


def provider_for_base_url(base_url: str | None) -> str:
    """Account provider: anthropic (including the default), kimi, or other."""
    if not base_url:
        return "anthropic"
    try:
        host = urllib.parse.urlsplit(base_url).hostname
    except ValueError:
        return "other"
    if host in _KIMI_HOSTS:
        return "kimi"
    if host == "api.anthropic.com":
        return "anthropic"
    return "other"


def _ratio(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = float(value)
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def _reset_unix(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _quota_exhausted(raw: dict) -> bool:
    ratio = _ratio(raw.get("used_ratio"))
    return ((ratio is not None and ratio >= 1.0) or raw.get("status") in ("rejected", "exhausted")
            or raw.get("limit_reached") is True)


def usage_from_response(data: dict, now: float | None = None) -> dict:
    """Convert Kimi's usages object to schema 1 (5h primary, monthly secondary)."""
    now = time.time() if now is None else now
    usages = data.get("usages") if isinstance(data, dict) else None
    if not isinstance(usages, dict):
        raise limits.LimitsUnavailable("Kimi usage API response has no usages object")

    windows = []
    reached = []
    for keys, kind, label in (
            (("limit_5h",), "primary", "5h"),
            (("limit_month_total", "limit_month_code"), "secondary", "month")):
        candidates = [usages[k] for k in keys if isinstance(usages.get(k), dict)]
        if not candidates:
            continue
        ratios = [_ratio(candidate.get("used_ratio")) for candidate in candidates]
        choice = max(range(len(candidates)),
                     key=lambda i: ratios[i] if ratios[i] is not None else -math.inf)
        raw, ratio = candidates[choice], ratios[choice]
        used = round(min(100.0, max(0.0, ratio * 100)), 1) if ratio is not None else None
        reset = _reset_unix(raw.get("reset_time"))
        windows.append({
            "kind": kind,
            "label": label,
            "used_percent": used,
            "remaining_percent": round(100.0 - used, 1) if used is not None else None,
            "resets_at_unix": reset,
            "resets_in_sec": max(0, int(reset - now)) if reset is not None else None,
            "resets_at": (datetime.fromtimestamp(reset).astimezone().isoformat(timespec="seconds")
                          if reset is not None else None),
        })
        if any(_quota_exhausted(candidate) for candidate in candidates):
            reached.append(f"{label} quota exhausted")

    if not windows or not any(w["used_percent"] is not None for w in windows):
        raise limits.LimitsUnavailable("Kimi usage API response has no usable quota ratios")
    bucket: dict[str, Any] = {"id": "kimi", "name": "kimi", "windows": windows}
    if reached:
        bucket["limit_reached"] = ", ".join(reached)
    measured = datetime.fromtimestamp(now).astimezone().isoformat(timespec="seconds")
    return {"schema": 1, "measured_at": measured, "buckets": [bucket]}


def read(api_key: str | None, timeout: float = TIMEOUT_SEC) -> dict:
    """Read Kimi quota with one GET. Never includes the key in an error message."""
    if not api_key:
        raise limits.LimitsUnavailable("Kimi API key is missing from the account's settings.json")
    request = urllib.request.Request(USAGE_URL, headers={
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
        "User-Agent": "TaskDelegator",
    }, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = getattr(response, "status", 200)
            if status != 200:
                raise limits.LimitsUnavailable(f"Kimi usage API returned HTTP {status}")
            raw = response.read()
    except urllib.error.HTTPError as e:
        raise limits.LimitsUnavailable(f"Kimi usage API returned HTTP {e.code}") from e
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise limits.LimitsUnavailable(f"Kimi usage API network error ({type(e).__name__})") from e
    try:
        data = json.loads(raw)
    except (UnicodeDecodeError, ValueError) as e:
        raise limits.LimitsUnavailable("Kimi usage API returned invalid JSON") from e
    if not isinstance(data, dict):
        raise limits.LimitsUnavailable("Kimi usage API returned a non-object JSON response")
    return usage_from_response(data)
