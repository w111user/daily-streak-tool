"""Offline setup diagnostics for desktop and server installations."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Any, Mapping

from daily_streak.browser import discover_browser_executable, get_user_data_dir
from daily_streak.config import load_config
from daily_streak.delivery_engine import (
    EngineMode,
    get_engine_capability,
    resolve_engine_mode,
)
from daily_streak.paths import get_data_dir
from daily_streak.schedule import schedule_from_config


class CheckStatus(str, Enum):
    PASS = "pass"
    WARN = "warn"
    FAIL = "fail"


@dataclass(frozen=True, slots=True)
class DoctorCheck:
    name: str
    status: CheckStatus
    message: str

    def to_dict(self) -> dict[str, str]:
        return {"name": self.name, "status": self.status.value, "message": self.message}


@dataclass(slots=True)
class DoctorReport:
    checks: list[DoctorCheck] = field(default_factory=list)

    def add(self, name: str, status: CheckStatus, message: str) -> None:
        self.checks.append(DoctorCheck(name, status, message))

    @property
    def pass_count(self) -> int:
        return sum(check.status is CheckStatus.PASS for check in self.checks)

    @property
    def warn_count(self) -> int:
        return sum(check.status is CheckStatus.WARN for check in self.checks)

    @property
    def fail_count(self) -> int:
        return sum(check.status is CheckStatus.FAIL for check in self.checks)

    def to_dict(self) -> dict[str, object]:
        return {
            "checks": [check.to_dict() for check in self.checks],
            "summary": {
                "pass": self.pass_count,
                "warn": self.warn_count,
                "fail": self.fail_count,
            },
        }


def collect_doctor_report(
    config_path: str | Path,
    *,
    cli_override: str | None = None,
    check_browser: bool | None = None,
) -> tuple[DoctorReport, dict[str, Any] | None]:
    """Inspect local configuration without starting a browser or sending data."""

    report = DoctorReport()
    python_status = CheckStatus.PASS if sys.version_info >= (3, 10) else CheckStatus.FAIL
    report.add(
        "python",
        python_status,
        f"Python {sys.version.split()[0]}" + ("" if python_status is CheckStatus.PASS else "; Python 3.10+ is required"),
    )

    path = Path(config_path)
    try:
        config = load_config(path)
    except FileNotFoundError:
        report.add("config", CheckStatus.FAIL, f"Configuration file not found: {path}")
        return report, None
    except Exception as exc:
        report.add("config", CheckStatus.FAIL, f"Configuration cannot be parsed: {exc}")
        return report, None
    report.add("config", CheckStatus.PASS, f"Configuration loaded from {path}")

    try:
        schedule = schedule_from_config(config)
    except ValueError as exc:
        report.add("schedule", CheckStatus.FAIL, str(exc))
    else:
        report.add(
            "schedule",
            CheckStatus.PASS,
            f"Daily at {schedule.time_text} {schedule.timezone}",
        )

    raw_recipients = config.get("recipients", [])
    recipients = raw_recipients if isinstance(raw_recipients, list) else []
    recipient_status = CheckStatus.PASS if recipients else CheckStatus.WARN
    report.add("recipients", recipient_status, f"{len(recipients)} configured")

    raw_videos = config.get("videos", [])
    videos = [item for item in raw_videos if isinstance(item, str) and item.strip()] if isinstance(raw_videos, list) else []
    video_status = CheckStatus.PASS if videos else CheckStatus.WARN
    report.add("videos", video_status, f"{len(videos)} configured")

    from daily_streak.videos import ContentType, extract_content_item_from_url
    photo_posts = [v for v in videos if extract_content_item_from_url(v)[1] == ContentType.PHOTO_UNSUPPORTED or "/photo/" in v]
    if photo_posts:
        report.add(
            "video_content_compatibility",
            CheckStatus.WARN,
            f"{len(photo_posts)} photo carousel URL(s) detected in videos list (unsupported for Video Card delivery): {photo_posts}",
        )
    else:
        report.add(
            "video_content_compatibility",
            CheckStatus.PASS,
            "All configured direct video URLs match standard video format",
        )

    data_dir = get_data_dir(config)
    try:
        probe_directory = _nearest_existing_directory(data_dir)
        descriptor, temporary_name = tempfile.mkstemp(dir=probe_directory, prefix=".doctor-")
        os.close(descriptor)
        Path(temporary_name).unlink(missing_ok=True)
    except Exception as exc:
        report.add("data_dir", CheckStatus.FAIL, f"Not writable: {data_dir} ({exc})")
    else:
        if data_dir.exists():
            message = f"Writable: {data_dir}"
        else:
            message = f"Parent is writable; data directory can be created: {data_dir}"
        report.add("data_dir", CheckStatus.PASS, message)

    _add_cookie_check(report, config)
    _add_session_context_check(report, config, cli_override=cli_override)
    _add_engine_checks(report, config, cli_override=cli_override, config_path=path)

    engine_mode = resolve_engine_mode(config, cli_override=cli_override)
    should_check_browser = (
        check_browser
        if check_browser is not None
        else (engine_mode == EngineMode.PLAYWRIGHT.value)
    )
    if should_check_browser:
        _add_browser_checks(report, config)
    return report, config


def _add_engine_checks(
    report: DoctorReport,
    config: Mapping[str, Any],
    cli_override: str | None = None,
    config_path: str | Path | None = None,
) -> None:
    try:
        from daily_streak.delivery_engine import resolve_engine

        resolution = resolve_engine(config, cli_override=cli_override)
        engine_mode = resolution.mode
        cap = get_engine_capability(engine_mode)
    except Exception as exc:
        report.add("engine", CheckStatus.FAIL, f"Invalid engine configuration: {exc}")
        return

    source_desc = f" (source: {resolution.source})" if resolution.source != "default" else ""
    report.add(
        "engine",
        CheckStatus.PASS,
        f"Delivery engine: {engine_mode} ({cap.display_name}){source_desc}",
    )

    if engine_mode == EngineMode.RUST_WSS.value or engine_mode == EngineMode.RUST_WSS:
        from daily_streak.rust_adapter import resolve_rust_engine_binary

        res = resolve_rust_engine_binary(config=config, config_path=config_path)
        if res.is_valid:
            report.add(
                "rust_engine",
                CheckStatus.PASS,
                f"Rust engine binary found and executable ({res.source}): {res.path}",
            )
        elif res.exists and not res.executable:
            report.add(
                "rust_engine",
                CheckStatus.FAIL,
                res.error or f"Rust engine binary found but lacks execute permission: {res.path}",
            )
        elif res.explicit:
            report.add(
                "rust_engine",
                CheckStatus.FAIL,
                res.error or f"Configured Rust engine binary not found ({res.source}): {res.path}",
            )
        else:
            report.add(
                "rust_engine",
                CheckStatus.WARN,
                "Rust engine binary not found. Set DAILY_STREAK_ENGINE_BIN, config engine.binary_path, or place daily-streak-engine in staging/system path.",
            )
        report.add(
            "browser_isolation",
            CheckStatus.PASS,
            "Rust WSS mode active: Chromium browser startup is disabled and isolated.",
        )


def _add_cookie_check(report: DoctorReport, config: Mapping[str, Any]) -> None:
    cookie_path = Path(str(config.get("cookie_file", "cookies.json")))
    if not cookie_path.exists():
        report.add("cookies", CheckStatus.WARN, f"Cookie file not found: {cookie_path}")
        return
    try:
        value = json.loads(cookie_path.read_text(encoding="utf-8"))
        if not isinstance(value, list):
            raise ValueError("cookie export must be a JSON list")
    except Exception as exc:
        report.add("cookies", CheckStatus.FAIL, f"Cookie file is not parseable: {exc}")
        return

    names = {c.get("name") for c in value if isinstance(c, dict)}
    has_session = "sessionid" in names or "sessionid_ss" in names
    has_ttwid = "ttwid" in names
    if has_session and has_ttwid:
        report.add(
            "cookies",
            CheckStatus.PASS,
            f"Cookie export is parseable with valid session context (sessionid, ttwid): {cookie_path}",
        )
    elif has_session:
        report.add("cookies", CheckStatus.PASS, f"Cookie export is parseable with sessionid: {cookie_path}")
    else:
        report.add("cookies", CheckStatus.WARN, f"Cookie export is parseable but missing sessionid: {cookie_path}")


def _add_session_context_check(
    report: DoctorReport,
    config: Mapping[str, Any],
    cli_override: str | None = None,
) -> None:
    from daily_streak.session_context import mask_device_id, resolve_session_context

    cookie_path = Path(str(config.get("cookie_file", "cookies.json")))
    engine_mode = resolve_engine_mode(config, cli_override=cli_override)
    res = resolve_session_context(
        cookie_path,
        explicit_device_id=config.get("device_id"),
        config=config,
        allow_legacy_env=True,
    )
    if res.is_valid:
        report.add(
            "session_context",
            CheckStatus.PASS,
            f"Device ID resolved from {res.source}: {mask_device_id(res.device_id)}",
        )
    else:
        if engine_mode in (EngineMode.RUST_WSS.value, EngineMode.RUST_WSS, "rust"):
            report.add(
                "session_context",
                CheckStatus.FAIL,
                f"Missing required device_id for {engine_mode} engine. "
                "Run 'streak session recover-device' to discover and persist it.",
            )
        else:
            report.add(
                "session_context",
                CheckStatus.WARN,
                "Device ID not resolved (optional for Playwright browser automation).",
            )


def _nearest_existing_directory(path: Path) -> Path:
    """Find a writable probe parent without creating the configured data path."""

    candidate = path
    while not candidate.exists():
        parent = candidate.parent
        if parent == candidate:
            break
        candidate = parent
    if not candidate.is_dir():
        raise NotADirectoryError(candidate)
    return candidate


def _add_browser_checks(report: DoctorReport, config: Mapping[str, Any]) -> None:
    raw_tiktok = config.get("tiktok", {})
    tiktok_config: Mapping[str, Any] = raw_tiktok if isinstance(raw_tiktok, Mapping) else {}
    preferred = tiktok_config.get("browser_executable") or tiktok_config.get("executable_path")
    executable = discover_browser_executable(preferred)
    if executable:
        report.add("browser", CheckStatus.PASS, f"Browser executable found: {executable}")
    else:
        report.add(
            "browser",
            CheckStatus.WARN,
            "No system Chrome/Chromium found; Playwright Chromium may be used if installed.",
        )

    playwright_available = importlib.util.find_spec("playwright") is not None
    report.add(
        "playwright",
        CheckStatus.PASS if playwright_available else CheckStatus.WARN,
        "Playwright package is available" if playwright_available else "Playwright package is not installed",
    )

    profile_dir = get_user_data_dir(tiktok_config)
    report.add("profile", CheckStatus.PASS, f"Browser profile directory: {profile_dir}")
    headless = bool(tiktok_config.get("headless", False))
    if headless:
        report.add("display", CheckStatus.PASS, "Headless browser mode is enabled")
    elif sys.platform.startswith("linux") and not os.environ.get("DISPLAY"):
        report.add(
            "display",
            CheckStatus.WARN,
            "Headed browser mode has no DISPLAY; enable tiktok.headless or run under xvfb-run.",
        )
    else:
        report.add("display", CheckStatus.PASS, "Headed browser mode has a display environment")
