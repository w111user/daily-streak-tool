"""First-class command-line interface for Daily Streak Tool v2."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
from datetime import datetime, timezone
import getpass
import json
import logging
import os
from pathlib import Path
import sys
from typing import Any, Callable, Mapping, Sequence, TextIO

from daily_streak import __version__
from daily_streak.config import DEFAULT_CONFIG_PATH, load_config
from daily_streak.doctor import CheckStatus, DoctorReport, collect_doctor_report
from daily_streak.history import RunHistoryStore
from daily_streak.models import RunSummary
from daily_streak.paths import get_data_dir
from daily_streak.schedule import next_run, schedule_from_config
from daily_streak.state import DailyStateStore, normalize_username


logger = logging.getLogger(__name__)

EXIT_OK = 0
EXIT_RECIPIENT_FAILURES = 1
EXIT_CONFIGURATION = 2
EXIT_RUNTIME = 3
EXIT_INTERRUPTED = 130

SenderFactory = Callable[[Mapping[str, Any]], Any]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="streak", description="Daily Streak Tool v2 command line")
    parser.add_argument(
        "--version",
        action="version",
        version=f"daily-streak-tool {__version__}",
        help="Show program's version number and exit",
    )
    parser.add_argument("-a", "--account", default=None, help="Named account instance (e.g. account-1)")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="Path to config.json")
    parser.add_argument("--engine", choices=["rust_wss", "playwright", "rust"], default=None, help="Execution engine (rust_wss or playwright)")
    parser.add_argument("--verbose", action="store_true", help="Enable debug logging on stderr")
    commands = parser.add_subparsers(dest="command", required=True)

    status = commands.add_parser("status", help="Show local daily state without launching a browser")
    status.add_argument("--json", action="store_true", dest="json_output", help="Emit JSON only on stdout")

    send = commands.add_parser("send", help="Send configured daily links")
    send.add_argument("--force", action="store_true", help="Ignore today’s completed-recipient state")
    send.add_argument(
        "--override-unresolved",
        action="store_true",
        dest="override_unresolved",
        help="Explicitly override hold on unresolved prior submissions (WARNING: may cause duplicate sends)",
    )
    send.add_argument("--dry-run", action="store_true", help="Execute send pipeline in dry-run mode without sending messages")
    send.add_argument(
        "--observer-live-test",
        action="store_true",
        dest="observer_live_test",
        help="Execute a controlled, one-shot Playwright live send experiment with DOM and network observers",
    )
    send.add_argument(
        "--recipient",
        type=str,
        default=None,
        help="Target recipient username (with optional '@') for targeted delivery or one-shot observer test; filters send to exactly one matching recipient",
    )
    send.add_argument(
        "--video",
        type=str,
        default=None,
        help="Target video URL for one-shot observer test",
    )
    send.add_argument(
        "--observation-window",
        type=float,
        default=15.0,
        help="Duration in seconds for bounded post-send observation (default: 15.0)",
    )
    send.add_argument("--json", action="store_true", dest="json_output", help="Emit JSON only on stdout")

    doctor = commands.add_parser("doctor", help="Check local CLI/server setup without sending")
    doctor.add_argument("--json", action="store_true", dest="json_output", help="Emit JSON only on stdout")
    doctor.add_argument(
        "--check-browser",
        action="store_true",
        dest="check_browser",
        help="Explicitly run browser and Playwright checks even when rust_wss engine is active",
    )

    history = commands.add_parser("history", help="Show recent local run history")
    history.add_argument("--limit", type=_positive_int, default=10, help="Number of recent runs (default: 10)")
    history.add_argument("--json", action="store_true", dest="json_output", help="Emit JSON only on stdout")

    daemon = commands.add_parser("daemon", help="Run the scheduled server daemon")
    daemon.add_argument("--status", action="store_true", help="Check daemon status and exit")
    daemon.add_argument("--stop", action="store_true", help="Stop running background daemon")
    daemon.add_argument("--json", action="store_true", dest="json_output", help="Emit JSON only on stdout")

    accounts = commands.add_parser("accounts", help="Manage named account instances")
    account_commands = accounts.add_subparsers(dest="account_command", required=True)

    acc_list = account_commands.add_parser("list", help="List all configured accounts")
    acc_list.add_argument("--json", action="store_true", dest="json_output", help="Emit JSON only on stdout")

    acc_create = account_commands.add_parser("create", help="Create a new named account instance")
    acc_create.add_argument("name", help="Account name (alphanumeric, hyphens, underscores)")
    acc_create.add_argument("--copy-from", default=None, help="Account name or config path to copy settings from")
    acc_create.add_argument("--cookie-file", default=None, help="Path to cookies file for this account")
    acc_create.add_argument("--schedule-time", default=None, help="Daily run time (HH:MM)")
    acc_create.add_argument("--schedule-timezone", default=None, help="Schedule timezone (e.g. Asia/Ho_Chi_Minh)")
    acc_create.add_argument("--run-on-start", action="store_true", help="Run sender immediately on daemon start")
    acc_create.add_argument("--json", action="store_true", dest="json_output", help="Emit JSON only on stdout")

    acc_status = account_commands.add_parser("status", help="Show status of accounts and daemon instances")
    acc_status.add_argument("name", nargs="?", default=None, help="Account name (optional; shows all if omitted)")
    acc_status.add_argument("--json", action="store_true", dest="json_output", help="Emit JSON only on stdout")

    acc_start = account_commands.add_parser("start", help="Start background daemon for an account")
    acc_start.add_argument("name", help="Account name to start daemon for")
    acc_start.add_argument("--json", action="store_true", dest="json_output", help="Emit JSON only on stdout")

    acc_stop = account_commands.add_parser("stop", help="Stop background daemon for an account")
    acc_stop.add_argument("name", help="Account name to stop daemon for")
    acc_stop.add_argument("--timeout", type=float, default=10.0, help="Stop timeout seconds (default: 10)")
    acc_stop.add_argument("--json", action="store_true", dest="json_output", help="Emit JSON only on stdout")

    acc_logs = account_commands.add_parser("logs", help="Tail daemon logs for an account")
    acc_logs.add_argument("name", help="Account name")
    acc_logs.add_argument("-n", "--lines", type=_positive_int, default=50, help="Number of log lines to show (default: 50)")
    acc_logs.add_argument("--json", action="store_true", dest="json_output", help="Emit JSON only on stdout")

    commands.add_parser("tui", help="Run the optional interactive Textual frontend")
    commands.add_parser("telegram-controller", help="Run the independent Telegram remote controller")

    recipients = commands.add_parser("recipients", help="Inspect or discover DM recipients")
    recipient_commands = recipients.add_subparsers(dest="recipient_command", required=True)
    for name, help_text in (
        ("list", "List configured recipients without launching a browser"),
        ("scan", "Scan currently visible TikTok DM conversations"),
        ("resolve", "Resolve configured display names to TikTok usernames"),
        ("refresh-streaks", "Refresh streak status from TikTok Android UI for configured recipients (read-only)"),
    ):
        child = recipient_commands.add_parser(name, help=help_text)
        child.add_argument("--json", action="store_true", dest="json_output", help="Emit JSON only on stdout")
        if name == "refresh-streaks":
            child.add_argument("--device", dest="device_id", default=None, help="Target Android device serial/ID")
        if name == "list":
            child.add_argument("--show-streaks", action="store_true", help="Display cached TikTok streak status")


    videos = commands.add_parser("videos", help="Inspect configured video links")
    video_commands = videos.add_subparsers(dest="video_command", required=True)
    video_list = video_commands.add_parser("list", help="List configured videos")
    video_list.add_argument("--json", action="store_true", dest="json_output", help="Emit JSON only on stdout")

    settings = commands.add_parser("settings", help="Inspect or change delivery engine settings")
    settings.add_argument("--engine", choices=["rust_wss", "playwright", "rust"], default=None, help="Configure delivery engine mode")
    settings.add_argument("--show", action="store_true", help="Show current delivery engine mode")
    settings.add_argument("--json", action="store_true", dest="json_output", help="Emit JSON only on stdout")

    messages = commands.add_parser("messages", help="Inspect and verify TikTok DM messages")
    message_commands = messages.add_subparsers(dest="message_command", required=True)

    msg_list = message_commands.add_parser("list", help="List recent messages from DM history")
    msg_list.add_argument("--recipient", default=None, help="Target recipient username")
    msg_list.add_argument("--conversation-id", default=None, help="Canonical conversation ID")
    msg_list.add_argument("--cursor", type=int, default=None, help="Pagination cursor timestamp in Unix epoch microseconds (defaults to 24h ago when --recipient is specified)")
    msg_list.add_argument("--limit", type=int, default=50, help="Maximum number of messages to fetch")
    msg_list.add_argument("--json", action="store_true", dest="json_output", help="Emit JSON only on stdout")

    msg_check = message_commands.add_parser("check", help="Verify delivery outcomes against live DM history")
    msg_check.add_argument("--recipient", default=None, help="Target recipient username")
    msg_check.add_argument("--all", action="store_true", help="Verify all recent unconfirmed attempts")
    msg_check.add_argument("--json", action="store_true", dest="json_output", help="Emit JSON only on stdout")

    session = commands.add_parser("session", help="Inspect and manage authenticated session context and device identity")
    session_commands = session.add_subparsers(dest="session_command", required=True)

    sess_inspect = session_commands.add_parser("inspect", help="Inspect authenticated session context and device identity")
    sess_inspect.add_argument("--json", action="store_true", dest="json_output", help="Emit JSON only on stdout")

    sess_recover = session_commands.add_parser("recover-device", help="Discover and persist device ID from cookie, metadata, or legacy environment")
    sess_recover.add_argument("--device-id", default=None, help="Explicit device ID to associate and persist")
    sess_recover.add_argument("--json", action="store_true", dest="json_output", help="Emit JSON only on stdout")

    sess_validate = session_commands.add_parser("validate", help="Validate full context restoration and Python-to-Rust IPC pipeline")
    sess_validate.add_argument("--json", action="store_true", dest="json_output", help="Emit JSON only on stdout")

    auth = commands.add_parser("auth", help="Bootstrap and manage Telegram Controller Owner and Operator auth")
    auth_commands = auth.add_subparsers(dest="auth_command", required=True)

    auth_init = auth_commands.add_parser("init-owner", help="Claim initial Owner ID when Owner list is empty")
    auth_init.add_argument("telegram_user_id", type=_positive_int, help="Numeric Telegram user ID for the first Owner")
    auth_init.add_argument("--json", action="store_true", dest="json_output", help="Emit JSON only on stdout")

    auth_list = auth_commands.add_parser("list-owners", help="List configured numeric Telegram Owner IDs")
    auth_list.add_argument("--json", action="store_true", dest="json_output", help="Emit JSON only on stdout")

    auth_pw = auth_commands.add_parser("set-password", help="Set or rotate the shared Operator password interactively")
    auth_pw.add_argument("--enable", action="store_true", help="Also set telegram.operator_auth.enabled=true")
    auth_pw.add_argument("--json", action="store_true", dest="json_output", help="Emit JSON only on stdout")
    return parser


def _positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a positive integer") from exc
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return parsed


def main(argv: Sequence[str] | None = None) -> int:
    """Run the CLI and return a documented process exit status."""

    return run_cli(argv)


def run_cli(
    argv: Sequence[str] | None = None,
    *,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    sender_factory: SenderFactory | None = None,
    password_reader: Callable[[str], str] | None = None,
) -> int:
    """Testable CLI dispatcher; JSON-producing commands never log to stdout."""

    stdout = stdout or sys.stdout
    stderr = stderr or sys.stderr
    parser = build_parser()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        arguments = parser.parse_args(argv)
    _configure_logging(bool(arguments.verbose), stderr)

    account_name = getattr(arguments, "account", None)
    if account_name:
        from daily_streak.accounts import AccountManager

        raw_config_path = Path(arguments.config)
        acc_mgr = AccountManager(base_dir=raw_config_path.parent, default_config_path=raw_config_path)
        if arguments.config == str(DEFAULT_CONFIG_PATH):
            try:
                acc = acc_mgr.get_account(account_name)
                config_path = acc.config_path
            except ValueError:
                config_path = acc_mgr.accounts_dir / account_name / "config.json"
        else:
            config_path = Path(arguments.config)
    else:
        config_path = Path(arguments.config)

    def _load_and_tag_config(path: Path) -> dict[str, Any]:
        cfg = load_config(path)
        if account_name and "account_name" not in cfg:
            cfg["account_name"] = account_name
        if getattr(arguments, "engine", None):
            from daily_streak.delivery_engine import set_engine_mode
            set_engine_mode(cfg, arguments.engine)
            cfg.setdefault("runtime", {})["engine"] = arguments.engine
        if getattr(arguments, "dry_run", False):
            cfg["dry_run"] = True
        cfg["_config_path"] = str(path.resolve())
        return cfg

    try:
        if arguments.command == "doctor":
            return _run_doctor(
                config_path,
                bool(arguments.json_output),
                stdout,
                cli_override=getattr(arguments, "engine", None),
                check_browser=bool(getattr(arguments, "check_browser", False)) or None,
            )
        if arguments.command == "status":
            config = _load_and_tag_config(config_path)
            payload = status_payload(config, cli_override=getattr(arguments, "engine", None))
            _write_payload(payload, bool(arguments.json_output), stdout, _format_status)
            return EXIT_OK
        if arguments.command == "history":
            config = _load_and_tag_config(config_path)
            records = RunHistoryStore(get_data_dir(config, account_name=account_name)).load(arguments.limit)
            payload = {"history": records}
            _write_payload(payload, bool(arguments.json_output), stdout, _format_history)
            return EXIT_OK
        if arguments.command == "videos":
            config = _load_and_tag_config(config_path)
            videos = configured_videos(config)
            _write_payload({"videos": videos}, bool(arguments.json_output), stdout, _format_videos)
            return EXIT_OK
        if arguments.command == "recipients":
            config = _load_and_tag_config(config_path)
            show_streaks = bool(getattr(arguments, "show_streaks", False))
            config_modified = False
            if arguments.recipient_command == "list":
                recipients = configured_recipients(config)
            elif arguments.recipient_command == "refresh-streaks":
                device_id = getattr(arguments, "device_id", None)
                recipients = asyncio.run(_run_recipient_action(config, arguments.recipient_command, device_id=device_id))
                show_streaks = True
            elif arguments.recipient_command == "resolve":
                from daily_streak.recipient_repair import (
                    VerificationStatus,
                    apply_recipient_repair,
                    extract_recipient_uid,
                    validate_and_classify_profile,
                )

                raw_resolved = asyncio.run(_run_recipient_action(config, arguments.recipient_command))
                recs = configured_recipients(config)
                resolved_recipients = []

                # Index resolved profiles by numeric user_id
                prof_by_uid: dict[int, dict[str, Any]] = {}
                for p in raw_resolved:
                    p_uid = extract_recipient_uid(p)
                    if p_uid:
                        prof_by_uid[p_uid] = p

                for r in recs:
                    r_copy = dict(r)
                    cfg_uid = extract_recipient_uid(r_copy)
                    matched_prof = prof_by_uid.get(cfg_uid) if cfg_uid else None

                    if matched_prof is not None:
                        res = validate_and_classify_profile(r_copy, matched_prof)
                        if res.status == VerificationStatus.VERIFIED_USERNAME_CHANGE:
                            # Auto-repair configuration atomically
                            apply_recipient_repair(
                                config,
                                r_copy,
                                res,
                                config_path=config_path,
                            )
                            config_modified = True
                            r_copy["profile_resolved"] = True
                        elif res.status == VerificationStatus.VERIFIED_UNCHANGED:
                            r_copy["profile_resolved"] = True
                            if res.returned_nickname:
                                r_copy["name"] = res.returned_nickname
                                r_copy["display_name"] = res.returned_nickname
                            if res.avatar_url:
                                r_copy["avatar_url"] = res.avatar_url
                        else:
                            r_copy["profile_resolved"] = False
                    else:
                        r_copy["profile_resolved"] = False

                    # Normalize output fields
                    uid_str = str(cfg_uid) if cfg_uid else str(r_copy.get("uid") or "")
                    r_copy["uid"] = uid_str
                    r_copy["recipient_uid"] = uid_str
                    r_name = str(r_copy.get("display_name") or r_copy.get("name") or "").strip()
                    r_user = str(r_copy.get("username") or "").strip().lstrip("@")
                    r_copy["username"] = r_user
                    r_copy["name"] = r_name or r_user or uid_str
                    r_copy["display_name"] = r_copy["name"]
                    resolved_recipients.append(r_copy)

                recipients = resolved_recipients if recs else raw_resolved
            else:
                recipients = asyncio.run(_run_recipient_action(config, arguments.recipient_command))

            if show_streaks and arguments.recipient_command != "refresh-streaks":
                from daily_streak.streak_reader import StreakCache, format_streak_display

                cache = StreakCache(get_data_dir(config, account_name=account_name))
                enriched: list[dict[str, Any]] = []
                for item in recipients:
                    row = dict(item)
                    username = str(row.get("username") or "")
                    record = cache.get(username) if username else None
                    row["streak"] = record.to_dict() if record else None
                    row["streak_display"] = format_streak_display(record)
                    enriched.append(row)
                recipients = enriched

            payload = {"recipients": recipients, "config_modified": config_modified, "show_streaks": show_streaks}
            _write_payload(payload, bool(arguments.json_output), stdout, _format_recipients)
            return EXIT_OK

        if arguments.command == "settings":
            return _run_settings(config_path, arguments, stdout, stderr)

        if arguments.command == "messages":
            return _run_messages(config_path, arguments, stdout, stderr, account_name=account_name)

        if arguments.command == "session":
            return _run_session(config_path, arguments, stdout, stderr, account_name=account_name)

        if arguments.command == "send":
            config = _load_and_tag_config(config_path)
            from daily_streak.delivery_engine import (
                get_engine_capability,
                resolve_engine_mode,
            )

            resolved_engine = resolve_engine_mode(config, cli_override=getattr(arguments, "engine", None))
            engine_cap = get_engine_capability(resolved_engine)
            if not bool(arguments.json_output) and not getattr(arguments, "observer_live_test", False):
                print(f"Selected delivery engine: {resolved_engine} ({engine_cap.display_name})", file=stdout)

            if getattr(arguments, "observer_live_test", False):
                engine = getattr(arguments, "engine", None)
                if engine == "rust" or os.environ.get("DAILY_STREAK_ENGINE") == "rust":
                    _write_error(stderr, "Error: One-shot observer test strictly requires Playwright engine. Rust engine cannot be used.")
                    return EXIT_CONFIGURATION

                recipient_arg = getattr(arguments, "recipient", None)
                video_arg = getattr(arguments, "video", None)
                obs_window = float(getattr(arguments, "observation_window", 15.0))

                if not recipient_arg:
                    recs = configured_recipients(config)
                    if len(recs) != 1:
                        _write_error(stderr, f"Error: --observer-live-test requires exactly one recipient (found {len(recs)} in config, use --recipient <username>).")
                        return EXIT_CONFIGURATION
                    recipient_arg = recs[0].get("username")

                if not video_arg:
                    vids = configured_videos(config)
                    unique_vids = list(dict.fromkeys(vids))
                    if len(unique_vids) != 1:
                        _write_error(stderr, f"Error: --observer-live-test requires exactly one video asset (found {len(unique_vids)} in config, use --video <url>).")
                        return EXIT_CONFIGURATION
                    video_arg = unique_vids[0]

                from daily_streak.live_observer import PlaywrightSendExecutor
                executor = PlaywrightSendExecutor(
                    config,
                    recipient_arg,
                    video_arg,
                    data_dir=get_data_dir(config, account_name=account_name),
                    observation_window_seconds=obs_window,
                    allow_same_day=bool(getattr(arguments, "force", False)),
                )

                try:
                    executor.validate_preflight()
                except Exception as val_exc:
                    _write_error(stderr, f"Preflight validation failed: {val_exc}")
                    return EXIT_CONFIGURATION

                if not bool(arguments.json_output):
                    print("=" * 60, file=stdout)
                    print("PLAYWRIGHT OBSERVER ONE-SHOT LIVE SEND EXPERIMENT", file=stdout)
                    print(f"Sender account:     w11user", file=stdout)
                    print(f"Target recipient:   @{executor.target_username}", file=stdout)
                    print(f"Selected asset:     {video_arg}", file=stdout)
                    print(f"Observation window: {obs_window:.1f}s", file=stdout)
                    print("=" * 60, file=stdout)

                attempt = asyncio.run(executor.execute_one_shot_test())
                payload = attempt.to_dict()

                if bool(arguments.json_output):
                    _write_payload(payload, True, stdout, lambda _: "")
                else:
                    print(f"Attempt ID:         {attempt.attempt_id}", file=stdout)
                    print(f"Delivery Status:    {attempt.terminal_delivery_status}", file=stdout)
                    print(f"Send Action Reached:{attempt.send_action_reached}", file=stdout)
                    print(f"Observed Messages:  {len(attempt.observed_messages)}", file=stdout)
                    print(f"Observed Net Events:{len(attempt.observed_network_events)}", file=stdout)
                    if attempt.reconciliation_result:
                        print(f"Rationale:          {attempt.reconciliation_result.get('decision_rationale')}", file=stdout)
                        print(f"Evidence Classes:   {attempt.reconciliation_result.get('evidence_classes')}", file=stdout)

                return EXIT_OK if attempt.terminal_delivery_status == "verified" else EXIT_RECIPIENT_FAILURES

            # Handle targeted recipient and video filters for standard/dry-run send
            target_recipient = getattr(arguments, "recipient", None)
            if target_recipient:
                norm_req = normalize_username(target_recipient)
                filtered = [
                    r for r in configured_recipients(config)
                    if normalize_username(r.get("username", "")) == norm_req
                    or str(r.get("uid") or "").strip() == target_recipient.strip()
                ]
                if not filtered:
                    _write_error(stderr, f"Error: Recipient '{target_recipient}' not found in configured recipients.")
                    return EXIT_CONFIGURATION
                if len(filtered) > 1:
                    exact_matches = [
                        r for r in filtered
                        if str(r.get("username") or "").strip().lstrip("@") == target_recipient.strip().lstrip("@")
                    ]
                    if len(exact_matches) == 1:
                        filtered = exact_matches
                    else:
                        _write_error(stderr, f"Error: Ambiguous recipient '{target_recipient}' matches multiple configured entries.")
                        return EXIT_CONFIGURATION
                config["recipients"] = filtered

            target_video = getattr(arguments, "video", None)
            if target_video:
                config["videos"] = [target_video]

            summary = asyncio.run(
                _run_send(
                    config,
                    bool(arguments.force),
                    sender_factory,
                    override_unresolved=bool(getattr(arguments, "override_unresolved", False)),
                    config_path=config_path,
                )
            )
            _write_payload(summary_to_payload(summary), bool(arguments.json_output), stdout, _format_summary)
            if summary.setup_error:
                return EXIT_RUNTIME
            return EXIT_RECIPIENT_FAILURES if (summary.failed_count or summary.unconfirmed_count) else EXIT_OK
        if arguments.command == "daemon":
            if getattr(arguments, "status", False):
                config = _load_and_tag_config(config_path)
                from daily_streak.daemon import DaemonManager

                mgr = DaemonManager(config_path, account_name=account_name)
                status = mgr.get_status()
                payload = {
                    "status": status["status"],
                    "pid": status["pid"],
                    "schedule_time": status["schedule_time"],
                    "timezone": status["timezone"],
                    "next_run": status["next_run"],
                    "run_on_start": status["run_on_start"],
                    "last_run": status["last_run"],
                }
                if account_name:
                    payload["account_name"] = account_name
                _write_payload(payload, bool(arguments.json_output), stdout, _format_daemon_status)
                return EXIT_OK
            if getattr(arguments, "stop", False):
                from daily_streak.daemon import DaemonManager

                mgr = DaemonManager(config_path, account_name=account_name)
                stopped = mgr.stop()
                if stopped:
                    print("Daemon stopped.", file=stdout)
                    return EXIT_OK
                print("Stop signal sent; daemon may be finishing an in-progress batch.", file=stdout)
                return EXIT_OK
            engine_override = getattr(arguments, "engine", None)
            return asyncio.run(
                _run_daemon(
                    config_path,
                    sender_factory,
                    account_name=account_name,
                    engine_override=engine_override,
                )
            )
        if arguments.command == "accounts":
            from daily_streak.accounts import AccountManager

            mgr = AccountManager(base_dir=config_path.parent, default_config_path=config_path)
            if arguments.account_command == "list":
                accounts = mgr.list_accounts(include_default=True)
                payload = {
                    "accounts": [
                        {
                            "name": acc.name,
                            "config_path": str(acc.config_path),
                            "data_dir": str(acc.data_dir),
                            "cookie_file": str(acc.cookie_file) if acc.cookie_file else None,
                            "schedule_time": acc.schedule_time,
                            "schedule_timezone": acc.schedule_timezone,
                            "enabled": acc.enabled,
                        }
                        for acc in accounts
                    ]
                }
                _write_payload(payload, bool(arguments.json_output), stdout, _format_accounts)
                return EXIT_OK
            if arguments.account_command == "create":
                acc = mgr.create_account(
                    arguments.name,
                    copy_from=arguments.copy_from,
                    cookie_file=arguments.cookie_file,
                    schedule_time=arguments.schedule_time,
                    schedule_timezone=arguments.schedule_timezone,
                    run_on_start=arguments.run_on_start,
                )
                payload = {
                    "created": True,
                    "account": {
                        "name": acc.name,
                        "config_path": str(acc.config_path),
                        "data_dir": str(acc.data_dir),
                        "cookie_file": str(acc.cookie_file) if acc.cookie_file else None,
                    },
                }
                if bool(arguments.json_output):
                    _write_payload(payload, True, stdout, lambda _: "")
                else:
                    print(f"Created account '{acc.name}' at {acc.config_path}", file=stdout)
                return EXIT_OK
            if arguments.account_command == "status":
                if arguments.name:
                    status = mgr.get_status(arguments.name)
                    statuses = [status]
                else:
                    statuses = mgr.get_all_statuses()
                conflicts = mgr.check_conflicts()
                payload = {"statuses": statuses, "conflicts": conflicts}
                _write_payload(payload, bool(arguments.json_output), stdout, _format_account_status)
                return EXIT_OK
            if arguments.account_command == "start":
                pid = mgr.start_daemon(arguments.name)
                payload = {"started": True, "account": arguments.name, "pid": pid}
                if bool(arguments.json_output):
                    _write_payload(payload, True, stdout, lambda _: "")
                else:
                    print(f"Daemon for account '{arguments.name}' started with PID {pid}.", file=stdout)
                return EXIT_OK
            if arguments.account_command == "stop":
                stopped = mgr.stop_daemon(arguments.name, timeout=getattr(arguments, "timeout", 10.0))
                payload = {"stopped": stopped, "account": arguments.name}
                if bool(arguments.json_output):
                    _write_payload(payload, True, stdout, lambda _: "")
                else:
                    if stopped:
                        print(f"Daemon for account '{arguments.name}' stopped.", file=stdout)
                    else:
                        print(f"Stop signal sent to account '{arguments.name}'; daemon may be finishing an in-progress batch.", file=stdout)
                return EXIT_OK
            if arguments.account_command == "logs":
                lines = mgr.read_logs(arguments.name, max_lines=arguments.lines)
                payload = {"account": arguments.name, "logs": lines}
                if bool(arguments.json_output):
                    _write_payload(payload, True, stdout, lambda _: "")
                else:
                    for line in lines:
                        print(line, file=stdout)
                return EXIT_OK
        if arguments.command == "tui":
            # Validate configuration before starting terminal takeover, but
            # defer importing the optional TUI package until this command.
            load_config(config_path)
            from daily_streak.tui import TuiUnavailableError, run_tui

            tui_kwargs: dict[str, Any] = {}
            if account_name:
                tui_kwargs["account_name"] = account_name
            engine_override = getattr(arguments, "engine", None)
            if engine_override is not None:
                tui_kwargs["engine_override"] = engine_override
            try:
                return run_tui(config_path, **tui_kwargs)
            except TuiUnavailableError as exc:
                _write_error(stderr, str(exc))
                return EXIT_RUNTIME
        if arguments.command == "telegram-controller":
            return asyncio.run(
                _run_telegram_controller(
                    config_path,
                    stderr,
                    sender_factory,
                    account_name=account_name,
                )
            )
        if arguments.command == "auth":
            return _run_auth_command(
                arguments,
                config_path,
                account_name,
                stdout,
                stderr,
                password_reader=password_reader,
            )
    except FileNotFoundError as exc:
        _write_error(stderr, f"Configuration error: {exc}")
        return EXIT_CONFIGURATION
    except ValueError as exc:
        _write_error(stderr, f"Configuration error: {exc}")
        return EXIT_CONFIGURATION
    except (KeyboardInterrupt, asyncio.CancelledError):
        _write_error(stderr, "Interrupted.")
        return EXIT_INTERRUPTED
    except Exception as exc:
        from daily_streak.android_streak_reader import (
            AdbDeviceNotFoundError,
            AdbMultipleDevicesError,
            AdbUnavailableError,
        )
        from daily_streak.api_streak_reader import (
            ApiStreakAuthError,
            ApiStreakError,
            ApiStreakNetworkError,
            ApiStreakParseError,
        )

        if isinstance(exc, ApiStreakAuthError):
            _write_error(
                stderr,
                f"Lỗi xác thực TikTok API: {exc}\n"
                "Vui lòng kiểm tra file cookies.json hoặc làm mới cookie phiên đăng nhập TikTok.",
            )
            return EXIT_RUNTIME
        if isinstance(exc, ApiStreakNetworkError):
            _write_error(
                stderr,
                f"Lỗi mạng TikTok API: {exc}\n"
                "Không thể kết nối đến máy chủ TikTok streak. Vui lòng kiểm tra kết nối mạng.",
            )
            return EXIT_RUNTIME
        if isinstance(exc, ApiStreakParseError):
            _write_error(
                stderr,
                f"Lỗi phân tích TikTok API: {exc}\n"
                "Phản hồi từ máy chủ TikTok không hợp lệ hoặc cấu trúc dữ liệu đã thay đổi.",
            )
            return EXIT_RUNTIME
        if isinstance(exc, ApiStreakError):
            _write_error(stderr, f"Lỗi TikTok API streak reader: {exc}")
            return EXIT_RUNTIME

        if isinstance(exc, AdbUnavailableError):
            _write_error(
                stderr,
                f"Lỗi ADB: {exc}\n"
                "Vui lòng cài đặt Android Debug Bridge ('adb') và đảm bảo lệnh có trong PATH.",
            )
            return EXIT_RUNTIME
        if isinstance(exc, AdbDeviceNotFoundError):
            _write_error(
                stderr,
                f"Lỗi thiết bị Android: {exc}\n"
                "Vui lòng cắm điện thoại qua USB, bật USB Debugging, hoặc cấu hình 'android.device_id'.",
            )
            return EXIT_RUNTIME
        if isinstance(exc, AdbMultipleDevicesError):
            _write_error(
                stderr,
                f"Nhiều thiết bị Android: {exc}\n"
                "Vui lòng truyền cờ '--device <device_id>' hoặc cấu hình 'android.device_id' trong config.json.",
            )
            return EXIT_RUNTIME

        logger.exception("Command failed")
        _write_error(stderr, f"Runtime error: {exc}")
        return EXIT_RUNTIME
    raise AssertionError("Unhandled CLI command")


def status_payload(
    config: Mapping[str, Any],
    *,
    now: datetime | None = None,
    cli_override: str | None = None,
) -> dict[str, object]:
    """Build the browser-free status representation used by human and JSON output."""

    schedule = schedule_from_config(config)
    data_dir = get_data_dir(config)
    current = now or datetime.now(timezone.utc)
    local_now = current.astimezone(schedule.timezone) if current.tzinfo else current.replace(tzinfo=timezone.utc).astimezone(schedule.timezone)
    daily_state = DailyStateStore(data_dir).load(local_now.date().isoformat(), str(schedule.timezone))
    recipients = configured_recipients(config)
    completed = sum(
        1
        for recipient in recipients
        if isinstance(recipient.get("username"), str)
        and daily_state.is_completed(recipient["username"])
    )
    if not completed:
        state = "idle"
    elif recipients and completed >= len(recipients):
        state = "complete"
    else:
        state = "in progress"
    history = RunHistoryStore(data_dir).load(limit=1)
    raw_tiktok = config.get("tiktok", {})
    tiktok_config = raw_tiktok if isinstance(raw_tiktok, Mapping) else {}

    from daily_streak.daemon import DaemonManager
    daemon_mgr = DaemonManager(config_path=DEFAULT_CONFIG_PATH, config_loader=lambda _: dict(config))
    daemon_status = daemon_mgr.get_status()

    from daily_streak.delivery_engine import get_engine_capability, resolve_engine

    engine_res = resolve_engine(config, cli_override=cli_override)
    engine_cap = get_engine_capability(engine_res.mode)

    return {
        "name": "Daily Streak Tool v2",
        "state": state,
        "recipients": len(recipients),
        "completed_today": completed,
        "videos": len(configured_videos(config)),
        "last_run": history[-1] if history else None,
        "schedule": {
            "time": schedule.time_text,
            "timezone": str(schedule.timezone),
            "next_run": next_run(schedule, local_now).isoformat(),
        },
        "engine": {
            "mode": engine_res.mode,
            "display_name": engine_cap.display_name,
            "source": engine_res.source,
        },
        "daemon": {"status": daemon_status["status"], "pid": daemon_status["pid"]},
        "browser": {"headless": bool(tiktok_config.get("headless", False))},
        "data_dir": str(data_dir),
    }


async def _run_send(
    config: Mapping[str, Any],
    force: bool,
    sender_factory: SenderFactory | None,
    *,
    override_unresolved: bool = False,
    config_path: Path | None = None,
) -> RunSummary:
    if sender_factory is None:
        from daily_streak.daemon import create_sender

        sender_factory = create_sender
    from daily_streak.daemon import supports_kwarg

    if config_path is not None and supports_kwarg(sender_factory, "config_path"):
        sender = sender_factory(config, config_path=config_path)
    else:
        sender = sender_factory(config)

    if supports_kwarg(sender.send_daily_links, "override_unresolved"):
        return await sender.send_daily_links(
            force=force, override_unresolved=override_unresolved
        )
    return await sender.send_daily_links(force=force)


async def _run_daemon(
    config_path: Path,
    sender_factory: SenderFactory | None,
    *,
    account_name: str | None = None,
    engine_override: str | None = None,
) -> int:
    from daily_streak.daemon import DaemonRunner
    from daily_streak.lock import DaemonLockedError

    runner = DaemonRunner(
        config_path,
        account_name=account_name,
        sender_factory=sender_factory or _default_sender_factory(engine_override=engine_override),
        engine_override=engine_override,
    )
    try:
        await runner.run_forever()
    except DaemonLockedError as exc:
        logger.error(str(exc))
        return EXIT_RUNTIME
    return EXIT_OK


async def _run_telegram_controller(
    config_path: Path,
    stderr: TextIO,
    sender_factory: SenderFactory | None,
    account_name: str | None = None,
) -> int:
    config = load_config(config_path)
    if account_name and "account_name" not in config:
        config["account_name"] = account_name
    raw_telegram = config.get("telegram", {})
    telegram_cfg: Mapping[str, Any] = (
        raw_telegram if isinstance(raw_telegram, Mapping) else {}
    )

    if not bool(telegram_cfg.get("enabled")):
        _write_error(
            stderr,
            "Configuration error: 'telegram.enabled' is false in config.json.\n"
            "Set 'telegram.enabled: true' to run the Telegram remote controller.",
        )
        return EXIT_CONFIGURATION

    if not telegram_cfg.get("bot_token") or not telegram_cfg.get("chat_id"):
        _write_error(
            stderr,
            "Configuration error: 'telegram.bot_token' and 'telegram.chat_id' must be configured in config.json.",
        )
        return EXIT_CONFIGURATION

    if not bool(telegram_cfg.get("commands_enabled")):
        _write_error(
            stderr,
            "Configuration error: Telegram remote commands are disabled.\n"
            "Set 'telegram.commands_enabled: true' in config.json to enable remote control.",
        )
        return EXIT_CONFIGURATION

    try:
        import telegram
        import telegram.ext
    except ImportError:
        _write_error(
            stderr,
            "Error: python-telegram-bot is required to run the Telegram remote controller.\n"
            "Install the telegram extra using:\n"
            "  pip install 'daily-streak-tool[telegram]'\n"
            "or (from wheel):\n"
            "  pip install '<wheel-path>[telegram]'",
        )
        return EXIT_RUNTIME

    from daily_streak.telegram_controller import TelegramController

    controller = TelegramController(
        config_path,
        account_name=account_name,
        sender_factory=sender_factory or _default_sender_factory(),
    )
    await controller.run_forever()
    return EXIT_OK


def _default_sender_factory(engine_override: str | None = None) -> SenderFactory:
    from daily_streak.daemon import create_sender

    if engine_override:
        def factory(config: Mapping[str, Any], **kwargs: Any) -> Any:
            call_kwargs = dict(kwargs)
            passed_override = call_kwargs.pop("engine_override", None)
            eff_override = passed_override if passed_override is not None else engine_override
            return create_sender(config, engine_override=eff_override, **call_kwargs)
        return factory

    return create_sender


async def _run_recipient_action(
    config: Mapping[str, Any],
    action: str,
    *,
    device_id: str | None = None,
) -> list[dict[str, str]]:
    """Delegate recipient browser or Android work to the shared adapter."""

    from daily_streak.recipient_actions import refresh_streaks, resolve_recipients, scan_recipients

    if action == "scan":
        from daily_streak.delivery_engine import resolve_engine_mode
        eff_engine = resolve_engine_mode(config)
        if eff_engine == "rust_wss":
            from daily_streak.recipients import scan_native_direct_message_recipients
            return await asyncio.to_thread(scan_native_direct_message_recipients, config)
        return await scan_recipients(config)
    if action == "resolve":
        from daily_streak.delivery_engine import resolve_engine_mode
        eff_engine = resolve_engine_mode(config)
        if eff_engine == "rust_wss":
            from daily_streak.recipients import resolve_native_recipients
            from daily_streak.recipient_repair import extract_recipient_uid
            recs = configured_recipients(config)
            candidate_uids = [
                str(extract_recipient_uid(r))
                for r in recs
                if extract_recipient_uid(r) is not None
            ]
            if not candidate_uids:
                return recs
            return await asyncio.to_thread(resolve_native_recipients, candidate_uids, config)
        return await resolve_recipients(config, configured_recipients(config))
    if action == "refresh-streaks":
        return await refresh_streaks(config, configured_recipients(config), force=True, device_id=device_id)
    raise ValueError(f"Unknown recipient operation: {action}")



def _run_settings(
    config_path: Path,
    arguments: argparse.Namespace,
    stdout: TextIO,
    stderr: TextIO,
) -> int:
    from daily_streak.config import load_config, save_config
    from daily_streak.delivery_engine import (
        EngineMode,
        get_engine_capability,
        resolve_engine_mode,
        set_engine_mode,
    )

    try:
        config = load_config(config_path, missing_ok=(config_path == DEFAULT_CONFIG_PATH))
    except Exception as exc:
        _write_error(stderr, f"Configuration error: {exc}")
        return EXIT_CONFIGURATION

    current_mode = resolve_engine_mode(config)
    cap = get_engine_capability(current_mode)

    if getattr(arguments, "show", False):
        payload = {
            "engine": {
                "mode": current_mode,
                "display_name": cap.display_name,
                "description": cap.description,
            }
        }
        _write_payload(
            payload,
            bool(arguments.json_output),
            stdout,
            lambda p: f"Selected delivery engine: {p['engine']['mode']} ({p['engine']['display_name']})",
        )
        return EXIT_OK

    if getattr(arguments, "engine", None):
        try:
            new_mode = set_engine_mode(config, arguments.engine)
            save_config(config, config_path)
            reloaded = load_config(config_path)
            verified_mode = resolve_engine_mode(reloaded)
            verified_cap = get_engine_capability(verified_mode)
        except Exception as exc:
            _write_error(stderr, f"Failed to update engine mode: {exc}")
            return EXIT_CONFIGURATION

        payload = {
            "updated": True,
            "engine": {
                "mode": verified_mode,
                "display_name": verified_cap.display_name,
                "description": verified_cap.description,
            },
        }
        _write_payload(
            payload,
            bool(arguments.json_output),
            stdout,
            lambda p: f"Delivery engine updated to: {p['engine']['mode']} ({p['engine']['display_name']})",
        )
        return EXIT_OK

    if bool(arguments.json_output):
        payload = {
            "engine": {
                "mode": current_mode,
                "display_name": cap.display_name,
                "description": cap.description,
            }
        }
        _write_payload(payload, True, stdout, lambda _: "")
        return EXIT_OK

    print("Daily Streak Tool — Settings\n", file=stdout)
    print("Delivery Engine\n", file=stdout)
    print("  [1] Rust Native WebSocket", file=stdout)
    print("  [2] Playwright Browser\n", file=stdout)
    print(f"Current selection: {cap.display_name}\n", file=stdout)

    try:
        choice = input("Select engine: ").strip()
    except (EOFError, KeyboardInterrupt):
        print("\nCancelled.", file=stderr)
        return EXIT_INTERRUPTED

    if not choice:
        print(f"Selection unchanged: {current_mode} ({cap.display_name})", file=stdout)
        return EXIT_OK

    if choice == "1":
        target_mode = EngineMode.RUST_WSS
    elif choice == "2":
        target_mode = EngineMode.PLAYWRIGHT
    else:
        print(f"Error: Invalid selection '{choice}'. Please enter 1 or 2.", file=stderr)
        return EXIT_CONFIGURATION

    try:
        new_mode = set_engine_mode(config, target_mode)
        save_config(config, config_path)
        reloaded = load_config(config_path)
        verified_mode = resolve_engine_mode(reloaded)
        verified_cap = get_engine_capability(verified_mode)
    except Exception as exc:
        _write_error(stderr, f"Failed to save engine configuration: {exc}")
        return EXIT_CONFIGURATION

    print(f"Delivery engine updated to: {verified_mode} ({verified_cap.display_name})", file=stdout)
    return EXIT_OK


def _run_messages(
    config_path: Path,
    arguments: argparse.Namespace,
    stdout: TextIO,
    stderr: TextIO,
    *,
    account_name: str | None = None,
) -> int:
    from daily_streak.config import load_config
    from daily_streak.delivery_verification import DeliveryVerificationService, VerificationResult
    from daily_streak.live_observer import AttemptStore
    from daily_streak.paths import get_data_dir
    from daily_streak.rust_adapter import RustEngineClient
    from daily_streak.state import normalize_username

    try:
        config = load_config(config_path, missing_ok=(config_path == DEFAULT_CONFIG_PATH))
    except Exception as exc:
        _write_error(stderr, f"Configuration error: {exc}")
        return EXIT_CONFIGURATION

    # Resolve cookies path
    cookie_val = config.get("cookie_file") or "cookies.json"
    p = Path(str(cookie_val)).expanduser()
    resolved_cookie = p.resolve() if p.is_absolute() else (config_path.parent / p).resolve()

    subcmd = getattr(arguments, "message_command", None)

    if subcmd == "list":
        limit = getattr(arguments, "limit", 50)
        target_recipient = getattr(arguments, "recipient", None)
        target_cid = getattr(arguments, "conversation_id", None)
        target_uid = None

        raw_cursor = getattr(arguments, "cursor", None)
        if raw_cursor is not None and raw_cursor < 0:
            _write_error(stderr, "Error: --cursor must be a non-negative integer (Unix epoch microseconds)")
            return EXIT_CONFIGURATION

        if raw_cursor is not None:
            cursor = raw_cursor
        elif target_recipient or target_cid:
            import time
            cursor = int((time.time() - 86400) * 1_000_000)
        else:
            cursor = 0

        if target_recipient and not target_cid:
            norm_target = normalize_username(target_recipient)
            # Check configured recipients
            for r in configured_recipients(config):
                r_user = normalize_username(r.get("username", ""))
                r_uid = str(r.get("uid") or "").strip()
                if norm_target in (r_user, r_uid):
                    target_uid = r_uid or None
                    if r.get("conversation_id"):
                        target_cid = str(r["conversation_id"])
                    break

        try:
            with RustEngineClient() as client:
                # If target recipient still needs resolution to conversation_id
                if target_recipient and not target_cid and not target_uid:
                    # Scan conversations to find matching recipient
                    convs = client.scan_conversations(cursor=0, limit=100, cookies_path=resolved_cookie)
                    norm_target = normalize_username(target_recipient)
                    for c in convs:
                        c_user = normalize_username(c.get("username", ""))
                        c_uid = str(c.get("recipient_uid") or "").strip()
                        if norm_target in (c_user, c_uid):
                            target_cid = c.get("conversation_id")
                            target_uid = c_uid or None
                            break

                # If recipient was specified, but could not be resolved to conversation_id or participant_uid:
                # Do not fall back to fetching messages across all conversations.
                if target_recipient and not target_cid and not target_uid:
                    if getattr(arguments, "json_output", False):
                        print("[]", file=stdout)
                        return EXIT_OK
                    _write_error(
                        stderr,
                        f"Recipient '@{target_recipient}' could not be resolved to a known conversation or UID.",
                    )
                    return EXIT_RUNTIME

                messages = client.get_messages(
                    conversation_id=target_cid,
                    participant_uid=target_uid,
                    cursor=cursor,
                    limit=limit,
                    cookies_path=resolved_cookie,
                )
                if target_cid:
                    messages = [m for m in messages if m.get("conversation_id") == target_cid]
        except Exception as exc:
            _write_error(stderr, f"Failed to retrieve messages: {exc}")
            return EXIT_RUNTIME

        if getattr(arguments, "json_output", False):
            print(json.dumps(messages, ensure_ascii=False), file=stdout)
            return EXIT_OK

        print(f"Direct Message History ({len(messages)} messages fetched):", file=stdout)
        if not messages:
            print("  (No messages found)", file=stdout)
            return EXIT_OK

        for idx, msg in enumerate(messages, 1):
            create_us = msg.get("create_time_us")
            create_ms = msg.get("create_time_ms") or msg.get("create_time") or 0
            if create_us:
                ts_sec = create_us / 1_000_000.0
            elif create_ms > 100_000_000_000_000:
                ts_sec = create_ms / 1_000_000.0
            elif create_ms > 0:
                ts_sec = create_ms / 1000.0
            else:
                ts_sec = 0.0

            ts_str = ""
            if ts_sec > 0:
                from datetime import datetime, timezone
                ts_str = datetime.fromtimestamp(ts_sec, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

            cid = msg.get("conversation_id", "")
            sender = msg.get("sender_uid") or msg.get("sender") or ""
            mtype = msg.get("message_type")
            smid = msg.get("server_message_id")
            content = msg.get("content") or ""

            content_desc = ""
            try:
                cdata = json.loads(content) if isinstance(content, str) else {}
                if mtype == 8 or cdata.get("aweType") == 800:
                    content_desc = f"[VideoCard itemId={cdata.get('itemId')}]"
                elif "text" in cdata:
                    content_desc = f"Text: {cdata.get('text')[:40]}"
            except Exception:
                content_desc = content[:40] if isinstance(content, str) else ""

            type_label = f"Type {mtype}"
            if mtype == 8:
                type_label = "Type 8 (VideoCard)"
            elif mtype == 7:
                type_label = "Type 7 (Text)"

            print(
                f"  [{idx:2d}] {ts_str} | Conv: {cid} | Sender: {sender} | {type_label} | SMID: {smid} | {content_desc}",
                file=stdout,
            )
        return EXIT_OK

    elif subcmd == "check":
        data_dir = get_data_dir(config, account_name=account_name)
        attempt_store = AttemptStore(data_dir)
        target_recipient = getattr(arguments, "recipient", None)
        check_all = getattr(arguments, "all", False)

        def _get_att_user(att: Any) -> str:
            return getattr(att, "recipient_username", None) or getattr(att, "recipient", None) or ""

        target_attempts = []
        if target_recipient:
            norm_req = normalize_username(target_recipient)
            all_attempts = attempt_store.load_all()
            target_attempts = [
                a for a in all_attempts if normalize_username(_get_att_user(a)) == norm_req
            ]
            if not target_attempts:
                # Fall back to latest if matches
                latest = attempt_store.load_latest()
                if latest and normalize_username(_get_att_user(latest)) == norm_req:
                    target_attempts = [latest]
            if not target_attempts:
                _write_error(stderr, f"No delivery attempts found for recipient '{target_recipient}' in {data_dir}.")
                return EXIT_RUNTIME
        elif check_all:
            target_attempts = attempt_store.load_all()
            if not target_attempts:
                latest = attempt_store.load_latest()
                if latest:
                    target_attempts = [latest]
            if not target_attempts:
                print("No delivery attempts found to check.", file=stdout)
                return EXIT_OK
        else:
            latest = attempt_store.load_latest()
            if not latest:
                _write_error(stderr, "No recent delivery attempts found.")
                return EXIT_RUNTIME
            target_attempts = [latest]

        # Fetch message history with optimal cursor window
        cursor = 0
        min_start_ms = 0
        for att in target_attempts:
            st = getattr(att, "started_at", None)
            if st:
                try:
                    from datetime import datetime
                    dt = datetime.fromisoformat(str(st).replace("Z", "+00:00"))
                    t_ms = int(dt.timestamp() * 1000)
                    if min_start_ms == 0 or t_ms < min_start_ms:
                        min_start_ms = t_ms
                except Exception:
                    pass
        if min_start_ms > 0:
            cursor = (min_start_ms - 120_000) * 1000

        try:
            with RustEngineClient() as client:
                history_messages = client.get_messages(
                    cursor=cursor,
                    limit=100,
                    cookies_path=resolved_cookie,
                )
        except Exception as exc:
            _write_error(stderr, f"Failed to retrieve DM history for verification: {exc}")
            return EXIT_RUNTIME

        service = DeliveryVerificationService()
        results: list[VerificationResult] = []
        for att in target_attempts:
            res = service.verify_attempt(att.to_dict(), history_messages)
            results.append(res)

        if getattr(arguments, "json_output", False):
            payload = [
                {
                    "recipient": r.recipient,
                    "recipient_uid": r.recipient_uid,
                    "status": r.status.value,
                    "detail": r.detail,
                    "conversation_id": r.conversation_id,
                    "server_message_id": r.server_message_id,
                    "client_message_id": r.client_message_id,
                    "message_type": r.message_type,
                    "video_item_id": r.video_item_id,
                    "awe_type": r.awe_type,
                    "is_verified": r.is_verified,
                }
                for r in results
            ]
            print(json.dumps(payload, ensure_ascii=False), file=stdout)
            return EXIT_OK

        print(f"Delivery Verification Outcomes ({len(results)} attempt(s) checked):\n", file=stdout)
        for r in results:
            status_symbol = "✓" if r.is_verified else ("○" if r.status.value == "SKIPPED" else "✗")
            print(f"  [{status_symbol}] Recipient: @{r.recipient}", file=stdout)
            print(f"      Status:            {r.status.value}", file=stdout)
            print(f"      Detail:            {r.detail}", file=stdout)
            if r.server_message_id:
                print(f"      Server Message ID: {r.server_message_id}", file=stdout)
            if r.conversation_id:
                print(f"      Conversation ID:   {r.conversation_id}", file=stdout)
            if r.video_item_id:
                print(f"      Video Item ID:     {r.video_item_id}", file=stdout)
            print("", file=stdout)

        return EXIT_OK

    _write_error(stderr, f"Unknown messages sub-command: {subcmd}")
    return EXIT_CONFIGURATION


def _run_session(
    config_path: Path,
    arguments: argparse.Namespace,
    stdout: TextIO,
    stderr: TextIO,
    *,
    account_name: str | None = None,
) -> int:
    from daily_streak.config import load_config
    from daily_streak.session_context import (
        DeviceContext,
        extract_cookies_and_identity,
        get_device_context_path,
        load_device_context,
        mask_device_id,
        resolve_session_context,
        save_device_context,
        validate_device_id,
    )

    try:
        config = load_config(config_path, missing_ok=(config_path == DEFAULT_CONFIG_PATH))
    except Exception as exc:
        _write_error(stderr, f"Configuration error: {exc}")
        return EXIT_CONFIGURATION

    cookie_val = config.get("cookie_file") or "cookies.json"
    p = Path(str(cookie_val)).expanduser()
    resolved_cookie = p.resolve() if p.is_absolute() else (config_path.parent / p).resolve()

    subcmd = getattr(arguments, "session_command", None)

    if subcmd == "inspect":
        cookie_info = extract_cookies_and_identity(resolved_cookie)
        res = resolve_session_context(
            resolved_cookie,
            explicit_device_id=config.get("device_id"),
            config=config,
            allow_legacy_env=True,
        )

        from daily_streak.rust_adapter import find_rust_engine_binary
        binary_path = find_rust_engine_binary(config=config, config_path=config_path)
        ipc_capable = bool(res.is_valid and binary_path and binary_path.is_file())

        payload = {
            "cookie_file": str(resolved_cookie),
            "cookie_file_exists": resolved_cookie.exists(),
            "has_session_cookie": bool(cookie_info["session_id"]),
            "device_id_found": res.is_valid,
            "device_id": mask_device_id(res.device_id),
            "source": res.source,
            "account_fingerprint": (res.account_fingerprint[:8] + "...") if res.account_fingerprint else None,
            "persisted_context_path": str(res.context_path),
            "persisted_context_valid": res.persisted_valid,
            "persisted_error": res.persisted_error,
            "ipc_pipeline_ready": ipc_capable,
            "sources_checked": res.sources_checked,
        }

        if bool(arguments.json_output):
            print(json.dumps(payload, indent=2), file=stdout)
        else:
            print("=" * 60, file=stdout)
            print("TIKTOK SESSION CONTEXT & DEVICE IDENTITY", file=stdout)
            print("=" * 60, file=stdout)
            print(f"Cookie jar path:         {resolved_cookie} ({'EXISTS' if resolved_cookie.exists() else 'MISSING'})", file=stdout)
            print(f"Session authenticated:   {'YES' if cookie_info['session_id'] else 'NO'}", file=stdout)
            print(f"Device ID resolved:      {'YES' if res.is_valid else 'NO'}", file=stdout)
            print(f"Device ID:               {mask_device_id(res.device_id)}", file=stdout)
            print(f"Resolution source:       {res.source or '<none>'}", file=stdout)
            print(f"Account fingerprint:     {(res.account_fingerprint[:8] + '...') if res.account_fingerprint else '<none>'}", file=stdout)
            print(f"Persisted context path:  {res.context_path}", file=stdout)
            print(f"Persisted context valid: {'YES' if res.persisted_valid else 'NO' + (f' ({res.persisted_error})' if res.persisted_error else '')}", file=stdout)
            print(f"Python->Rust IPC ready:  {'YES' if ipc_capable else 'NO'}", file=stdout)
            print("=" * 60, file=stdout)

        return EXIT_OK if res.is_valid else EXIT_CONFIGURATION

    if subcmd == "recover-device":
        explicit_arg = getattr(arguments, "device_id", None)
        if explicit_arg:
            clean_arg = validate_device_id(explicit_arg)
            if not clean_arg:
                _write_error(stderr, f"Invalid device ID format: {explicit_arg}. Expected numeric ID (8-30 digits).")
                return EXIT_CONFIGURATION

        cookie_info = extract_cookies_and_identity(resolved_cookie)
        account_fp = cookie_info["account_fingerprint"]

        res = resolve_session_context(
            resolved_cookie,
            explicit_device_id=explicit_arg,
            config=config,
            allow_legacy_env=True,
            auto_persist=False,
        )

        if res.is_valid:
            if not account_fp:
                _write_error(
                    stderr,
                    f"Cannot persist device context: Cookie jar at {resolved_cookie} has no authenticated session ('sessionid' missing).\n"
                    "Please log in or export valid authenticated cookies first.",
                )
                return EXIT_CONFIGURATION

            now_iso = datetime.now(timezone.utc).isoformat()
            ctx = DeviceContext(
                device_id=res.device_id,
                source=res.source or "recovered",
                account_fingerprint=account_fp,
                created_at=now_iso,
                updated_at=now_iso,
            )
            save_device_context(ctx, res.context_path)

            payload = {
                "recovered": True,
                "device_id": mask_device_id(res.device_id),
                "source": res.source,
                "persisted_to": str(res.context_path),
                "account_fingerprint": (account_fp[:8] + "...") if account_fp else None,
            }
            if bool(arguments.json_output):
                print(json.dumps(payload, indent=2), file=stdout)
            else:
                print("=" * 60, file=stdout)
                print("DEVICE ID RECOVERY & PERSISTENCE SUCCESSFUL", file=stdout)
                print("=" * 60, file=stdout)
                print(f"Resolved Device ID:  {mask_device_id(res.device_id)}", file=stdout)
                print(f"Discovered source:   {res.source}", file=stdout)
                print(f"Persisted to:        {res.context_path}", file=stdout)
                print(f"Permissions:         0600 (read/write by owner only)", file=stdout)
                print(f"Account binding:     {(account_fp[:8] + '...') if account_fp else '<unauthenticated>'}", file=stdout)
                print("=" * 60, file=stdout)
            return EXIT_OK
        else:
            payload = {
                "recovered": False,
                "sources_checked": res.sources_checked,
                "error": res.error,
            }
            if bool(arguments.json_output):
                print(json.dumps(payload, indent=2), file=stdout)
            else:
                _write_error(
                    stderr,
                    f"Device ID recovery failed. Checked sources: {', '.join(res.sources_checked)}.\n"
                    "No candidate device ID found. You can explicitly provide one via:\n"
                    "  streak session recover-device --device-id <ID>\n"
                    "or set TIKTOK_DEVICE_ID in your bootstrap shell.",
                )
            return EXIT_CONFIGURATION

    if subcmd == "validate":
        # Step 1: Cookie/session association
        cookie_info = extract_cookies_and_identity(resolved_cookie)
        step1_ok = bool(cookie_info["exists"] and cookie_info["session_id"])
        step1_msg = "Cookie file valid with sessionid" if step1_ok else (cookie_info.get("error") or "Missing sessionid")

        # Step 2: Persisted context
        context_path = get_device_context_path(resolved_cookie)
        persisted_ctx, persisted_err = load_device_context(context_path, expected_fingerprint=cookie_info["account_fingerprint"])
        step2_ok = persisted_ctx is not None
        step2_msg = f"Persisted context valid ({persisted_ctx.source})" if step2_ok else (persisted_err or "No valid persisted context")

        # Step 3: Resolver output
        res = resolve_session_context(
            resolved_cookie,
            config=config,
            allow_legacy_env=True,
        )
        step3_ok = res.is_valid
        step3_msg = f"Resolved from {res.source}: {mask_device_id(res.device_id)}" if step3_ok else (res.error or "Resolution failed")

        # Step 4: Python-to-Rust IPC serialization
        from daily_streak.rust_adapter import RustEngineClient, RustWssSender, find_rust_engine_binary
        step4_ok = False
        step4_msg = ""
        try:
            sender = RustWssSender(config, config_path=config_path)
            if sender.device_id and sender.device_id == res.device_id:
                step4_ok = True
                step4_msg = f"RustWssSender loaded device_id: {mask_device_id(sender.device_id)}"
            else:
                step4_msg = f"RustWssSender device_id mismatch: {mask_device_id(sender.device_id)} vs {mask_device_id(res.device_id)}"
        except Exception as exc:
            step4_msg = f"RustWssSender initialization failed: {exc}"

        # Step 5: Rust-side device ID resolution
        binary_path = find_rust_engine_binary(config=config, config_path=config_path)
        step5_ok = False
        step5_msg = ""
        if not binary_path or not binary_path.is_file():
            step5_msg = "Rust engine binary not found"
        else:
            try:
                client = RustEngineClient(binary_path)
                client.start()
                try:
                    resp = client.send_command(
                        "validate_context",
                        cookies_path=str(resolved_cookie),
                        device_id=res.device_id,
                    )
                    if resp.get("valid"):
                        step5_ok = True
                        step5_msg = f"Rust engine confirmed valid context (source: {resp.get('source')})"
                    else:
                        step5_msg = f"Rust engine validation rejected: {resp}"
                finally:
                    client.stop()
            except Exception as exc:
                step5_msg = f"Rust engine IPC validation failed: {exc}"

        all_ok = step1_ok and step2_ok and step3_ok and step4_ok and step5_ok
        payload = {
            "valid": all_ok,
            "steps": {
                "1_cookie_association": {"pass": step1_ok, "detail": step1_msg},
                "2_persisted_context": {"pass": step2_ok, "detail": step2_msg},
                "3_resolver_output": {"pass": step3_ok, "detail": step3_msg},
                "4_python_ipc_serialization": {"pass": step4_ok, "detail": step4_msg},
                "5_rust_device_resolution": {"pass": step5_ok, "detail": step5_msg},
            },
        }

        if bool(arguments.json_output):
            print(json.dumps(payload, indent=2), file=stdout)
        else:
            print("=" * 60, file=stdout)
            print("SESSION CONTEXT & IPC RESTORATION VALIDATION", file=stdout)
            print("=" * 60, file=stdout)
            print(f"[Step 1] Cookie Association:       {'PASS' if step1_ok else 'FAIL'} - {step1_msg}", file=stdout)
            print(f"[Step 2] Persisted Context:        {'PASS' if step2_ok else 'FAIL'} - {step2_msg}", file=stdout)
            print(f"[Step 3] Resolver Output:          {'PASS' if step3_ok else 'FAIL'} - {step3_msg}", file=stdout)
            print(f"[Step 4] Python IPC Serialization: {'PASS' if step4_ok else 'FAIL'} - {step4_msg}", file=stdout)
            print(f"[Step 5] Rust Engine Resolution:   {'PASS' if step5_ok else 'FAIL'} - {step5_msg}", file=stdout)
            print("=" * 60, file=stdout)
            print(f"Overall Result: {'ALL CHECKS PASSED' if all_ok else 'VALIDATION FAILED'}", file=stdout)
            print("=" * 60, file=stdout)

        return EXIT_OK if all_ok else EXIT_CONFIGURATION

    _write_error(stderr, f"Unknown session sub-command: {subcmd}")
    return EXIT_CONFIGURATION


def _run_doctor(
    config_path: Path,
    json_output: bool,
    stdout: TextIO,
    *,
    cli_override: str | None = None,
    check_browser: bool | None = None,
) -> int:
    report, _ = collect_doctor_report(
        config_path, cli_override=cli_override, check_browser=check_browser
    )
    _write_payload(report.to_dict(), json_output, stdout, _format_doctor)
    if any(
        check.status is CheckStatus.FAIL and check.name in {"config", "schedule"}
        for check in report.checks
    ):
        return EXIT_CONFIGURATION
    return EXIT_RUNTIME if report.fail_count else EXIT_OK


def configured_recipients(config: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw_recipients = config.get("recipients", [])
    if not isinstance(raw_recipients, list):
        return []
    recipients: list[dict[str, Any]] = []
    for item in raw_recipients:
        if not isinstance(item, Mapping):
            continue
        entry = dict(item)
        entry["name"] = str(item.get("name") or "")
        entry["username"] = str(item.get("username") or "")
        recipients.append(entry)
    return recipients


def configured_videos(config: Mapping[str, Any]) -> list[str]:
    raw_videos = config.get("videos", [])
    return [video.strip() for video in raw_videos if isinstance(video, str) and video.strip()] if isinstance(raw_videos, list) else []


def summary_to_payload(summary: RunSummary) -> dict[str, object]:
    return {
        "started_at": summary.started_at.isoformat(),
        "finished_at": summary.finished_at.isoformat() if summary.finished_at else None,
        "elapsed_seconds": summary.elapsed_seconds,
        "success": summary.success_count,
        "failed": summary.failed_count,
        "unconfirmed": summary.unconfirmed_count,
        "acknowledged_unconfirmed": summary.acknowledged_unconfirmed_count,
        "skipped": summary.skipped_count,
        "setup_error": summary.setup_error,
        "results": [result.to_dict() for result in summary.results],
    }


def _write_payload(
    payload: Mapping[str, object],
    json_output: bool,
    stdout: TextIO,
    formatter: Callable[[Mapping[str, object]], str],
) -> None:
    if json_output:
        print(json.dumps(payload, ensure_ascii=False), file=stdout)
    else:
        print(formatter(payload), file=stdout)


def _format_status(payload: Mapping[str, object]) -> str:
    schedule = payload["schedule"]
    assert isinstance(schedule, Mapping)
    browser = payload["browser"]
    assert isinstance(browser, Mapping)
    last_run = payload.get("last_run")
    if isinstance(last_run, Mapping):
        unconfirmed_text = f", {last_run.get('unconfirmed', 0)} unconfirmed" if last_run.get("unconfirmed") else ""
        last_text = f"{last_run.get('success', 0)} success, {last_run.get('failed', 0)} failed{unconfirmed_text}, {last_run.get('skipped', 0)} skipped"
    else:
        last_text = "none"
    browser_text = "headless" if browser.get("headless") else "headed"
    engine = payload.get("engine")
    if isinstance(engine, Mapping):
        engine_text = f"{engine.get('display_name', 'Unknown')} ({engine.get('mode', 'unknown')})"
    else:
        engine_text = "Playwright Browser (playwright)"
    return "\n".join(
        (
            str(payload["name"]),
            "",
            f"State         {payload['state']}",
            f"Recipients    {payload['recipients']}",
            f"Completed     {payload['completed_today']} today",
            f"Videos        {payload['videos']}",
            f"Last run      {last_text}",
            f"Schedule      {schedule['time']} {schedule['timezone']}",
            f"Next run      {schedule['next_run']}",
            f"Daemon        {_daemon_text(payload.get('daemon'))}",
            f"Engine        {engine_text}",
            f"Browser       {browser_text}",
            f"Data dir      {payload['data_dir']}",
        )
    )


def _daemon_text(daemon_info: object) -> str:
    if isinstance(daemon_info, Mapping):
        status = str(daemon_info.get("status", "Stopped"))
        pid = daemon_info.get("pid")
        return f"{status} (PID {pid})" if pid else status
    return "Stopped"


def _format_daemon_status(payload: Mapping[str, object]) -> str:
    status_text = f"Status:       {payload.get('status')}"
    if payload.get("pid"):
        status_text += f" (PID {payload.get('pid')})"
    lines = [
        "Daily Streak Tool Daemon",
        "",
        status_text,
        f"Schedule:     {payload.get('schedule_time')} ({payload.get('timezone')})",
        f"Next run:     {payload.get('next_run')}",
        f"Run on start: {'Yes' if payload.get('run_on_start') else 'No'}",
    ]
    last_run = payload.get("last_run")
    if isinstance(last_run, Mapping):
        lines.append(
            f"Last batch:   {last_run.get('success', 0)} success, "
            f"{last_run.get('failed', 0)} failed, {last_run.get('unconfirmed', 0)} unconfirmed, "
            f"{last_run.get('skipped', 0)} skipped"
        )
    return "\n".join(lines)


def _format_summary(payload: Mapping[str, object]) -> str:
    elapsed = payload.get("elapsed_seconds")
    elapsed_text = f"{float(elapsed):.1f}s" if elapsed is not None else "unknown duration"
    unconfirmed = payload.get("unconfirmed", 0)
    ack = payload.get("acknowledged_unconfirmed", 0)
    unconfirmed_text = f"{unconfirmed} ({ack} acknowledged)" if ack else f"{unconfirmed}"
    lines = [
        f"Finished in {elapsed_text}",
        f"Success    : {payload['success']}",
        f"Failed     : {payload['failed']}",
        f"Unconfirmed: {unconfirmed_text}",
        f"Skipped    : {payload['skipped']}",
    ]
    if payload.get("setup_error"):
        lines.append(f"Setup error: {payload['setup_error']}")
    return "\n".join(lines)


def _format_history(payload: Mapping[str, object]) -> str:
    records = payload.get("history")
    if not isinstance(records, list) or not records:
        return "No run history."
    lines = []
    for record in records:
        if not isinstance(record, Mapping):
            continue
        lines.append(
            f"{record.get('finished_at') or record.get('started_at')}  "
            f"{record.get('success', 0)} success, {record.get('failed', 0)} failed, "
            f"{record.get('unconfirmed', 0)} unconfirmed, "
            f"{record.get('skipped', 0)} skipped"
        )
    return "\n".join(lines) or "No run history."


def _format_doctor(payload: Mapping[str, object]) -> str:
    checks = payload.get("checks")
    lines = ["Daily Streak Tool doctor", ""]
    if isinstance(checks, list):
        for check in checks:
            if isinstance(check, Mapping):
                lines.append(
                    f"{str(check.get('status', 'warn')).upper():4} "
                    f"{check.get('name')}: {check.get('message')}"
                )
    summary = payload.get("summary")
    if isinstance(summary, Mapping):
        lines.extend(
            (
                "",
                f"Summary: {summary.get('pass', 0)} pass, {summary.get('warn', 0)} warn, {summary.get('fail', 0)} fail",
            )
        )
    return "\n".join(lines)


def _format_recipients(payload: Mapping[str, object]) -> str:
    recipients = payload.get("recipients")
    if not isinstance(recipients, list) or not recipients:
        return "No recipients configured or found."
    lines = []
    show_streaks = bool(payload.get("show_streaks"))
    for recipient in recipients:
        if not isinstance(recipient, Mapping):
            continue
        name = recipient.get("display_name") or recipient.get("name") or "(unnamed)"
        username = recipient.get("username") or "unresolved"
        base_line = f"{name}  @{username}" if username != "unresolved" else f"{name}  (unresolved)"
        if show_streaks:
            streak_disp = str(recipient.get("streak_display") or "Chưa xác định")
            lines.append(f"{base_line}  [Streak: {streak_disp}]")
        else:
            lines.append(base_line)
    if payload.get("config_modified"):
        lines.append("Configuration was updated.")
    else:
        lines.append("Configuration was not modified.")
    return "\n".join(lines)



def _format_videos(payload: Mapping[str, object]) -> str:
    videos = payload.get("videos")
    if not isinstance(videos, list) or not videos:
        return "No videos configured."
    return "\n".join(f"{index}. {video}" for index, video in enumerate(videos, start=1))


def _format_accounts(payload: Mapping[str, object]) -> str:
    accounts = payload.get("accounts", [])
    if not isinstance(accounts, list) or not accounts:
        return "No accounts configured."
    lines = ["Configured Accounts:", ""]
    for acc in accounts:
        if isinstance(acc, Mapping):
            name = acc.get("name", "unknown")
            cfg = acc.get("config_path", "")
            cookie = acc.get("cookie_file") or "none"
            lines.append(f"- {name} (config: {cfg}, cookies: {cookie})")
    return "\n".join(lines)


def _format_account_status(payload: Mapping[str, object]) -> str:
    statuses = payload.get("statuses", [])
    conflicts = payload.get("conflicts", [])
    lines = ["Multi-Account Daemon Status:", ""]
    if isinstance(statuses, list):
        for st in statuses:
            if isinstance(st, Mapping):
                acc_name = st.get("account_name", "unknown")
                status = st.get("status", "Stopped")
                pid = st.get("pid")
                pid_text = f" (PID {pid})" if pid else ""
                sched = f"{st.get('schedule_time')} ({st.get('timezone')})"
                next_r = st.get("next_run", "N/A")
                lines.append(f"Account: {acc_name}")
                lines.append(f"  Status:    {status}{pid_text}")
                lines.append(f"  Schedule:  {sched}")
                lines.append(f"  Next run:  {next_r}")
                last_run = st.get("last_run")
                if isinstance(last_run, Mapping):
                    lines.append(
                        f"  Last run:  {last_run.get('success', 0)} success, "
                        f"{last_run.get('failed', 0)} failed, {last_run.get('unconfirmed', 0)} unconfirmed"
                    )
                lines.append("")
    if isinstance(conflicts, list) and conflicts:
        lines.append("Warnings / Conflicts:")
        for cf in conflicts:
            if isinstance(cf, Mapping):
                lines.append(f"  ! {cf.get('message')}")
    return "\n".join(lines).rstrip()


def _configure_logging(verbose: bool, stderr: TextIO) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=stderr,
        force=True,
    )


def _write_error(stderr: TextIO, message: str) -> None:
    print(message, file=stderr)


def _resolve_auth_audit_path(config_path: Path, account_name: str | None) -> Path:
    try:
        cfg = load_config(config_path)
        data_dir = get_data_dir(cfg, account_name=account_name)
    except Exception:
        data_dir = config_path.parent / "data"
    return data_dir / "telegram-auth-audit.jsonl"


def _run_auth_command(
    arguments: argparse.Namespace,
    config_path: Path,
    account_name: str | None,
    stdout: TextIO,
    stderr: TextIO,
    *,
    password_reader: Callable[[str], str] | None = None,
) -> int:
    from daily_streak.telegram.auth_audit import AuthAuditLogger
    from daily_streak.telegram.owner_manager import OwnerManager
    from daily_streak.telegram.session_store import (
        ConfigSessionStore,
        ConfigSessionStoreError,
        hash_operator_password,
    )

    audit_logger = AuthAuditLogger(_resolve_auth_audit_path(config_path, account_name))
    store = ConfigSessionStore(config_path, audit_logger=audit_logger)
    owner_mgr = OwnerManager(store)
    json_out = bool(getattr(arguments, "json_output", False))

    try:
        if arguments.auth_command == "init-owner":
            result = owner_mgr.init_owner(arguments.telegram_user_id)
            if not result.success:
                _write_error(stderr, f"Owner initialization rejected ({result.status}): {result.error}")
                return EXIT_CONFIGURATION
            payload = {
                "status": result.status,
                "owners": result.owners,
                "config_path": str(config_path),
            }
            _write_payload(
                payload,
                json_out,
                stdout,
                lambda p: f"Initialized first Owner: {p['owners'][0]} (config: {p['config_path']})",
            )
            return EXIT_OK

        if arguments.auth_command == "list-owners":
            owners = owner_mgr.list_owners()
            payload = {
                "owners": owners,
                "count": len(owners),
                "config_path": str(config_path),
            }
            _write_payload(
                payload,
                json_out,
                stdout,
                lambda p: (
                    "Configured Owners (empty)"
                    if not p["owners"]
                    else "Configured Owners:\n" + "\n".join(f"  - {uid}" for uid in p["owners"])
                ),
            )
            return EXIT_OK

        if arguments.auth_command == "set-password":
            # Validate config readability & schema before prompting
            cfg = store.load_validated_config()
            reader = password_reader or getpass.getpass
            pw1 = reader("New Operator password: ")
            pw2 = reader("Confirm Operator password: ")
            try:
                if not isinstance(pw1, str) or not isinstance(pw2, str) or pw1 != pw2:
                    _write_error(stderr, "Password mismatch or invalid input; Operator password unchanged.")
                    return EXIT_CONFIGURATION
                if not pw1.strip() or len(pw1) < 8:
                    _write_error(stderr, "Operator password must be at least 8 non-whitespace characters.")
                    return EXIT_CONFIGURATION
                pw_hash = hash_operator_password(pw1)
            finally:
                pw1 = ""
                pw2 = ""

            raw_tg = cfg.get("telegram", {})
            raw_op = raw_tg.get("operator_auth") if isinstance(raw_tg, Mapping) else None
            enable_target: bool | None
            if bool(getattr(arguments, "enable", False)):
                enable_target = True
            elif not isinstance(raw_op, Mapping) or "enabled" not in raw_op:
                enable_target = True
            else:
                enable_target = None

            invalidated = store.set_password_hash(pw_hash, enable=enable_target)
            del pw_hash
            updated_cfg = store.load_validated_config()
            op_enabled = bool(
                (updated_cfg.get("telegram", {}) or {}).get("operator_auth", {}).get("enabled", False)
            )
            payload = {
                "updated": True,
                "enabled": op_enabled,
                "invalidated_sessions": invalidated,
                "kdf": "argon2id (m=19456,t=3,p=1)",
                "config_path": str(config_path),
            }
            _write_payload(
                payload,
                json_out,
                stdout,
                lambda p: (
                    f"Operator password updated cleanly (enabled={p['enabled']}, "
                    f"invalidated_sessions={p['invalidated_sessions']}, kdf={p['kdf']})."
                ),
            )
            return EXIT_OK
    except ConfigSessionStoreError as exc:
        _write_error(stderr, f"Authentication configuration error: {exc}")
        return EXIT_CONFIGURATION

    _write_error(stderr, f"Unknown auth subcommand: {arguments.auth_command}")
    return EXIT_CONFIGURATION


if __name__ == "__main__":
    sys.exit(main())
