"""Telegram Controller v2 package for Daily Streak Tool."""

from __future__ import annotations

from daily_streak.telegram.auth import AuthManager, Role
from daily_streak.telegram.auth_audit import AuthAuditLogger
from daily_streak.telegram.backup import BackupManager
from daily_streak.telegram.confirmation import ConfirmationManager, RunConfirmation
from daily_streak.telegram.controller import (
    CONFIRMATION_EXPIRATION_SECONDS,
    TelegramControllerV2,
    TelegramExtraRequiredError,
)
from daily_streak.telegram.health import ComponentHealth, HealthChecker, HealthReport
from daily_streak.telegram.lock import ControllerLock
from daily_streak.telegram.logs import LogReader, redact_secrets
from daily_streak.telegram.owner_manager import OwnerManager, OwnerMutationResult
from daily_streak.telegram.router import TelegramRouter
from daily_streak.telegram.session_store import (
    AuthAttemptResult,
    ConfigSessionStore,
    ConfigSessionStoreError,
    SessionPolicy,
    SessionStatus,
    hash_operator_password,
    password_hash_fingerprint,
    validate_operator_auth_schema,
    verify_operator_password,
)
from daily_streak.telegram.systemd import (
    MockSystemdAdapter,
    SystemdAdapter,
    SystemdSchedulerAdapter,
)

# Backwards compatible alias
TelegramController = TelegramControllerV2

__all__ = [
    "AuthAttemptResult",
    "AuthAuditLogger",
    "AuthManager",
    "BackupManager",
    "CONFIRMATION_EXPIRATION_SECONDS",
    "ComponentHealth",
    "ConfigSessionStore",
    "ConfigSessionStoreError",
    "ConfirmationManager",
    "ControllerLock",
    "HealthChecker",
    "HealthReport",
    "LogReader",
    "MockSystemdAdapter",
    "OwnerManager",
    "OwnerMutationResult",
    "Role",
    "RunConfirmation",
    "SessionPolicy",
    "SessionStatus",
    "SystemdAdapter",
    "SystemdSchedulerAdapter",
    "TelegramController",
    "TelegramControllerV2",
    "TelegramExtraRequiredError",
    "TelegramRouter",
    "hash_operator_password",
    "password_hash_fingerprint",
    "redact_secrets",
    "validate_operator_auth_schema",
    "verify_operator_password",
]
