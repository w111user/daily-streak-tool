"""Isolated systemd scheduler adapter with strict unit allowlists and read-back verification."""

from __future__ import annotations

import abc
import asyncio
import logging
import shutil
from typing import Any


logger = logging.getLogger(__name__)

ALLOWED_SYSTEMD_UNITS: frozenset[str] = frozenset({
    "daily-streak.timer",
    "daily-streak.service",
})


class SystemdAdapter(abc.ABC):
    """Abstract interface for inspecting and controlling systemd scheduler units."""

    @abc.abstractmethod
    async def get_timer_status(self) -> dict[str, Any]:
        """Return timer state (active, enabled, next_trigger, etc.)."""

    @abc.abstractmethod
    async def get_service_status(self) -> dict[str, Any]:
        """Return sender service state (active, sub_state, result, etc.)."""

    @abc.abstractmethod
    async def start_timer(self) -> tuple[bool, str]:
        """Enable and start the sender timer, returning (success, message)."""

    @abc.abstractmethod
    async def stop_timer(self) -> tuple[bool, str]:
        """Stop and disable the sender timer, returning (success, message)."""


class SystemdSchedulerAdapter(SystemdAdapter):
    """Production systemd adapter enforcing strict unit allowlists and parameter isolation."""

    def __init__(
        self,
        *,
        timer_unit: str = "daily-streak.timer",
        service_unit: str = "daily-streak.service",
        timeout_seconds: float = 5.0,
    ) -> None:
        if timer_unit not in ALLOWED_SYSTEMD_UNITS:
            raise ValueError(f"Unit {timer_unit} is not in the systemd allowlist: {ALLOWED_SYSTEMD_UNITS}")
        if service_unit not in ALLOWED_SYSTEMD_UNITS:
            raise ValueError(f"Unit {service_unit} is not in the systemd allowlist: {ALLOWED_SYSTEMD_UNITS}")

        self.timer_unit = timer_unit
        self.service_unit = service_unit
        self.timeout_seconds = timeout_seconds

    async def _run_systemctl(self, args: list[str]) -> tuple[int, str, str]:
        """Execute a user-mode systemctl command with fixed arguments and no shell."""
        systemctl_bin = shutil.which("systemctl")
        if not systemctl_bin:
            return -1, "", "systemctl binary not found"

        cmd = [systemctl_bin, "--user"] + args
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(),
                timeout=self.timeout_seconds,
            )
            return (
                proc.returncode if proc.returncode is not None else -1,
                stdout.decode("utf-8", errors="replace").strip(),
                stderr.decode("utf-8", errors="replace").strip(),
            )
        except asyncio.TimeoutError:
            logger.error("systemctl command timed out: %s", " ".join(cmd))
            return -1, "", f"Command timed out after {self.timeout_seconds}s"
        except Exception as exc:
            logger.exception("Failed to execute systemctl command: %s", cmd)
            return -1, "", str(exc)

    async def get_timer_status(self) -> dict[str, Any]:
        """Inspect timer active status, enablement, next trigger, and last trigger."""
        ret_active, out_active, _ = await self._run_systemctl(["is-active", self.timer_unit])
        ret_enabled, out_enabled, _ = await self._run_systemctl(["is-enabled", self.timer_unit])
        _, show_out, _ = await self._run_systemctl([
            "show",
            self.timer_unit,
            "--property=NextElapseUSecRealtime,LastTriggerUSec",
        ])

        next_trigger = "N/A"
        last_trigger = "N/A"
        for line in show_out.splitlines():
            if line.startswith("NextElapseUSecRealtime="):
                val = line.split("=", 1)[1].strip()
                if val and val != "0":
                    next_trigger = val
            elif line.startswith("LastTriggerUSec="):
                val = line.split("=", 1)[1].strip()
                if val and val != "0":
                    last_trigger = val

        is_active = (ret_active == 0 and out_active == "active")
        is_enabled = (ret_enabled == 0 and out_enabled == "enabled")

        return {
            "unit": self.timer_unit,
            "is_active": is_active,
            "active_state": out_active or "unknown",
            "is_enabled": is_enabled,
            "enabled_state": out_enabled or "unknown",
            "next_trigger": next_trigger,
            "last_trigger": last_trigger,
        }

    async def get_service_status(self) -> dict[str, Any]:
        """Inspect sender service active status, substate, result, and main PID."""
        ret_active, out_active, _ = await self._run_systemctl(["is-active", self.service_unit])
        _, show_out, _ = await self._run_systemctl([
            "show",
            self.service_unit,
            "--property=SubState,Result,MainPID,ExecMainCode,ExecMainStatus",
        ])

        props: dict[str, str] = {}
        for line in show_out.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                props[k.strip()] = v.strip()

        is_active = (ret_active == 0 and out_active == "active")
        pid_raw = props.get("MainPID")
        pid = int(pid_raw) if pid_raw and pid_raw.isdigit() and int(pid_raw) > 0 else None

        return {
            "unit": self.service_unit,
            "is_active": is_active,
            "active_state": out_active or "unknown",
            "sub_state": props.get("SubState", "unknown"),
            "result": props.get("Result", "unknown"),
            "main_pid": pid,
            "exit_code": props.get("ExecMainStatus"),
        }

    async def start_timer(self) -> tuple[bool, str]:
        """Enable and start the sender timer, verifying state via read-back."""
        ret, out, err = await self._run_systemctl(["start", self.timer_unit])
        if ret != 0:
            return False, f"Failed to start {self.timer_unit}: {err or out}"

        # Read-back verification
        st = await self.get_timer_status()
        if not st.get("is_active"):
            return False, f"Timer {self.timer_unit} was started but is not reporting active state."

        return True, f"Timer {self.timer_unit} is active."

    async def stop_timer(self) -> tuple[bool, str]:
        """Stop and disable the sender timer, verifying state via read-back."""
        ret, out, err = await self._run_systemctl(["stop", self.timer_unit])
        if ret != 0:
            return False, f"Failed to stop {self.timer_unit}: {err or out}"

        # Read-back verification
        st = await self.get_timer_status()
        if st.get("is_active"):
            return False, f"Timer {self.timer_unit} was stopped but is still reporting active state."

        return True, f"Timer {self.timer_unit} stopped successfully."


class MockSystemdAdapter(SystemdAdapter):
    """Deterministic in-memory systemd adapter for unit testing and offline development."""

    def __init__(
        self,
        *,
        timer_active: bool = True,
        timer_enabled: bool = True,
        service_active: bool = False,
        next_trigger: str = "2026-11-24 00:00:00 +07",
        last_result: str = "success",
    ) -> None:
        self.timer_active = timer_active
        self.timer_enabled = timer_enabled
        self.service_active = service_active
        self.next_trigger = next_trigger
        self.last_result = last_result
        self.calls: list[str] = []

    async def get_timer_status(self) -> dict[str, Any]:
        return {
            "unit": "daily-streak.timer",
            "is_active": self.timer_active,
            "active_state": "active" if self.timer_active else "inactive",
            "is_enabled": self.timer_enabled,
            "enabled_state": "enabled" if self.timer_enabled else "disabled",
            "next_trigger": self.next_trigger,
            "last_trigger": "2026-11-23 00:00:00 +07",
        }

    async def get_service_status(self) -> dict[str, Any]:
        return {
            "unit": "daily-streak.service",
            "is_active": self.service_active,
            "active_state": "active" if self.service_active else "inactive",
            "sub_state": "running" if self.service_active else "dead",
            "result": self.last_result,
            "main_pid": 12345 if self.service_active else None,
            "exit_code": "0",
        }

    async def start_timer(self) -> tuple[bool, str]:
        self.calls.append("start_timer")
        self.timer_active = True
        return True, "Timer daily-streak.timer is active (mock)."

    async def stop_timer(self) -> tuple[bool, str]:
        self.calls.append("stop_timer")
        self.timer_active = False
        return True, "Timer daily-streak.timer stopped successfully (mock)."
