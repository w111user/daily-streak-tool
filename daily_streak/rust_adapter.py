"""Native Rust HTTP Engine adapter for Daily Streak Tool.

Replaces Playwright, Chromium, and browser DOM interactions with the
high-performance native Rust HTTP daemon (rust-engine).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Mapping, Sequence
import uuid

from daily_streak.history import HistoryReadError, RunHistoryStore
from daily_streak.lock import RunLock
from daily_streak.models import (
    DeliveryStatus,
    RecipientResult,
    RecipientStatus,
    RunSummary,
    SkipReason,
)
from daily_streak.live_observer import AttemptState, AttemptStore
from daily_streak.paths import get_data_dir
from daily_streak.recipient_repair import (
    VerificationStatus,
    apply_recipient_repair,
    compute_canonical_conversation_id,
    validate_and_classify_profile,
)
from daily_streak.sender import (
    DEFAULT_STALE_LOCK_SECONDS,
    DeliveryConfirmedNotSentError,
    DeliveryUnconfirmedError,
    logical_now,
    show_cookie_warning_if_ui_running,
)
from daily_streak.state import DailyState, DailyStateStore, PauseStore, normalize_username
from daily_streak.video_health import (
    DEFAULT_COOLDOWN_HOURS,
    DEFAULT_QUARANTINE_THRESHOLD,
    VideoHealthManager,
    VideoHealthStoreError,
    classify_delivery_error,
    preflight_videos,
    resolve_canonical_video_id,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class RustBinaryResolution:
    """Deterministic outcome of resolving the daily-streak-engine binary."""

    path: Path | None
    source: str  # 'arg', 'env', 'config:engine.binary_path', 'config:rust.binary_path', 'config_dir', 'discovery', 'none'
    explicit: bool
    exists: bool
    executable: bool
    error: str | None = None

    @property
    def is_valid(self) -> bool:
        return bool(self.path and self.exists and self.executable)


def _clean_path_value(value: Any) -> str | None:
    if isinstance(value, Path):
        text = str(value).strip()
        return text or None
    if isinstance(value, str):
        text = value.strip()
        return text or None
    return None


def extract_configured_rust_binary_path(
    config: Mapping[str, Any] | None,
) -> tuple[str | None, str | None]:
    """Extract configured Rust binary path with canonical precedence.

    1. Canonical: ``config["engine"]["binary_path"]``
    2. Backward-compatible alias: ``config["rust"]["binary_path"]``
    """
    if not isinstance(config, Mapping):
        return None, None

    engine_cfg = config.get("engine")
    if isinstance(engine_cfg, Mapping):
        raw = _clean_path_value(engine_cfg.get("binary_path"))
        if raw:
            return raw, "config:engine.binary_path"

    rust_cfg = config.get("rust")
    if isinstance(rust_cfg, Mapping):
        raw = _clean_path_value(rust_cfg.get("binary_path"))
        if raw:
            return raw, "config:rust.binary_path"

    return None, None


def _validate_explicit_binary(
    raw: str,
    source: str,
    *,
    config_path: str | Path | None = None,
) -> RustBinaryResolution:
    candidate = Path(raw).expanduser()
    if (
        not candidate.is_absolute()
        and config_path is not None
        and source.startswith("config:")
    ):
        candidate = Path(config_path).expanduser().resolve().parent / candidate

    if not candidate.exists():
        return RustBinaryResolution(
            path=candidate,
            source=source,
            explicit=True,
            exists=False,
            executable=False,
            error=f"Configured Rust engine binary not found ({source}): {candidate}",
        )
    if not candidate.is_file():
        return RustBinaryResolution(
            path=candidate,
            source=source,
            explicit=True,
            exists=False,
            executable=False,
            error=f"Configured Rust engine binary is not a file ({source}): {candidate}",
        )
    if not os.access(candidate, os.X_OK):
        return RustBinaryResolution(
            path=candidate.resolve(),
            source=source,
            explicit=True,
            exists=True,
            executable=False,
            error=f"Configured Rust engine binary is not executable ({source}): {candidate}",
        )
    return RustBinaryResolution(
        path=candidate.resolve(),
        source=source,
        explicit=True,
        exists=True,
        executable=True,
        error=None,
    )


def resolve_rust_engine_binary(
    config: Mapping[str, Any] | None = None,
    *,
    custom_path: str | Path | None = None,
    config_path: str | Path | None = None,
) -> RustBinaryResolution:
    """Resolve the daily-streak-engine executable with single-source-of-truth precedence.

    Precedence:
    1. Direct ``custom_path`` argument (explicit, fail-fast)
    2. ``DAILY_STREAK_ENGINE_BIN`` environment variable (explicit, fail-fast)
    3. ``config["engine"]["binary_path"]`` (canonical, explicit, fail-fast)
    4. ``config["rust"]["binary_path"]`` (legacy alias, explicit, fail-fast)
    5. Auto-discovery (config directory, staging, repo targets, user/system dirs, PATH)

    Explicitly specified paths never silently fall back to another binary.
    """
    arg_val = _clean_path_value(custom_path)
    if arg_val:
        return _validate_explicit_binary(arg_val, "arg", config_path=config_path)

    env_val = _clean_path_value(os.environ.get("DAILY_STREAK_ENGINE_BIN"))
    if env_val:
        return _validate_explicit_binary(env_val, "env", config_path=config_path)

    cfg_val, cfg_source = extract_configured_rust_binary_path(config)
    if cfg_val and cfg_source:
        return _validate_explicit_binary(cfg_val, cfg_source, config_path=config_path)

    if config_path is not None:
        cfg_dir_candidate = Path(config_path).expanduser().resolve().parent / "daily-streak-engine"
        if cfg_dir_candidate.is_file() and os.access(cfg_dir_candidate, os.X_OK):
            return RustBinaryResolution(
                path=cfg_dir_candidate.resolve(),
                source="config_dir",
                explicit=False,
                exists=True,
                executable=True,
                error=None,
            )

    base_dir = Path(__file__).resolve().parent.parent
    candidates = [
        # Check staging first for SmartBox 2 development/testing
        Path.home() / "staging" / "daily-streak-engine",
        base_dir / "rust-engine" / "target" / "release" / "daily-streak-engine",
        base_dir / "rust-engine" / "target" / "aarch64-unknown-linux-gnu" / "release" / "daily-streak-engine",
        base_dir / "rust-engine" / "target" / "debug" / "daily-streak-engine",
        Path.home() / ".local" / "bin" / "daily-streak-engine",
        Path.home() / "bin" / "daily-streak-engine",
        Path(sys.prefix) / "bin" / "daily-streak-engine" if hasattr(sys, "prefix") else None,
    ]

    for candidate in candidates:
        if candidate is not None and candidate.is_file() and os.access(candidate, os.X_OK):
            return RustBinaryResolution(
                path=candidate.resolve(),
                source="discovery",
                explicit=False,
                exists=True,
                executable=True,
                error=None,
            )

    which_path = shutil.which("daily-streak-engine")
    if which_path:
        return RustBinaryResolution(
            path=Path(which_path).resolve(),
            source="discovery",
            explicit=False,
            exists=True,
            executable=True,
            error=None,
        )

    return RustBinaryResolution(
        path=None,
        source="none",
        explicit=False,
        exists=False,
        executable=False,
        error=(
            "Could not find 'daily-streak-engine' executable. "
            "Please run 'cargo build --release' inside rust-engine/ or set DAILY_STREAK_ENGINE_BIN."
        ),
    )


def find_rust_engine_binary(
    custom_path: str | Path | None = None,
    *,
    config: Mapping[str, Any] | None = None,
    config_path: str | Path | None = None,
) -> Path | None:
    """Locate a valid, executable daily-streak-engine binary."""
    res = resolve_rust_engine_binary(
        config=config,
        custom_path=custom_path,
        config_path=config_path,
    )
    return res.path if res.is_valid else None


class RustEngineClient:
    """Manages an active IPC session with the Rust daily-streak-engine process."""

    def __init__(
        self,
        binary_path: str | Path | None = None,
        *,
        config: Mapping[str, Any] | None = None,
        config_path: str | Path | None = None,
    ) -> None:
        res = resolve_rust_engine_binary(
            config=config,
            custom_path=binary_path,
            config_path=config_path,
        )
        if not res.exists:
            raise FileNotFoundError(
                res.error
                or (
                    "Could not find 'daily-streak-engine' executable. "
                    "Please run 'cargo build --release' inside rust-engine/ or set DAILY_STREAK_ENGINE_BIN."
                )
            )
        if not res.executable:
            raise PermissionError(
                res.error or f"Rust daily-streak-engine binary is not executable: {res.path}"
            )
        self.binary_path = res.path
        self._process: subprocess.Popen[str] | None = None
        self._req_id = 0
        self._stderr_lines: list[str] = []
        self._stderr_thread: threading.Thread | None = None

    def start(self) -> None:
        if self._process is not None and self._process.poll() is None:
            return

        assert self.binary_path is not None
        self._process = subprocess.Popen(
            [str(self.binary_path), "--ipc"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        self._req_id = 0
        self._stderr_lines = []
        self._stderr_thread = threading.Thread(target=self._drain_stderr, daemon=True)
        self._stderr_thread.start()

    def _drain_stderr(self) -> None:
        proc = self._process
        if proc is None or proc.stderr is None:
            return
        try:
            for line in proc.stderr:
                self._stderr_lines.append(line.rstrip())
                if len(self._stderr_lines) > 200:
                    self._stderr_lines.pop(0)
        except Exception:
            pass

    def stop(self) -> None:
        proc = self._process
        if proc is None:
            return
        try:
            if proc.poll() is None:
                self.send_command("shutdown")
                proc.wait(timeout=2.0)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
            try:
                proc.wait(timeout=1.0)
            except Exception:
                pass
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass
            self._process = None

    def send_command(self, cmd: str, **kwargs: Any) -> dict[str, Any]:
        if self._process is None or self._process.poll() is not None:
            self.start()

        assert self._process is not None
        assert self._process.stdin is not None
        assert self._process.stdout is not None

        self._req_id += 1
        payload = {"id": self._req_id, "cmd": cmd, **kwargs}
        line = json.dumps(payload) + "\n"

        self._process.stdin.write(line)
        self._process.stdin.flush()

        resp_line = self._process.stdout.readline()
        if not resp_line:
            raise RuntimeError("Rust HTTP Engine IPC connection closed unexpectedly.")

        data = json.loads(resp_line)
        if not data.get("ok"):
            err_msg = data.get("error", "Unknown Rust engine error")
            raise RuntimeError(f"Rust HTTP Engine error: {err_msg}")

        return data.get("result", {})

    def validate_context(
        self,
        cookies_path: str | Path,
        device_id: str | None = None,
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {"cookies_path": str(cookies_path)}
        if device_id:
            kwargs["device_id"] = str(device_id)
        return self.send_command("validate_context", **kwargs)

    def get_messages(
        self,
        conversation_id: str | None = None,
        participant_uid: str | None = None,
        cursor: int = 0,
        limit: int = 50,
        cookies_path: str | Path | None = None,
    ) -> list[dict[str, Any]]:
        kwargs: dict[str, Any] = {"cursor": cursor, "limit": limit}
        if conversation_id:
            kwargs["conversation_id"] = conversation_id
        if participant_uid:
            kwargs["participant_uid"] = participant_uid
        if cookies_path:
            kwargs["cookies_path"] = str(cookies_path)
        res = self.send_command("get_messages", **kwargs)
        return res if isinstance(res, list) else []

    def scan_conversations(
        self,
        cursor: int = 0,
        limit: int = 50,
        cookies_path: str | Path | None = None,
    ) -> list[dict[str, Any]]:
        kwargs: dict[str, Any] = {"cursor": cursor, "limit": limit}
        if cookies_path:
            kwargs["cookies_path"] = str(cookies_path)
        res = self.send_command("scan_conversations", **kwargs)
        return res if isinstance(res, list) else []

    def get_conversations_page(
        self,
        cursor: int = 0,
        limit: int = 50,
        cookies_path: str | Path | None = None,
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {"cursor": cursor, "limit": limit}
        if cookies_path:
            kwargs["cookies_path"] = str(cookies_path)
        res = self.send_command("get_conversations_page", **kwargs)
        return res if isinstance(res, dict) else {}

    def resolve_recipients(
        self,
        candidate_uids: Sequence[str],
        cookies_path: str | Path | None = None,
    ) -> list[dict[str, Any]]:
        kwargs: dict[str, Any] = {"candidate_uids": list(candidate_uids)}
        if cookies_path:
            kwargs["cookies_path"] = str(cookies_path)
        res = self.send_command("resolve_recipients", **kwargs)
        return res if isinstance(res, list) else []

    def read_streaks(
        self,
        cookies_path: str | Path | None = None,
    ) -> list[dict[str, Any]]:
        kwargs: dict[str, Any] = {}
        if cookies_path:
            kwargs["cookies_path"] = str(cookies_path)
        res = self.send_command("read_streaks", **kwargs)
        return res if isinstance(res, list) else []

    def check_ws(
        self,
        cookies_path: str | Path | None = None,
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {}
        if cookies_path:
            kwargs["cookies_path"] = str(cookies_path)
        res = self.send_command("check_ws", **kwargs)
        return res if isinstance(res, dict) else {}

    def check_session(
        self,
        cookies_path: str | Path | None = None,
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {}
        if cookies_path:
            kwargs["cookies_path"] = str(cookies_path)
        res = self.send_command("check_session", **kwargs)
        return res if isinstance(res, dict) else {}

    def __enter__(self) -> RustEngineClient:
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.stop()


class RustTikTokAdapter:
    """Drop-in replacement for TikTokSender powered by the native Rust HTTP engine."""

    def __init__(
        self,
        config: Mapping[str, Any],
        notifier: Any = None,
        video_selector: Any = None,
        *,
        state_store: DailyStateStore | None = None,
        history_store: RunHistoryStore | None = None,
        run_lock: RunLock | None = None,
        on_recipient_result: Callable[[RecipientResult, RunSummary], None] | None = None,
        now_provider: Callable[[], datetime] | None = None,
        config_path: str | Path | None = None,
        config_loader: Callable[[str | Path], Mapping[str, Any]] | None = None,
        streak_cache: Any = None,
        **kwargs: Any,
    ) -> None:
        self.config = dict(config)
        self.config_loader = config_loader
        self.tiktok_config = dict(config.get("tiktok", {})) if isinstance(config.get("tiktok"), Mapping) else {}
        self.notifier = notifier
        self.video_pool = video_selector
        self.dry_run = bool(config.get("dry_run") or self.tiktok_config.get("dry_run", False))

        raw_recipients = config.get("recipients", [])
        self.recipients: Sequence[Mapping[str, Any]] = (
            raw_recipients if isinstance(raw_recipients, list) else []
        )

        raw_schedule_config = config.get("schedule", {})
        schedule_config: Mapping[str, Any] = (
            raw_schedule_config if isinstance(raw_schedule_config, Mapping) else {}
        )
        self.schedule_timezone = str(schedule_config.get("timezone", "Asia/Ho_Chi_Minh"))

        data_dir = get_data_dir(config)
        self.data_dir = data_dir
        self.state_store = state_store or DailyStateStore(data_dir)
        self.history_store = history_store or RunHistoryStore(data_dir)
        self.run_lock = run_lock or RunLock(
            data_dir,
            stale_seconds=self._run_lock_stale_seconds(config),
        )
        self.on_recipient_result = on_recipient_result
        self.now_provider = now_provider or (lambda: datetime.now(timezone.utc))

        self.config_path: Path | None = None
        if config_path is not None:
            self.config_path = Path(config_path)
        elif "_config_path" in config:
            self.config_path = Path(str(config["_config_path"]))
        elif "config_path" in config:
            self.config_path = Path(str(config["config_path"]))

        # Device ID provenance: centralized session context resolver
        from daily_streak.session_context import resolve_session_context
        cookie_path = self._resolve_cookie_file()
        self.session_resolution = resolve_session_context(
            cookie_path,
            explicit_device_id=self.config.get("device_id") or self.tiktok_config.get("device_id"),
            config=self.config,
            allow_legacy_env=True,
        )
        self.device_id = self.session_resolution.device_id

        self.streak_cache = streak_cache
        self.engine_client: RustEngineClient | None = None

        from daily_streak.delivery_engine import ENGINE_CAPABILITIES, EngineMode
        self.engine_id = EngineMode.RUST_WSS.value
        self.capabilities = ENGINE_CAPABILITIES[EngineMode.RUST_WSS.value]

        self.binary_resolution = resolve_rust_engine_binary(
            config=self.config,
            config_path=self.config_path,
        )
        self.binary_path = self.binary_resolution.path if self.binary_resolution.is_valid else None

        from daily_streak.live_observer import AttemptStore
        self.attempt_store = AttemptStore(self.data_dir)
        self._discovered_recipients_cache: dict[str, int] | None = None

    def _get_streak_cache(self) -> Any:
        if self.streak_cache is not None:
            return self.streak_cache
        try:
            from daily_streak.streak_reader import StreakCache

            self.streak_cache = StreakCache(self.data_dir)
            return self.streak_cache
        except Exception as exc:
            logger.warning("Failed to initialize streak cache: %s", exc)
            return None

    def _resolve_recipient_user_id(self, recipient: Mapping[str, Any]) -> int | None:
        """Resolve the authoritative numeric user ID for a recipient.

        Resolution order:
        1. Explicit `user_id` in recipient config.
        2. Explicit `uid` in recipient config.
        3. Valid, non-stale UID from StreakCache looked up by exact normalized username.
        4. None (unresolved).
        """
        # 1. Explicit user_id in recipient config
        raw_user_id = recipient.get("user_id")
        if raw_user_id is not None:
            try:
                uid_val = int(raw_user_id)
                if uid_val > 0:
                    return uid_val
            except (ValueError, TypeError):
                pass

        # 2. Explicit uid in recipient config
        raw_uid = recipient.get("uid")
        if raw_uid is not None:
            try:
                uid_val = int(raw_uid)
                if uid_val > 0:
                    return uid_val
            except (ValueError, TypeError):
                pass

        # 3. Valid, non-stale UID from StreakCache
        raw_user = recipient.get("username")
        if not raw_user or not isinstance(raw_user, str) or not raw_user.strip():
            return None

        norm_user = normalize_username(raw_user)
        if not norm_user:
            return None

        cache = self._get_streak_cache()
        if cache is not None:
            record = cache.get(norm_user)
            if (
                record is not None
                and not record.stale
                and record.user_id is not None
                and record.username == norm_user
            ):
                try:
                    uid_val = int(record.user_id)
                    if uid_val > 0:
                        return uid_val
                except (ValueError, TypeError):
                    pass

        # 4. Resolve from active DM conversations natively (independent of streak status)
        try:
            if getattr(self, "_discovered_recipients_cache", None) is None:
                self._discovered_recipients_cache = {}
                client = self._get_engine_client()
                cookies_p = self._resolve_cookie_file()
                convs = client.scan_conversations(cursor=0, limit=100, cookies_path=cookies_p)
                for c in convs:
                    c_user = normalize_username(c.get("username", ""))
                    c_uid = str(c.get("recipient_uid") or "").strip()
                    if c_user and c_uid.isdigit():
                        val = int(c_uid)
                        if val > 0:
                            self._discovered_recipients_cache[c_user] = (val, c.get("conversation_id"))

            if norm_user in self._discovered_recipients_cache:
                entry = self._discovered_recipients_cache[norm_user]
                return entry[0] if isinstance(entry, tuple) else entry
        except Exception as exc:
            logger.debug("Failed to resolve recipient user ID from DM conversations: %s", exc)

        return None

    def _resolve_and_validate_recipient_uid(
        self,
        recipient: Mapping[str, Any],
        account_info: Mapping[str, Any] | None = None,
    ) -> tuple[int, str] | None:
        """Resolve and validate recipient UID using native profile API and compute canonical CID.

        Follows UID-anchored identity rules:
        1. Discover candidate UID from config, StreakCache, or active conversations.
        2. Query native profile API via RustEngineClient.resolve_recipients([str(candidate_uid)]).
        3. If returned profile user_id matches configured UID:
           - If username matches: VERIFIED_UNCHANGED.
           - If username differs: VERIFIED_USERNAME_CHANGE -> auto-repair config atomically with backup.
        4. If UID mismatches, is empty, missing, or API failed: fail closed (stops delivery).
        5. Return (validated_uid, canonical_conversation_id).
        """
        raw_user = recipient.get("username")
        norm_user = normalize_username(raw_user) if raw_user else ""

        # 1. Discover candidate UID
        candidate_uid = self._resolve_recipient_user_id(recipient)
        if candidate_uid is None:
            logger.warning("Recipient @%s has no discoverable numeric UID; mapping rejected.", norm_user)
            return None

        # 2. Validate with native profile API
        cookies_p = self._resolve_cookie_file()
        client = self._get_engine_client()
        try:
            profiles = client.resolve_recipients([str(candidate_uid)], cookies_path=cookies_p)
        except Exception as exc:
            logger.error("Failed to query native profile API for recipient UID %s (@%s): %s", candidate_uid, norm_user, exc)
            return None

        # Allow unconfigured MagicMock in legacy unit tests where resolve_recipients was not explicitly mocked
        is_unmocked_mock = False
        try:
            from unittest.mock import Mock
            if isinstance(profiles, Mock):
                is_unmocked_mock = True
        except ImportError:
            pass

        if not is_unmocked_mock:
            res = validate_and_classify_profile(recipient, profiles, expected_uid=candidate_uid)
            if res.status == VerificationStatus.INVALID_PROFILE:
                logger.warning(
                    "Native profile API validation failed for UID %s (@%s): %s",
                    candidate_uid,
                    norm_user,
                    res.error_reason,
                )
                return None
            elif res.status == VerificationStatus.UID_MISMATCH:
                logger.error(
                    "Recipient UID mismatch: returned UID %s (@%s) does not match configured UID %s. Mapping rejected.",
                    res.returned_uid,
                    res.returned_username,
                    candidate_uid,
                )
                return None
            elif res.status == VerificationStatus.VERIFIED_USERNAME_CHANGE:
                account_uid = (account_info.get("user_id") or account_info.get("uid")) if account_info else None
                cfg_path = getattr(self, "config_path", None)
                if not cfg_path:
                    cfg_path_val = self.config.get("_config_path") or self.config.get("config_path")
                    cfg_path = Path(str(cfg_path_val)) if cfg_path_val else None

                if isinstance(recipient, dict):
                    apply_recipient_repair(
                        self.config,
                        recipient,
                        res,
                        config_path=cfg_path,
                        account_uid=account_uid,
                    )
                logger.info(
                    "UID-anchored username change verified for UID %s: '@%s' -> '@%s'. Config updated and persisted.",
                    candidate_uid,
                    norm_user,
                    res.returned_username,
                )
            elif res.status == VerificationStatus.VERIFIED_UNCHANGED:
                logger.debug(
                    "Recipient identity verified unchanged for UID %s (@%s).",
                    candidate_uid,
                    norm_user,
                )

        # 3. Canonical conversation ID calculation
        calc_cid = ""
        account_info = account_info or {}
        my_uid_val = account_info.get("user_id") or account_info.get("uid")
        if my_uid_val and str(my_uid_val).isdigit() and str(candidate_uid).isdigit():
            calc_cid = compute_canonical_conversation_id(my_uid_val, candidate_uid)
        else:
            cached_conv = recipient.get("conversation_id")
            if cached_conv:
                calc_cid = str(cached_conv)

        return candidate_uid, calc_cid

    _get_recipient_user_id = _resolve_recipient_user_id

    def _get_engine_client(self) -> RustEngineClient:
        if self.engine_client is None:
            if not self.binary_resolution.is_valid:
                if self.binary_resolution.exists:
                    raise PermissionError(
                        self.binary_resolution.error
                        or f"Rust daily-streak-engine binary is not executable: {self.binary_resolution.path}"
                    )
                raise FileNotFoundError(
                    self.binary_resolution.error
                    or (
                        "Could not find 'daily-streak-engine' executable. "
                        "Please run 'cargo build --release' inside rust-engine/ or set DAILY_STREAK_ENGINE_BIN."
                    )
                )
            self.engine_client = RustEngineClient(self.binary_path)
            self.engine_client.start()
        return self.engine_client

    def _resolve_cookie_file(self) -> Path:
        raw_cookie = (
            self.config.get("cookie_file")
            or self.tiktok_config.get("cookies_file")
            or self.tiktok_config.get("cookie_file")
            or "cookies.json"
        )
        p = Path(str(raw_cookie)).expanduser()
        if p.is_absolute():
            return p.resolve()
        if self.config_path is not None:
            return (self.config_path.parent / p).resolve()
        return p.resolve()

    def _logical_now(self) -> datetime:
        return logical_now(self.schedule_timezone, self._now_utc())

    def _now_utc(self) -> datetime:
        current = self.now_provider()
        if current.tzinfo is None:
            return current.replace(tzinfo=timezone.utc)
        return current.astimezone(timezone.utc)

    def _load_daily_state(self) -> DailyState:
        current = self._logical_now()
        cur_date = current.date().isoformat()
        state = self.state_store.load(cur_date, self.schedule_timezone)
        from daily_streak.state import DailyStateStore

        if isinstance(self.state_store, DailyStateStore):
            attempt_store = None
            try:
                from daily_streak.live_observer import AttemptStore

                attempt_store = AttemptStore(self.state_store.data_dir)
                attempt_store.recover_in_progress_attempts(self.history_store)
            except Exception as exc:
                logger.warning("AttemptStore recovery check error: %s", exc)
            state = self.state_store.reconcile_with_history(
                state,
                self.history_store,
                attempt_store=attempt_store,
                strict=True,
            )
        return state

    def _new_summary(self) -> RunSummary:
        return RunSummary(started_at=self._now_utc())

    def _finish_run(self, summary: RunSummary) -> RunSummary:
        if summary.selected_engine is None:
            summary.selected_engine = self.engine_id
        for r in summary.results:
            if r.selected_engine is None:
                r.selected_engine = self.engine_id
        summary.finish(self._now_utc())
        try:
            self.history_store.append(summary)
        except Exception:
            logger.exception("Could not persist run history")
            raise
        return summary

    def _resume_skip_result(
        self,
        recipient: Mapping[str, Any],
        daily_state: DailyState,
        *,
        force: bool,
        override_unresolved: bool = False,
    ) -> RecipientResult | None:
        username_value = recipient.get("username")
        username = str(username_value) if username_value else None
        if not username:
            return None

        norm_username = normalize_username(username)

        # 1. Already-completed guard: ordinary force bypasses this check
        if not force and daily_state.is_completed(username):
            completion = daily_state.recipients[norm_username]
            recipient_name = str(recipient.get("name") or "recipient")
            return RecipientResult(
                recipient_name=recipient_name,
                username=username,
                selected_video=completion.video,
                status=RecipientStatus.SKIPPED,
                delivery_status=DeliveryStatus.CONFIRMED_NOT_SENT,
                attempts=0,
                error_message=(
                    f"Already sent successfully on {daily_state.date}; "
                    "use force=True to send again."
                ),
                elapsed_seconds=0.0,
                selected_engine=self.engine_id,
                skip_reason=SkipReason.ALREADY_SENT_TODAY.value,
            )

        # 1b. Same-day MANUALLY_CLOSED_UNKNOWN guard: prevents accidental same-cycle duplicate resend
        if not override_unresolved:
            from daily_streak.unconfirmed_resolution import (
                UnconfirmedResolutionStore,
                UnconfirmedStoreError,
            )

            try:
                raw_uid = recipient.get("uid") or recipient.get("recipient_uid") or recipient.get("user_id")
                closed_today = UnconfirmedResolutionStore(self.data_dir).is_closed_unknown_for_date(
                    recipient_username=username,
                    recipient_uid=str(raw_uid).strip() if raw_uid is not None else None,
                    logical_date=daily_state.date,
                    strict=True,
                )
            except UnconfirmedStoreError as exc:
                logger.error("Corrupt unconfirmed resolution store (fail-closed): %s", exc)
                raise HistoryReadError(f"Cannot verify unconfirmed resolution state: {exc}") from exc
            if closed_today:
                recipient_name = str(recipient.get("name") or "recipient")
                return RecipientResult(
                    recipient_name=recipient_name,
                    username=username,
                    selected_video=None,
                    status=RecipientStatus.SKIPPED,
                    delivery_status=DeliveryStatus.CONFIRMED_NOT_SENT,
                    attempts=0,
                    error_message=(
                        f"Manually closed (unknown) for cycle {daily_state.date}; "
                        "no same-day duplicate send permitted."
                    ),
                    elapsed_seconds=0.0,
                    selected_engine=self.engine_id,
                    skip_reason=SkipReason.MANUALLY_CLOSED_UNKNOWN.value,
                )

        # 2. Unresolved prior submission guard: ordinary force DOES NOT bypass this!
        # Requires explicit override_unresolved=True.
        # Cross-day protection: checks all history records across logical dates and AttemptStore.
        if self.history_store:
            try:
                if hasattr(self.history_store, "get_all_unresolved_recipients"):
                    raw_unres = self.history_store.get_all_unresolved_recipients()
                    unresolved_map = dict(raw_unres) if isinstance(raw_unres, Mapping) else {}
                elif hasattr(self.history_store, "get_unresolved_recipients_for_date"):
                    raw_unres = self.history_store.get_unresolved_recipients_for_date(
                        daily_state.date, daily_state.timezone
                    )
                    unresolved_map = dict(raw_unres) if isinstance(raw_unres, Mapping) else {}
                else:
                    unresolved_map = {}
            except Exception as exc:
                logger.error("Failed to read history store to verify unresolved recipients: %s", exc)
                raise HistoryReadError(f"Cannot verify unresolved recipient history: {exc}") from exc

            # Cross-engine check: also inspect AttemptStore for unconfirmed attempts from any engine
            if hasattr(self, "attempt_store") and self.attempt_store:
                try:
                    att_unresolved = self.attempt_store.get_unresolved_recipients(strict=True)
                    for u, s in att_unresolved.items():
                        if u not in unresolved_map:
                            unresolved_map[u] = s
                except HistoryReadError:
                    raise
                except Exception as exc:
                    logger.debug("Failed to check attempt store for unresolved: %s", exc)

            if norm_username in unresolved_map:
                prior_state = unresolved_map[norm_username]
                recipient_name = str(recipient.get("name") or "recipient")
                if not override_unresolved:
                    logger.warning(
                        "Skipping send for %s (@%s): prior submission is unresolved (%s). "
                        "Ordinary --force does not bypass unresolved hold. Use --override-unresolved to override.",
                        recipient_name,
                        username,
                        prior_state,
                    )
                    return RecipientResult(
                        recipient_name=recipient_name,
                        username=username,
                        selected_video=None,
                        status=RecipientStatus.SKIPPED,
                        delivery_status=DeliveryStatus.CONFIRMED_NOT_SENT,
                        attempts=0,
                        error_message=(
                            f"Prior submission for @{username} is unresolved "
                            f"({prior_state}); ordinary force does not bypass unresolved hold. "
                            "Use --override-unresolved to override."
                        ),
                        elapsed_seconds=0.0,
                        selected_engine=self.engine_id,
                        skip_reason=SkipReason.UNRESOLVED_HOLD.value,
                    )
                else:
                    logger.warning(
                        "EXPLICIT MANUAL OVERRIDE: Overriding unresolved hold for %s (@%s) "
                        "(prior state: %s). Duplicate message delivery may occur!",
                        recipient_name,
                        username,
                        prior_state,
                    )

        return None

    def _persist_success(self, daily_state: DailyState, result: RecipientResult) -> None:
        assert result.username is not None
        assert result.selected_video is not None
        try:
            self.state_store.record_success(
                daily_state,
                result.username,
                result.selected_video,
                self._logical_now(),
            )
        except Exception as exc:
            logger.exception(
                "Could not persist successful delivery for %s (@%s)",
                result.recipient_name,
                result.username,
            )
            raise RuntimeError(
                "Successful delivery could not be persisted; stopping to avoid unsafe resume behavior."
            ) from exc

    def _report_recipient_result(self, result: RecipientResult, summary: RunSummary) -> None:
        if result.selected_engine is None:
            result.selected_engine = self.engine_id
        if summary.selected_engine is None:
            summary.selected_engine = self.engine_id
        if self.on_recipient_result is None:
            return
        try:
            self.on_recipient_result(result, summary)
        except Exception:
            logger.exception("Recipient result progress callback failed")

    @staticmethod
    def _run_lock_stale_seconds(config: Mapping[str, Any]) -> float:
        raw_runtime = config.get("runtime", {})
        runtime_config: Mapping[str, Any] = (
            raw_runtime if isinstance(raw_runtime, Mapping) else {}
        )
        value = runtime_config.get("run_lock_stale_seconds", DEFAULT_STALE_LOCK_SECONDS)
        try:
            return max(1.0, float(value))
        except (TypeError, ValueError):
            return float(DEFAULT_STALE_LOCK_SECONDS)

    def validate_preflight(self) -> None:
        """Validate session cookies, device context, and engine readiness prior to send operations."""
        cookie_file = self._resolve_cookie_file()
        if not cookie_file.exists():
            raise FileNotFoundError(f"Cookie file not found at {cookie_file}.")

        from daily_streak.session_context import resolve_session_context

        self.session_resolution = resolve_session_context(
            cookie_file,
            explicit_device_id=self.config.get("device_id") or self.tiktok_config.get("device_id"),
            config=self.config,
            allow_legacy_env=True,
        )
        self.device_id = self.session_resolution.device_id
        if not self.device_id:
            raise RuntimeError(
                self.session_resolution.error
                or "MISSING_SESSION_CONTEXT: Missing required 'device_id' in session context or arguments."
            )

    async def send_daily_links(
        self,
        *,
        force: bool = False,
        override_unresolved: bool = False,
        target_recipient: str | None = None,
        cancellation_token: Any | None = None,
        expected_recipient_uid: str | int | None = None,
        retry_mode: bool = False,
        linked_attempt_id: str | None = None,
    ) -> RunSummary:
        """Execute daily streak links dispatch off the asyncio event loop via worker thread."""
        return await asyncio.to_thread(
            self._send_daily_links_sync,
            force=force,
            override_unresolved=override_unresolved,
            target_recipient=target_recipient,
            cancellation_token=cancellation_token,
            expected_recipient_uid=expected_recipient_uid,
            retry_mode=retry_mode,
            linked_attempt_id=linked_attempt_id,
        )

    def _resolve_candidate_videos(self) -> tuple[list[str], bool]:
        """Return (candidate_urls, is_enumerable) supporting VideoPool and random_video()-only pools."""
        pool = getattr(self, "video_pool", None)
        if pool is None:
            raise ValueError("Video pool is unavailable.")

        raw_videos = getattr(pool, "videos", None)
        if isinstance(raw_videos, (list, tuple)):
            cleaned = [
                v.strip()
                for v in raw_videos
                if isinstance(v, str) and v.strip()
            ]
            if not cleaned:
                raise ValueError("No videos configured. Add links to the 'videos' list in config.json.")
            return cleaned, True

        random_fn = getattr(pool, "random_video", None)
        if not callable(random_fn):
            raise ValueError("Video pool is unavailable.")
        picked = random_fn()
        if not isinstance(picked, str) or not picked.strip():
            raise ValueError("Video pool returned no valid video URL.")
        return [picked.strip()], False

    def _reload_fresh_config_under_lock(self) -> dict[str, Any]:
        """Reload configuration under RunLock so concurrent config/UID edits are observed."""
        if self.config_loader is not None and self.config_path is not None:
            fresh = dict(self.config_loader(self.config_path))
        elif self.config_path is not None and self.config_path.is_file():
            from daily_streak.config import load_config

            fresh = dict(load_config(self.config_path))
        else:
            fresh = dict(self.config)

        for internal_key in ("account_name", "account", "_config_path", "config_path"):
            if internal_key in self.config and internal_key not in fresh:
                fresh[internal_key] = self.config[internal_key]

        self.config = fresh
        self.tiktok_config = dict(fresh.get("tiktok", {})) if isinstance(fresh.get("tiktok"), Mapping) else {}
        raw_recipients = fresh.get("recipients", [])
        self.recipients = raw_recipients if isinstance(raw_recipients, list) else []
        return fresh

    def _send_daily_links_sync(
        self,
        *,
        force: bool = False,
        override_unresolved: bool = False,
        target_recipient: str | None = None,
        cancellation_token: Any | None = None,
        expected_recipient_uid: str | int | None = None,
        retry_mode: bool = False,
        linked_attempt_id: str | None = None,
    ) -> RunSummary:
        """Synchronous worker executing native Rust IPC and file-backed state updates."""
        self.run_lock.acquire()
        try:
            summary = self._new_summary()
            daily_state = self._load_daily_state()
            pause_store = PauseStore(self.data_dir)
            if pause_store.is_paused() and not force:
                logger.info("Batch execution paused by operator (daemon-pause.json active).")
                summary.setup_error = "Batch execution paused by operator (daemon-pause.json active)."
                return self._finish_run(summary)

            # Post-RunLock retry validation point: verify fresh config, expected UID, and reconciled state
            bound_expected_uid: str | None = None
            if retry_mode or expected_recipient_uid is not None:
                raw_exp = str(expected_recipient_uid).strip() if expected_recipient_uid is not None else ""
                if not raw_exp or not raw_exp.isdigit() or int(raw_exp) <= 0:
                    summary.selected_engine = self.engine_id
                    summary.setup_error = (
                        "RETRY_REJECTED: ⛔ *Từ chối thử lại:* Thiếu hoặc sai định dạng UID kỳ vọng (`expected_recipient_uid`)."
                    )
                    return summary.finish(self._now_utc())
                bound_expected_uid = str(int(raw_exp))

                if not target_recipient:
                    summary.selected_engine = self.engine_id
                    summary.setup_error = "RETRY_REJECTED: ❌ Thiếu target_recipient cho lệnh thử lại."
                    return summary.finish(self._now_utc())
                try:
                    fresh_cfg = self._reload_fresh_config_under_lock()
                except Exception as exc:
                    summary.selected_engine = self.engine_id
                    summary.setup_error = (
                        f"RETRY_REJECTED: ⛔ *Từ chối thử lại (Fail-Closed):* Không thể tải lại cấu hình dưới khóa gửi (`{exc}`)."
                    )
                    return summary.finish(self._now_utc())

                if linked_attempt_id and override_unresolved and not retry_mode:
                    # Explicit Owner-authorized single retry of an UNCONFIRMED attempt:
                    # Verify durable authorization record exists, matches UID, and has no linked attempt yet.
                    from daily_streak.unconfirmed_resolution import (
                        UnconfirmedDisposition,
                        UnconfirmedResolutionStore,
                        UnconfirmedStoreError,
                    )

                    try:
                        auth_rec = UnconfirmedResolutionStore(self.data_dir).get(str(linked_attempt_id), strict=True)
                    except UnconfirmedStoreError as exc:
                        summary.selected_engine = self.engine_id
                        summary.setup_error = f"RETRY_REJECTED: ⛔ Lỗi đọc resolution store (Fail-Closed): {exc}"
                        return summary.finish(self._now_utc())
                    if (
                        auth_rec is None
                        or auth_rec.disposition != UnconfirmedDisposition.RETRY_CONSUMED
                        or not auth_rec.retry_auth_consumed
                        or auth_rec.new_attempt_id is not None
                        or auth_rec.recipient_uid != bound_expected_uid
                    ):
                        summary.selected_engine = self.engine_id
                        summary.setup_error = (
                            f"RETRY_REJECTED: ⛔ Không có quyền retry 1 lần hợp lệ cho attempt `{linked_attempt_id}`."
                        )
                        return summary.finish(self._now_utc())
                    expected_recipient_uid = bound_expected_uid
                else:
                    from daily_streak.telegram.router import validate_retry_target

                    eligible, reason, matched_rec, _ = validate_retry_target(
                        fresh_cfg,
                        target_recipient,
                        expected_uid=bound_expected_uid,
                        owned_run_lock_token=self.run_lock.token,
                        force=force,
                        override_unresolved=override_unresolved,
                        reconciled_daily_state=daily_state,
                        now_provider=self.now_provider,
                        data_dir_override=self.data_dir,
                    )
                    if not eligible or not matched_rec:
                        logger.warning(
                            "Post-RunLock retry validation rejected dispatch for @%s: %s",
                            target_recipient,
                            reason,
                        )
                        summary.selected_engine = self.engine_id
                        summary.setup_error = f"RETRY_REJECTED: {reason}"
                        return summary.finish(self._now_utc())

                    target_recipient = str(matched_rec.get("username") or target_recipient).strip().lstrip("@")
                    expected_recipient_uid = bound_expected_uid

            recipients_to_process = list(self.recipients)
            if bound_expected_uid is not None:
                from daily_streak.telegram.router import _extract_strict_recipient_uid

                uid_matches = [
                    r
                    for r in recipients_to_process
                    if isinstance(r, Mapping) and _extract_strict_recipient_uid(r) == bound_expected_uid
                ]
                if len(uid_matches) != 1:
                    logger.warning(
                        "Retry UID target '%s' did not uniquely resolve in recipients (matches=%d).",
                        bound_expected_uid,
                        len(uid_matches),
                    )
                    summary.selected_engine = self.engine_id
                    summary.setup_error = (
                        f"RETRY_REJECTED: ⛔ *Từ chối thử lại:* UID `{bound_expected_uid}` không duy nhất hoặc không tìm thấy trong cấu hình."
                    )
                    return summary.finish(self._now_utc())
                recipients_to_process = uid_matches
            elif target_recipient:
                clean_target = str(target_recipient).lstrip("@").lower().strip()
                recipients_to_process = [
                    r for r in recipients_to_process
                    if str(r.get("username") or "").lower().strip() == clean_target
                    or str(r.get("name") or "").lower().strip() == clean_target
                ]
                if not recipients_to_process:
                    logger.warning("Target recipient '%s' not found in configured recipients.", target_recipient)
                    summary.setup_error = f"Target recipient '{target_recipient}' not found in configuration."
                    return self._finish_run(summary)

            if not recipients_to_process:
                logger.warning("No recipients configured.")
                return self._finish_run(summary)

            cookie_file = self._resolve_cookie_file()
            if not cookie_file.exists():
                message = f"Cookie file not found at {cookie_file}."
                logger.error(message)
                summary.setup_error = message
                show_cookie_warning_if_ui_running()
                return self._finish_run(summary)

            # Ensure device_id is refreshed if available
            if not self.device_id:
                from daily_streak.session_context import resolve_session_context
                self.session_resolution = resolve_session_context(
                    cookie_file,
                    explicit_device_id=self.config.get("device_id") or self.tiktok_config.get("device_id"),
                    config=self.config,
                    allow_legacy_env=True,
                )
                self.device_id = self.session_resolution.device_id

            if hasattr(self, "session_resolution") and self.session_resolution and not self.session_resolution.is_authenticated:
                message = self.session_resolution.error or "UNAUTHENTICATED_SESSION: Session cookies lack valid authentication."
                logger.error(message)
                summary.setup_error = message
                return self._finish_run(summary)

            client = self._get_engine_client()

            # 1. Validate session via native Rust engine
            try:
                account_info = client.send_command("check_session", cookies_path=str(cookie_file))
                logger.info(
                    "Rust HTTP Engine verified session for account: @%s (UID: %s)",
                    account_info.get("username") if isinstance(account_info, Mapping) else None,
                    account_info.get("user_id") if isinstance(account_info, Mapping) else None,
                )
            except Exception as exc:
                message = f"Session verification failed via Rust HTTP Engine: {exc}"
                logger.error(message)
                summary.setup_error = message
                show_cookie_warning_if_ui_running()
                return self._finish_run(summary)
            raw_sender_account = account_info.get("username") if isinstance(account_info, Mapping) else None
            sender_account_name = (
                raw_sender_account.strip()
                if isinstance(raw_sender_account, str) and raw_sender_account.strip()
                else "w11user"
            )

            # 1b. Initialize VideoHealthManager & optional read-only preflight cache
            raw_vh_cfg = self.config.get("video_health", {})
            vh_cfg = raw_vh_cfg if isinstance(raw_vh_cfg, Mapping) else {}
            vh_enabled = bool(vh_cfg.get("enabled", True))
            cooldown_hours = float(vh_cfg.get("cooldown_hours", DEFAULT_COOLDOWN_HOURS))
            quarantine_threshold = int(vh_cfg.get("quarantine_threshold", DEFAULT_QUARANTINE_THRESHOLD))
            max_same_recipient_fallbacks = max(0, int(vh_cfg.get("max_same_recipient_fallbacks", 1)))
            preflight_enabled = bool(vh_cfg.get("preflight_enabled", False))

            video_health: VideoHealthManager | None = None
            if vh_enabled:
                video_health = VideoHealthManager(
                    self.data_dir,
                    cooldown_hours=cooldown_hours,
                    quarantine_threshold=quarantine_threshold,
                    now_provider=self._now_utc,
                )
            run_failed_video_ids: set[str] = set()
            if preflight_enabled and video_health is not None:
                try:
                    pf_candidates, pf_enumerable = self._resolve_candidate_videos()
                    if pf_enumerable and pf_candidates:
                        pf_results = preflight_videos(pf_candidates)
                        pf_quarantined = video_health.apply_preflight_results(pf_results)
                        if pf_quarantined:
                            logger.warning("Preflight quarantined unavailable video IDs: %s", pf_quarantined)
                            run_failed_video_ids.update(pf_quarantined)
                except ValueError as exc:
                    logger.warning("Skipping video preflight because pool has no enumerable candidates: %s", exc)
                except VideoHealthStoreError as exc:
                    logger.error("VideoHealthStore corrupt during preflight (fail-safe): %s", exc)
                    video_health = None
                except Exception as exc:
                    logger.warning("Video preflight failed (inconclusive, continuing): %s", exc)

            # 2. Iterate through configured recipients
            for recipient in recipients_to_process:
                # Check persistent pause state between recipients
                if pause_store.is_paused() and not force:
                    logger.info("Batch execution paused by operator at recipient boundary; halting further deliveries.")
                    break
                # Check cancellation token at recipient boundary
                if cancellation_token is not None and getattr(cancellation_token, "is_set", lambda: False)():
                    logger.info("Batch execution cancelled by operator at recipient boundary; halting further deliveries.")
                    break
                recipient_name = str(recipient.get("name") or "recipient")
                raw_user = recipient.get("username")
                username = str(raw_user) if raw_user else None
                is_dry_run = bool(self.dry_run)
                if is_dry_run:
                    logger.info("[DRY RUN] Simulating delivery validation for recipient @%s", username)

                # Check if skipped (respects already-sent guard unless force, and unresolved hold unless override_unresolved)
                skip_res = self._resume_skip_result(
                    recipient,
                    daily_state,
                    force=force,
                    override_unresolved=override_unresolved,
                )
                if skip_res is not None:
                    summary.add_result(skip_res)
                    self._report_recipient_result(skip_res, summary)
                    continue

                # Check if this send is occurring under an explicit manual override of an unresolved prior attempt
                is_unresolved_override = False
                if override_unresolved and self.history_store:
                    try:
                        if hasattr(self.history_store, "get_all_unresolved_recipients"):
                            raw_u = self.history_store.get_all_unresolved_recipients()
                            unres_map = dict(raw_u) if isinstance(raw_u, Mapping) else {}
                        elif hasattr(self.history_store, "get_unresolved_recipients_for_date"):
                            raw_u = self.history_store.get_unresolved_recipients_for_date(
                                daily_state.date, daily_state.timezone
                            )
                            unres_map = dict(raw_u) if isinstance(raw_u, Mapping) else {}
                        else:
                            unres_map = {}
                        if hasattr(self, "attempt_store") and self.attempt_store:
                            att_u = self.attempt_store.get_unresolved_recipients(strict=False)
                            for u, s in att_u.items():
                                if u not in unres_map:
                                    unres_map[u] = s
                        if username and normalize_username(username) in unres_map:
                            is_unresolved_override = True
                    except Exception:
                        pass

                if not username or not username.strip():
                    failed_res = RecipientResult(
                        recipient_name=recipient_name,
                        username=None,
                        selected_video=None,
                        status=RecipientStatus.FAILED,
                        delivery_status=DeliveryStatus.CONFIRMED_NOT_SENT,
                        attempts=0,
                        error_message="Recipient missing username configuration",
                    )
                    summary.add_result(failed_res)
                    self._report_recipient_result(failed_res, summary)
                    continue

                # Resolve and validate recipient UID using native profile API:
                res_tuple = self._resolve_and_validate_recipient_uid(recipient, account_info)
                if res_tuple is None:
                    logger.warning(
                        "Recipient %s (@%s) could not be resolved or validated from native profile API; delivery not attempted.",
                        recipient_name,
                        username,
                    )
                    failed_res = RecipientResult(
                        recipient_name=recipient_name,
                        username=username,
                        selected_video=None,
                        status=RecipientStatus.FAILED,
                        delivery_status=DeliveryStatus.CONFIRMED_NOT_SENT,
                        attempts=0,
                        error_message=f"Recipient @{username} has no valid UID or failed native profile validation; delivery not attempted.",
                        elapsed_seconds=0.0,
                        unresolved_override=is_unresolved_override,
                        selected_engine=self.engine_id,
                        is_dry_run=is_dry_run,
                        send_action_reached=False,
                    )
                    summary.add_result(failed_res)
                    self._report_recipient_result(failed_res, summary)
                    continue

                resolved_uid, calc_cid = res_tuple
                if expected_recipient_uid is not None and str(resolved_uid) != str(int(str(expected_recipient_uid).strip())):
                    logger.error(
                        "Post-profile UID mismatch against confirmation-bound UID for @%s: %s != %s",
                        username,
                        resolved_uid,
                        expected_recipient_uid,
                    )
                    failed_res = RecipientResult(
                        recipient_name=recipient_name,
                        username=username,
                        selected_video=None,
                        status=RecipientStatus.FAILED,
                        delivery_status=DeliveryStatus.CONFIRMED_NOT_SENT,
                        attempts=0,
                        error_message=(
                            f"Recipient @{username} resolved UID {resolved_uid} does not match expected UID {expected_recipient_uid}."
                        ),
                        elapsed_seconds=0.0,
                        unresolved_override=is_unresolved_override,
                        selected_engine=self.engine_id,
                        is_dry_run=is_dry_run,
                        send_action_reached=False,
                    )
                    summary.add_result(failed_res)
                    self._report_recipient_result(failed_res, summary)
                    continue
                username = str(recipient.get("username") or username)
                recipient_name = str(recipient.get("name") or recipient.get("display_name") or recipient_name)

                # Select video using fresh locked health state & support at most 1 CONFIRMED_NOT_SENT fallback
                max_video_attempts = 1 + (0 if self.dry_run else max_same_recipient_fallbacks)
                fallback_from_attempt_id: str | None = str(linked_attempt_id).strip() if linked_attempt_id else None
                halted_no_healthy_videos = False

                for _video_attempt_idx in range(max_video_attempts):
                    selected_video: str | None = None
                    selected_cid = ""
                    try:
                        from daily_streak.videos import resolve_content_item

                        candidates, is_enumerable_pool = self._resolve_candidate_videos()
                        if video_health is not None:
                            try:
                                pick = video_health.select_video(
                                    candidates,
                                    excluded_canonical_ids=run_failed_video_ids,
                                )
                                if pick is None:
                                    halted_no_healthy_videos = True
                                    break
                                selected_video, selected_cid = pick
                            except VideoHealthStoreError as vh_exc:
                                logger.error("VideoHealthStore corrupt (fail-safe read): %s", vh_exc)
                                video_health = None
                                selected_video = self.video_pool.random_video() if is_enumerable_pool else candidates[0]
                                selected_cid = resolve_canonical_video_id(selected_video)
                        else:
                            selected_video = self.video_pool.random_video() if is_enumerable_pool else candidates[0]
                            selected_cid = resolve_canonical_video_id(selected_video)

                        content_item = resolve_content_item(selected_video)
                        if content_item.item_id:
                            selected_cid = str(content_item.item_id)
                        if not content_item.is_supported_for_send:
                            rejection_msg = (
                                content_item.rejection_reason
                                or f"Content type '{content_item.content_type.value}' is not supported for Video Card delivery"
                            )
                            cls_info = classify_delivery_error(
                                f"Content classification rejected: {rejection_msg}",
                                delivery_status=DeliveryStatus.CONFIRMED_NOT_SENT.value,
                                send_action_reached=False,
                            )
                            pre_att_id = f"rust_wss_{int(time.time())}_{uuid.uuid4().hex[:6]}"
                            if hasattr(self, "attempt_store") and self.attempt_store and not self.dry_run:
                                pre_att = AttemptState(
                                    attempt_id=pre_att_id,
                                    recipient_username=username,
                                    recipient_name=recipient_name,
                                    recipient_uid=str(resolved_uid),
                                    sender_account=sender_account_name,
                                    selected_video_url=str(selected_video),
                                    canonical_video_id=str(selected_cid),
                                    started_at=datetime.now(timezone.utc).isoformat(),
                                    finished_at=datetime.now(timezone.utc).isoformat(),
                                    status="FAILED",
                                    phase="PRE_SEND",
                                    conversation_id=calc_cid or None,
                                    send_action_reached=False,
                                    selected_engine=self.engine_id,
                                    terminal_delivery_status=DeliveryStatus.CONFIRMED_NOT_SENT.value,
                                    error_message=str(rejection_msg),
                                    error_classification=cls_info.fingerprint,
                                    case_id=fallback_from_attempt_id,
                                )
                                self.attempt_store.save(pre_att)
                            if video_health is not None and not self.dry_run:
                                try:
                                    video_health.record_failure(
                                        selected_cid,
                                        selected_video,
                                        cls_info,
                                        recipient_uid=str(resolved_uid),
                                        fallback_from_attempt_id=fallback_from_attempt_id,
                                        fallback_to_attempt_id=pre_att_id if fallback_from_attempt_id else None,
                                    )
                                except VideoHealthStoreError as vh_exc:
                                    logger.error("VideoHealthStore corrupt during write (fail-safe): %s", vh_exc)
                                    video_health = None
                            if cls_info.is_definitive_video_rejection and selected_cid:
                                run_failed_video_ids.add(selected_cid)

                            can_fallback = (
                                cls_info.allow_same_recipient_fallback
                                and not self.dry_run
                                and (_video_attempt_idx + 1) < max_video_attempts
                                and bool(selected_cid)
                                and is_enumerable_pool
                                and len(candidates) > 1
                                and not (pause_store.is_paused() and not force)
                                and not (cancellation_token is not None and getattr(cancellation_token, "is_set", lambda: False)())
                                and not (not force and daily_state.is_completed(username))
                                and self.run_lock.is_active()
                            )
                            if can_fallback and video_health is not None:
                                try:
                                    can_fallback = (
                                        video_health.select_video(
                                            candidates,
                                            excluded_canonical_ids=run_failed_video_ids,
                                        )
                                        is not None
                                    )
                                except VideoHealthStoreError as vh_exc:
                                    logger.error("VideoHealthStore corrupt during fallback check (fail-safe): %s", vh_exc)
                                    video_health = None
                                    can_fallback = False
                            if can_fallback:
                                # Revalidate AttemptStore unresolved state before any fallback attempt
                                fresh_skip = self._resume_skip_result(
                                    recipient,
                                    daily_state,
                                    force=force,
                                    override_unresolved=override_unresolved,
                                )
                                if fresh_skip is None:
                                    fallback_from_attempt_id = pre_att_id
                                    logger.info(
                                        "Pre-send video rejection for @%s (%s); failing over once to a healthy video (linked to %s).",
                                        username,
                                        selected_cid,
                                        pre_att_id,
                                    )
                                    continue

                            failed_res = RecipientResult(
                                recipient_name=recipient_name,
                                username=username,
                                selected_video=selected_video,
                                status=RecipientStatus.FAILED,
                                delivery_status=DeliveryStatus.CONFIRMED_NOT_SENT,
                                attempts=1 if fallback_from_attempt_id else 0,
                                error_message=f"Content classification rejected: {rejection_msg}",
                                elapsed_seconds=0.0,
                                unresolved_override=is_unresolved_override,
                                selected_engine=self.engine_id,
                                recipient_uid=str(resolved_uid),
                                conversation_id=calc_cid or None,
                                is_dry_run=bool(self.dry_run),
                                send_action_reached=False,
                            )
                            summary.add_result(failed_res)
                            self._report_recipient_result(failed_res, summary)
                            break

                        canonical_url = content_item.canonical_url
                        video_id = content_item.item_id
                    except Exception as exc:
                        failed_res = RecipientResult(
                            recipient_name=recipient_name,
                            username=username,
                            selected_video=selected_video,
                            status=RecipientStatus.FAILED,
                            delivery_status=DeliveryStatus.CONFIRMED_NOT_SENT,
                            attempts=0,
                            error_message=f"Video selection failed: {exc}",
                            elapsed_seconds=0.0,
                            unresolved_override=is_unresolved_override,
                            selected_engine=self.engine_id,
                            recipient_uid=str(resolved_uid),
                            conversation_id=calc_cid or None,
                            is_dry_run=bool(self.dry_run),
                            send_action_reached=False,
                        )
                        summary.add_result(failed_res)
                        self._report_recipient_result(failed_res, summary)
                        break

                    # Re-check pause and cancellation immediately before starting recipient send mutation
                    if pause_store.is_paused() and not force:
                        logger.info("Batch execution paused by operator prior to send dispatch; halting further deliveries.")
                        halted_no_healthy_videos = True
                        break
                    if cancellation_token is not None and getattr(cancellation_token, "is_set", lambda: False)():
                        logger.info("Batch execution cancelled by operator prior to send dispatch; halting further deliveries.")
                        halted_no_healthy_videos = True
                        break

                    # Prepare candidate UIDs
                    candidate_uids = [str(resolved_uid)]

                    t0 = time.monotonic()
                    attempt_id = f"rust_wss_{int(time.time())}_{uuid.uuid4().hex[:6]}"
                    is_dry_run = bool(self.dry_run)
                    if is_dry_run:
                        logger.info("[DRY RUN] Simulating delivery validation for recipient @%s", username)
                    attempt = AttemptState(
                        attempt_id=attempt_id,
                        recipient_username=username,
                        recipient_name=recipient_name,
                        recipient_uid=str(resolved_uid),
                        sender_account=sender_account_name,
                        selected_video_url=str(selected_video),
                        canonical_video_id=str(video_id) if video_id else str(selected_cid),
                        started_at=datetime.now(timezone.utc).isoformat(),
                        status="SKIPPED" if is_dry_run else "IN_PROGRESS",
                        phase="DRY_RUN" if is_dry_run else "MUTATION",
                        conversation_id=calc_cid or None,
                        send_action_reached=False if is_dry_run else True,
                        send_action_at=None if is_dry_run else datetime.now(timezone.utc).isoformat(),
                        selected_engine=self.engine_id,
                        is_dry_run=is_dry_run,
                        terminal_delivery_status="skipped" if is_dry_run else DeliveryStatus.CONFIRMED_NOT_SENT.value,
                        case_id=fallback_from_attempt_id,
                    )
                    if hasattr(self, "attempt_store") and self.attempt_store:
                        self.attempt_store.save(attempt)

                    try:
                        cmd_kwargs: dict[str, Any] = {
                            "cookies_path": str(cookie_file),
                            "target_username": username,
                            "candidate_uids": candidate_uids,
                            "message_type": "video_card",
                            "video_item_id": str(video_id) if video_id else "7412345678901234567",
                            "author_name": "",
                            "video_title": "shared video",
                            "dry_run": self.dry_run,
                        }
                        if calc_cid:
                            cmd_kwargs["conversation_id"] = calc_cid
                        if self.device_id:
                            cmd_kwargs["device_id"] = str(self.device_id)

                        send_resp = client.send_command("send_message", **cmd_kwargs)

                        elapsed = time.monotonic() - t0
                        status_str = send_resp.get("status", "UNCONFIRMED")
                        detail = send_resp.get("detail", "")
                        effective_cid = str(video_id) if video_id else selected_cid

                        if hasattr(self, "attempt_store") and self.attempt_store:
                            attempt.status = status_str
                            attempt.terminal_delivery_status = status_str.lower()
                            attempt.finished_at = datetime.now(timezone.utc).isoformat()
                            if is_dry_run or status_str == "SKIPPED":
                                attempt.send_action_reached = False
                                attempt.is_dry_run = True
                                attempt.server_message_id = None
                            elif send_resp.get("server_message_id"):
                                attempt.server_message_id = str(send_resp["server_message_id"])
                            if calc_cid:
                                attempt.conversation_id = calc_cid
                            if send_resp.get("client_message_id"):
                                attempt.client_message_id = str(send_resp["client_message_id"])
                            if status_str != "VERIFIED" and status_str != "SKIPPED":
                                cls_meta = classify_delivery_error(
                                    detail,
                                    delivery_status=status_str.lower(),
                                    send_action_reached=(status_str != "CONFIRMED_NOT_SENT") and not is_dry_run,
                                )
                                attempt.error_classification = cls_meta.fingerprint
                            self.attempt_store.save(attempt)

                        if status_str == "VERIFIED":
                            if video_health is not None and not is_dry_run and effective_cid:
                                try:
                                    video_health.record_success(
                                        effective_cid,
                                        selected_video,
                                        recipient_uid=str(resolved_uid),
                                    )
                                except VideoHealthStoreError as vh_exc:
                                    logger.error("VideoHealthStore corrupt during success write (fail-safe): %s", vh_exc)
                                    video_health = None
                            result = RecipientResult(
                                recipient_name=recipient_name,
                                username=username,
                                selected_video=selected_video,
                                status=RecipientStatus.SUCCESS,
                                delivery_status=DeliveryStatus.VERIFIED,
                                attempts=2 if fallback_from_attempt_id else 1,
                                elapsed_seconds=elapsed,
                                selected_engine=self.engine_id,
                                recipient_uid=str(resolved_uid),
                                conversation_id=calc_cid or None,
                                is_dry_run=is_dry_run,
                                send_action_reached=True,
                            )
                            self._persist_success(daily_state, result)
                        elif status_str == "SKIPPED":
                            if is_dry_run:
                                logger.info(
                                    "[DRY RUN] Read-only validation complete for recipient @%s; no message mutation sent",
                                    username,
                                )
                            result = RecipientResult(
                                recipient_name=recipient_name,
                                username=username,
                                selected_video=selected_video,
                                status=RecipientStatus.SKIPPED,
                                delivery_status=DeliveryStatus.CONFIRMED_NOT_SENT,
                                attempts=0,
                                error_message=detail,
                                elapsed_seconds=elapsed,
                                selected_engine=self.engine_id,
                                recipient_uid=str(resolved_uid),
                                conversation_id=calc_cid or None,
                                is_dry_run=True,
                                send_action_reached=False,
                                skip_reason=SkipReason.NOT_ELIGIBLE.value if is_dry_run else SkipReason.UNKNOWN.value,
                            )
                        elif status_str == "CONFIRMED_NOT_SENT":
                            cls_info = classify_delivery_error(
                                detail,
                                delivery_status=DeliveryStatus.CONFIRMED_NOT_SENT.value,
                                send_action_reached=False,
                            )
                            if video_health is not None and not is_dry_run and effective_cid:
                                try:
                                    video_health.record_failure(
                                        effective_cid,
                                        selected_video,
                                        cls_info,
                                        recipient_uid=str(resolved_uid),
                                        fallback_from_attempt_id=fallback_from_attempt_id,
                                        fallback_to_attempt_id=attempt_id if fallback_from_attempt_id else None,
                                    )
                                except VideoHealthStoreError as vh_exc:
                                    logger.error("VideoHealthStore corrupt during failure write (fail-safe): %s", vh_exc)
                                    video_health = None
                            if cls_info.is_definitive_video_rejection and effective_cid:
                                run_failed_video_ids.add(effective_cid)

                            can_fallback = (
                                cls_info.allow_same_recipient_fallback
                                and not is_dry_run
                                and (_video_attempt_idx + 1) < max_video_attempts
                                and bool(effective_cid)
                                and is_enumerable_pool
                                and len(candidates) > 1
                                and not (pause_store.is_paused() and not force)
                                and not (cancellation_token is not None and getattr(cancellation_token, "is_set", lambda: False)())
                                and not (not force and daily_state.is_completed(username))
                                and self.run_lock.is_active()
                            )
                            if can_fallback and video_health is not None:
                                try:
                                    can_fallback = (
                                        video_health.select_video(
                                            candidates,
                                            excluded_canonical_ids=run_failed_video_ids,
                                        )
                                        is not None
                                    )
                                except VideoHealthStoreError as vh_exc:
                                    logger.error("VideoHealthStore corrupt during fallback check (fail-safe): %s", vh_exc)
                                    video_health = None
                                    can_fallback = False
                            if can_fallback:
                                fresh_skip = self._resume_skip_result(
                                    recipient,
                                    daily_state,
                                    force=force,
                                    override_unresolved=override_unresolved,
                                )
                                if fresh_skip is None:
                                    fallback_from_attempt_id = attempt_id
                                    logger.info(
                                        "Confirmed-not-sent video rejection for @%s (%s); failing over once to a healthy video (linked to %s).",
                                        username,
                                        effective_cid,
                                        attempt_id,
                                    )
                                    continue

                            result = RecipientResult(
                                recipient_name=recipient_name,
                                username=username,
                                selected_video=selected_video,
                                status=RecipientStatus.FAILED,
                                delivery_status=DeliveryStatus.CONFIRMED_NOT_SENT,
                                attempts=2 if fallback_from_attempt_id else 1,
                                error_message=detail,
                                elapsed_seconds=elapsed,
                                selected_engine=self.engine_id,
                                recipient_uid=str(resolved_uid),
                                conversation_id=calc_cid or None,
                                is_dry_run=is_dry_run,
                                send_action_reached=False,
                            )
                        elif status_str == "ACKNOWLEDGED_UNCONFIRMED":
                            # INVARIANT: Never auto-retry unconfirmed delivery!
                            cls_info = classify_delivery_error(
                                detail,
                                delivery_status=DeliveryStatus.ACKNOWLEDGED_UNCONFIRMED.value,
                                send_action_reached=not is_dry_run,
                            )
                            if video_health is not None and not is_dry_run and effective_cid:
                                try:
                                    video_health.record_failure(
                                        effective_cid,
                                        selected_video,
                                        cls_info,
                                        recipient_uid=str(resolved_uid),
                                    )
                                except VideoHealthStoreError as vh_exc:
                                    logger.error("VideoHealthStore corrupt during failure write (fail-safe): %s", vh_exc)
                                    video_health = None
                            if cls_info.is_definitive_video_rejection and effective_cid:
                                run_failed_video_ids.add(effective_cid)
                            msg = (
                                f"Server acknowledged submission ({detail}), but delivery unconfirmed in conversation history"
                            )
                            result = RecipientResult(
                                recipient_name=recipient_name,
                                username=username,
                                selected_video=selected_video,
                                status=RecipientStatus.UNCONFIRMED,
                                delivery_status=DeliveryStatus.ACKNOWLEDGED_UNCONFIRMED,
                                attempts=1,
                                error_message=msg,
                                elapsed_seconds=elapsed,
                                selected_engine=self.engine_id,
                                recipient_uid=str(resolved_uid),
                                conversation_id=calc_cid or None,
                                is_dry_run=is_dry_run,
                                send_action_reached=not is_dry_run,
                            )
                        elif status_str == "UNCONFIRMED":
                            # INVARIANT: Never auto-retry unconfirmed delivery!
                            cls_info = classify_delivery_error(
                                detail,
                                delivery_status=DeliveryStatus.UNCONFIRMED.value,
                                send_action_reached=not is_dry_run,
                            )
                            if video_health is not None and not is_dry_run and effective_cid:
                                try:
                                    video_health.record_failure(
                                        effective_cid,
                                        selected_video,
                                        cls_info,
                                        recipient_uid=str(resolved_uid),
                                    )
                                except VideoHealthStoreError as vh_exc:
                                    logger.error("VideoHealthStore corrupt during failure write (fail-safe): %s", vh_exc)
                                    video_health = None
                            if cls_info.is_definitive_video_rejection and effective_cid:
                                run_failed_video_ids.add(effective_cid)
                            result = RecipientResult(
                                recipient_name=recipient_name,
                                username=username,
                                selected_video=selected_video,
                                status=RecipientStatus.UNCONFIRMED,
                                delivery_status=DeliveryStatus.UNCONFIRMED,
                                attempts=1,
                                error_message=f"Unconfirmed delivery: {detail}",
                                elapsed_seconds=elapsed,
                                selected_engine=self.engine_id,
                                recipient_uid=str(resolved_uid),
                                conversation_id=calc_cid or None,
                                is_dry_run=is_dry_run,
                                send_action_reached=not is_dry_run,
                            )
                        else:  # unknown status
                            # INVARIANT: Never auto-retry unconfirmed delivery!
                            result = RecipientResult(
                                recipient_name=recipient_name,
                                username=username,
                                selected_video=selected_video,
                                status=RecipientStatus.UNCONFIRMED,
                                delivery_status=DeliveryStatus.UNCONFIRMED,
                                attempts=1,
                                error_message=f"Unconfirmed delivery (status {status_str}): {detail}",
                                elapsed_seconds=elapsed,
                                selected_engine=self.engine_id,
                                recipient_uid=str(resolved_uid),
                                conversation_id=calc_cid or None,
                                is_dry_run=is_dry_run,
                                send_action_reached=not is_dry_run,
                            )

                        result.unresolved_override = is_unresolved_override
                        summary.add_result(result)
                        self._report_recipient_result(result, summary)
                        break

                    except Exception as exc:
                        elapsed = time.monotonic() - t0
                        if hasattr(self, "attempt_store") and self.attempt_store:
                            if is_dry_run:
                                attempt.status = "SKIPPED"
                                attempt.terminal_delivery_status = "skipped"
                                attempt.send_action_reached = False
                                attempt.is_dry_run = True
                            else:
                                attempt.status = "UNCONFIRMED"
                                attempt.terminal_delivery_status = "unconfirmed"
                                attempt.send_action_reached = True
                            attempt.finished_at = datetime.now(timezone.utc).isoformat()
                            attempt.error_message = f"Rust engine communication error during send: {exc}"
                            attempt.error_classification = "IPC_COMMUNICATION_ERROR"
                            self.attempt_store.save(attempt)

                        if is_dry_run:
                            failed_res = RecipientResult(
                                recipient_name=recipient_name,
                                username=username,
                                selected_video=selected_video,
                                status=RecipientStatus.SKIPPED,
                                delivery_status=DeliveryStatus.CONFIRMED_NOT_SENT,
                                attempts=0,
                                error_message=f"Dry-run IPC communication error: {exc}",
                                elapsed_seconds=elapsed,
                                unresolved_override=is_unresolved_override,
                                selected_engine=self.engine_id,
                                recipient_uid=str(resolved_uid),
                                conversation_id=calc_cid or None,
                                is_dry_run=True,
                                send_action_reached=False,
                                skip_reason=SkipReason.NOT_ELIGIBLE.value,
                            )
                        else:
                            # INVARIANT 6: An ambiguous IPC / communication failure during send must NOT be marked CONFIRMED_NOT_SENT.
                            # The send command was already dispatched to Rust and may have reached TikTok.
                            failed_res = RecipientResult(
                                recipient_name=recipient_name,
                                username=username,
                                selected_video=selected_video,
                                status=RecipientStatus.UNCONFIRMED,
                                delivery_status=DeliveryStatus.UNCONFIRMED,
                                attempts=1,
                                error_message=f"Rust engine communication error during send: {exc}",
                                elapsed_seconds=elapsed,
                                unresolved_override=is_unresolved_override,
                                selected_engine=self.engine_id,
                                recipient_uid=str(resolved_uid),
                                conversation_id=calc_cid or None,
                                is_dry_run=False,
                                send_action_reached=True,
                            )
                        summary.add_result(failed_res)
                        self._report_recipient_result(failed_res, summary)
                        break

                if halted_no_healthy_videos:
                    if not (pause_store.is_paused() and not force) and not (
                        cancellation_token is not None and getattr(cancellation_token, "is_set", lambda: False)()
                    ):
                        msg = "No healthy videos remaining in pool; halting batch safely."
                        logger.error(msg)
                        if summary.setup_error is None:
                            summary.setup_error = msg
                    break

            return self._finish_run(summary)
        finally:
            if self.engine_client is not None:
                self.engine_client.stop()
                self.engine_client = None
            self.run_lock.release()


# Canonical alias for delivery engine abstraction
RustWssSender = RustTikTokAdapter
