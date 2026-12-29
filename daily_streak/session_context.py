"""Authoritative Session Context and Device ID Resolver for Daily Streak Tool.

This module provides a single source of truth for discovering, validating,
persisting, restoring, and checking TikTok device identifiers across sessions.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import time
from typing import Any, Mapping

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1
CONTEXT_FILENAME = "device_context.json"
SUPPORTED_COOKIE_DEVICE_NAMES = ("device_id", "tt_device_id", "web_id", "wid")
DEVICE_ID_REGEX = re.compile(r"^\d{8,30}$")

LEGACY_ENV_VARS = ("TIKTOK_DEVICE_ID", "DAILY_STREAK_DEVICE_ID")

ERROR_UNAUTHENTICATED_SESSION = "UNAUTHENTICATED_SESSION"
ERROR_MISSING_CONTEXT_FINGERPRINT = "MISSING_CONTEXT_FINGERPRINT"
ERROR_ACCOUNT_FINGERPRINT_MISMATCH = "ACCOUNT_FINGERPRINT_MISMATCH"
ERROR_MISSING_SESSION_CONTEXT = "MISSING_SESSION_CONTEXT"


def mask_device_id(device_id: str | None) -> str:
    """Mask device ID for safe display in CLI and logs.

    Never prints full identifier. E.g. 7656371827538658836 -> 765***8836.
    """
    if not device_id:
        return "<none>"
    clean = str(device_id).strip()
    if len(clean) <= 6:
        return "***"
    return f"{clean[:3]}***{clean[-4:]}"


def validate_device_id(candidate: Any) -> str | None:
    """Validate that candidate is a plausible TikTok numeric device ID.

    Rejects:
    - None, empty, or whitespace-only strings
    - Non-numeric strings (like captcha tokens 'verify_...' from s_v_web_id)
    - Canonical conversation IDs ('0:1:...')
    - Obvious synthetic test placeholders ('0', '12345678')
    """
    if candidate is None:
        return None
    clean = str(candidate).strip()
    if not clean or not DEVICE_ID_REGEX.match(clean):
        return None
    # Reject obvious placeholders
    if set(clean) == {"0"} or clean in {"12345678", "123456789", "1234567890"}:
        return None
    return clean


def compute_account_fingerprint(session_id: str | None, uid: str | None = None) -> str:
    """Compute a non-reversible SHA-256 fingerprint for account/session binding.

    Binds persisted device context to the active authenticated cookie session,
    preventing context leakage across different TikTok account logins.
    An authenticated session MUST contain a valid sessionid or sessionid_ss.
    A uid_tt cookie alone never qualifies as an authenticated session.
    """
    if not session_id:
        return ""
    clean_sid = str(session_id).strip()
    if not clean_sid:
        return ""
    clean_uid = str(uid).strip() if uid else ""
    seed = f"daily_streak_device_context_fingerprint_v1:{clean_sid}:{clean_uid}"
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:32]


@dataclass
class DeviceContext:
    """Persisted session metadata record."""

    schema_version: int = SCHEMA_VERSION
    device_id: str = ""
    source: str = ""  # "explicit", "persisted", "cookie", "browser_session", "legacy_environment"
    account_fingerprint: str = ""
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "device_id": self.device_id,
            "source": self.source,
            "account_fingerprint": self.account_fingerprint,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DeviceContext:
        return cls(
            schema_version=int(data.get("schema_version", SCHEMA_VERSION)),
            device_id=str(data.get("device_id", "")).strip(),
            source=str(data.get("source", "")).strip(),
            account_fingerprint=str(data.get("account_fingerprint", "")).strip(),
            created_at=str(data.get("created_at", "")).strip(),
            updated_at=str(data.get("updated_at", "")).strip(),
        )


def get_device_context_path(cookie_file: str | Path) -> Path:
    """Return the context file path adjacent to the cookie jar."""
    return Path(cookie_file).resolve().parent / CONTEXT_FILENAME


def save_device_context(context: DeviceContext, context_path: Path) -> None:
    """Atomically write DeviceContext to disk with restrictive 0600 permissions.

    Writes to a temporary file in the same directory, flushes, fsyncs,
    sets 0600 permissions, atomically renames over the target path, and fsyncs
    the parent directory where supported.
    """
    context_path = Path(context_path).resolve()
    parent_dir = context_path.parent

    # 1. Directory creation & permission verification
    is_new_dir = not parent_dir.exists()
    try:
        parent_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError as exc:
        raise RuntimeError(f"Failed to create directory {parent_dir}: {exc}") from exc

    try:
        dir_stat = parent_dir.stat()
        # Verify ownership: only adjust permissions if owned by current user
        if hasattr(os, "getuid") and dir_stat.st_uid == os.getuid():
            # If newly created, or if it is a dedicated session directory
            # (e.g. named 'session' or '.session'), ensure restrictive 0700 permissions.
            # Do NOT blindly chmod shared directories like '/tmp' or user root.
            if is_new_dir or parent_dir.name in ("session", ".session"):
                try:
                    os.chmod(parent_dir, 0o700)
                except OSError:
                    pass
    except OSError:
        pass

    temp_path = parent_dir / f".{context_path.name}.tmp.{os.getpid()}_{time.time_ns()}"
    content = json.dumps(context.to_dict(), indent=2) + "\n"

    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
        mode = 0o600
        fd = os.open(temp_path, flags, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())

        try:
            os.chmod(temp_path, 0o600)
        except OSError:
            pass

        # Atomic rename: preserves existing context if write/fsync failed prior to this
        os.replace(temp_path, context_path)

        # Crash durability: fsync parent directory where supported
        try:
            dir_fd = os.open(parent_dir, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except (OSError, AttributeError):
            pass
    except Exception as exc:
        if temp_path.exists():
            try:
                temp_path.unlink()
            except OSError:
                pass
        raise RuntimeError(f"Failed to atomically persist device context to {context_path}: {exc}") from exc


def load_device_context(
    context_path: Path,
    expected_fingerprint: str | None = None,
) -> tuple[DeviceContext | None, str | None]:
    """Load and validate persisted DeviceContext from disk.

    Returns:
        (DeviceContext, None) on success.
        (None, error_reason) on failure or validation mismatch.
    """
    if not context_path.exists():
        return None, "Device context file does not exist"

    try:
        data = json.loads(context_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return None, f"Malformed JSON in device context file: {exc}"
    except Exception as exc:
        return None, f"Failed to read device context file: {exc}"

    if not isinstance(data, dict):
        return None, "Device context file must contain a JSON object"

    schema = data.get("schema_version")
    if schema != SCHEMA_VERSION:
        return None, f"Unsupported schema_version: {schema} (expected {SCHEMA_VERSION})"

    candidate_id = validate_device_id(data.get("device_id"))
    if not candidate_id:
        return None, "Device context contains missing or invalid device_id"

    ctx = DeviceContext.from_dict(data)
    ctx.device_id = candidate_id

    # Enforce strict account fingerprint binding:
    # 1. A missing stored fingerprint must always reject persisted-context restoration
    if not ctx.account_fingerprint or not ctx.account_fingerprint.strip():
        return None, (
            f"{ERROR_MISSING_CONTEXT_FINGERPRINT}: Persisted device context has no account fingerprint binding"
        )

    # 2. When verifying against a session: an empty expected fingerprint must reject restoration
    if expected_fingerprint is not None:
        clean_expected_fp = str(expected_fingerprint).strip()
        if not clean_expected_fp:
            return None, (
                f"{ERROR_UNAUTHENTICATED_SESSION}: Cannot restore persisted device context "
                "without an active authenticated session fingerprint"
            )

        # 3. A fingerprint mismatch must always reject restoration
        if ctx.account_fingerprint.strip() != clean_expected_fp:
            bound_str = ctx.account_fingerprint.strip()[:8]
            curr_str = clean_expected_fp[:8]
            return None, (
                f"{ERROR_ACCOUNT_FINGERPRINT_MISMATCH}: Account fingerprint mismatch: "
                f"Context bound to {bound_str}..., current session is {curr_str}..."
            )

    return ctx, None


def extract_cookies_and_identity(cookie_file: str | Path) -> dict[str, Any]:
    """Parse cookie jar and extract cookies map, sessionid, uid, and account fingerprint."""
    cookie_path = Path(cookie_file).resolve()
    result: dict[str, Any] = {
        "exists": cookie_path.exists(),
        "path": cookie_path,
        "cookies": {},
        "session_id": None,
        "uid": None,
        "account_fingerprint": "",
        "cookie_device_id": None,
        "error": None,
    }
    if not cookie_path.exists():
        result["error"] = f"Cookie file not found: {cookie_path}"
        return result

    try:
        content = cookie_path.read_text(encoding="utf-8")
        data = json.loads(content)
    except Exception as exc:
        result["error"] = f"Failed to parse cookie file: {exc}"
        return result

    cookies_map: dict[str, str] = {}
    top_level_did = None

    if isinstance(data, list):
        for item in data:
            if isinstance(item, dict) and "name" in item and "value" in item:
                cookies_map[str(item["name"])] = str(item["value"])
    elif isinstance(data, dict):
        if "cookies" in data and isinstance(data["cookies"], list):
            for item in data["cookies"]:
                if isinstance(item, dict) and "name" in item and "value" in item:
                    cookies_map[str(item["name"])] = str(item["value"])
        for k, v in data.items():
            if isinstance(v, str):
                cookies_map[k] = v
        for key in ("device_id", "web_id", "user_unique_id"):
            if key in data and isinstance(data[key], (str, int)):
                top_level_did = validate_device_id(data[key])
                if top_level_did:
                    break

    result["cookies"] = cookies_map
    session_id = cookies_map.get("sessionid") or cookies_map.get("sessionid_ss")
    uid = cookies_map.get("uid_tt") or cookies_map.get("user_id") or cookies_map.get("uid")

    clean_session_id = str(session_id).strip() if session_id and str(session_id).strip() else None
    clean_uid = str(uid).strip() if uid and str(uid).strip() else None
    is_authenticated = clean_session_id is not None

    result["session_id"] = clean_session_id
    result["uid"] = clean_uid
    result["is_authenticated"] = is_authenticated
    result["account_fingerprint"] = compute_account_fingerprint(clean_session_id, clean_uid)

    did = top_level_did
    if not did:
        for cname in SUPPORTED_COOKIE_DEVICE_NAMES:
            val = cookies_map.get(cname)
            candidate = validate_device_id(val)
            if candidate:
                did = candidate
                break
    result["cookie_device_id"] = did
    return result


def inspect_browser_metadata(
    cookie_file: str | Path,
    *,
    expected_session_id: str | None = None,
    expected_fingerprint: str | None = None,
) -> tuple[str | None, str | None]:
    """Inspect browser session metadata or storageState files in the cookie directory.

    Enforces account association:
    - Never inspects or accepts browser-derived device IDs when expected_session_id is missing.
    - When metadata includes cookies, compares metadata session identity against the expected session.
    - If metadata has no verifiable session identity, returns None (directory adjacency alone is never trusted).
    """
    if not expected_session_id or not str(expected_session_id).strip():
        return None, f"{ERROR_UNAUTHENTICATED_SESSION}: Browser metadata discovery requires an authenticated session"

    clean_expected_sid = str(expected_session_id).strip()
    cookie_dir = Path(cookie_file).resolve().parent
    metadata_candidates = (
        cookie_dir / "session_metadata.json",
        cookie_dir / ".session_metadata.json",
        cookie_dir / "storageState.json",
    )

    for meta_path in metadata_candidates:
        if not meta_path.exists():
            continue
        try:
            data = json.loads(meta_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                continue

            # Check if this metadata file contains a verifiable session identity
            meta_sid = None
            meta_uid = None

            # 1. Playwright storageState format: cookies array
            cookies_list = data.get("cookies")
            if isinstance(cookies_list, list):
                for c in cookies_list:
                    if isinstance(c, dict) and "name" in c and "value" in c:
                        cname = str(c["name"])
                        cval = str(c["value"]).strip()
                        if cname in ("sessionid", "sessionid_ss") and not meta_sid:
                            meta_sid = cval
                        elif cname in ("uid_tt", "user_id", "uid") and not meta_uid:
                            meta_uid = cval

            # 2. Key-value session metadata format
            if not meta_sid:
                for k in ("session_id", "sessionid", "sessionid_ss"):
                    if k in data and isinstance(data[k], str) and data[k].strip():
                        meta_sid = data[k].strip()
                        break
            if not meta_uid:
                for k in ("uid_tt", "user_id", "uid"):
                    if k in data and isinstance(data[k], (str, int)) and str(data[k]).strip():
                        meta_uid = str(data[k]).strip()
                        break

            # 3. Verify session association
            if not meta_sid:
                # Metadata has NO verifiable session identity!
                # Directory adjacency alone is never trusted as proof of account association.
                continue

            if meta_sid != clean_expected_sid:
                # Session mismatch! Metadata belongs to another account.
                continue

            if expected_fingerprint:
                meta_fp = compute_account_fingerprint(meta_sid, meta_uid)
                if meta_fp and meta_fp != expected_fingerprint:
                    continue

            # 4. Association verified! Extract device ID
            # Top-level keys
            for key in ("device_id", "web_id", "wid"):
                val = validate_device_id(data.get(key))
                if val:
                    return val, None

            # Origins localStorage (Playwright storageState)
            origins = data.get("origins", [])
            if isinstance(origins, list):
                for origin in origins:
                    if isinstance(origin, dict) and "localStorage" in origin:
                        for item in origin.get("localStorage", []):
                            if isinstance(item, dict) and item.get("name") in ("device_id", "web_id", "wid"):
                                val = validate_device_id(item.get("value"))
                                if val:
                                    return val, None
        except Exception:
            continue

    return None, "No verified browser metadata associated with current session"


@dataclass
class SessionContextResolution:
    """Comprehensive result of session context and device ID resolution."""

    device_id: str | None
    source: str | None  # "explicit", "persisted", "cookie", "browser_session", "legacy_environment"
    account_fingerprint: str
    context_path: Path
    cookie_file: Path
    is_authenticated: bool = False
    persisted_context: DeviceContext | None = None
    persisted_valid: bool = False
    persisted_error: str | None = None
    sources_checked: list[str] = field(default_factory=list)
    error: str | None = None

    @property
    def is_valid(self) -> bool:
        return self.device_id is not None and len(self.device_id) > 0


def resolve_session_context(
    cookie_file: str | Path,
    *,
    explicit_device_id: str | None = None,
    config: Mapping[str, Any] | None = None,
    allow_legacy_env: bool = True,
    auto_persist: bool = False,
) -> SessionContextResolution:
    """Resolve TikTok device_id in deterministic precedence order.

    Precedence order:
    1. Explicit device ID supplied by current caller (or config override).
    2. Persisted device context associated with the current account/session.
    3. Verified device ID fields in the cookie jar.
    4. Verified browser/session metadata matching current authenticated session.
    5. Legacy TIKTOK_DEVICE_ID environment variable (for initial migration only).

    If no valid source exists, returns device_id=None with clear error.
    """
    cookie_path = Path(cookie_file).resolve()
    context_path = get_device_context_path(cookie_path)
    sources_checked: list[str] = []

    if not cookie_path.exists():
        return SessionContextResolution(
            device_id=None,
            source=None,
            account_fingerprint="",
            context_path=context_path,
            cookie_file=cookie_path,
            sources_checked=sources_checked,
            error=f"Cookie file not found at {cookie_path}",
        )

    cookie_info = extract_cookies_and_identity(cookie_path)
    account_fp = cookie_info["account_fingerprint"]
    session_id = cookie_info["session_id"]
    is_authenticated = cookie_info.get("is_authenticated", False)

    # 1. Explicit device ID
    sources_checked.append("explicit")
    candidate_explicit = None
    if explicit_device_id:
        candidate_explicit = validate_device_id(explicit_device_id)
    elif config:
        cfg_did = config.get("device_id")
        if not cfg_did and isinstance(config.get("tiktok"), Mapping):
            cfg_did = config["tiktok"].get("device_id")
        candidate_explicit = validate_device_id(cfg_did)

    if candidate_explicit:
        res = SessionContextResolution(
            device_id=candidate_explicit,
            source="explicit",
            account_fingerprint=account_fp,
            context_path=context_path,
            cookie_file=cookie_path,
            is_authenticated=is_authenticated,
            sources_checked=sources_checked,
        )
        if auto_persist and is_authenticated and account_fp:
            now_iso = datetime.now(timezone.utc).isoformat()
            ctx = DeviceContext(
                device_id=candidate_explicit,
                source="explicit",
                account_fingerprint=account_fp,
                created_at=now_iso,
                updated_at=now_iso,
            )
            try:
                save_device_context(ctx, context_path)
                res.persisted_context = ctx
                res.persisted_valid = True
            except Exception as exc:
                logger.warning("Failed to auto-persist explicit device context: %s", exc)
        return res

    # Enforce authentication requirement before evaluating lower precedence sources
    if not is_authenticated:
        # Check persisted context to record the specific rejection reason
        _, persisted_err = load_device_context(context_path, expected_fingerprint=account_fp)
        sources_checked.extend(["persisted_context", "cookie_jar", "browser_session_metadata"])
        error_msg = (
            f"{ERROR_UNAUTHENTICATED_SESSION}: Missing authenticated session tokens in {cookie_path}. "
            "Expected 'sessionid' or 'sessionid_ss'."
        )
        return SessionContextResolution(
            device_id=None,
            source=None,
            account_fingerprint="",
            context_path=context_path,
            cookie_file=cookie_path,
            persisted_error=persisted_err,
            sources_checked=sources_checked,
            error=error_msg,
        )

    # 2. Persisted context associated with current account/session
    sources_checked.append("persisted_context")
    persisted_ctx, persisted_err = load_device_context(context_path, expected_fingerprint=account_fp)
    if persisted_ctx:
        return SessionContextResolution(
            device_id=persisted_ctx.device_id,
            source="persisted",
            account_fingerprint=account_fp,
            context_path=context_path,
            cookie_file=cookie_path,
            is_authenticated=True,
            persisted_context=persisted_ctx,
            persisted_valid=True,
            sources_checked=sources_checked,
        )

    # 3. Verified cookie jar fields
    sources_checked.append("cookie_jar")
    candidate_cookie = cookie_info.get("cookie_device_id")
    if candidate_cookie:
        res = SessionContextResolution(
            device_id=candidate_cookie,
            source="cookie",
            account_fingerprint=account_fp,
            context_path=context_path,
            cookie_file=cookie_path,
            is_authenticated=True,
            persisted_error=persisted_err,
            sources_checked=sources_checked,
        )
        if auto_persist and account_fp:
            now_iso = datetime.now(timezone.utc).isoformat()
            ctx = DeviceContext(
                device_id=candidate_cookie,
                source="cookie",
                account_fingerprint=account_fp,
                created_at=now_iso,
                updated_at=now_iso,
            )
            try:
                save_device_context(ctx, context_path)
                res.persisted_context = ctx
                res.persisted_valid = True
            except Exception as exc:
                logger.warning("Failed to auto-persist cookie device context: %s", exc)
        return res

    # 4. Browser / session metadata (verified for current authenticated session)
    sources_checked.append("browser_session_metadata")
    candidate_browser, _ = inspect_browser_metadata(
        cookie_path,
        expected_session_id=session_id,
        expected_fingerprint=account_fp,
    )
    if candidate_browser:
        res = SessionContextResolution(
            device_id=candidate_browser,
            source="browser_session",
            account_fingerprint=account_fp,
            context_path=context_path,
            cookie_file=cookie_path,
            is_authenticated=True,
            persisted_error=persisted_err,
            sources_checked=sources_checked,
        )
        if auto_persist and account_fp:
            now_iso = datetime.now(timezone.utc).isoformat()
            ctx = DeviceContext(
                device_id=candidate_browser,
                source="browser_session",
                account_fingerprint=account_fp,
                created_at=now_iso,
                updated_at=now_iso,
            )
            try:
                save_device_context(ctx, context_path)
                res.persisted_context = ctx
                res.persisted_valid = True
            except Exception as exc:
                logger.warning("Failed to auto-persist browser device context: %s", exc)
        return res

    # 5. Legacy environment variables (migration and bootstrap only)
    sources_checked.append("legacy_environment")
    if allow_legacy_env:
        for env_var in LEGACY_ENV_VARS:
            val = os.environ.get(env_var)
            candidate_env = validate_device_id(val)
            if candidate_env:
                res = SessionContextResolution(
                    device_id=candidate_env,
                    source="legacy_environment",
                    account_fingerprint=account_fp,
                    context_path=context_path,
                    cookie_file=cookie_path,
                    is_authenticated=True,
                    persisted_error=persisted_err,
                    sources_checked=sources_checked,
                )
                if auto_persist and account_fp:
                    now_iso = datetime.now(timezone.utc).isoformat()
                    ctx = DeviceContext(
                        device_id=candidate_env,
                        source="legacy_environment",
                        account_fingerprint=account_fp,
                        created_at=now_iso,
                        updated_at=now_iso,
                    )
                    try:
                        save_device_context(ctx, context_path)
                        res.persisted_context = ctx
                        res.persisted_valid = True
                    except Exception as exc:
                        logger.warning("Failed to auto-persist legacy env device context: %s", exc)
                return res

    # None resolved
    error_msg = (
        f"{ERROR_MISSING_SESSION_CONTEXT}: Missing required 'device_id' in session context or arguments. "
        f"Checked sources: {', '.join(sources_checked)}. "
        "Run 'streak session recover-device' to discover and persist device_id."
    )
    return SessionContextResolution(
        device_id=None,
        source=None,
        account_fingerprint=account_fp,
        context_path=context_path,
        cookie_file=cookie_path,
        is_authenticated=True,
        persisted_error=persisted_err,
        sources_checked=sources_checked,
        error=error_msg,
    )
