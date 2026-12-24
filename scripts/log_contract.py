"""Zero-dependency single-line JSON logging contract implementation.

Runtime logs use ts/level/service/event/msg/trace_id and attach error_type on error/critical.
LOG_SERVICE_NAME and LOG_PROBE_TRACE_ID override service/trace for CI probes.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import traceback
from datetime import datetime, timezone
from itertools import islice
from typing import Any, TextIO


LOG_CONTRACT_SCHEMA_VERSION = 1
DEFAULT_LOG_SERVICE = "exam-video-solver"
DEFAULT_TRACE_ID = "local"

LOG_LEVELS = ("debug", "info", "warn", "error", "critical")
LEVEL_NAMES = {
    logging.DEBUG: "debug",
    logging.INFO: "info",
    logging.WARNING: "warn",
    logging.ERROR: "error",
    logging.CRITICAL: "critical",
}
EVENT_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_]{1,63}$")
SERVICE_NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
TRACE_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
SENSITIVE_KEY_TOKENS = (
    "token",
    "secret",
    "password",
    "passwd",
    "pwd",
    "passphrase",
    "credential",
    "cookie",
    "authorization",
    "apikey",
    "privatekey",
    "accesskey",
    "barkkey",
    "secretkey",
    "sessionkey",
)
NON_SENSITIVE_KEY_PATTERN = re.compile(
    r"^(?:token_count|token_usage|token_limit|token_type|token_limit_parameter|"
    r"token_total|token_quota|token_budget|prompt_tokens|completion_tokens|"
    r"input_tokens|output_tokens|total_tokens|max_tokens|min_tokens|cached_tokens|"
    r"credential_type|credentials_type)$"
)
UNSAFE_KEYS = frozenset({"__proto__", "constructor", "prototype"})

URL_CREDENTIALS_PATTERN = re.compile(
    r"([a-z][a-z0-9+.-]{0,31}://)[^\s/@]+@",
    re.IGNORECASE,
)
BEARER_CREDENTIALS_PATTERN = re.compile(r"(\bbearer\s+)[^\s\"']+", re.IGNORECASE)
GITHUB_TOKEN_PATTERN = re.compile(r"\b(?:gh[pousr]_|github_pat_)[A-Za-z0-9_]+\b")
SENSITIVE_TEXT_KEY = (
    r"(?:access[_-]?key|api[_-]?key|bark[_-]?key|private[_-]?key|secret[_-]?key|"
    r"session[_-]?(?:id|key|token)|passphrases?|passwords?|passwd|pwd|secrets?|tokens?|"
    r"credentials?|cookies?|authorization)(?:\d+)?"
)
AUTHORIZATION_PAIR_PATTERN = re.compile(
    r"(\bauthorization\b[\"']?\s*[=:]\s*)"
    r"(?:\"[^\"\n]*\"|'[^'\n]*'|[^\"'\r\n]*)",
    re.IGNORECASE,
)
COOKIE_HEADER_PATTERN = re.compile(
    r"(\bcookie\b[\"']?\s*[=:]\s*)[^\r\n]*",
    re.IGNORECASE,
)
QUOTED_DOUBLE_SENSITIVE_PAIR_PATTERN = re.compile(
    r"([\"']?" + SENSITIVE_TEXT_KEY + r"[\"']?\s*[=:]\s*)\"[^\"\n]*\"",
    re.IGNORECASE,
)
QUOTED_SINGLE_SENSITIVE_PAIR_PATTERN = re.compile(
    r"([\"']?" + SENSITIVE_TEXT_KEY + r"[\"']?\s*[=:]\s*)'[^'\n]*'",
    re.IGNORECASE,
)
SENSITIVE_PAIR_PATTERN = re.compile(
    r"([\"']?" + SENSITIVE_TEXT_KEY + r"[\"']?\s*[=:]\s*)"
    r"(?!\*\*\*)([^;\r\n]+)",
    re.IGNORECASE,
)
REDACTED = "***"
UTC = timezone.utc  # noqa: UP017 - Python 3.9 compatibility
MAX_FIELD_DEPTH = 4
MAX_ARRAY_LENGTH = 50
MAX_STRING_LENGTH = 4000
MAX_STACK_LENGTH = 1000


class LogContractError(RuntimeError):
    """Raised when a log record cannot satisfy the unified contract."""


def resolve_log_service(env: dict[str, str] | None = None) -> str:
    """Resolve service name from LOG_SERVICE_NAME with the repo service default."""
    source = env if env is not None else os.environ
    candidate = str(source.get("LOG_SERVICE_NAME", "")).strip()
    if candidate and SERVICE_NAME_PATTERN.fullmatch(candidate):
        return candidate
    return DEFAULT_LOG_SERVICE


def resolve_log_trace_id(env: dict[str, str] | None = None) -> str:
    """Resolve trace id from LOG_PROBE_TRACE_ID with the local default."""
    source = env if env is not None else os.environ
    candidate = str(source.get("LOG_PROBE_TRACE_ID", "")).strip()
    if candidate and TRACE_ID_PATTERN.fullmatch(candidate):
        return candidate
    return DEFAULT_TRACE_ID


def redact_text(text: str) -> str:
    """Redact URL credentials, Authorization values, Bearer/GitHub tokens and key-value secrets."""
    redacted = _redact_private_keys(text)
    redacted = URL_CREDENTIALS_PATTERN.sub(rf"\1{REDACTED}@", redacted)
    redacted = GITHUB_TOKEN_PATTERN.sub(REDACTED, redacted)
    redacted = AUTHORIZATION_PAIR_PATTERN.sub(_redact_authorization, redacted)
    redacted = COOKIE_HEADER_PATTERN.sub(rf"\1{REDACTED}", redacted)
    redacted = QUOTED_DOUBLE_SENSITIVE_PAIR_PATTERN.sub(rf'\1"{REDACTED}"', redacted)
    redacted = QUOTED_SINGLE_SENSITIVE_PAIR_PATTERN.sub(rf"\1'{REDACTED}'", redacted)
    redacted = BEARER_CREDENTIALS_PATTERN.sub(rf"\1{REDACTED}", redacted)
    redacted = SENSITIVE_PAIR_PATTERN.sub(rf"\1{REDACTED}", redacted)
    return redacted


def _redact_private_keys(text: str) -> str:
    """Linearly replace PEM private-key blocks while preserving following log lines."""
    output: list[str] = []
    in_block = False
    for line in text.splitlines(keepends=True):
        upper = line.upper()
        has_begin = "-----BEGIN " in upper and (
            "PRIVATE KEY-----" in upper or "PRIVATE KEY BLOCK-----" in upper
        )
        has_end = "-----END " in upper and (
            "PRIVATE KEY-----" in upper or "PRIVATE KEY BLOCK-----" in upper
        )
        if not in_block and has_begin:
            in_block = not has_end
            output.append("***" + ("\n" if line.endswith("\n") else ""))
        elif in_block:
            if has_end:
                in_block = False
        else:
            output.append(line)
    if in_block:
        output.append("[redacted-unterminated-private-key]\n")
    return "".join(output)


def _redact_authorization(match: re.Match[str]) -> str:
    """Mask the whole Authorization value (scheme, credentials, Digest params or multi-values)."""
    return f"{match.group(1)}{REDACTED}"


def _clip_string(text: str, limit: int = MAX_STRING_LENGTH) -> str:
    return text if len(text) <= limit else f"{text[:limit]}...[truncated]"


def _clean_text(text: str, limit: int = MAX_STRING_LENGTH) -> str:
    return _clip_string(redact_text(text), limit)


def _is_sensitive_key(key: str) -> bool:
    normalized = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", key).lower()
    if NON_SENSITIVE_KEY_PATTERN.fullmatch(normalized):
        return False
    compact = normalized.replace("_", "").replace("-", "")
    return any(token in compact for token in SENSITIVE_KEY_TOKENS)


def error_type_of(error: Any) -> str:
    """Derive a stable non-empty error type from an exception or error-like value."""
    if isinstance(error, BaseException):
        name = type(error).__name__
    elif isinstance(error, str):
        match = re.match(r"^([A-Za-z][A-Za-z0-9_.-]{0,63})(?::|\s|$)", error.strip())
        name = (
            match.group(1)
            if match and re.search(r"(?:error|exception)$", match.group(1), re.IGNORECASE)
            else ""
        )
    elif isinstance(error, type):
        name = error.__name__
    else:
        name = type(error).__name__ if error is not None else ""
    return _clip_string(redact_text(name or "ApplicationError"), 128)


def _error_field(error: Any) -> Any:
    if not isinstance(error, BaseException):
        return _clean_text(str(error))
    field: dict[str, Any] = {
        "name": error_type_of(error),
        "message": _clean_text(str(error)),
    }
    tb = error.__traceback__
    if tb is not None:
        formatted = "".join(traceback.format_exception(type(error), error, tb, limit=20))
        field["stack"] = _clean_text(formatted, MAX_STACK_LENGTH)
    return field


def _sanitize_value(value: Any, depth: int) -> Any:
    if value is None or isinstance(value, (bool, int, float)):  # noqa: UP038
        return value
    if isinstance(value, str):
        return _clean_text(value)
    if isinstance(value, BaseException):
        return _error_field(value)
    if depth >= MAX_FIELD_DEPTH:
        return "[depth-limit]"
    if isinstance(value, dict):
        sanitized: dict[str, Any] = {}
        for key, item in value.items():
            key_text = str(key)
            if key_text in UNSAFE_KEYS:
                continue
            safe_key = _clean_text(key_text, 128)
            if isinstance(item, bool):
                sanitized[safe_key] = item
            elif _is_sensitive_key(key_text):
                sanitized[safe_key] = REDACTED
            else:
                sanitized[safe_key] = _sanitize_value(item, depth + 1)
        return sanitized
    if isinstance(value, (list, tuple, set)):  # noqa: UP038
        total = len(value)
        items = (
            list(value[:MAX_ARRAY_LENGTH])
            if isinstance(value, list | tuple)
            else list(islice(value, MAX_ARRAY_LENGTH))
        )
        sanitized_items = [_sanitize_value(item, depth + 1) for item in items]
        if total > MAX_ARRAY_LENGTH:
            sanitized_items.append(f"...[{total} items]")
        return sanitized_items
    return _clean_text(str(value))


def _sanitize_fields(fields: dict[str, Any] | None) -> dict[str, Any]:
    if not fields:
        return {}
    sanitized = _sanitize_value(fields, 0)
    return sanitized if isinstance(sanitized, dict) else {}


def _utc_now(now: datetime | None = None) -> str:
    dt = now or datetime.now(UTC)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def build_log_record(
    level: str,
    event: str,
    msg: str,
    *,
    error: Any = None,
    fields: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Build one contract-compliant record; invalid level/event/empty msg raise."""
    normalized_level = str(level).strip().lower()
    if normalized_level not in LOG_LEVELS:
        raise LogContractError(f"invalid log level: {level!r}")
    if not isinstance(event, str) or not EVENT_NAME_PATTERN.fullmatch(event):
        raise LogContractError(f"invalid log event: {event!r}")
    message = _clean_text(str(msg).strip())
    if not message:
        raise LogContractError("log message must not be empty")

    record: dict[str, Any] = {
        "ts": _utc_now(now),
        "level": normalized_level,
        "service": resolve_log_service(),
        "trace_id": resolve_log_trace_id(),
        "event": event,
        "msg": message,
    }
    merged_fields = dict(fields or {})
    needs_error_type = normalized_level in ("error", "critical")
    if error is not None or needs_error_type:
        record["error_type"] = error_type_of(error) if error is not None else "ApplicationError"
        if error is not None:
            merged_fields["error"] = _error_field(error)
    if merged_fields:
        record["fields"] = _sanitize_fields(merged_fields)
    return record


def _fallback_record(level: str, event: str, exc: BaseException) -> dict[str, Any]:
    return {
        "ts": _utc_now(),
        "level": "error",
        "service": resolve_log_service(),
        "trace_id": resolve_log_trace_id(),
        "event": "log_contract_violation",
        "msg": _clean_text(str(exc) or type(exc).__name__),
        "error_type": error_type_of(exc),
        "fields": {
            "original_level": _clean_text(str(level), 32),
            "original_event": _clean_text(str(event), 128),
        },
    }


def _write_record(record: dict[str, Any], stream: TextIO | None = None) -> None:
    if stream is not None:
        target = stream
    elif record.get("level") in ("error", "critical"):
        target = sys.stderr
    else:
        target = sys.stdout
    target.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
    target.flush()


def emit_event(
    level: str,
    event: str,
    msg: str,
    *,
    error: Any = None,
    fields: dict[str, Any] | None = None,
    stream: TextIO | None = None,
) -> None:
    """Emit one contract record to stdout; contract failures degrade to log_contract_violation."""
    try:
        record = build_log_record(level, event, msg, error=error, fields=fields)
    except Exception as exc:  # log-contract: allow-swallow - fallback keeps logging fail-safe
        record = _fallback_record(level, event, exc)
    _write_record(record, stream)


def _normalize_event(raw: str) -> str:
    candidate = re.sub(r"[^a-z0-9_]", "_", str(raw).strip().lower()).strip("_")
    if candidate and candidate[0].isdigit():
        candidate = f"e_{candidate}"
    candidate = candidate[:64].rstrip("_")
    if len(candidate) >= 2 and EVENT_NAME_PATTERN.fullmatch(candidate):
        return candidate
    return "app_log"


class ContractLogHandler(logging.Handler):
    """Logging handler that renders standard logging records as unified contract JSON lines."""

    def __init__(self, stream: TextIO | None = None) -> None:
        super().__init__()
        self._stream = stream

    def emit(self, record: logging.LogRecord) -> None:
        try:
            level = LEVEL_NAMES.get(record.levelno)
            if level is None:
                level = (
                    "debug"
                    if record.levelno < logging.INFO
                    else "error"
                    if record.levelno >= logging.ERROR
                    else "info"
                )
            event_override = getattr(record, "event", None)
            if isinstance(event_override, str) and EVENT_NAME_PATTERN.fullmatch(event_override):
                event = event_override
            else:
                event = _normalize_event(getattr(record, "funcName", ""))
            error = None
            exc_info = record.exc_info
            if exc_info and exc_info[1] is not None:
                error = exc_info[1]
            fields = getattr(record, "fields", None)
            if fields is not None and not isinstance(fields, dict):
                fields = {"value": fields}
            output = build_log_record(level, event, record.getMessage(), error=error, fields=fields)
        except Exception as exc:  # log-contract: allow-swallow - fallback keeps logging fail-safe
            output = _fallback_record("error", "logging_emit", exc)
        try:
            _write_record(output, self._stream)
        except OSError:
            self.handleError(record)


def configure_logging(
    level: int | str = logging.INFO,
    stream: TextIO | None = None,
) -> None:
    """Install contract JSON handlers on root and common server loggers."""
    if isinstance(level, str):
        normalized = level.strip().upper()
        if normalized == "WARN":
            normalized = "WARNING"
        level = getattr(logging, normalized, logging.INFO)
    root = logging.getLogger()
    for existing in list(root.handlers):
        root.removeHandler(existing)
    root.addHandler(ContractLogHandler(stream=stream))
    root.setLevel(level)
    for logger_name in ("uvicorn", "uvicorn.error", "uvicorn.access", "werkzeug"):
        named = logging.getLogger(logger_name)
        for existing in list(named.handlers):
            named.removeHandler(existing)
        named.addHandler(ContractLogHandler(stream=stream))
        named.setLevel(level)
        named.propagate = False
