"""Optional Textual frontend built on the shared Daily Streak Tool core."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import inspect
import logging
from pathlib import Path
import platform
import sys
from typing import Any, Awaitable, Callable, Mapping, Sequence

from daily_streak.cli import configured_videos, status_payload
from daily_streak.config import DEFAULT_CONFIG_PATH, load_config, save_config
from daily_streak.history import RunHistoryStore
from daily_streak.models import RecipientResult, RunSummary
from daily_streak.paths import get_data_dir
from daily_streak.state import normalize_username
from daily_streak.streak_reader import StreakCache, format_streak_display


logger = logging.getLogger(__name__)

RecipientAction = Callable[..., Awaitable[list[dict[str, str]]]]
TuiSenderFactory = Callable[[Mapping[str, Any], Callable[[RecipientResult, RunSummary], None]], Any]


@dataclass
class _CatalogRecipient:
    """One TUI row and its selection state in the same coherent catalog."""

    values: dict[str, Any]
    selected: bool = False


class TuiUnavailableError(RuntimeError):
    """Raised when the optional Textual dependency is not installed."""


class TuiInputError(ValueError):
    """A recoverable TUI action error that should not produce a traceback."""


def _operation_error_status(error: Exception) -> tuple[str, bool]:
    """Return the UI status and whether an operational error should be logged."""

    if isinstance(error, TuiInputError) or bool(
        getattr(error, "expected_operation_error", False)
    ):
        return str(error), False
    return f"Operation failed: {error}", True


def _default_notifier_factory(config: Mapping[str, Any]) -> Any:
    from daily_streak.notifications import Notifier

    return Notifier(config)


class TuiController:
    """Textual-free adapter state that delegates every operation to shared core.

    Browser-backed operations are imported only when scan, resolve, or send is
    requested.  The controller itself is intentionally small and testable on a
    server that does not install Textual, Playwright, or desktop packages.
    """

    def __init__(
        self,
        config_path: str | Path = DEFAULT_CONFIG_PATH,
        *,
        account_name: str | None = None,
        account_manager: Any | None = None,
        config_loader: Callable[[str | Path], dict[str, Any]] = load_config,
        config_saver: Callable[[Mapping[str, Any], str | Path], None] = save_config,
        sender_factory: TuiSenderFactory | None = None,
        scan_action: RecipientAction | None = None,
        resolve_action: RecipientAction | None = None,
        daemon_manager: Any | None = None,
        notifier_factory: Callable[[Mapping[str, Any]], Any] | None = None,
        engine_override: str | None = None,
    ) -> None:
        self.config_path = Path(config_path)
        self.config_loader = config_loader
        self.config_saver = config_saver
        self.sender_factory = sender_factory
        self.scan_action = scan_action or _scan_recipients
        self.resolve_action = resolve_action or _resolve_recipients
        self.notifier_factory = notifier_factory
        self.cli_engine_override = str(engine_override).strip().lower() if engine_override else None
        self.session_engine_override: str | None = None

        if account_manager is not None:
            self.account_manager = account_manager
        else:
            from daily_streak.accounts import AccountManager

            self.account_manager = AccountManager(
                base_dir=self.config_path.parent,
                default_config_path=self.config_path,
                config_loader=self.config_loader,
                config_saver=self.config_saver,
            )

        self.active_account_name = str(account_name).strip() if account_name else None

        if daemon_manager is not None:
            self.daemon_manager = daemon_manager
        else:
            from daily_streak.daemon import DaemonManager

            self.daemon_manager = DaemonManager(
                self.config_path,
                account_name=self.active_account_name,
                config_loader=self.config_loader,
            )
        self.config: dict[str, Any] = {}
        self._catalog: list[_CatalogRecipient] = []
        self.current_results: list[RecipientResult] = []
        self.last_summary: RunSummary | None = None
        self._progress_callback: Callable[[RecipientResult, RunSummary], None] | None = None
        self.scan_continuation_cursor: int = 0
        self.scan_completion_status: str = "IDLE"
        self.scan_pages_scanned: int = 0
        self.scan_metrics: dict[str, Any] = {}
        self.reload()

    def list_accounts(self) -> list[Any]:
        """Return discovered account instances."""
        return self.account_manager.list_accounts(include_default=False)

    def check_conflicts(self) -> list[dict[str, Any]]:
        """Return cross-account conflicts and warnings."""
        return self.account_manager.check_conflicts()

    def select_account(self, name: str) -> None:
        """Switch active account and reload configuration, catalog, and daemon manager."""
        if name in ("default", ""):
            self.active_account_name = None
            self.config_path = self.account_manager.default_config_path
            from daily_streak.daemon import DaemonManager

            self.daemon_manager = DaemonManager(
                self.config_path,
                account_name=None,
                config_loader=self.config_loader,
            )
            self.reload()
            return

        account = self.account_manager.get_account(name)
        self.active_account_name = account.name
        self.config_path = account.config_path
        from daily_streak.daemon import DaemonManager

        self.daemon_manager = DaemonManager(
            self.config_path,
            account_name=account.name,
            config_loader=self.config_loader,
        )
        self.reload()

    def daemon_status(self, account_name: str | None = None) -> dict[str, Any]:
        """Return structured daemon status from the daemon manager."""
        if account_name and account_name != self.active_account_name:
            return self.account_manager.get_status(account_name)
        return self.daemon_manager.get_status()

    def daemon_logs(self, account_name: str | None = None, max_lines: int = 100) -> list[str]:
        """Return recent bounded log lines from the daemon log file."""
        if account_name and account_name != self.active_account_name:
            return self.account_manager.read_logs(account_name, max_lines=max_lines)
        return self.daemon_manager.read_logs(max_lines=max_lines)

    def start_daemon(self, account_name: str | None = None) -> int:
        """Start the background daemon process with effective engine."""
        eff_engine = self.get_engine_mode()
        if account_name and account_name != self.active_account_name:
            return self.account_manager.start_daemon(account_name, engine_override=eff_engine)
        return self.daemon_manager.start(engine_override=eff_engine)

    def stop_daemon(self, account_name: str | None = None, timeout: float = 10.0) -> bool:
        """Stop the background daemon process gracefully."""
        if account_name and account_name != self.active_account_name:
            return self.account_manager.stop_daemon(account_name, timeout=timeout)
        return self.daemon_manager.stop(timeout=timeout)

    def reload(self) -> None:
        """Refresh configuration, dashboard state, history, and selected recipients."""

        raw_cfg = self.config_loader(self.config_path)
        self.config = dict(raw_cfg)
        if self.active_account_name and "account_name" not in self.config:
            self.config["account_name"] = self.active_account_name
        self.streak_cache = StreakCache(get_data_dir(self.config, account_name=self.active_account_name))
        # Configured recipients are the initial catalog, not merely a detached
        # selection set.  This makes their rows render before any browser scan.
        self._catalog = [
            _CatalogRecipient(values=dict(recipient), selected=True)
            for recipient in _raw_recipients(self.config)
        ]

    def dashboard(self) -> dict[str, object]:
        """Return the existing browser-free dashboard status representation."""

        return status_payload(self.config, cli_override=self.cli_engine_override)

    def history(self, limit: int = 20) -> list[dict[str, Any]]:
        """Read history through the shared durable history store."""

        return RunHistoryStore(get_data_dir(self.config, account_name=self.active_account_name)).load(limit)

    def history_rows(self, limit: int = 20) -> list[dict[str, object]]:
        """Return formatted history rows for rendering, with legacy fallback."""

        records = self.history(limit)
        rows: list[dict[str, object]] = []
        for record in records:
            timestamp = str(record.get("finished_at") or record.get("started_at") or "")
            rows.append(
                {
                    "finished": timestamp,
                    "success": int(record.get("success", 0) or 0),
                    "failed": int(record.get("failed", 0) or 0),
                    "unconfirmed": int(record.get("unconfirmed", 0) or 0),
                    "skipped": int(record.get("skipped", 0) or 0),
                }
            )
        return rows

    def get_engine_resolution(self) -> Any:
        """Return the active delivery engine resolution with provenance."""
        from daily_streak.delivery_engine import resolve_engine

        return resolve_engine(
            self.config,
            cli_override=self.cli_engine_override,
            session_override=self.session_engine_override,
        )

    def get_engine_mode(self) -> str:
        """Return the active delivery engine mode."""
        return self.get_engine_resolution().mode

    def set_session_engine_mode(self, mode: str | None) -> str:
        """Set or reset an in-memory session engine override without modifying config.json."""
        from daily_streak.delivery_engine import ENGINE_ALIASES, EngineMode

        if mode is None:
            self.session_engine_override = None
            return self.get_engine_mode()
        raw = str(mode).strip().lower()
        if raw not in ENGINE_ALIASES:
            supported = [m.value for m in EngineMode]
            raise ValueError(f"Invalid engine mode '{mode}'. Supported modes: {', '.join(supported)}")
        self.session_engine_override = ENGINE_ALIASES[raw].value
        return self.session_engine_override

    def persist_engine_mode(self, mode: str) -> str:
        """Update and save the delivery engine mode to config.json."""
        from daily_streak.delivery_engine import set_engine_mode

        resolved = set_engine_mode(self.config, mode)
        self.config_saver(self.config, self.config_path)
        self.session_engine_override = None
        self.reload()
        return resolved

    def set_engine_mode(self, mode: str) -> str:
        """Backward compatible helper to persist delivery engine mode."""
        return self.persist_engine_mode(mode)

    def videos(self) -> list[str]:
        """Return videos through the same configuration helper used by CLI."""

        return configured_videos(self.config)

    @property
    def selected_recipient_count(self) -> int:
        """Return the number of catalog recipients selected for TUI actions."""

        return len(self._selected_recipients())

    @property
    def has_selected_recipients(self) -> bool:
        """Whether a resolve or send action has a selected recipient target."""

        return bool(self._selected_recipients())

    def recipient_rows(self) -> list[dict[str, object]]:
        """Return catalog rows for rendering without exposing mutable internals."""

        rows: list[dict[str, object]] = []
        for catalog_recipient in self._catalog:
            vals = catalog_recipient.values
            username = str(vals.get("username") or "").strip()
            name = str(vals.get("name") or vals.get("display_name") or "").strip()
            uid = str(vals.get("uid") or vals.get("recipient_uid") or "").strip()

            if vals.get("profile_resolved") is True:
                profile_status = "Resolved"
            elif vals.get("profile_resolved") is False and "profile_resolved" in vals:
                profile_status = "Unresolved"
            elif name and username:
                profile_status = "Configured"
            else:
                profile_status = "Unresolved"

            record = self.streak_cache.get(username) if username else None
            streak_display = format_streak_display(record)
            rows.append(
                {
                    "key": self._recipient_key(vals),
                    "selected": catalog_recipient.selected,
                    "name": name if name else (f"@{username}" if username else "(unresolved)"),
                    "display_name": name,
                    "username": username,
                    "uid": uid,
                    "profile_resolved": bool(vals.get("profile_resolved", False)),
                    "profile_status": profile_status,
                    "streak": streak_display,
                }
            )
        return rows


    def toggle_recipient(self, key: str, persist: bool = False) -> bool:
        """Select or deselect one catalog recipient (session-only by default)."""

        for catalog_recipient in self._catalog:
            if self._recipient_key(catalog_recipient.values) == key:
                catalog_recipient.selected = not catalog_recipient.selected
                if persist:
                    self._persist_selection()
                return catalog_recipient.selected
        raise ValueError("Recipient is not present in the current TUI catalog.")

    def select_all(self, persist: bool = False) -> None:
        """Select all catalog recipients (session-only by default)."""

        for catalog_recipient in self._catalog:
            catalog_recipient.selected = True
        if persist:
            self._persist_selection()

    def deselect_all(self, persist: bool = False) -> None:
        """Deselect all catalog recipients (session-only by default)."""

        for catalog_recipient in self._catalog:
            catalog_recipient.selected = False
        if persist:
            self._persist_selection()

    def save_selection(self) -> dict[str, Any]:
        """Save currently selected recipients to config.json after creating a timestamped backup."""
        from datetime import datetime, timezone
        import shutil

        backup_path = None
        if self.config_path.exists():
            timestamp_str = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
            backup_path = self.config_path.with_name(f"{self.config_path.name}.bak.{timestamp_str}")
            shutil.copy2(self.config_path, backup_path)

        self._persist_selection()
        return {
            "backup_path": str(backup_path) if backup_path else "",
            "saved_count": len(self.config.get("recipients", [])),
        }

    def get_unresolved_holds(self) -> dict[str, str]:
        """Return dict of username -> status for any unresolved delivery holds."""
        data_dir = get_data_dir(self.config, account_name=self.active_account_name)
        unresolved: dict[str, str] = {}
        try:
            from daily_streak.history import RunHistoryStore
            unresolved.update(RunHistoryStore(data_dir).get_all_unresolved_recipients())
        except Exception:
            pass
        try:
            from daily_streak.live_observer import AttemptStore
            unresolved.update(AttemptStore(data_dir).get_unresolved_recipients())
        except Exception:
            pass
        return unresolved

    async def scan(
        self,
        on_progress: Callable[[dict[str, Any]], None] | None = None,
        reset: bool = False,
    ) -> list[dict[str, object]]:
        """Scan DM conversations in a temporary shared browser or native Rust session."""
        eff_engine = self.get_engine_mode()
        if eff_engine == "rust_wss":
            from daily_streak.recipients import scan_native_direct_message_recipients
            cfg = self._config_with_effective_engine()
            cursor = 0 if reset else self.scan_continuation_cursor
            existing = [c.values for c in self._catalog] if not reset else None
            result = await asyncio.to_thread(
                scan_native_direct_message_recipients,
                cfg,
                cursor=cursor,
                existing_recipients=existing,
                on_progress=on_progress,
                return_metadata=True,
            )
            if isinstance(result, dict):
                discovered = result.get("recipients", [])
                self.scan_completion_status = str(result.get("status") or "COMPLETE")
                self.scan_continuation_cursor = int(result.get("last_cursor", 0) or 0)
                if reset:
                    self.scan_pages_scanned = int(result.get("pages_scanned", 0) or 0)
                else:
                    self.scan_pages_scanned += int(result.get("pages_scanned", 0) or 0)
                self.scan_metrics = result
            else:
                discovered = result
                self.scan_completion_status = "COMPLETE"
                self.scan_continuation_cursor = 0
            self._merge_recipients(discovered)
            return self.recipient_rows()
        discovered = await self.scan_action(self._config_with_effective_engine())
        self._merge_recipients(discovered)
        return self.recipient_rows()

    async def resolve(self) -> list[dict[str, object]]:
        """Resolve selected display names in a temporary shared browser or native Rust session."""
        eff_engine = self.get_engine_mode()
        selected = self._selected_recipients()
        if not selected:
            raise TuiInputError("Select at least one recipient before resolving usernames.")
        if eff_engine == "rust_wss":
            from daily_streak.recipients import resolve_native_recipients
            candidate_uids = [
                str(r.get("uid") or "").strip()
                for r in selected
                if str(r.get("uid") or "").strip().isdigit()
            ]
            if not candidate_uids:
                raise TuiInputError("Selected recipients do not have numeric UIDs to resolve.")
            cfg = self._config_with_effective_engine()
            resolved = await asyncio.to_thread(resolve_native_recipients, candidate_uids, cfg)
            self._merge_recipients(resolved)
            return self.recipient_rows()
        resolved = await self.resolve_action(
            self._config_with_selected_recipients(),
            _recipient_strings(selected),
        )
        self._merge_recipients(resolved)
        return self.recipient_rows()

    async def refresh_streaks(self) -> list[dict[str, object]]:
        """Refresh streak statuses for selected recipients via TikTok API / Android."""

        from daily_streak.android_streak_reader import AdbError
        from daily_streak.api_streak_reader import ApiStreakError
        from daily_streak.recipient_actions import refresh_streaks

        selected = self._selected_recipients()
        targets = selected if selected else [c.values for c in self._catalog]
        if not targets:
            raise TuiInputError("No recipients available to refresh streaks.")
        try:
            await refresh_streaks(self._config_with_effective_engine(), targets, force=True)
        except ApiStreakError as exc:
            raise TuiInputError(f"Không thể làm mới streak qua TikTok API: {exc}") from exc
        except AdbError as exc:
            raise TuiInputError(f"Không thể làm mới streak qua Android: {exc}") from exc
        self.streak_cache.load()
        return self.recipient_rows()

    async def send(self, *, force: bool = False) -> RunSummary:
        """Use the shared sender and expose its typed progress callbacks."""

        selected = self._selected_recipients()
        if not selected:
            raise TuiInputError("Select at least one recipient before sending.")

        self.current_results = []
        self.last_summary = None
        selected_config = self._config_with_selected_recipients()
        eff_engine = self.get_engine_mode()
        if self.sender_factory is None:
            from daily_streak.daemon import create_sender

            sender = create_sender(
                selected_config,
                on_recipient_result=self._on_recipient_result,
                config_path=self.config_path,
                engine_override=eff_engine,
            )
        else:
            from daily_streak.daemon import supports_kwarg

            kwargs: dict[str, Any] = {}
            if supports_kwarg(self.sender_factory, "config_path"):
                kwargs["config_path"] = self.config_path
            if supports_kwarg(self.sender_factory, "engine_override"):
                kwargs["engine_override"] = eff_engine
            sender = self.sender_factory(
                selected_config,
                self._on_recipient_result,
                **kwargs,
            )
        summary = await sender.send_daily_links(force=force)
        self.last_summary = summary
        self.current_results = list(summary.results)

        if summary is not None:
            notifier = None
            if self.notifier_factory is not None:
                notifier = self.notifier_factory(selected_config)
            elif hasattr(sender, "notifier") and hasattr(sender.notifier, "batch_completion"):
                notifier = sender.notifier
            else:
                notifier = _default_notifier_factory(selected_config)

            if notifier is not None and hasattr(notifier, "batch_completion"):
                try:
                    res = notifier.batch_completion(summary)
                    if inspect.isawaitable(res):
                        await res
                except Exception:
                    logger.exception("Failed to send batch completion notification")

        return summary

    def set_progress_callback(
        self,
        callback: Callable[[RecipientResult, RunSummary], None] | None,
    ) -> None:
        """Set the adapter callback used by the concrete Textual application."""

        self._progress_callback = callback

    def _on_recipient_result(self, result: RecipientResult, summary: RunSummary) -> None:
        self.current_results = list(summary.results)
        if self._progress_callback:
            self._progress_callback(result, summary)

    def _persist_selection(self) -> None:
        self.config["recipients"] = self._selected_recipient_mappings()
        self.config_saver(self.config, self.config_path)

    def _config_with_effective_engine(self) -> dict[str, Any]:
        """Build configuration dictionary with current effective engine."""
        cfg = dict(self.config)
        cfg["_config_path"] = str(self.config_path.resolve())
        eff_mode = self.get_engine_mode()
        if not isinstance(cfg.get("engine"), dict):
            cfg["engine"] = {}
        cfg["engine"]["mode"] = eff_mode
        return cfg

    def _config_with_selected_recipients(self) -> dict[str, Any]:
        """Build the exact recipient selection consumed by resolve and send."""

        selected_config = self._config_with_effective_engine()
        selected_config["recipients"] = self._selected_recipient_mappings()
        return selected_config

    def _selected_recipient_mappings(self) -> list[dict[str, Any]]:
        return [
            dict(catalog_recipient.values)
            for catalog_recipient in self._catalog
            if catalog_recipient.selected
        ]

    def _selected_recipients(self) -> list[dict[str, Any]]:
        return [
            catalog_recipient.values
            for catalog_recipient in self._catalog
            if catalog_recipient.selected
        ]

    def _merge_recipients(self, discovered: Sequence[Mapping[str, Any]]) -> None:
        """Merge browser or native discoveries without silently selecting new recipients."""

        for discovered_recipient in discovered:
            candidate = dict(discovered_recipient)
            candidate_name = str(candidate.get("name") or candidate.get("display_name") or "").strip()
            candidate_username = str(candidate.get("username") or "").strip()
            candidate_uid = str(candidate.get("uid") or candidate.get("recipient_uid") or "").strip()
            candidate_cid = str(candidate.get("conversation_id") or "").strip()

            if not candidate_name and not candidate_username and not candidate_uid:
                continue

            index = self._find_catalog_index(
                name=candidate_name,
                username=candidate_username,
                uid=candidate_uid,
                conversation_id=candidate_cid,
            )
            if index is None:
                new_entry = dict(candidate)
                if not new_entry.get("name"):
                    new_entry["name"] = candidate_name
                self._catalog.append(_CatalogRecipient(values=new_entry, selected=False))
                continue

            current = self._catalog[index].values
            for field, value in candidate.items():
                if value is not None and value != "":
                    # Do not overwrite manually configured display names
                    if field == "name" and str(current.get("name") or "").strip():
                        continue
                    current[field] = value

    def _find_catalog_index(
        self,
        name: str = "",
        username: str = "",
        uid: str = "",
        conversation_id: str = "",
    ) -> int | None:
        clean_uid = str(uid).strip()
        clean_cid = str(conversation_id).strip()
        normalized_username = normalize_username(username) if username else ""
        normalized_name = str(name).strip().casefold()

        # 1. Match by UID first
        if clean_uid:
            for index, catalog_recipient in enumerate(self._catalog):
                r = catalog_recipient.values
                existing_uid = str(r.get("uid") or r.get("recipient_uid") or "").strip()
                if existing_uid and existing_uid == clean_uid:
                    return index

        # 2. Match by Canonical Conversation ID
        if clean_cid:
            for index, catalog_recipient in enumerate(self._catalog):
                r = catalog_recipient.values
                existing_cid = str(r.get("conversation_id") or "").strip()
                if existing_cid and existing_cid == clean_cid:
                    return index

        # 3. Match by Normalized Username
        if normalized_username:
            for index, catalog_recipient in enumerate(self._catalog):
                r = catalog_recipient.values
                existing_username = str(r.get("username") or "").strip()
                if existing_username and normalize_username(existing_username) == normalized_username:
                    return index

        # 4. Match by Display Name as a fallback
        if normalized_name:
            for index, catalog_recipient in enumerate(self._catalog):
                r = catalog_recipient.values
                existing_uid = str(r.get("uid") or r.get("recipient_uid") or "").strip()
                if clean_uid and existing_uid and clean_uid != existing_uid:
                    continue
                existing_username = str(r.get("username") or "").strip()
                if normalized_username and existing_username and normalize_username(existing_username) != normalized_username:
                    continue
                existing_name = str(r.get("name") or r.get("display_name") or "").strip()
                if existing_name and existing_name.casefold() == normalized_name:
                    return index

        return None

    @staticmethod
    def _recipient_key(recipient: Mapping[str, Any]) -> str:
        uid = str(recipient.get("uid") or recipient.get("recipient_uid") or "").strip()
        if uid:
            return f"uid:{uid}"
        username = str(recipient.get("username") or "").strip()
        if username:
            return f"username:{normalize_username(username)}"
        name = str(recipient.get("name") or recipient.get("display_name") or "").strip()
        return f"name:{name.casefold()}"


async def _scan_recipients(config: Mapping[str, Any]) -> list[dict[str, str]]:
    from daily_streak.recipient_actions import scan_recipients

    return await scan_recipients(config)


async def _resolve_recipients(
    config: Mapping[str, Any],
    recipients: Sequence[Mapping[str, str]],
) -> list[dict[str, str]]:
    from daily_streak.recipient_actions import resolve_recipients

    return await resolve_recipients(config, recipients)


def _raw_recipients(config: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    recipients = config.get("recipients", [])
    return [recipient for recipient in recipients if isinstance(recipient, Mapping)] if isinstance(recipients, list) else []


def _recipient_strings(recipients: Sequence[Mapping[str, Any]]) -> list[dict[str, str]]:
    return [
        {
            "name": str(recipient.get("name") or ""),
            "username": str(recipient.get("username") or ""),
        }
        for recipient in recipients
    ]


class _TuiLogHandler(logging.Handler):
    """Forward standard logging into RichLog without retaining unbounded output."""

    def __init__(self, app: Any) -> None:
        super().__init__()
        self.app = app

    def emit(self, record: logging.LogRecord) -> None:
        try:
            if record.exc_info and not logger.isEnabledFor(logging.DEBUG):
                formatter = self.formatter or logging.Formatter()
                message = (
                    f"{formatter.formatTime(record)} {record.levelname} "
                    f"{record.name}: {record.getMessage()}"
                )
            else:
                message = self.format(record)
            self.app.call_after_refresh(self.app.append_log, message)
        except Exception:
            # Logging must never disrupt a sender operation or terminal UI.
            pass


_cached_engine_select_modal: type | None = None


def _get_engine_select_modal_class() -> type:
    """Return the Textual EngineSelectModal class, importing Textual on demand."""
    global _cached_engine_select_modal
    if _cached_engine_select_modal is not None:
        return _cached_engine_select_modal

    try:
        from textual.app import ComposeResult
        from textual.binding import Binding
        from textual.containers import Horizontal, Vertical
        from textual.screen import ModalScreen
        from textual.widgets import (
            Button,
            Checkbox,
            RadioButton,
            RadioSet,
            Static,
        )
    except ModuleNotFoundError as exc:
        if exc.name and exc.name.startswith("textual"):
            raise TuiUnavailableError(
                "Textual TUI support is not installed. Install it with: pip install 'daily-streak-tool[tui]'"
            ) from exc
        raise

    class EngineSelectModal(ModalScreen[None]):
        """Modal screen for interactive delivery engine selection and optional persistence."""

        DEFAULT_CSS = """
        EngineSelectModal {
            align: center middle;
        }
        #engine-modal-dialog {
            width: 78;
            height: auto;
            border: thick $primary;
            background: $surface;
            padding: 1 2;
        }
        #engine-modal-title {
            text-style: bold;
            color: $accent;
            margin-bottom: 1;
        }
        #engine-modal-status {
            margin-bottom: 1;
            color: $text;
        }
        #engine-cli-warning {
            color: $error;
            margin-bottom: 1;
            text-style: bold;
        }
        #engine-radioset {
            margin-bottom: 1;
        }
        #engine-persist-checkbox {
            margin-bottom: 1;
        }
        #engine-warning {
            color: $warning;
            margin-bottom: 1;
        }
        #engine-modal-buttons {
            height: 3;
            align: right middle;
        }
        #engine-modal-buttons Button {
            margin-left: 1;
        }
        """

        BINDINGS = [Binding("escape", "dismiss", "Cancel")]

        def __init__(
            self,
            tui_ctrl: TuiController,
            on_complete: Callable[[str | None, bool], None] | None = None,
        ) -> None:
            super().__init__()
            self.tui_ctrl = tui_ctrl
            self.on_complete = on_complete

        def compose(self) -> ComposeResult:
            res = self.tui_ctrl.get_engine_resolution()
            with Vertical(id="engine-modal-dialog"):
                yield Static("Configure Delivery Engine", id="engine-modal-title")
                yield Static(
                    f"Active Engine: {res.mode.upper()}  |  Resolution Source: {res.source}",
                    id="engine-modal-status",
                )
                if res.source == "cli":
                    yield Static(
                        f"⚠ Locked by CLI Override: The delivery engine is currently locked to '{res.mode}' via command-line argument (--engine). "
                        "TUI session changes or resets will not override the CLI argument in this process.",
                        id="engine-cli-warning",
                    )
                with RadioSet(id="engine-radioset"):
                    yield RadioButton(
                        "Rust Native WebSocket (rust_wss) — Native delivery, ARM64/SmartBox 2",
                        value=(res.mode == "rust_wss"),
                        id="radio-rust-wss",
                    )
                    yield RadioButton(
                        "Playwright Browser (playwright) — Browser automation, Desktop",
                        value=(res.mode == "playwright"),
                        id="radio-playwright",
                    )
                    yield RadioButton(
                        "Follow Configuration / Default (Reset session override)",
                        value=False,
                        id="radio-reset",
                    )
                is_arm64 = sys.platform.startswith("linux") and platform.machine().lower() in ("aarch64", "armv7l", "arm64", "armv8l")
                warn_text = (
                    "⚠ Resource Notice: Playwright requires ~350MiB+ RAM. On limited ARM64 devices (SmartBox 2), this causes high memory pressure."
                    if is_arm64
                    else "Notice: Playwright runs Chromium in background. Rust WSS connects directly via WebSocket."
                )
                yield Static(warn_text, id="engine-warning")
                yield Checkbox(
                    "Persist selection to config.json (modifies engine.mode)",
                    id="engine-persist-checkbox",
                )
                with Horizontal(id="engine-modal-buttons"):
                    yield Button("Apply", variant="primary", id="btn-apply-engine")
                    yield Button("Cancel", id="btn-cancel-engine")

        def on_button_pressed(self, event: Button.Pressed) -> None:
            if event.button.id == "btn-apply-engine":
                radioset = self.query_one("#engine-radioset", RadioSet)
                idx = radioset.pressed_index
                chosen: str | None = None
                if idx == 0:
                    chosen = "rust_wss"
                elif idx == 1:
                    chosen = "playwright"
                elif idx == 2:
                    chosen = None  # Reset to config/default
                else:
                    self.dismiss()
                    return
                checkbox = self.query_one("#engine-persist-checkbox", Checkbox)
                persist = checkbox.value
                self.dismiss()
                if self.on_complete is not None:
                    self.on_complete(chosen, persist)
            elif event.button.id == "btn-cancel-engine":
                self.dismiss()

    _cached_engine_select_modal = EngineSelectModal
    return EngineSelectModal


_cached_send_confirm_modal: type | None = None


def _get_send_confirmation_modal_class() -> type:
    """Return the Textual SendConfirmationModal class, importing Textual on demand."""
    global _cached_send_confirm_modal
    if _cached_send_confirm_modal is not None:
        return _cached_send_confirm_modal

    try:
        from textual.app import ComposeResult
        from textual.binding import Binding
        from textual.containers import Horizontal, Vertical
        from textual.screen import ModalScreen
        from textual.widgets import Button, DataTable, Static
    except ModuleNotFoundError as exc:
        if exc.name and exc.name.startswith("textual"):
            raise TuiUnavailableError(
                "Textual TUI support is not installed. Install it with: pip install 'daily-streak-tool[tui]'"
            ) from exc
        raise

    class SendConfirmationModal(ModalScreen[None]):
        """Modal dialog to review selected recipients and confirm before sending."""

        DEFAULT_CSS = """
        SendConfirmationModal {
            align: center middle;
        }
        #send-confirm-dialog {
            width: 82;
            height: auto;
            max-height: 85%;
            border: thick $primary;
            background: $surface;
            padding: 1 2;
        }
        #send-confirm-title {
            color: $accent;
            text-style: bold;
            margin-bottom: 1;
        }
        #send-confirm-info {
            margin-bottom: 1;
        }
        #send-confirm-table {
            height: auto;
            max-height: 12;
            margin-bottom: 1;
        }
        #send-confirm-warning {
            color: $warning;
            text-style: bold;
            margin-bottom: 1;
        }
        #send-confirm-buttons {
            height: 3;
            align: right middle;
        }
        #send-confirm-buttons Button {
            margin-left: 1;
        }
        """

        BINDINGS = [Binding("escape", "dismiss_modal", "Cancel")]

        def __init__(
            self,
            tui_ctrl: TuiController,
            force: bool = False,
            on_confirm: Callable[[bool], None] | None = None,
        ) -> None:
            super().__init__()
            self.tui_ctrl = tui_ctrl
            self.force = force
            self.on_confirm = on_confirm

        def compose(self) -> ComposeResult:
            res = self.tui_ctrl.get_engine_resolution()
            selected_rows = [r for r in self.tui_ctrl.recipient_rows() if r.get("selected")]
            holds = self.tui_ctrl.get_unresolved_holds()

            has_holds = any(str(r.get("username") or "") in holds for r in selected_rows)
            mode_label = "FORCE SEND (Bypasses streaks)" if self.force else "Normal Send (Daily Resume)"
            engine_label = f"{res.mode.upper()} ({res.source})"

            with Vertical(id="send-confirm-dialog"):
                yield Static("Confirm Delivery Run", id="send-confirm-title")
                yield Static(
                    f"Engine: {engine_label}  |  Mode: {mode_label}  |  Selected: {len(selected_rows)} recipient(s)",
                    id="send-confirm-info",
                )
                table = DataTable(id="send-confirm-table")
                yield table
                if has_holds:
                    yield Static(
                        "⚠ Warning: One or more selected recipients have unresolved delivery holds! "
                        "Sending will fail or be blocked to prevent duplicate delivery.",
                        id="send-confirm-warning",
                    )
                with Horizontal(id="send-confirm-buttons"):
                    btn_label = "Proceed Force Send" if self.force else "Proceed Send"
                    variant = "error" if self.force else "primary"
                    yield Button(btn_label, variant=variant, id="btn-proceed-send")
                    yield Button("Cancel", id="btn-cancel-send")

        def on_mount(self) -> None:
            table = self.query_one("#send-confirm-table", DataTable)
            table.add_columns("Name", "Username", "UID", "Profile", "Streak", "Hold")
            selected_rows = [r for r in self.tui_ctrl.recipient_rows() if r.get("selected")]
            holds = self.tui_ctrl.get_unresolved_holds()
            for r in selected_rows:
                uname = str(r.get("username") or "")
                hold_status = holds.get(uname, "-")
                table.add_row(
                    str(r.get("name") or "-"),
                    f"@{uname}" if uname else "-",
                    str(r.get("uid") or "-"),
                    str(r.get("profile_status") or "-"),
                    str(r.get("streak") or "-"),
                    hold_status,
                )

        def on_button_pressed(self, event: Button.Pressed) -> None:
            if event.button.id == "btn-proceed-send":
                self.dismiss()
                if self.on_confirm is not None:
                    self.on_confirm(self.force)
            elif event.button.id == "btn-cancel-send":
                self.dismiss()

        def action_dismiss_modal(self) -> None:
            self.dismiss()

    _cached_send_confirm_modal = SendConfirmationModal
    return SendConfirmationModal


def run_tui(
    config_path: str | Path = DEFAULT_CONFIG_PATH,
    *,
    account_name: str | None = None,
    engine_override: str | None = None,
) -> int:
    """Run the optional Textual app, importing Textual only at invocation time."""

    app = create_tui_app(
        config_path, account_name=account_name, engine_override=engine_override
    )
    app.run()
    return 0


def create_tui_app(
    config_path: str | Path = DEFAULT_CONFIG_PATH,
    controller: TuiController | None = None,
    *,
    account_name: str | None = None,
    engine_override: str | None = None,
) -> Any:
    """Create the concrete Textual app while keeping module import dependency-free."""

    try:
        from textual.app import App, ComposeResult
        from textual.binding import Binding
        from textual.containers import Horizontal, Vertical
        from textual.screen import ModalScreen
        from textual.widgets import (
            Button,
            Checkbox,
            DataTable,
            Footer,
            Header,
            RadioButton,
            RadioSet,
            RichLog,
            Static,
            TabbedContent,
            TabPane,
        )
    except ModuleNotFoundError as exc:
        if exc.name and exc.name.startswith("textual"):
            raise TuiUnavailableError(
                "Textual TUI support is not installed. Install it with: pip install 'daily-streak-tool[tui]'"
            ) from exc
        raise

    controller = controller or TuiController(
        config_path, account_name=account_name, engine_override=engine_override
    )

    EngineSelectModal = _get_engine_select_modal_class()
    SendConfirmationModal = _get_send_confirmation_modal_class()

    class StreakTui(App[None]):
        """Interactive dashboard; it holds no browser resources while idle."""

        TITLE = "Daily Streak Tool v2"
        CSS = """
        #engine-banner { height: 1; padding: 0 2; text-style: bold; color: $accent; }
        #run-status { height: 3; padding: 1 2; }
        #dashboard { height: auto; padding: 1 2; }
        DataTable { height: 1fr; }
        #logs-panel { height: 14; }
        #logs { height: 1fr; border: solid $primary; padding: 0 1; }
        TabbedContent { height: 1fr; }
        #daemon-account-banner { height: 1; padding: 0 2; text-style: bold; color: $text; }
        #daemon-accounts-table { height: 6; margin: 0 0 1 0; }
        #daemon-info { height: auto; padding: 1 2; }
        #daemon-buttons { height: 3; padding: 0 2; margin: 1 0; }
        #daemon-buttons Button { margin-right: 1; }
        #daemon-logs-title { height: 1; padding: 0 2; }
        #daemon-logs { height: 1fr; border: solid $primary; padding: 0 1; }
        """
        BINDINGS = [
            Binding("x", "send", "Send"),
            Binding("enter", "send", "Send", show=False),
            Binding("f", "force_send", "Force send"),
            Binding("s", "save_selection", "Save selection"),
            Binding("c", "scan", "Scan/Resume inbox"),
            Binding("C", "scan_reset", "Full Re-scan (From 0)"),
            Binding("r", "resolve", "Resolve"),
            Binding("g", "refresh_streaks", "Streaks"),
            Binding("t", "refresh_streaks", "Streaks", show=False),
            Binding("e", "select_engine", "Engine"),
            Binding("space", "toggle_recipient", "Toggle"),
            Binding("a", "select_all", "Select all"),
            Binding("d", "deselect_all", "Deselect"),
            Binding("u", "start_daemon", "Start daemon"),
            Binding("k", "stop_daemon", "Stop daemon"),
            Binding("q", "quit", "Quit"),
        ]

        def __init__(self) -> None:
            super().__init__()
            self.controller = controller
            self._operation_task: asyncio.Task[None] | None = None
            res = self.controller.get_engine_resolution()
            if res.mode == "rust_wss":
                self._run_status = "Idle — Rust WSS engine active (Native WebSocket delivery, browser isolated)."
            else:
                self._run_status = "Idle — Playwright engine active (browser launches only for send, scan, or resolve)."
            self._log_handler: _TuiLogHandler | None = None
            self._recipient_rows: list[dict[str, object]] = []

        def _format_engine_banner(self) -> str:
            res = self.controller.get_engine_resolution()
            account = self.controller.active_account_name or "default"
            cfg_name = self.controller.config_path.name
            if res.mode == "rust_wss":
                badge = "[RUST WSS] [NATIVE]"
            else:
                badge = "[PLAYWRIGHT] [BROWSER]"
            source_label = res.source.replace("_", " ")
            return f"Account: {account} | Config: {cfg_name} | Engine: {badge} | Source: {source_label}"

        def compose(self) -> ComposeResult:
            yield Header()
            yield Static(self._format_engine_banner(), id="engine-banner", markup=False)
            yield Static(id="run-status")
            with TabbedContent():
                with TabPane("Dashboard", id="dashboard-tab"):
                    yield Static(id="dashboard")
                    yield DataTable(id="results")
                with TabPane("Recipients", id="recipients-tab"):
                    yield DataTable(id="recipients")
                with TabPane("Videos", id="videos-tab"):
                    yield DataTable(id="videos")
                with TabPane("History", id="history-tab"):
                    yield DataTable(id="history")
                with TabPane("Daemon", id="daemon-tab"):
                    yield Static("Active Account: ...", id="daemon-account-banner")
                    yield DataTable(id="daemon-accounts-table")
                    yield Static(id="daemon-info")
                    with Horizontal(id="daemon-buttons"):
                        yield Button("Start Daemon", id="btn-start-daemon", variant="success")
                        yield Button("Stop Daemon", id="btn-stop-daemon", variant="error")
                        yield Button("Refresh Status", id="btn-refresh-daemon", variant="primary")
                        yield Button("Refresh Logs", id="btn-refresh-daemon-logs")
                    yield Static("Daemon Logs (bounded tail):", id="daemon-logs-title")
                    yield RichLog(id="daemon-logs", max_lines=200, wrap=True, highlight=False, markup=False)
            with Vertical(id="logs-panel"):
                yield Static("Live logs", id="logs-title")
                yield RichLog(id="logs", max_lines=300, wrap=True, highlight=False, markup=False)
            yield Footer()

        def on_mount(self) -> None:
            self.query_one("#results", DataTable).add_columns(
                "Recipient", "Username", "Status", "Attempts", "Video", "Error"
            )
            self.query_one("#recipients", DataTable).add_columns(
                "Selected", "Name", "Username", "Profile", "Streak"
            )
            self.query_one("#videos", DataTable).add_columns("#", "Video")
            self.query_one("#history", DataTable).add_columns(
                "Finished", "Success", "Failed", "Unconfirmed", "Skipped"
            )
            self.query_one("#daemon-accounts-table", DataTable).add_columns(
                "Account", "Status", "PID", "Next Run", "Schedule", "Last Batch"
            )

            self._log_handler = _TuiLogHandler(self)
            self._log_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
            logging.getLogger().addHandler(self._log_handler)
            self.controller.set_progress_callback(self._on_recipient_result)
            self._render_all()

        def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
            if event.data_table.id == "daemon-accounts-table":
                self._switch_account_by_index(event.cursor_row)

        def on_data_table_cell_selected(self, event: DataTable.CellSelected) -> None:
            if event.data_table.id == "daemon-accounts-table":
                self._switch_account_by_index(event.coordinate.row)

        def _switch_account_by_index(self, row_index: int) -> None:
            if self._busy():
                return
            accounts = self.controller.list_accounts()
            if 0 <= row_index < len(accounts):
                target_name = accounts[row_index].name
                if target_name != self.controller.active_account_name:
                    self.controller.select_account(target_name)
                    self._run_status = f"Active account switched to '{target_name}'."
                    self._render_all()

        def on_unmount(self) -> None:
            if self._log_handler is not None:
                logging.getLogger().removeHandler(self._log_handler)
            self.controller.set_progress_callback(None)

        def append_log(self, message: str) -> None:
            logs = self.query_one("#logs", RichLog)
            follow_tail = logs.is_vertical_scroll_end
            logs.write(message, scroll_end=follow_tail)
            if follow_tail:
                logs.scroll_end(animate=False)

        def on_button_pressed(self, event: Button.Pressed) -> None:
            if event.button.id == "btn-start-daemon":
                self.action_start_daemon()
            elif event.button.id == "btn-stop-daemon":
                self.action_stop_daemon()
            elif event.button.id == "btn-refresh-daemon":
                self.action_refresh_daemon()
            elif event.button.id == "btn-refresh-daemon-logs":
                self.action_refresh_daemon_logs()

        def action_refresh(self) -> None:
            if self._busy():
                return
            try:
                self.controller.reload()
            except Exception as exc:
                self._run_status = f"Refresh failed: {exc}"
                self.append_log(self._run_status)
            else:
                self._run_status = "Refreshed configuration, status, history, and daemon."
            self._render_all()

        def action_select_engine(self) -> None:
            if self._busy():
                return
            self.push_screen(EngineSelectModal(self.controller, self._on_engine_applied))

        def _on_engine_applied(self, chosen_mode: str | None, persist: bool) -> None:
            if chosen_mode is None:
                self.controller.set_session_engine_mode(None)
                res = self.controller.get_engine_resolution()
                if res.source == "cli":
                    self._run_status = (
                        f"Session engine override cleared, but effective engine remains locked to "
                        f"'{res.mode}' via CLI override."
                    )
                else:
                    self._run_status = f"Reset delivery engine to configuration default: '{res.mode}' ({res.source})."
            elif persist:
                self.controller.persist_engine_mode(chosen_mode)
                res = self.controller.get_engine_resolution()
                if res.source == "cli":
                    self._run_status = (
                        f"Delivery engine updated in config.json to '{chosen_mode}', "
                        f"but effective engine remains locked to '{res.mode}' via CLI override."
                    )
                else:
                    self._run_status = f"Delivery engine set to '{chosen_mode}' and persisted to config.json."
            else:
                self.controller.set_session_engine_mode(chosen_mode)
                res = self.controller.get_engine_resolution()
                if res.source == "cli":
                    self._run_status = (
                        f"Delivery engine session override set to '{chosen_mode}', "
                        f"but effective engine remains locked to '{res.mode}' via CLI override."
                    )
                else:
                    self._run_status = f"Delivery engine set to '{chosen_mode}' for this TUI session only (unpersisted)."
            self.append_log(self._run_status)
            self._render_all()

        def action_send(self) -> None:
            if self._busy():
                return
            if not self.controller.has_selected_recipients:
                self._run_status = "Select at least one recipient before sending."
                self._render_status()
                return
            self.push_screen(SendConfirmationModal(self.controller, force=False, on_confirm=self._on_send_confirmed))

        def action_send_confirm(self) -> None:
            self.action_send()

        def action_force_send(self) -> None:
            if self._busy():
                return
            if not self.controller.has_selected_recipients:
                self._run_status = "Select at least one recipient before force-sending."
                self._render_status()
                return
            self.push_screen(SendConfirmationModal(self.controller, force=True, on_confirm=self._on_send_confirmed))

        def action_force_send_confirm(self) -> None:
            self.action_force_send()

        def _on_send_confirmed(self, force: bool) -> None:
            mode = self.controller.get_engine_mode()
            backend = "Rust Native WebSocket" if mode == "rust_wss" else "Playwright Browser"
            desc = (
                f"Force-sending via {backend} to all selected recipients..."
                if force
                else f"Sending via {backend} with normal daily resume..."
            )
            self._start_operation(desc, self.controller.send(force=force))

        def action_save_selection(self) -> None:
            if self._busy():
                return
            try:
                info = self.controller.save_selection()
                self._run_status = (
                    f"Saved {info['saved_count']} selected recipient(s) to {self.controller.config_path.name} "
                    f"(Backup: {Path(info['backup_path']).name})."
                )
            except Exception as exc:
                self._run_status = f"Failed to save recipient selection: {exc}"
            self._render_all()

        def action_scan(self, reset: bool = False) -> None:
            if self._busy():
                return
            mode = self.controller.get_engine_mode()
            if mode == "rust_wss":
                def _scan_progress(event: dict[str, Any]) -> None:
                    stage = event.get("stage")
                    status_code = str(event.get("status") or "SCANNING").upper()
                    if stage == "fetching_pages":
                        status = (
                            f"[{status_code}] Inbox Scan: Page {event.get('page')} — "
                            f"{event.get('conversations_count')} convs, {event.get('unique_participants')} participants "
                            f"(+{event.get('newly_discovered', 0)} new, cursor={event.get('request_cursor')})..."
                        )
                    elif stage == "resolving_profiles":
                        status = (
                            f"[RESOLVING] Profiles: {event.get('profiles_resolved')}/{event.get('total_profiles')} "
                            f"({event.get('conversations_count')} convs)..."
                        )
                    elif stage == "complete":
                        if status_code == "COMPLETE":
                            status = (
                                f"[COMPLETE] Full inbox scan complete: {event.get('total_recipients')} recipients cataloged "
                                f"({event.get('profiles_resolved')} profiles resolved across {event.get('pages_scanned', 0)} pages)."
                            )
                        elif status_code == "INCOMPLETE":
                            status = (
                                f"[INCOMPLETE] Scan paused at page limit ({event.get('pages_scanned', 0)} pages): "
                                f"{event.get('total_recipients')} recipients. More pages available. Press 'c' to resume from cursor {event.get('last_cursor')}."
                            )
                        elif status_code == "CURSOR_CYCLE":
                            status = (
                                f"[CURSOR_CYCLE] Cursor loop detected at {event.get('last_cursor')}: "
                                f"{event.get('total_recipients')} recipients cataloged across {event.get('pages_scanned', 0)} pages."
                            )
                        elif status_code == "INTERRUPTED":
                            status = (
                                f"[INTERRUPTED] Scan interrupted: {event.get('total_recipients')} recipients preserved. "
                                f"Press 'c' to resume from cursor {event.get('last_cursor')}."
                            )
                        else:
                            status = f"[{status_code}] Inbox scan finished: {event.get('total_recipients')} recipients."
                    else:
                        status = f"Scanning inbox: {event}"
                    self.call_from_thread(self._update_scan_status, status)

                desc = "Resetting and scanning DM inbox natively from cursor 0..." if reset else "Scanning DM inbox natively via Rust engine..."
                self._start_operation(
                    desc,
                    self.controller.scan(on_progress=_scan_progress, reset=reset),
                )
            else:
                self._start_operation(
                    "Scanning DM conversations via Playwright Browser...",
                    self.controller.scan(),
                )

        def action_scan_reset(self) -> None:
            self.action_scan(reset=True)

        def _update_scan_status(self, status: str) -> None:
            self._run_status = status
            self._render_status()

        def action_resolve(self) -> None:
            if self._busy():
                return
            if not self.controller.has_selected_recipients:
                self._run_status = "Select at least one recipient before resolving usernames."
                self._render_status()
                return
            mode = self.controller.get_engine_mode()
            if mode == "rust_wss":
                self._start_operation(
                    "Resolving usernames natively via Rust engine...",
                    self.controller.resolve(),
                )
            else:
                self._start_operation(
                    "Resolving selected usernames via Playwright Browser...",
                    self.controller.resolve(),
                )

        def action_refresh_streaks(self) -> None:
            if self._busy():
                return
            self._start_operation(
                "Refreshing TikTok streak statuses via Python HTTP (standalone API reader)...",
                self.controller.refresh_streaks(),
            )

        def action_toggle_recipient(self) -> None:
            if self._busy():
                return
            table = self.query_one("#recipients", DataTable)
            row_index = table.cursor_row
            if row_index is None or not 0 <= row_index < len(self._recipient_rows):
                self._run_status = "Select a recipient row before toggling."
                self._render_status()
                return
            row = self._recipient_rows[row_index]
            selected = self.controller.toggle_recipient(str(row["key"]), persist=False)
            self._run_status = f"Recipient {'selected' if selected else 'deselected'} (session-only; press 's' to save)."
            self._render_all()

        def action_select_all(self) -> None:
            if self._busy():
                return
            self.controller.select_all(persist=False)
            self._run_status = "All catalog recipients selected (session-only; press 's' to save)."
            self._render_all()

        def action_deselect_all(self) -> None:
            if self._busy():
                return
            self.controller.deselect_all(persist=False)
            self._run_status = "All recipients deselected (session-only; press 's' to save)."
            self._render_all()

        def action_quit(self) -> None:
            self.exit()

        def action_start_daemon(self) -> None:
            self._start_operation("Starting background daemon...", self._async_start_daemon())

        async def _async_start_daemon(self) -> str:
            loop = asyncio.get_running_loop()
            try:
                pid = await loop.run_in_executor(None, self.controller.start_daemon)
            except Exception as exc:
                self._render_daemon()
                raise TuiInputError(f"Could not start daemon: {exc}") from exc
            self._render_daemon()
            return f"Daemon started successfully (PID {pid})."

        def action_stop_daemon(self) -> None:
            self._start_operation("Stopping background daemon...", self._async_stop_daemon())

        async def _async_stop_daemon(self) -> str:
            loop = asyncio.get_running_loop()
            try:
                stopped = await loop.run_in_executor(None, self.controller.stop_daemon)
            except Exception as exc:
                self._render_daemon()
                raise TuiInputError(f"Could not stop daemon: {exc}") from exc
            self._render_daemon()
            if stopped:
                return "Daemon stopped successfully."
            return "Stop signal sent; daemon may be finishing an in-progress batch."

        def action_refresh_daemon(self) -> None:
            self._render_daemon()
            self._run_status = "Refreshed daemon status and logs."
            self._render_status()

        def action_refresh_daemon_logs(self) -> None:
            self._render_daemon_logs()
            self._run_status = "Refreshed daemon logs."
            self._render_status()

        def _start_operation(self, description: str, operation: Awaitable[object]) -> None:
            if self._busy():
                operation.close() if hasattr(operation, "close") else None
                return
            self._run_status = description
            self._render_status()
            self._operation_task = asyncio.create_task(self._run_operation(operation))

        async def _run_operation(self, operation: Awaitable[object]) -> None:
            try:
                result = await operation
            except asyncio.CancelledError:
                self._run_status = "Operation cancelled."
                raise
            except Exception as exc:
                self._run_status, should_log = _operation_error_status(exc)
                if should_log:
                    if logger.isEnabledFor(logging.DEBUG):
                        logger.exception("TUI operation failed")
                    else:
                        logger.error("TUI operation failed: %s", exc)
            else:
                if isinstance(result, RunSummary):
                    self._run_status = (
                        f"Finished: {result.success_count} success, {result.failed_count} failed, "
                        f"{result.unconfirmed_count} unconfirmed, {result.skipped_count} skipped."
                    )
                elif isinstance(result, str):
                    self._run_status = result
                elif self._run_status and self._run_status.startswith(("[COMPLETE]", "[INCOMPLETE]", "[CURSOR_CYCLE]", "[INTERRUPTED]")):
                    pass
                else:
                    self._run_status = "Operation completed."
            finally:
                self._operation_task = None
                if self.is_mounted:
                    self._render_all()

        def _on_recipient_result(self, result: RecipientResult, summary: RunSummary) -> None:
            self._run_status = (
                f"{result.status.value.title()}: {result.recipient_name} "
                f"({summary.success_count} success, {summary.failed_count} failed, "
                f"{summary.unconfirmed_count} unconfirmed, {summary.skipped_count} skipped)"
            )
            self._render_status()
            self._render_results()

        def _render_all(self) -> None:
            self._render_engine_banner()
            self._render_status()
            self._render_dashboard()
            self._render_results()
            self._render_recipients()
            self._render_videos()
            self._render_history()
            self._render_daemon()

        def _render_engine_banner(self) -> None:
            banner_text = self._format_engine_banner()
            try:
                self.query_one("#engine-banner", Static).update(banner_text)
            except Exception:
                pass

        def _render_daemon(self) -> None:
            status = self.controller.daemon_status()
            active_name = self.controller.active_account_name or "default"
            cfg_name = self.controller.config_path.name

            # Account banner
            try:
                banner = self.query_one("#daemon-account-banner", Static)
                banner.update(f"Active Account: {active_name}  ({cfg_name})")
            except Exception:
                pass

            # Accounts table
            try:
                table = self.query_one("#daemon-accounts-table", DataTable)
                table.clear(columns=False)
                accounts = self.controller.list_accounts()
                for acc in accounts:
                    acc_status = self.controller.daemon_status(acc.name)
                    marker = "▶ " if acc.name == active_name else "  "
                    pid_disp = str(acc_status.get("pid") or "-")
                    last_run_item = acc_status.get("last_run")
                    if isinstance(last_run_item, Mapping):
                        last_str = f"{last_run_item.get('success', 0)} ok, {last_run_item.get('failed', 0)} fail"
                    else:
                        last_str = "None"
                    table.add_row(
                        f"{marker}{acc.name}",
                        str(acc_status.get("status", "Stopped")),
                        pid_disp,
                        str(acc_status.get("next_run", "N/A")),
                        f"{acc.schedule_time} ({acc.schedule_timezone})",
                        last_str,
                    )
            except Exception:
                pass

            # Action buttons label
            try:
                btn_start = self.query_one("#btn-start-daemon", Button)
                btn_stop = self.query_one("#btn-stop-daemon", Button)
                btn_start.label = f"Start Daemon ({active_name})"
                btn_stop.label = f"Stop Daemon ({active_name})"
            except Exception:
                pass

            lines = [
                f"Daemon Status:       {status['status']}" + (f" (PID: {status['pid']})" if status.get("pid") else ""),
                f"Configured Schedule: {status['schedule_time']} ({status['timezone']})",
                f"Next Scheduled Run:  {status['next_run']}",
                f"Run On Start:        {'Enabled (runs immediately on start)' if status['run_on_start'] else 'Disabled'}",
            ]
            last_run = status.get("last_run")
            if last_run:
                finished_at = last_run.get("finished_at") or last_run.get("started_at") or "unknown"
                lines.append(
                    f"Last Batch Outcome:  {last_run.get('success', 0)} success, "
                    f"{last_run.get('failed', 0)} failed, {last_run.get('unconfirmed', 0)} unconfirmed, "
                    f"{last_run.get('skipped', 0)} skipped ({finished_at})"
                )
            else:
                lines.append("Last Batch Outcome:  No runs recorded yet.")

            conflicts = self.controller.check_conflicts()
            if conflicts:
                lines.append("")
                lines.append("Multi-Account Warnings / Conflicts:")
                for cf in conflicts:
                    lines.append(f"  ! {cf.get('message')}")

            self.query_one("#daemon-info", Static).update("\n".join(lines))
            self._render_daemon_logs()

        def _render_daemon_logs(self) -> None:
            logs = self.controller.daemon_logs(max_lines=100)
            rich_log = self.query_one("#daemon-logs", RichLog)
            rich_log.clear()
            if not logs:
                rich_log.write("No daemon logs recorded yet.")
            else:
                for line in logs:
                    rich_log.write(line)

        def _render_status(self) -> None:
            self.query_one("#run-status", Static).update(self._run_status)

        def _render_dashboard(self) -> None:
            dashboard = self.controller.dashboard()
            res = self.controller.get_engine_resolution()
            from daily_streak.delivery_engine import get_engine_capability

            cap = get_engine_capability(res.mode)
            engine_name = f"{cap.display_name} ({res.mode}) [Source: {res.source}]"
            browser_desc = (
                "isolated / disabled (Native WebSocket active)"
                if res.mode == "rust_wss"
                else ("headless" if dashboard["browser"]["headless"] else "headed")  # type: ignore[index]
            )
            last_summary = self.controller.last_summary
            summary_text = "No TUI send has run yet."
            if last_summary:
                summary_text = (
                    f"Current TUI run: {last_summary.success_count} success, "
                    f"{last_summary.failed_count} failed, {last_summary.unconfirmed_count} unconfirmed, "
                    f"{last_summary.skipped_count} skipped."
                )
            self.query_one("#dashboard", Static).update(
                "\n".join(
                    (
                        f"State: {dashboard['state']}  Engine: {engine_name}",
                        f"Recipients: {dashboard['recipients']}  Completed today: {dashboard['completed_today']}",
                        f"Videos: {dashboard['videos']}  Browser: {browser_desc}",
                        f"Schedule: {dashboard['schedule']['time']} {dashboard['schedule']['timezone']}",  # type: ignore[index]
                        summary_text,
                    )
                )
            )

        def _render_results(self) -> None:
            table = self.query_one("#results", DataTable)
            table.clear(columns=False)
            for result in self.controller.current_results:
                table.add_row(
                    result.recipient_name,
                    result.username or "",
                    result.status.value,
                    str(result.attempts),
                    result.selected_video or "",
                    result.error_message or "",
                )

        def _render_recipients(self) -> None:
            table = self.query_one("#recipients", DataTable)
            table.clear(columns=False)
            self._recipient_rows = self.controller.recipient_rows()
            for row in self._recipient_rows:
                table.add_row(
                    "✓" if row["selected"] else "",
                    str(row["name"]),
                    f"@{row['username']}" if row["username"] else "(unresolved)",
                    str(row.get("profile_status") or "Unresolved"),
                    str(row.get("streak") or "Chưa xác định"),
                )


        def _render_videos(self) -> None:
            table = self.query_one("#videos", DataTable)
            table.clear(columns=False)
            for index, video in enumerate(self.controller.videos(), start=1):
                table.add_row(str(index), video)

        def _render_history(self) -> None:
            table = self.query_one("#history", DataTable)
            table.clear(columns=False)
            for row in self.controller.history_rows():
                table.add_row(
                    str(row["finished"]),
                    str(row["success"]),
                    str(row["failed"]),
                    str(row["unconfirmed"]),
                    str(row["skipped"]),
                )

        def _busy(self) -> bool:
            if self._operation_task is None or self._operation_task.done():
                return False
            self._run_status = "An operation is already in progress."
            self._render_status()
            return True

    return StreakTui()


def __getattr__(name: str) -> Any:
    if name == "EngineSelectModal":
        return _get_engine_select_modal_class()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "EngineSelectModal",
    "TuiController",
    "TuiInputError",
    "TuiUnavailableError",
    "create_tui_app",
    "run_tui",
]

