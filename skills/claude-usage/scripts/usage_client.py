"""Client for the undocumented Claude subscription usage endpoint.

    GET https://api.anthropic.com/api/oauth/usage

This endpoint is not part of the public API. It can change or vanish without
notice, so every field is read defensively.

Two things about it are non-obvious and load-bearing:

1. The ``User-Agent: claude-code/<version>`` header is mandatory. Without it you
   are routed into an aggressively rate-limited bucket that returns 429s more or
   less permanently. See anthropics/claude-code#31637 and #30930.
2. Its 429s carry no ``Retry-After`` and can persist for hours, so we enforce a
   hard one-fetch-per-10-minutes floor plus a backoff ladder that survives
   across processes.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import IntEnum, StrEnum
from pathlib import Path
from typing import Any

USAGE_URL = "https://api.anthropic.com/api/oauth/usage"

#: Authoritative source for which plan the account is on. The credential blob's
#: `subscriptionType` / `rateLimitTier` are written at login and are NOT updated
#: when the subscription changes — an account upgraded from Pro to Max keeps
#: reporting `pro` indefinitely. Only this endpoint tells the truth.
PROFILE_URL = "https://api.anthropic.com/api/oauth/profile"

OAUTH_BETA = "oauth-2025-04-20"
KEYCHAIN_SERVICE = "Claude Code-credentials"

#: Plans change rarely, so this is cached hard — one request per day at most.
PROFILE_TTL_SECONDS = 86_400

#: Used only when `claude --version` cannot be run. The header must be present
#: and must look like a real Claude Code version.
FALLBACK_CLI_VERSION = "2.1.205"

#: Hard floor between network fetches. Everything else in the design follows
#: from this number.
CACHE_TTL_SECONDS = 600

#: Escalating cooldowns after consecutive 429s: 3, 6, 12, then 15 minutes.
BACKOFF_LADDER_SECONDS = (180, 360, 720, 900)

_HTTP_TIMEOUT = 15
_LOCK_STALE_SECONDS = 60
_CLI_VERSION_TTL_SECONDS = 86_400

AUTH_REMEDIATION = """\
To fix this, either:

  1. Mint a long-lived token (recommended — it does not expire like the
     cached session credential does):

         claude setup-token
         export CLAUDE_CODE_OAUTH_TOKEN=<the printed token>

  2. Or start any `claude` session, which refreshes the stored credential.

This tool never writes to your stored credentials and never touches your
refresh token, so it cannot repair the credential itself."""


class ExitCode(IntEnum):
    OK = 0
    ERROR = 1
    THRESHOLD = 2
    AUTH = 3
    RATE_LIMITED = 4
    STALE = 5


class Window(StrEnum):
    FIVE_HOUR = "five_hour"
    SEVEN_DAY = "seven_day"
    SEVEN_DAY_OPUS = "seven_day_opus"
    SEVEN_DAY_SONNET = "seven_day_sonnet"


class Source(StrEnum):
    NETWORK = "network"
    CACHE = "cache"
    STALE_CACHE = "stale-cache"


class UsageError(Exception):
    exit_code = ExitCode.ERROR

    @property
    def summary(self) -> str:
        """First line only — for embedding in a one-line warning.

        The full multi-line remediation is worth printing when we are about to
        exit non-zero, but not on every call that quietly serves cached data.
        """
        return str(self).strip().splitlines()[0]


class AuthError(UsageError):
    exit_code = ExitCode.AUTH


class RateLimitedError(UsageError):
    exit_code = ExitCode.RATE_LIMITED


# --------------------------------------------------------------------------
# Paths and small helpers
# --------------------------------------------------------------------------


def config_dir() -> Path:
    raw = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(raw).expanduser() if raw else Path.home() / ".claude"


def _state_key() -> str:
    return hashlib.sha256(str(config_dir()).encode()).hexdigest()[:8]


def state_dir() -> Path:
    base = Path(os.environ.get("CLAUDE_USAGE_STATE_DIR") or os.environ.get("TMPDIR") or "/tmp")
    path = base / "claude-usage"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _state_file(prefix: str) -> Path:
    return state_dir() / f"{prefix}-{_state_key()}.json"


def _read_json(path: Path) -> Any | None:
    try:
        with path.open(encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        # A truncated or corrupt state file should degrade to "no state",
        # never crash the caller.
        return None


def _write_json_atomic(path: Path, payload: Any) -> None:
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    try:
        with tmp.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)


def parse_timestamp(value: Any) -> datetime | None:
    """Parse an ISO 8601 string or epoch number into an aware UTC datetime."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=UTC)
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def format_duration(seconds: float | None) -> str:
    if seconds is None:
        return "unknown"
    total = int(max(0, seconds))
    if total < 60:
        return f"{total}s"
    minutes, _ = divmod(total, 60)
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    if days:
        return f"{days}d{hours}h"
    if hours:
        return f"{hours}h{minutes:02d}m"
    return f"{minutes}m"


def _as_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------
# Credentials
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Credentials:
    token: str
    expires_at: datetime | None
    subscription_type: str | None
    source: str

    @property
    def is_expired(self) -> bool:
        return self.expires_at is not None and self.expires_at <= datetime.now(UTC)


def _keychain_service() -> str:
    raw = os.environ.get("CLAUDE_CONFIG_DIR")
    if not raw:
        return KEYCHAIN_SERVICE
    digest = hashlib.sha256(raw.encode()).hexdigest()[:8]
    return f"{KEYCHAIN_SERVICE}-{digest}"


def _credentials_from_blob(blob: str, source: str) -> Credentials | None:
    try:
        data = json.loads(blob)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    oauth = data.get("claudeAiOauth")
    if not isinstance(oauth, dict):
        oauth = data
    token = oauth.get("accessToken")
    if not isinstance(token, str) or not token.strip():
        return None
    expires_raw = oauth.get("expiresAt")
    expires_at = None
    if isinstance(expires_raw, (int, float)) and not isinstance(expires_raw, bool):
        # Stored in milliseconds since the epoch.
        expires_at = datetime.fromtimestamp(float(expires_raw) / 1000.0, tz=UTC)
    subscription = oauth.get("subscriptionType")
    return Credentials(
        token=token.strip(),
        expires_at=expires_at,
        subscription_type=subscription if isinstance(subscription, str) else None,
        source=source,
    )


def _from_keychain() -> Credentials | None:
    if not shutil.which("security"):
        return None
    try:
        result = subprocess.run(
            ["security", "find-generic-password", "-s", _keychain_service(), "-w"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0 or not result.stdout.strip():
        return None
    return _credentials_from_blob(result.stdout, "keychain")


def _from_file() -> Credentials | None:
    path = config_dir() / ".credentials.json"
    try:
        return _credentials_from_blob(path.read_text(encoding="utf-8"), str(path))
    except OSError:
        return None


def _from_secret_tool() -> Credentials | None:
    if not shutil.which("secret-tool"):
        return None
    try:
        result = subprocess.run(
            ["secret-tool", "lookup", "service", KEYCHAIN_SERVICE],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0 or not result.stdout.strip():
        return None
    return _credentials_from_blob(result.stdout, "secret-tool")


def get_credentials() -> Credentials:
    """Resolve credentials without validating expiry."""
    env_token = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN")
    if env_token and env_token.strip():
        return Credentials(env_token.strip(), None, None, "env")

    for loader in (_from_keychain, _from_file, _from_secret_tool):
        creds = loader()
        if creds is not None:
            return creds

    raise AuthError(f"No Claude OAuth credentials found.\n\n{AUTH_REMEDIATION}")


def get_valid_credentials() -> Credentials:
    """Resolve credentials and reject expired ones up front."""
    creds = get_credentials()
    if creds.is_expired:
        assert creds.expires_at is not None
        raise AuthError(
            f"Stored Claude credential expired on "
            f"{creds.expires_at.strftime('%Y-%m-%d %H:%M UTC')} "
            f"(source: {creds.source}).\n\n{AUTH_REMEDIATION}"
        )
    return creds


# --------------------------------------------------------------------------
# User-Agent — mandatory, see module docstring
# --------------------------------------------------------------------------


def _detect_cli_version() -> str:
    claude = shutil.which("claude")
    if claude:
        try:
            result = subprocess.run(
                [claude, "--version"], capture_output=True, text=True, timeout=10
            )
        except (OSError, subprocess.SubprocessError):
            result = None
        if result is not None and result.returncode == 0:
            match = re.search(r"(\d+\.\d+\.\d+)", result.stdout)
            if match:
                return match.group(1)
    return FALLBACK_CLI_VERSION


def get_cli_version() -> str:
    path = _state_file("cliver")
    cached = _read_json(path)
    if isinstance(cached, dict):
        stamped = cached.get("at")
        version = cached.get("version")
        if isinstance(version, str) and isinstance(stamped, (int, float)):
            if time.time() - stamped < _CLI_VERSION_TTL_SECONDS:
                return version
    version = _detect_cli_version()
    _write_json_atomic(path, {"version": version, "at": time.time()})
    return version


def get_user_agent() -> str:
    return f"claude-code/{get_cli_version()}"


def build_headers(token: str) -> dict[str, str]:
    user_agent = get_user_agent()
    # Guard against ever shipping a request without the header that keeps us
    # out of the punitive rate-limit bucket.
    if not user_agent.startswith("claude-code/"):
        raise UsageError(f"refusing to send a request with User-Agent {user_agent!r}")
    return {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Authorization": f"Bearer {token}",
        "anthropic-beta": OAUTH_BETA,
        "User-Agent": user_agent,
    }


# --------------------------------------------------------------------------
# Backoff state (persisted so a fresh process cannot reset it)
# --------------------------------------------------------------------------


def _backoff_path() -> Path:
    return _state_file("backoff")


def backoff_remaining() -> int:
    state = _read_json(_backoff_path())
    if not isinstance(state, dict):
        return 0
    until = state.get("until")
    if not isinstance(until, (int, float)):
        return 0
    return max(0, int(until - time.time()))


def _record_rate_limit() -> None:
    state = _read_json(_backoff_path())
    strikes = 0
    if isinstance(state, dict) and isinstance(state.get("strikes"), int):
        strikes = state["strikes"]
    index = min(strikes, len(BACKOFF_LADDER_SECONDS) - 1)
    cooldown = BACKOFF_LADDER_SECONDS[index]
    _write_json_atomic(
        _backoff_path(),
        {"strikes": strikes + 1, "until": time.time() + cooldown, "cooldown": cooldown},
    )


def _clear_backoff() -> None:
    _backoff_path().unlink(missing_ok=True)


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------


def _raise_for_error_payload(payload: Any) -> None:
    """The endpoint sometimes returns an error envelope with a 200."""
    if not isinstance(payload, dict) or payload.get("type") != "error":
        return
    error = payload.get("error") if isinstance(payload.get("error"), dict) else {}
    kind = error.get("type")
    message = error.get("message") or "unknown error"
    if kind == "authentication_error":
        raise AuthError(f"API rejected the credential: {message}\n\n{AUTH_REMEDIATION}")
    if kind == "rate_limit_error":
        raise RateLimitedError(f"Rate limited by the usage endpoint: {message}")
    raise UsageError(f"Usage endpoint error ({kind}): {message}")


def http_get_usage(token: str) -> dict[str, Any]:
    request = urllib.request.Request(USAGE_URL, headers=build_headers(token), method="GET")
    try:
        with urllib.request.urlopen(request, timeout=_HTTP_TIMEOUT) as response:
            body = response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:500]
        if exc.code == 429:
            raise RateLimitedError(
                "Rate limited by the usage endpoint (HTTP 429). It sends no "
                "Retry-After, so a cooldown has been recorded locally."
            ) from exc
        if exc.code in (401, 403):
            raise AuthError(
                f"API rejected the credential (HTTP {exc.code}).\n\n{AUTH_REMEDIATION}"
            ) from exc
        raise UsageError(f"Usage endpoint returned HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise UsageError(f"Could not reach the usage endpoint: {exc.reason}") from exc
    except TimeoutError as exc:
        raise UsageError("Timed out talking to the usage endpoint.") from exc

    try:
        payload = json.loads(body)
    except ValueError as exc:
        raise UsageError("Usage endpoint returned a non-JSON response.") from exc

    _raise_for_error_payload(payload)
    if not isinstance(payload, dict):
        raise UsageError("Usage endpoint returned an unexpected payload shape.")
    return payload


# --------------------------------------------------------------------------
# Parsed view
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class WindowState:
    name: str
    utilization: float
    resets_at: datetime | None
    present: bool

    @property
    def remaining(self) -> float:
        return max(0.0, 100.0 - self.utilization)

    @property
    def resets_in_seconds(self) -> int | None:
        if self.resets_at is None:
            return None
        return max(0, int((self.resets_at - datetime.now(UTC)).total_seconds()))

    @property
    def reset_elapsed(self) -> bool:
        """True once this window's reset timestamp is in the past.

        Combined with a stale cache this means the reading predates a rollover:
        the window has almost certainly reset and the cached utilization is
        meaningless. Callers must not treat such a number as current.
        """
        return self.resets_at is not None and self.resets_at <= datetime.now(UTC)

    def to_dict(self) -> dict[str, Any]:
        return {
            "utilization": round(self.utilization, 2),
            "remaining": round(self.remaining, 2),
            "resets_at": self.resets_at.isoformat().replace("+00:00", "Z") if self.resets_at else None,
            "resets_in_seconds": self.resets_in_seconds,
            "resets_in": format_duration(self.resets_in_seconds),
            "present": self.present,
            "reset_elapsed": self.reset_elapsed,
        }


@dataclass(frozen=True, slots=True)
class ExtraUsage:
    is_enabled: bool
    monthly_limit_cents: int | None
    used_credits_cents: int | None
    utilization: float | None

    def to_dict(self) -> dict[str, Any]:
        def dollars(cents: int | None) -> float | None:
            return None if cents is None else round(cents / 100.0, 2)

        return {
            "is_enabled": self.is_enabled,
            "utilization": self.utilization,
            "used_credits_usd": dollars(self.used_credits_cents),
            "monthly_limit_usd": dollars(self.monthly_limit_cents),
        }


@dataclass(frozen=True, slots=True)
class CacheInfo:
    fetched_at: datetime
    source: Source

    @property
    def age_seconds(self) -> int:
        return max(0, int((datetime.now(UTC) - self.fetched_at).total_seconds()))

    @property
    def is_stale(self) -> bool:
        return self.age_seconds >= CACHE_TTL_SECONDS

    @property
    def next_refresh_at(self) -> datetime:
        return self.fetched_at + timedelta(seconds=CACHE_TTL_SECONDS)

    @property
    def seconds_until_refresh(self) -> int:
        return max(0, int((self.next_refresh_at - datetime.now(UTC)).total_seconds()))

    def to_dict(self) -> dict[str, Any]:
        return {
            "fetched_at": self.fetched_at.isoformat().replace("+00:00", "Z"),
            "age_seconds": self.age_seconds,
            "age": format_duration(self.age_seconds),
            "is_stale": self.is_stale,
            "next_refresh_at": self.next_refresh_at.isoformat().replace("+00:00", "Z"),
            "seconds_until_refresh": self.seconds_until_refresh,
            "source": str(self.source),
        }


@dataclass(frozen=True, slots=True)
class Snapshot:
    windows: dict[str, WindowState]
    extra_usage: ExtraUsage
    cache: CacheInfo
    subscription_type: str | None
    warnings: tuple[str, ...]
    raw: dict[str, Any]

    def window(self, name: str) -> WindowState:
        try:
            return self.windows[name]
        except KeyError:
            raise UsageError(f"unknown window {name!r}") from None

    @property
    def unreliable_windows(self) -> tuple[str, ...]:
        """Windows whose cached reading predates their own reset.

        Only possible on a stale cache. The window has rolled over since the
        reading was taken, so the utilization is almost certainly too high —
        but by an unknown amount, so it cannot simply be corrected.
        """
        if not self.cache.is_stale:
            return ()
        return tuple(
            name for name, state in self.windows.items() if state.present and state.reset_elapsed
        )

    def all_warnings(self) -> tuple[str, ...]:
        warnings = list(self.warnings)
        unreliable = self.unreliable_windows
        if unreliable:
            warnings.append(
                f"{', '.join(unreliable)} reading is {format_duration(self.cache.age_seconds)} old "
                f"and predates the window's own reset — the real usage is lower by an unknown "
                f"amount. Refresh before trusting it."
            )
        return tuple(warnings)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "cache": self.cache.to_dict(),
            "subscription_type": self.subscription_type,
        }
        for name, state in self.windows.items():
            payload[name] = state.to_dict()
        payload["extra_usage"] = self.extra_usage.to_dict()
        if self.unreliable_windows:
            payload["unreliable_windows"] = list(self.unreliable_windows)
        warnings = self.all_warnings()
        if warnings:
            payload["warnings"] = list(warnings)
        return payload


def _parse_window(raw: dict[str, Any], name: str) -> WindowState:
    block = raw.get(name)
    if not isinstance(block, dict):
        # `seven_day_opus` / `seven_day_sonnet` are null when unused.
        return WindowState(name=name, utilization=0.0, resets_at=None, present=False)
    utilization = _as_float(block.get("utilization")) or 0.0
    return WindowState(
        name=name,
        utilization=utilization,
        resets_at=parse_timestamp(block.get("resets_at")),
        present=True,
    )


def _parse_extra(raw: dict[str, Any]) -> ExtraUsage:
    block = raw.get("extra_usage")
    if not isinstance(block, dict):
        return ExtraUsage(False, None, None, None)

    def cents(value: Any) -> int | None:
        number = _as_float(value)
        return None if number is None else int(number)

    return ExtraUsage(
        is_enabled=bool(block.get("is_enabled")),
        monthly_limit_cents=cents(block.get("monthly_limit")),
        used_credits_cents=cents(block.get("used_credits")),
        utilization=_as_float(block.get("utilization")),
    )


def build_snapshot(
    raw: dict[str, Any],
    fetched_at: datetime,
    source: Source,
    subscription_type: str | None,
    warnings: tuple[str, ...] = (),
) -> Snapshot:
    windows = {window.value: _parse_window(raw, window.value) for window in Window}
    return Snapshot(
        windows=windows,
        extra_usage=_parse_extra(raw),
        cache=CacheInfo(fetched_at=fetched_at, source=source),
        subscription_type=subscription_type,
        warnings=warnings,
        raw=raw,
    )


# --------------------------------------------------------------------------
# Cache, history, stampede lock
# --------------------------------------------------------------------------


def _cache_path() -> Path:
    return _state_file("usage")


def _history_path() -> Path:
    return _state_file("history")


@dataclass(frozen=True, slots=True)
class CacheRecord:
    fetched_at: datetime
    raw: dict[str, Any]


def read_cache() -> CacheRecord | None:
    data = _read_json(_cache_path())
    if not isinstance(data, dict):
        return None
    fetched_at = parse_timestamp(data.get("fetched_at"))
    raw = data.get("raw")
    if fetched_at is None or not isinstance(raw, dict):
        return None
    return CacheRecord(fetched_at=fetched_at, raw=raw)


def _write_cache(raw: dict[str, Any], fetched_at: datetime) -> None:
    _write_json_atomic(
        _cache_path(),
        {"fetched_at": fetched_at.isoformat().replace("+00:00", "Z"), "raw": raw},
    )


def record_history(raw: dict[str, Any], fetched_at: datetime, settings: dict[str, Any]) -> None:
    """Append a utilization sample. This is what makes burn rate free."""
    max_age = settings.get("history_max_age_seconds", 21_600)
    max_samples = settings.get("history_max_samples", 200)

    entries = _read_json(_history_path())
    if not isinstance(entries, list):
        entries = []

    sample: dict[str, Any] = {"t": fetched_at.isoformat().replace("+00:00", "Z")}
    for window in Window:
        block = raw.get(window.value)
        if isinstance(block, dict):
            utilization = _as_float(block.get("utilization"))
            if utilization is not None:
                sample[window.value] = utilization
            resets_at = block.get("resets_at")
            if window is Window.FIVE_HOUR and isinstance(resets_at, str):
                sample["five_hour_resets_at"] = resets_at
    entries.append(sample)

    cutoff = datetime.now(UTC) - timedelta(seconds=max_age)
    kept = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        stamped = parse_timestamp(entry.get("t"))
        if stamped is not None and stamped >= cutoff:
            kept.append(entry)
    _write_json_atomic(_history_path(), kept[-max_samples:])


def read_history() -> list[dict[str, Any]]:
    entries = _read_json(_history_path())
    if not isinstance(entries, list):
        return []
    return [entry for entry in entries if isinstance(entry, dict)]


class _StampedeLock:
    """Best-effort cross-process lock so parallel sessions make one request."""

    def __init__(self) -> None:
        self._path = state_dir() / f"usage-{_state_key()}.lock"
        self.acquired = False

    def __enter__(self) -> _StampedeLock:
        try:
            age = time.time() - self._path.stat().st_mtime
            if age > _LOCK_STALE_SECONDS:
                self._path.unlink(missing_ok=True)
        except OSError:
            pass
        try:
            handle = os.open(self._path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except OSError as exc:
            if exc.errno != errno.EEXIST:
                # Cannot lock (read-only tmp, etc.) — proceed unguarded rather
                # than failing the whole call.
                self.acquired = True
            return self
        os.close(handle)
        self.acquired = True
        return self

    def __exit__(self, *_exc: object) -> None:
        if self.acquired:
            self._path.unlink(missing_ok=True)


# --------------------------------------------------------------------------
# The one function callers actually use
# --------------------------------------------------------------------------


def fetch_usage(
    *,
    fresh: bool = False,
    force: bool = False,
    settings: dict[str, Any] | None = None,
) -> Snapshot:
    """Return a usage snapshot, hitting the network at most once per TTL.

    ``fresh`` asks for current data but still respects the 10-minute floor;
    ``force`` is the documented escape hatch that ignores it.
    """
    settings = settings or {}
    cached = read_cache()
    now = datetime.now(UTC)
    warnings: list[str] = []

    age = (now - cached.fetched_at).total_seconds() if cached else None
    within_floor = age is not None and age < CACHE_TTL_SECONDS

    if within_floor and not force:
        if fresh:
            assert cached is not None
            remaining = int(CACHE_TTL_SECONDS - (age or 0))
            warnings.append(
                f"--fresh ignored: the 10-minute floor allows the next fetch in "
                f"{format_duration(remaining)}. Use --fresh --force to override."
            )
        assert cached is not None
        return build_snapshot(
            cached.raw, cached.fetched_at, Source.CACHE, detect_plan_hint(), tuple(warnings)
        )

    cooldown = backoff_remaining()
    if cooldown > 0 and not force:
        if cached is not None:
            warnings.append(
                f"serving cached data: rate-limit cooldown active for another "
                f"{format_duration(cooldown)}."
            )
            return build_snapshot(
                cached.raw, cached.fetched_at, Source.STALE_CACHE, detect_plan_hint(), tuple(warnings)
            )
        raise RateLimitedError(
            f"Rate-limit cooldown active for another {format_duration(cooldown)} "
            f"and no cached usage data is available."
        )

    with _StampedeLock() as lock:
        if not lock.acquired and cached is not None:
            warnings.append("another process is refreshing; served cached data.")
            return build_snapshot(
                cached.raw, cached.fetched_at, Source.STALE_CACHE, detect_plan_hint(), tuple(warnings)
            )

        try:
            credentials = get_valid_credentials()
            raw = http_get_usage(credentials.token)
        except RateLimitedError:
            _record_rate_limit()
            if cached is not None:
                warnings.append("rate limited on refresh; served cached data.")
                return build_snapshot(
                    cached.raw, cached.fetched_at, Source.STALE_CACHE, detect_plan_hint(), tuple(warnings)
                )
            raise
        except (AuthError, UsageError) as exc:
            if cached is not None:
                hint = " Run `claude setup-token` to fix." if isinstance(exc, AuthError) else ""
                warnings.append(f"refresh failed: {exc.summary}{hint} Served cached data.")
                return build_snapshot(
                    cached.raw, cached.fetched_at, Source.STALE_CACHE, detect_plan_hint(), tuple(warnings)
                )
            raise

        fetched_at = datetime.now(UTC)
        _clear_backoff()
        _write_cache(raw, fetched_at)
        record_history(raw, fetched_at, settings)
        return build_snapshot(
            raw, fetched_at, Source.NETWORK, detect_plan_hint(), tuple(warnings)
        )


def http_get_profile(token: str) -> dict[str, Any]:
    request = urllib.request.Request(PROFILE_URL, headers=build_headers(token), method="GET")
    try:
        with urllib.request.urlopen(request, timeout=_HTTP_TIMEOUT) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        raise UsageError(f"Could not read the account profile: {exc}") from exc
    _raise_for_error_payload(payload)
    if not isinstance(payload, dict):
        raise UsageError("Profile endpoint returned an unexpected payload shape.")
    return payload


def plan_tier_from_profile(profile: dict[str, Any]) -> str | None:
    """Pull the rate-limit tier (e.g. `default_claude_max_5x`) out of a profile."""
    organization = profile.get("organization")
    if isinstance(organization, dict):
        for key in ("rate_limit_tier", "organization_type"):
            value = organization.get(key)
            if isinstance(value, str) and value:
                return value
    account = profile.get("account")
    if isinstance(account, dict):
        if account.get("has_claude_max"):
            return "claude_max"
        if account.get("has_claude_pro"):
            return "claude_pro"
    return None


def detect_plan_hint(force: bool = False) -> str | None:
    """Best available answer to "which plan is this account on?".

    Prefers the profile endpoint over the credential blob, because the blob is
    written at login and never corrected afterwards. Cached for a day, and
    entirely non-fatal: plan detection failing must never break a usage read.
    """
    cached = _read_json(_state_file("plan"))
    cached = cached if isinstance(cached, dict) else None

    if cached and not force:
        stamped = cached.get("at")
        tier = cached.get("tier")
        if isinstance(tier, str) and isinstance(stamped, (int, float)):
            if time.time() - stamped < PROFILE_TTL_SECONDS:
                return tier

    try:
        credentials = get_valid_credentials()
        tier = plan_tier_from_profile(http_get_profile(credentials.token))
    except UsageError:
        tier = None

    if tier:
        _write_json_atomic(_state_file("plan"), {"tier": tier, "at": time.time()})
        return tier

    # Fall back to a previously cached answer, then to the (unreliable) blob.
    if cached and isinstance(cached.get("tier"), str):
        return cached["tier"]
    try:
        return get_credentials().subscription_type
    except UsageError:
        return None
