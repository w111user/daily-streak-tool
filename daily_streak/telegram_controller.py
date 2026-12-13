"""Independent Telegram Remote Controller for Daily Streak Tool v2.

This module re-exports from ``daily_streak.telegram`` for backwards compatibility.
"""

from __future__ import annotations

from daily_streak.daemon import (
    DaemonManager,
    DaemonService,
    ProcessDaemonManager,
    SystemdDaemonManager,
    create_daemon_service,
    create_sender,
)
from daily_streak.telegram import (
    AuthManager,
    BackupManager,
    CONFIRMATION_EXPIRATION_SECONDS,
    ComponentHealth,
    ConfirmationManager,
    HealthChecker,
    HealthReport,
    LogReader,
    MockSystemdAdapter,
    Role,
    RunConfirmation,
    SystemdAdapter,
    SystemdSchedulerAdapter,
    TelegramController,
    TelegramControllerV2,
    TelegramExtraRequiredError,
    TelegramRouter,
    redact_secrets,
)

__all__ = [
    "AuthManager",
    "BackupManager",
    "CONFIRMATION_EXPIRATION_SECONDS",
    "ComponentHealth",
    "ConfirmationManager",
    "DaemonManager",
    "DaemonService",
    "HealthChecker",
    "HealthReport",
    "LogReader",
    "MockSystemdAdapter",
    "ProcessDaemonManager",
    "Role",
    "RunConfirmation",
    "SystemdAdapter",
    "SystemdDaemonManager",
    "SystemdSchedulerAdapter",
    "TelegramController",
    "TelegramControllerV2",
    "TelegramExtraRequiredError",
    "TelegramRouter",
    "create_daemon_service",
    "create_sender",
    "redact_secrets",
]
