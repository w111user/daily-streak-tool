"""Diagnostic health monitoring for Telegram Controller v2 and Daily Streak Tool."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import shutil
import time
from typing import Any, Mapping

from daily_streak.lock import DaemonLock, RunLock, StreakLock, _process_is_alive
from daily_streak.paths import get_data_dir
from daily_streak.schedule import schedule_from_config
from daily_streak.state import PauseStore
from daily_streak.telegram.systemd import SystemdAdapter


logger = logging.getLogger(__name__)

STAGING_READ_ONLY_LABEL = "STAGING — READ ONLY"
PRODUCTION_READ_ONLY_PILOT_LABEL = "PRODUCTION — READ-ONLY PILOT"


@dataclass(slots=True)
class ComponentHealth:
    name: str
    status: str  # "healthy", "isolated", "expected", "degraded", "unhealthy"
    details: str
    is_local: bool = True


def _escape_markdown_v1(text: Any) -> str:
    """Escape Telegram Markdown v1 metacharacters outside code spans."""
    raw = str(text if text is not None else "")
    try:
        from telegram.helpers import escape_markdown

        escaped = escape_markdown(raw, version=1)
        if isinstance(escaped, str):
            return escaped
    except Exception:
        pass
    for ch in ("_", "*", "`", "["):
        raw = raw.replace(ch, f"\\{ch}")
    return raw


@dataclass(slots=True)
class HealthReport:
    overall_status: str  # "healthy", "degraded", "unhealthy"
    components: list[ComponentHealth]
    checked_at: str
    environment_mode: str | None = None

    def to_markdown(self) -> str:
        icons = {
            "healthy": "✅",
            "isolated": "🔒",
            "expected": "🔒",
            "degraded": "⚠️",
            "unhealthy": "❌",
        }
        overall_icon = icons.get(self.overall_status, "ℹ️")
        safe_checked_at = str(self.checked_at).replace("`", "'")
        safe_overall = str(self.overall_status).upper().replace("`", "'")
        lines = [
            f"{overall_icon} *Báo cáo Sức khỏe Hệ thống (Health Check)*",
        ]
        if self.environment_mode:
            safe_env = str(self.environment_mode).replace("`", "'")
            lines.append(f"• *Chế độ môi trường:* `{safe_env}`")
        lines.extend([
            f"• *Thời điểm kiểm tra:* `{safe_checked_at}`",
            f"• *Trạng thái tổng quát:* `{safe_overall}`\n",
        ])

        for c in self.components:
            icon = icons.get(c.status, "•")
            scope = "local" if c.is_local else "external"
            badge = f"{scope}, {c.status.upper()}" if c.status in ("isolated", "expected") else scope
            safe_name = _escape_markdown_v1(c.name)
            safe_details = _escape_markdown_v1(c.details)
            lines.append(f"{icon} *{safe_name}* `[{badge}]`: {safe_details}")

        return "\n".join(lines)


class HealthChecker:
    """Collects multi-component diagnostic health metrics."""

    def __init__(
        self,
        config: Mapping[str, Any],
        config_path: Path,
        systemd_adapter: SystemdAdapter,
        *,
        account_name: str | None = None,
        controller_pid: int | None = None,
        controller_start_time: float | None = None,
        last_poll_time: float | None = None,
        poll_error_count: int = 0,
        staging_read_only: bool = False,
        production_read_only_pilot: bool = False,
    ) -> None:
        if staging_read_only and production_read_only_pilot:
            raise ValueError("staging_read_only and production_read_only_pilot are mutually exclusive")
        self.config = config
        self.config_path = config_path
        self.systemd_adapter = systemd_adapter
        self.account_name = account_name
        self.controller_pid = os.getpid() if controller_pid is None else controller_pid
        self.controller_start_time = controller_start_time or time.time()
        self.last_poll_time = last_poll_time
        self.poll_error_count = poll_error_count
        self.staging_read_only = bool(staging_read_only)
        self.production_read_only_pilot = bool(production_read_only_pilot)

    def _validate_staging_config_and_files(self) -> ComponentHealth:
        """Verify configuration validity and required staging files in read-only staging mode."""
        if not isinstance(self.config, Mapping):
            return ComponentHealth(
                name="Staging Configuration",
                status="unhealthy",
                details="Loaded configuration is not a mapping",
                is_local=True,
            )
        if not self.config_path.is_file():
            return ComponentHealth(
                name="Staging Configuration",
                status="unhealthy",
                details=f"Configuration file missing: {self.config_path}",
                is_local=True,
            )
        try:
            schedule_from_config(self.config)
        except Exception as exc:
            return ComponentHealth(
                name="Staging Configuration",
                status="unhealthy",
                details=f"Invalid schedule configuration: {exc}",
                is_local=True,
            )

        recipients = self.config.get("recipients")
        videos = self.config.get("videos")
        if not isinstance(recipients, list) or not recipients:
            return ComponentHealth(
                name="Staging Configuration",
                status="unhealthy",
                details="Invalid or empty recipients list in staging configuration",
                is_local=True,
            )
        if not isinstance(videos, list) or not any(isinstance(v, str) and v.strip() for v in videos):
            return ComponentHealth(
                name="Staging Configuration",
                status="unhealthy",
                details="Invalid or empty videos list in staging configuration",
                is_local=True,
            )

        tg = self.config.get("telegram")
        if not isinstance(tg, Mapping):
            return ComponentHealth(
                name="Staging Configuration",
                status="unhealthy",
                details="Missing telegram configuration object",
                is_local=True,
            )
        if bool(tg.get("enabled", False)):
            return ComponentHealth(
                name="Staging Configuration",
                status="unhealthy",
                details="Unexpected telegram.enabled=true (batch Notifier must remain disabled in staging)",
                is_local=True,
            )
        if not bool(tg.get("commands_enabled", False)):
            return ComponentHealth(
                name="Staging Configuration",
                status="unhealthy",
                details="telegram.commands_enabled is false",
                is_local=True,
            )
        auth_users = tg.get("authorized_users")
        if (
            not isinstance(auth_users, Mapping)
            or bool(auth_users.get("owners"))
            or bool(auth_users.get("operators"))
            or not isinstance(auth_users.get("viewers"), list)
            or len(auth_users.get("viewers", [])) != 1
        ):
            return ComponentHealth(
                name="Staging Configuration",
                status="unhealthy",
                details="RBAC violation: staging must authorize exactly 1 VIEWER with 0 owners/operators",
                is_local=True,
            )

        env_file = self.config_path.parent / "staging-bot.env"
        if not env_file.is_file():
            return ComponentHealth(
                name="Staging Configuration",
                status="unhealthy",
                details=f"Required staging credential file missing: {env_file.name}",
                is_local=True,
            )
        env_mode = os.stat(env_file).st_mode & 0o777
        if env_mode != 0o600:
            return ComponentHealth(
                name="Staging Configuration",
                status="unhealthy",
                details=f"Insecure permissions on {env_file.name}: expected 0o600, got {oct(env_mode)}",
                is_local=True,
            )

        return ComponentHealth(
            name="Staging Configuration",
            status="healthy",
            details=f"Valid VIEWER-only config & {env_file.name} present",
            is_local=True,
        )

    async def check(self) -> HealthReport:
        components: list[ComponentHealth] = []
        data_dir = get_data_dir(self.config, account_name=self.account_name)

        # 1. Controller Process & Heartbeat
        uptime = int(time.time() - self.controller_start_time)
        hours, rem = divmod(uptime, 3600)
        mins, secs = divmod(rem, 60)
        pid_alive = isinstance(self.controller_pid, int) and self.controller_pid > 0 and _process_is_alive(self.controller_pid)
        if pid_alive:
            components.append(ComponentHealth(
                name="Controller Process",
                status="healthy",
                details=f"PID {self.controller_pid}, Uptime {hours}h {mins}m {secs}s",
                is_local=True,
            ))
        else:
            components.append(ComponentHealth(
                name="Controller Process",
                status="unhealthy",
                details=f"Controller PID {self.controller_pid} is not running",
                is_local=True,
            ))

        require_strict_hb = self.staging_read_only or self.production_read_only_pilot
        hb_path = data_dir / "telegram-heartbeat.json"
        if hb_path.is_file():
            try:
                hb_data = json.loads(hb_path.read_text(encoding="utf-8"))
                hb_ts = hb_data.get("timestamp") if isinstance(hb_data, Mapping) else None
                if hb_ts:
                    hb_dt = datetime.fromisoformat(str(hb_ts))
                    if hb_dt.tzinfo is None:
                        hb_dt = hb_dt.replace(tzinfo=timezone.utc)
                    age_seconds = max(0, int((datetime.now(timezone.utc) - hb_dt).total_seconds()))
                    st = "healthy" if age_seconds < 60 else ("degraded" if age_seconds < 180 else "unhealthy")
                    components.append(ComponentHealth(
                        name="Heartbeat Telemetry",
                        status=st,
                        details=f"Pulse {age_seconds}s ago (PID {hb_data.get('pid')})",
                        is_local=True,
                    ))
                elif require_strict_hb:
                    components.append(ComponentHealth(
                        name="Heartbeat Telemetry",
                        status="unhealthy",
                        details="Heartbeat file missing timestamp field",
                        is_local=True,
                    ))
            except Exception as exc:
                components.append(ComponentHealth(
                    name="Heartbeat Telemetry",
                    status="unhealthy" if require_strict_hb else "degraded",
                    details=f"Heartbeat file unreadable: {exc}",
                    is_local=True,
                ))
        elif require_strict_hb:
            components.append(ComponentHealth(
                name="Heartbeat Telemetry",
                status="unhealthy",
                details=f"Heartbeat file missing at {hb_path.name}",
                is_local=True,
            ))

        # 2. Telegram Polling
        if self.last_poll_time:
            poll_diff = int(time.time() - self.last_poll_time)
            if self.poll_error_count >= 5:
                poll_st = "unhealthy"
            elif poll_diff >= 120 or self.poll_error_count > 0:
                poll_st = "degraded"
            else:
                poll_st = "healthy"
            components.append(ComponentHealth(
                name="Telegram Polling",
                status=poll_st,
                details=f"Last poll {poll_diff}s ago, errors: {self.poll_error_count}",
                is_local=False,
            ))
        else:
            poll_st = (
                "unhealthy"
                if self.poll_error_count >= 5
                else ("degraded" if self.poll_error_count > 0 else "healthy")
            )
            components.append(ComponentHealth(
                name="Telegram Polling",
                status=poll_st,
                details=f"Active (errors: {self.poll_error_count})",
                is_local=False,
            ))

        if self.staging_read_only:
            components.append(self._validate_staging_config_and_files())

        # 3. Systemd Scheduler (Timer & Service)
        try:
            timer_st = await self.systemd_adapter.get_timer_status()
            timer_active = bool(timer_st.get("is_active", False))
            timer_enabled = bool(timer_st.get("is_enabled", False))
            if self.staging_read_only:
                if timer_active or timer_enabled:
                    components.append(ComponentHealth(
                        name="Systemd Timer",
                        status="unhealthy",
                        details=(
                            f"UNEXPECTED ACTIVATION in staging read-only mode: "
                            f"active={timer_active}, enabled={timer_enabled} ({timer_st.get('unit', 'unknown')})"
                        ),
                        is_local=True,
                    ))
                else:
                    components.append(ComponentHealth(
                        name="Systemd Timer",
                        status="isolated",
                        details="Intentionally disabled in staging read-only mode (scheduler isolated)",
                        is_local=True,
                    ))
            else:
                components.append(ComponentHealth(
                    name="Systemd Timer",
                    status="healthy" if timer_active else "degraded",
                    details=f"{timer_st.get('active_state', 'unknown')} (next: {timer_st.get('next_trigger', 'N/A')})",
                    is_local=True,
                ))
        except Exception as exc:
            components.append(ComponentHealth(
                name="Systemd Timer",
                status="unhealthy",
                details=f"Error checking timer: {exc}",
                is_local=True,
            ))

        try:
            svc_st = await self.systemd_adapter.get_service_status()
            last_res = svc_st.get("result", "unknown")
            svc_active = bool(svc_st.get("is_active", False))
            if self.staging_read_only:
                dl = DaemonLock(data_dir, config_path=self.config_path)
                daemon_lock_active = dl.is_active() or dl.path.exists()
                if svc_active or daemon_lock_active:
                    components.append(ComponentHealth(
                        name="Sender Service",
                        status="unhealthy",
                        details=(
                            f"UNEXPECTED ACTIVATION in staging read-only mode: "
                            f"service_active={svc_active}, daemon_lock_active={daemon_lock_active}"
                        ),
                        is_local=True,
                    ))
                elif last_res not in ("success", "unknown", "staging-isolated"):
                    components.append(ComponentHealth(
                        name="Sender Service",
                        status="degraded",
                        details=f"Unexpected sender result in staging: {last_res}",
                        is_local=True,
                    ))
                else:
                    components.append(ComponentHealth(
                        name="Sender Service",
                        status="isolated",
                        details="Intentionally disabled in staging read-only mode (sender hard-disabled)",
                        is_local=True,
                    ))
            else:
                svc_status = "healthy" if (svc_active or last_res in ("success", "unknown")) else "degraded"
                components.append(ComponentHealth(
                    name="Sender Service",
                    status=svc_status,
                    details=f"State: {svc_st.get('active_state')}, Last Result: {last_res}",
                    is_local=True,
                ))
        except Exception as exc:
            components.append(ComponentHealth(
                name="Sender Service",
                status="unhealthy",
                details=f"Error checking service: {exc}",
                is_local=True,
            ))

        # 4. Rust Engine Binary
        engine_bin = os.environ.get("DAILY_STREAK_ENGINE_BIN")
        if not engine_bin and isinstance(self.config.get("rust"), Mapping):
            raw_bin = self.config["rust"].get("binary_path")
            if raw_bin:
                engine_bin = str(raw_bin)
        if not engine_bin:
            candidate_bin = self.config_path.parent / "daily-streak-engine"
            if candidate_bin.is_file():
                engine_bin = str(candidate_bin)

        if engine_bin and Path(engine_bin).is_file():
            is_exec = os.access(engine_bin, os.X_OK)
            components.append(ComponentHealth(
                name="Rust Delivery Engine",
                status="healthy" if is_exec else "unhealthy",
                details=f"Path: {engine_bin} (executable: {is_exec})",
                is_local=True,
            ))
        else:
            missing_engine_status = (
                "unhealthy"
                if (
                    (self.staging_read_only or self.production_read_only_pilot)
                    and self.config.get("engine", {}).get("mode") == "rust_wss"
                )
                else "degraded"
            )
            components.append(ComponentHealth(
                name="Rust Delivery Engine",
                status=missing_engine_status,
                details="Native binary not found; falling back to python/playwright if configured",
                is_local=True,
            ))

        # 5. Session & Cookie File
        raw_cookie_file = self.config.get("cookie_file", "cookies.json")
        cookie_path = Path(raw_cookie_file)
        if not cookie_path.is_absolute():
            cookie_path = self.config_path.parent / cookie_path

        if cookie_path.is_file():
            try:
                data = json.loads(cookie_path.read_text(encoding="utf-8"))
                count = len(data) if isinstance(data, list) else 0
                components.append(ComponentHealth(
                    name="TikTok Session Cookies",
                    status="healthy" if count > 0 else "degraded",
                    details=f"{count} cookies loaded from {cookie_path.name}",
                    is_local=True,
                ))
            except Exception as exc:
                components.append(ComponentHealth(
                    name="TikTok Session Cookies",
                    status="unhealthy",
                    details=f"Malformed cookie file: {exc}",
                    is_local=True,
                ))
        else:
            components.append(ComponentHealth(
                name="TikTok Session Cookies",
                status="unhealthy",
                details=f"Cookie file not found at {cookie_path}",
                is_local=True,
            ))

        # 6. Data Directory Writability
        try:
            data_dir.mkdir(parents=True, exist_ok=True)
            test_file = data_dir / f".health_probe_{os.getpid()}_{int(time.time())}.tmp"
            test_file.write_text("probe", encoding="utf-8")
            test_file.unlink()
            components.append(ComponentHealth(
                name="Data Directory",
                status="healthy",
                details=f"Writable ({data_dir})",
                is_local=True,
            ))
        except Exception as exc:
            components.append(ComponentHealth(
                name="Data Directory",
                status="unhealthy",
                details=f"Cannot write to {data_dir}: {exc}",
                is_local=True,
            ))

        # 7. Locks & Pause State
        run_lock = RunLock(data_dir)
        is_running = run_lock.is_active()
        pause_store = PauseStore(data_dir)
        is_paused = pause_store.is_paused()

        if self.staging_read_only and is_running:
            components.append(ComponentHealth(
                name="Execution Lock (send.lock)",
                status="unhealthy",
                details="UNEXPECTED ACTIVATION: send.lock is active in staging read-only mode",
                is_local=True,
            ))
        elif self.staging_read_only:
            components.append(ComponentHealth(
                name="Execution Lock (send.lock)",
                status="isolated",
                details="Idle (sender execution hard-disabled)",
                is_local=True,
            ))
        else:
            components.append(ComponentHealth(
                name="Execution Lock (send.lock)",
                status="healthy",
                details="Busy (sending in progress)" if is_running else "Idle (ready)",
                is_local=True,
            ))

        if self.staging_read_only:
            components.append(ComponentHealth(
                name="Persistent Pause State",
                status="isolated",
                details="PAUSED (staging read-only)" if is_paused else "Inactive (scheduler isolated)",
                is_local=True,
            ))
        else:
            components.append(ComponentHealth(
                name="Persistent Pause State",
                status="degraded" if is_paused else "healthy",
                details="PAUSED (automated batches inhibited)" if is_paused else "Active (normal)",
                is_local=True,
            ))

        # Overall Status Resolution ("isolated" / "expected" are intentional non-failure states)
        statuses = [c.status for c in components]
        if "unhealthy" in statuses:
            overall = "unhealthy"
        elif "degraded" in statuses:
            overall = "degraded"
        else:
            overall = "healthy"

        if self.staging_read_only:
            env_mode: str | None = STAGING_READ_ONLY_LABEL
        elif self.production_read_only_pilot:
            env_mode = PRODUCTION_READ_ONLY_PILOT_LABEL
        else:
            env_mode = None

        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        return HealthReport(
            overall_status=overall,
            components=components,
            checked_at=now_str,
            environment_mode=env_mode,
        )
