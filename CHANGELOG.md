# Changelog

All notable changes to the **Daily Streak Tool** project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

## [3.0.0] - Unreleased *(Preparing on `release/v3.0.0`)*

> **Lý do nâng cấp Major Version (SemVer):** Phiên bản **3.0.0** thống nhất toàn bộ metadata đóng gói (từ `2.4.0rc1` / `2.4.0-rc.1` lên `3.0.0`) và đánh dấu việc hợp nhất kiến trúc **Đa Engine (`rust_wss` Native WebSocket + `playwright` Chromium)**, **Telegram Controller V2** (RBAC, Dynamic Operator Auth Argon2id, Self-Service Multi-Owner Management), **`VideoHealthManager`**, quản lý **`UNCONFIRMED`** 3 cấp độ và vận hành **systemd user timer** thành một nền tảng hoàn chỉnh.

### Added
- **Viết lại hoàn toàn `README.md` (tiếng Việt + thuật ngữ kỹ thuật tiếng Anh chuẩn):** Bao gồm 2 sơ đồ kiến trúc Mermaid (`flowchart TB` hệ thống và `flowchart LR` luồng chọn engine/gửi tin fail-closed), bảng so sánh `rust_wss` vs `playwright`, danh mục lệnh CLI/Telegram xác minh từ mã nguồn, hướng dẫn systemd/SmartBox, quản lý trạng thái, bảo mật và hướng dẫn nâng cấp `v2.6.2 → v3.0.0`.
- **Hợp nhất các tính năng đã phát triển từ v2.4–v2.6.2:** Rust Native WebSocket Engine (`rust_wss`), dry-run non-mutation guard, Photo Mode guard, `device_context.json` 5 tầng, UID-anchored username auto-repair, Telegram Controller V2 (`command_registry.py`, role-aware `/help`), Dynamic Operator Auth (Argon2id), Self-Service Multi-Owner Management, `VideoHealthManager`, quản lý `UNCONFIRMED` (Individual / Group / ALL + `ForceReply`), và đồng bộ rollover chu kỳ ngày.

### Changed
- **Thống nhất phiên bản về `3.0.0`:**
  - `pyproject.toml`: `version = "3.0.0"`
  - `daily_streak/__init__.py`: `__version__ = "3.0.0"`
  - `rust-engine/Cargo.toml` & `rust-engine/Cargo.lock`: `daily-streak-engine` `version = "3.0.0"`
  - `daily_streak/telegram/router.py`: `/version` đọc động từ `daily_streak.__version__` thay vì chuỗi cứng `v2.4.0rc1`.
  - Cập nhật kiểm thử tương ứng tại `tests/test_cli.py` và `tests/test_telegram_controller_v2.py`.
- **Đồng bộ tài liệu đi kèm:** Cập nhật `docs/INSTALLATION.md`, `docs/UPGRADE_AND_MIGRATION.md`, `docs/TELEGRAM_COMMANDS.md`, `docs/PERMISSION_MATRIX.md`, `docs/VIDEO_FAILOVER_AND_UNCONFIRMED_MANAGEMENT.md` và `rust-engine/README.md` khớp chính xác với mã nguồn hiện tại.

### Fixed
- **Thống nhất phân giải đường dẫn Rust engine (`resolve_rust_engine_binary`):** Đồng bộ `rust_adapter.py`, `doctor.py`, `telegram/health.py` và `cli.py` theo thứ tự ưu tiên duy nhất (`DAILY_STREAK_ENGINE_BIN` > `engine.binary_path` > alias `rust.binary_path` > `<config_dir>` > auto-discovery) và báo lỗi ngay nếu đường dẫn tường minh không hợp lệ (không fallback âm thầm).
- Đính chính thông tin trong `docs/INSTALLATION.md` (`Python >= 3.10`, `telegram.bot_token` đọc từ `config.json` thay vì biến môi trường, lưu ý POSIX `fcntl`), xóa mâu thuẫn mô tả bulk action trong `docs/VIDEO_FAILOVER_AND_UNCONFIRMED_MANAGEMENT.md`, và thay username mẫu trong `rust-engine/README.md` bằng dữ liệu giả lập an toàn (`example_tiktok_user`).

---

## [v2.6.2-rc.1] - 2026-12-24 *(Pre-release)*

> Lưu ý đóng gói: Git tag/release là `v2.6.2-rc.1`, trong khi Python distribution metadata trong `pyproject.toml` vẫn giữ `2.4.0rc1` để bảo toàn tính tương thích.

### Added
- **Centralized Command Registry & Role-Aware `/help`** (`daily_streak/telegram/command_registry.py`): Đồng bộ toàn bộ 33 lệnh đã đăng ký (bao gồm `/unconfirmed` subcommands, `/videos`, `/video-health`, `/run-details`, `/whoami`, `/owners`, `/add-owner`, `/remove-owner`), phân nhóm dễ đọc trên mobile, lọc theo RBAC (`UNAUTHORIZED`, `VIEWER`, `OPERATOR`, `OWNER`) và tự động chia trang an toàn dưới giới hạn Telegram.
- **Tài liệu công khai tiếng Việt**: Bổ sung `docs/TELEGRAM_COMMANDS.md`, cập nhật `docs/PERMISSION_MATRIX.md` và `README.md`.
- **Quản lý `UNCONFIRMED` (tích hợp từ V2.5–V2.6.1)**: Hỗ trợ cá nhân (`/unconfirmed resolve`), gom theo video (`/unconfirmed groups`), xử lý hàng loạt (`/unconfirmed all`), xác nhận hai bước + `ForceReply` (`CLOSE ALL <N>`) và nút `CANCEL OPERATION`.
- **Video Health Management (`VideoHealthManager`)**: Theo dõi `HEALTHY`, `SUSPECT`, `QUARANTINED`, `RECOVERING`, tự động loại video `QUARANTINED` và dừng an toàn khi không còn video hợp lệ.
- **Reporting & Observability**: Bổ sung `SkipReason`, `RunOutcome`, `operation_id`, `/run-details [operation_id]`, và thông báo trung thực cho lượt chạy `0` thành công / `ALL_SKIPPED_NO_DELIVERY`.

### Fixed
- **Daily-cycle rollover deadlock (`history.py`)**: Đối chiếu `RunHistoryStore.get_all_unresolved_recipients()` và `get_unresolved_recipients_for_date()` với `UnconfirmedResolutionStore` (`RESOLVED_DISPOSITIONS`) có kiểm tra timestamp và cô lập UID (chống cross-UID username reuse), giữ nguyên fail-closed `strict=True` và lịch sử gốc.
- **Playwright Guard 1b parity (`sender.py`)**: Bổ sung kiểm tra `is_closed_unknown_for_date()` để bảo vệ chống gửi trùng trong ngày đồng nhất với Rust engine.
- **Scheduler `/status` (`controller.py`)**: Ủy quyền `/status` sang `router.render_dashboard()` khi chạy chế độ `systemd` v2 (hiển thị chính xác `daily-streak.timer` thay vì `Daemon scheduler: Stopped`).
- **`/videos` badge & trailing-slash normalization (`video_health.py`, `router.py`)**: Ánh xạ cả short URL (có hoặc không có `/`) lẫn canonical ID để hiển thị đúng trạng thái `QUARANTINED`.
- **Markdown escaping (`notifications.py`)**: Escape lý do trong `RETRY_REJECTED` tránh lỗi parse entities của Telegram.

### Changed
- `format_batch_completion_message()` luôn hiển thị `Operation ID` và `Skip reasons` khi `skipped > 0` để phân biệt rõ hoàn tất thực thi với hoàn tất gửi tin nhắn.

---

## [Unreleased]

### Added

- **Dry-Run Non-Mutation Guard Architecture**:
  - Trait-based delivery services abstraction (`DeliveryServices`) and WebSocket dispatcher (`WebSocketDispatcher`) in `rust-engine/src/delivery.rs`, enabling isolated dependency-injection testing.
  - Provable guarantee that `dry_run = true` performs live read-only validation (account check, recipient resolution, streak check, device ID resolution) but completely bypasses WebSocket frame transmission and HTTP POST message mutation.
  - Explicit dry-run propagation from Python `RustTikTokAdapter` to Rust IPC `send_message`, guaranteeing `dry_run=True/False` is never defaulted or omitted.
  - Defensive clearing of `server_message_id = None` on dry-run attempts even if a mocked response provides one.
  - Prominent `[DRY RUN]` INFO level logging markers during dry-run validation cycles.
  - Comprehensive unit test suites: `rust-engine/tests/dry_run_tests.rs` (12 tests) and `tests/test_dry_run_mutation_guard.py` (10 tests).
- **Session Identity Isolation & Strict Binding**:
  - Authenticated session enforcement requiring `sessionid` or `sessionid_ss` in `daily_streak/session_context.py`; `uid_tt` alone never qualifies as an authenticated session.
  - Structured error constants: `ERROR_UNAUTHENTICATED_SESSION`, `ERROR_MISSING_CONTEXT_FINGERPRINT`, `ERROR_ACCOUNT_FINGERPRINT_MISMATCH`, and `ERROR_MISSING_SESSION_CONTEXT`.
  - Stored context files (`device_context.json`) and session directories hardened with `0600` and `0700` permissions respectively, accompanied by parent-directory `fsync` on commit.
  - Strict browser metadata verification requiring matching session cookies and account IDs before accepting candidate device IDs from adjacent browser artifacts.
  - 26 comprehensive session identity isolation regression tests in `tests/test_session_identity_isolation.py`.
- **Playwright Test Runner Stabilization**:
  - Created `tests/conftest.py` with automatic fallback to bundled Playwright driver (`.venv`) to resolve Debian distribution packaging mismatch (`python3-playwright` 1.55.0 vs `node-playwright` 1.38.0).
  - Hardened browser lifecycle in `tests/test_draftjs_composer.py` with explicit try/finally cleanup.

### Changed

- **Rust Engine Delivery Abstraction**: Refactored `DeliveryEngine` to accept mockable traits while maintaining 100% backward compatibility via `DeliveryEngine::new(transport)`.
- **Validation Semantics**: Formally codified dry-run semantics as live read-only network validation with local `AttemptStore` persistence (`status: SKIPPED`, `is_dry_run: True`, `send_action_reached: False`).

---

- **Device ID Auto Discovery & Persistence System**: Robust session context management (`daily_streak/session_context.py`) that discovers, validates, persists, and forwards TikTok `device_id` into the Rust Native WebSocket delivery engine (`rust_wss`), permanently eliminating post-reboot `MISSING_SESSION_CONTEXT` failures.
- **Atomic File Persistence (`device_context.json`)**: Context is securely stored at `<cookie_file_parent>/device_context.json` using atomic temporary file creation, fsync, and replace, guarded by `0600` file permissions and non-reversible salted SHA-256 account fingerprint validation.
- **Strict 5-Tier Precedence Resolver**:
  1. Explicit caller argument / config (`--device-id`, `config.json`)
  2. Persisted context (`device_context.json`) verified against current account fingerprint
  3. Verified cookie jar fields (`device_id`, `tt_device_id`, `web_id`, `wid`)
  4. Verified browser metadata (`storageState.json`, `session_metadata.json`)
  5. Legacy environment variables (`TIKTOK_DEVICE_ID`, `DAILY_STREAK_DEVICE_ID`)
- **New CLI Session Commands**:
  - `streak session inspect [--json]`: Inspects cookie existence, auth status, device ID resolution source, masked ID (`765***8836`), fingerprint matching, and Rust IPC engine readiness.
  - `streak session recover-device [--device-id ID]`: Recovers or sets candidate device ID, persists atomically to `device_context.json` with 0600 permissions, and validates without sending any TikTok messages.
  - `streak session validate`: End-to-end 5-step validation verifying cookie association, persisted context, resolver output, Python IPC serialization, and Rust engine IPC context verification.
- **Rust Engine IPC Zero-Mutation Validation**: Added `validate_context` command in `rust-engine/src/ipc.rs` and `Session::set_device_id` in `rust-engine/src/session.rs` to verify session context without triggering network traffic or mutating message queues.
- **Daemon & CLI Preflight Guard**: `DaemonRunner.run_once()` and `streak send` now execute `sender.validate_preflight()` before entering the recipient loop. Missing device context halts execution cleanly with a configuration error before attempting delivery, preventing 18 repeated failures and spurious recipient holds.
- **Rust Engine Dry-Run Preflight**: Moved device ID resolution before dry-run branches in `rust-engine/src/delivery.rs`, ensuring `--dry-run` accurately reflects real runtime session prerequisites.
- **Doctor Diagnostic Integration**: Added `session_context` check to `streak doctor` verifying `device_id` presence for `rust_wss` delivery engine.

---

## [2.4.0rc1] - 2026-11-11

### Major Pre-Release Consolidation Milestone

Version 2.4.0rc1 represents a comprehensive architecture overhaul and stabilization release. It officially establishes the **Rust Native WebSocket Engine (`rust_wss`)** as the primary, default execution engine for all CLI, TUI, Daemon, and Telegram Controller operations.

### Added

- **Rust Native WebSocket Engine (`rust_wss`)**: Complete asynchronous engine implemented in Rust (`daily-streak-engine`) utilizing `tokio-tungstenite`, line-delimited JSON IPC, and raw binary Protobuf message serialization for TikTok Frontier Gateway (`wss://frontier-va.tiktokv.com/ws/v2`).
- **TikTok Content Classification & Photo Mode Guard**: Pre-send detection and classification of TikTok URLs. Prevents sending Photo Mode / carousel posts (`/photo/<id>`) via Video Card serializer (`message_type=8`), preventing server-side Inner IM Envelope status `200001` rejections.
- **Canonical Conversation ID Computation**: Strict numerical sorting of TikTok 64-bit UIDs (`0:1:<smaller_uid>:<larger_uid>`) via `ConversationClient::build_conversation_id`, eliminating directional conversation mismatches regardless of sender/recipient UID order.
- **Full DM Inbox Discovery & Profile Hydration**: Unconstrained cursor-based inbox pagination in both Rust and Python (`streak tui` key `c`). Scans beyond previous 25-page limits, collects all 1-on-1 conversations, resolves friend profiles, and tracks `tag 9` and `tag 2` message counts.
- **Interactive Recipient Catalog in TUI**: Multi-selection recipient table in Textual TUI (`streak tui`), allowing operators to review discovered conversations, toggle recipients with Space, and execute targeted sends.
- **Dedicated Telegram Controller Daemon**: Standalone background service (`streak telegram-controller` / `daily-streak-telegram-controller.service`) providing remote status monitoring, pause/resume, and safe manual batch sends with a 60-second interactive confirmation window.
- **Root `--version` CLI Argument**: Added `--version` flag directly to `streak` parser, outputting `daily-streak-tool 2.4.0rc1`.
- **Pre-Midnight Clean Slate Tooling**: Dedicated state reset automation (`execute_phase2e14_reset.py`) with cryptographic SHA256 manifest generation for seamless daily testing and production resets.

### Changed

- **Default Execution Engine**: Changed the default delivery engine from `playwright` to `rust_wss`. All CLI `streak send` operations and scheduled daemon runs now execute via the ultra-lightweight Rust engine by default.
- **Sender Factory Architecture**: Refactored `daily_streak/daemon.py` and `daily_streak/cli.py` to prevent duplicate `engine_override` keyword argument propagation during scheduled runs.
- **Preflight Validation Ordering**: Reordered preflight checks in `daily_streak/live_observer.py` so empty URL checks validate before invoking network resolution.
- **Memory Footprint**: Reduced runtime memory footprint from ~350MB+ (Chromium) to <15MB (`daily-streak-engine`), enabling stable 24/7 background operation on ARM64 single-board computers (such as VNPT SmartBox 2).

### Fixed

- **Recipient `@le.van.vinh122` Delivery Failure**: Resolved a critical bug in `rust-engine/src/websocket.rs` where conversation IDs were formatted with recipient UID first (`0:1:<recip>:<sender>`). Replaced with canonical numerical comparison, resolving Inner IM status `200001` failures.
- **Scheduled Daemon Midnight Crash**: Fixed `TypeError: daily_streak.daemon.create_sender() got multiple values for keyword argument 'engine_override'` occurring at midnight execution.
- **Premature Inbox Discovery Termination**: Eliminated the hardcoded 25-page limit in `rust-engine` combo decoder and Python pagination coordinator.
- **Detached Daemon Test Race Condition**: Added bounded polling in `test_detached_start_and_status_with_real_subprocess` to eliminate intermittent test failures under heavy CPU load.
- **Stale Delivery State Holds**: Fixed persistent unconfirmed delivery holds preventing repeated testing of valid recipients.

### Improved

- **Automated Test Coverage**: Expanded automated test suites to **659 Python tests** (100% passing, 1 skipped) and **114 Rust tests** (100% passing).
- **ARM64 Cross-Compilation**: Streamlined cross-compilation pipeline for `aarch64-unknown-linux-gnu` with optimized release profile (LTO enabled, symbols stripped, binary size ~3.4MB).

### Known Limitations

- **Video Pool Configuration**: One configured TikTok URL in staging (`https://vt.tiktok.com/ZSbY1soeC/`) resolves to a Photo Mode post (`tiktok.com/@uniedu.it/photo/7689322532134030612`). It is safely rejected by the new content classification guard, but should be replaced with a standard video URL.
- **Multi-Account Scope**: Multi-account support is functional at the CLI and directory level (`streak accounts`), but Textual TUI and Telegram Controller currently focus on the primary account.

---

## [2.3.4] - 2026-11-09

### Summary of 2.3.x Release Line
- Integrated initial Rust native HTTP engine.
- Introduced Playwright DOM live observer for outgoing chat bubbles.
- Added Textual TUI with basic status monitoring and daemon control.
- Added Telegram summary notifications.
- Developed multi-account configuration structure.
