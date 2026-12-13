"""Configurable Multi-Engine Architecture for Daily Streak Tool.

Provides explicit, independent delivery engine selection:
- 'rust_wss': Native Rust WebSocket delivery engine (low-resource devices like SmartBox 2)
- 'playwright': Playwright browser automation (desktops/laptops)
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import logging
import os
from pathlib import Path
from typing import Any, Mapping, Protocol, runtime_checkable

logger = logging.getLogger(__name__)


class EngineMode(str, Enum):
    """Canonical delivery engine mode identifiers."""

    RUST_WSS = "rust_wss"
    PLAYWRIGHT = "playwright"


# Backward-compatible alias mapping
ENGINE_ALIASES: dict[str, EngineMode] = {
    "rust": EngineMode.RUST_WSS,
    "rust_wss": EngineMode.RUST_WSS,
    "playwright": EngineMode.PLAYWRIGHT,
}

DEFAULT_ENGINE_MODE = EngineMode.PLAYWRIGHT


@dataclass(frozen=True)
class EngineResolution:
    """The outcome of deterministic delivery engine resolution with provenance."""

    mode: str
    source: str  # 'cli', 'tui_session', 'env', 'config', 'legacy_config', 'default'


class CapabilityStatus(str, Enum):
    """Implementation status of a feature under a specific delivery engine."""

    AVAILABLE = "available"
    UNSUPPORTED = "unsupported"
    AVAILABLE_PENDING_INTEGRATION = "available_pending_python_integration"
    BROWSER_REQUIRED = "browser_required"


class BackendType(str, Enum):
    """The concrete subsystem or backend that executes an operation."""

    RUST_WSS = "Rust WebSocket"
    RUST_IPC = "Rust IPC"
    RUST_HTTP = "Rust HTTP"
    PYTHON_HTTP = "Python HTTP"
    PLAYWRIGHT = "Playwright"
    LOCAL_FS = "Local filesystem"
    UNSUPPORTED = "Unsupported"


@dataclass(frozen=True)
class OperationCapability:
    """Declared capability of a specific operation under an engine."""

    operation: str
    engine_id: str
    status: CapabilityStatus
    backend: BackendType
    description: str
    requires_browser: bool = False


CAPABILITY_REGISTRY: dict[tuple[str, str], OperationCapability] = {
    # Video delivery (Native Video Card type 8)
    ("video_delivery", EngineMode.RUST_WSS.value): OperationCapability(
        operation="video_delivery",
        engine_id=EngineMode.RUST_WSS.value,
        status=CapabilityStatus.AVAILABLE,
        backend=BackendType.RUST_WSS,
        description="Native Rust WebSocket delivery (Protobuf aweType:800)",
        requires_browser=False,
    ),
    ("video_delivery", EngineMode.PLAYWRIGHT.value): OperationCapability(
        operation="video_delivery",
        engine_id=EngineMode.PLAYWRIGHT.value,
        status=CapabilityStatus.AVAILABLE,
        backend=BackendType.PLAYWRIGHT,
        description="Playwright browser automation card delivery",
        requires_browser=True,
    ),
    # Recipient scanning (visible DM conversation list)
    ("recipient_scan", EngineMode.RUST_WSS.value): OperationCapability(
        operation="recipient_scan",
        engine_id=EngineMode.RUST_WSS.value,
        status=CapabilityStatus.AVAILABLE,
        backend=BackendType.RUST_IPC,
        description="Native DM conversation discovery via Rust engine (get_by_user_combo)",
        requires_browser=False,
    ),
    ("recipient_scan", EngineMode.PLAYWRIGHT.value): OperationCapability(
        operation="recipient_scan",
        engine_id=EngineMode.PLAYWRIGHT.value,
        status=CapabilityStatus.AVAILABLE,
        backend=BackendType.PLAYWRIGHT,
        description="Playwright DOM conversation list scraper",
        requires_browser=True,
    ),
    # Recipient resolution (nickname / UID)
    ("recipient_resolve", EngineMode.RUST_WSS.value): OperationCapability(
        operation="recipient_resolve",
        engine_id=EngineMode.RUST_WSS.value,
        status=CapabilityStatus.AVAILABLE,
        backend=BackendType.RUST_IPC,
        description="Native UID profile resolver via Rust engine (/tiktok/v1/im/user/profile/)",
        requires_browser=False,
    ),
    ("recipient_resolve", EngineMode.PLAYWRIGHT.value): OperationCapability(
        operation="recipient_resolve",
        engine_id=EngineMode.PLAYWRIGHT.value,
        status=CapabilityStatus.AVAILABLE,
        backend=BackendType.PLAYWRIGHT,
        description="Playwright DOM recipient resolver",
        requires_browser=True,
    ),
    # Streak refresh
    ("streak_refresh", EngineMode.RUST_WSS.value): OperationCapability(
        operation="streak_refresh",
        engine_id=EngineMode.RUST_WSS.value,
        status=CapabilityStatus.AVAILABLE,
        backend=BackendType.PYTHON_HTTP,
        description="Native Protobuf streak reader (/tiktok/v1/im/streaks/get)",
        requires_browser=False,
    ),
    ("streak_refresh", EngineMode.PLAYWRIGHT.value): OperationCapability(
        operation="streak_refresh",
        engine_id=EngineMode.PLAYWRIGHT.value,
        status=CapabilityStatus.AVAILABLE,
        backend=BackendType.PYTHON_HTTP,
        description="Standalone Python HTTP API reader",
        requires_browser=False,
    ),
    # History reconciliation
    ("history_reconciliation", EngineMode.RUST_WSS.value): OperationCapability(
        operation="history_reconciliation",
        engine_id=EngineMode.RUST_WSS.value,
        status=CapabilityStatus.AVAILABLE,
        backend=BackendType.RUST_IPC,
        description="Native DM message verification and history reconciliation via Rust engine",
        requires_browser=False,
    ),
    ("history_reconciliation", EngineMode.PLAYWRIGHT.value): OperationCapability(
        operation="history_reconciliation",
        engine_id=EngineMode.PLAYWRIGHT.value,
        status=CapabilityStatus.AVAILABLE,
        backend=BackendType.PLAYWRIGHT,
        description="Playwright DOM conversation observer",
        requires_browser=True,
    ),
    # Plain text delivery
    ("plain_text_delivery", EngineMode.RUST_WSS.value): OperationCapability(
        operation="plain_text_delivery",
        engine_id=EngineMode.RUST_WSS.value,
        status=CapabilityStatus.UNSUPPORTED,
        backend=BackendType.UNSUPPORTED,
        description="Plain text messaging is not supported by TikTok Web IM; only Native Video Cards (type 8)",
        requires_browser=False,
    ),
    ("plain_text_delivery", EngineMode.PLAYWRIGHT.value): OperationCapability(
        operation="plain_text_delivery",
        engine_id=EngineMode.PLAYWRIGHT.value,
        status=CapabilityStatus.UNSUPPORTED,
        backend=BackendType.UNSUPPORTED,
        description="Plain text messaging is not supported by TikTok Web IM; only Native Video Cards (type 8)",
        requires_browser=True,
    ),
}


def get_operation_capability(operation: str, engine_mode: str | EngineMode) -> OperationCapability:
    """Retrieve capability descriptor for a specific operation under an engine."""
    val = engine_mode.value if isinstance(engine_mode, EngineMode) else str(engine_mode).strip().lower()
    canonical = ENGINE_ALIASES.get(val)
    if canonical:
        key = (operation, canonical.value)
        if key in CAPABILITY_REGISTRY:
            return CAPABILITY_REGISTRY[key]
        raise ValueError(f"Operation '{operation}' not registered for engine '{canonical.value}'.")
    supported = [m.value for m in EngineMode]
    raise ValueError(f"Unknown engine mode '{val}'. Supported modes: {', '.join(supported)}")


@dataclass(frozen=True)
class EngineCapability:
    """Declared capabilities, constraints, and runtime requirements of a delivery engine."""

    engine_id: str
    display_name: str
    description: str
    supports_video_card: bool = True
    supports_plain_text: bool = False
    supports_url_sharing: bool = False
    supports_dom_observation: bool = False
    supports_raw_ws_capture: bool = True
    supports_low_resource_arm64: bool = False
    requires_browser: bool = False


ENGINE_CAPABILITIES: dict[str, EngineCapability] = {
    EngineMode.RUST_WSS.value: EngineCapability(
        engine_id=EngineMode.RUST_WSS.value,
        display_name="Rust Native WebSocket",
        description="High-performance native WebSocket delivery for low-resource devices (SmartBox 2, ARM64)",
        supports_video_card=True,
        supports_plain_text=False,
        supports_url_sharing=False,
        supports_dom_observation=False,
        supports_raw_ws_capture=True,
        supports_low_resource_arm64=True,
        requires_browser=False,
    ),
    EngineMode.PLAYWRIGHT.value: EngineCapability(
        engine_id=EngineMode.PLAYWRIGHT.value,
        display_name="Playwright Browser",
        description="Browser automation engine with full DOM and network observation for desktop/laptops",
        supports_video_card=True,
        supports_plain_text=True,
        supports_url_sharing=True,
        supports_dom_observation=True,
        supports_raw_ws_capture=True,
        supports_low_resource_arm64=False,
        requires_browser=True,
    ),
}


class UnsupportedCapabilityError(ValueError):
    """Raised when an operation is requested that the active engine does not support."""


def get_engine_capability(mode: str | EngineMode) -> EngineCapability:
    """Retrieve capability descriptor for an engine mode."""
    val = mode.value if isinstance(mode, EngineMode) else str(mode).strip().lower()
    canonical = ENGINE_ALIASES.get(val)
    if canonical and canonical.value in ENGINE_CAPABILITIES:
        return ENGINE_CAPABILITIES[canonical.value]
    supported = [m.value for m in EngineMode]
    raise ValueError(f"Unknown engine mode '{val}'. Supported modes: {', '.join(supported)}")


def validate_engine_capability(mode: str | EngineMode, operation: str) -> None:
    """Validate that the given engine supports the requested delivery operation."""
    cap = get_engine_capability(mode)
    if operation == "video_card" and not cap.supports_video_card:
        raise UnsupportedCapabilityError(
            f"Engine '{cap.display_name}' does not support Native Video Card delivery."
        )
    if operation in ("text", "plain_text") and not cap.supports_plain_text:
        raise UnsupportedCapabilityError(
            f"Engine '{cap.display_name}' does not support plain text messaging. Only Native Video Cards (type 8) are supported."
        )
    if operation == "url_sharing" and not cap.supports_url_sharing:
        raise UnsupportedCapabilityError(
            f"Engine '{cap.display_name}' does not support direct URL sharing. Use Native Video Cards (type 8)."
        )
    if operation == "dom_observation" and not cap.supports_dom_observation:
        raise UnsupportedCapabilityError(
            f"Engine '{cap.display_name}' does not support browser DOM observation."
        )


def resolve_engine(
    config: Mapping[str, Any] | None = None,
    *,
    cli_override: str | None = None,
    session_override: str | None = None,
) -> EngineResolution:
    """Deterministically resolve the active delivery engine mode and provenance.

    Precedence order:
    1. Explicit per-invocation CLI override (--engine)
    2. Interactive TUI session override (session-only, unpersisted)
    3. Environment variable (DAILY_STREAK_ENGINE)
    4. Configured engine mode (config["engine"]["mode"] or config["engine"])
    5. Legacy config runtime setting (config["runtime"]["engine"])
    6. Documented legacy default ('playwright')

    Raises ValueError if an invalid or unsupported engine mode is specified.
    """
    # 1. Per-invocation CLI Override
    if cli_override is not None and str(cli_override).strip():
        raw = str(cli_override).strip().lower()
        if raw in ENGINE_ALIASES:
            return EngineResolution(mode=ENGINE_ALIASES[raw].value, source="cli")
        supported = [m.value for m in EngineMode]
        raise ValueError(
            f"Invalid engine override '{cli_override}'. Supported modes: {', '.join(supported)}"
        )

    # 2. Interactive TUI Session Override
    if session_override is not None and str(session_override).strip():
        raw = str(session_override).strip().lower()
        if raw in ENGINE_ALIASES:
            return EngineResolution(mode=ENGINE_ALIASES[raw].value, source="tui_session")
        supported = [m.value for m in EngineMode]
        raise ValueError(
            f"Invalid session engine override '{session_override}'. Supported modes: {', '.join(supported)}"
        )

    # 3. Environment Variable
    env_engine = os.environ.get("DAILY_STREAK_ENGINE")
    if env_engine is not None and env_engine.strip():
        raw = env_engine.strip().lower()
        if raw in ENGINE_ALIASES:
            return EngineResolution(mode=ENGINE_ALIASES[raw].value, source="env")
        supported = [m.value for m in EngineMode]
        raise ValueError(
            f"Invalid DAILY_STREAK_ENGINE '{env_engine}'. Supported modes: {', '.join(supported)}"
        )

    # 4. Configured Engine Section
    if config is not None:
        raw_engine = config.get("engine")
        if isinstance(raw_engine, Mapping):
            mode = raw_engine.get("mode")
            if mode is not None and str(mode).strip():
                raw = str(mode).strip().lower()
                if raw in ENGINE_ALIASES:
                    return EngineResolution(mode=ENGINE_ALIASES[raw].value, source="config")
                supported = [m.value for m in EngineMode]
                raise ValueError(
                    f"Invalid engine.mode '{mode}' in configuration. Supported modes: {', '.join(supported)}"
                )
        elif isinstance(raw_engine, str) and raw_engine.strip():
            raw = raw_engine.strip().lower()
            if raw in ENGINE_ALIASES:
                return EngineResolution(mode=ENGINE_ALIASES[raw].value, source="config")
            supported = [m.value for m in EngineMode]
            raise ValueError(
                f"Invalid engine '{raw_engine}' in configuration. Supported modes: {', '.join(supported)}"
            )

        # 5. Legacy Runtime Section
        raw_runtime = config.get("runtime")
        if isinstance(raw_runtime, Mapping):
            legacy = raw_runtime.get("engine")
            if legacy is not None and str(legacy).strip():
                raw = str(legacy).strip().lower()
                if raw in ENGINE_ALIASES:
                    return EngineResolution(mode=ENGINE_ALIASES[raw].value, source="legacy_config")
                supported = [m.value for m in EngineMode]
                raise ValueError(
                    f"Invalid runtime.engine '{legacy}' in configuration. Supported modes: {', '.join(supported)}"
                )

    # 6. Documented Legacy Default
    return EngineResolution(mode=DEFAULT_ENGINE_MODE.value, source="default")


def resolve_engine_mode(
    config: Mapping[str, Any] | None = None,
    *,
    cli_override: str | None = None,
    session_override: str | None = None,
) -> str:
    """Deterministically resolve the active delivery engine mode.

    Calls resolve_engine and returns its canonical mode identifier.
    """
    return resolve_engine(
        config,
        cli_override=cli_override,
        session_override=session_override,
    ).mode


def set_engine_mode(config: dict[str, Any], mode: str | EngineMode) -> str:
    """Set the engine mode in the configuration dictionary.

    Validates the mode and updates config["engine"]["mode"].
    Preserves all other configuration values.
    Returns the canonical mode string.
    """
    raw = mode.value if isinstance(mode, EngineMode) else str(mode).strip().lower()
    if raw not in ENGINE_ALIASES:
        supported = [m.value for m in EngineMode]
        raise ValueError(
            f"Invalid engine mode '{mode}'. Supported modes: {', '.join(supported)}"
        )
    canonical = ENGINE_ALIASES[raw].value
    if not isinstance(config.get("engine"), dict):
        config["engine"] = {}
    config["engine"]["mode"] = canonical
    return canonical


@runtime_checkable
class DeliveryEngineAdapter(Protocol):
    """Protocol for unified delivery engine adapters."""

    @property
    def engine_id(self) -> str:
        """The canonical engine mode string."""
        ...

    @property
    def capabilities(self) -> EngineCapability:
        """The declared capabilities of this engine."""
        ...
