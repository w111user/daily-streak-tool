# Daily Streak Tool v3.0.0

![Version](https://img.shields.io/badge/version-3.0.0-blue)
![Python](https://img.shields.io/badge/python-%3E%3D3.10-brightgreen)
![Rust](https://img.shields.io/badge/rust-2021-orange)
![License](https://img.shields.io/badge/license-MIT-lightgrey)
[![XERJ Corpus Hub contributor](https://hub.xerj.org/contributors/w111user/badge.svg)](https://hub.xerj.org/contributors/w111user)
> **Trạng thái nhánh `release/v3.0.0`:** Bản phát hành **v3.0.0** đang được chuẩn bị và kiểm chứng trên nhánh `release/v3.0.0` (chưa tạo Git tag `v3.0.0` và chưa xuất bản GitHub Release). Toàn bộ package metadata Python (`pyproject.toml`, `daily_streak.__version__`), Rust (`rust-engine/Cargo.toml`, `Cargo.lock`) và Telegram `/version` đã được đồng bộ thống nhất về **`3.0.0`**.

**Daily Streak Tool v3.0.0** là hệ thống tự động gửi **Native Video Card** qua TikTok Direct Message để duy trì chuỗi daily streak hàng ngày, được thiết kế theo nguyên tắc **fail-closed**, **chống gửi trùng (duplicate prevention)** và **quan sát trung thực (honest observability)**. Phiên bản v3.0.0 hợp nhất kiến trúc **Đa Engine (`rust_wss` Native WebSocket + `playwright` Chromium)**, **Telegram Controller V2** với phân quyền **RBAC**, xác thực **Dynamic Operator (Argon2id)**, quản lý **Multi-Owner** tự phục vụ, **`VideoHealthManager`**, quản lý **`UNCONFIRMED`** theo 3 cấp độ (Individual / Group by Video / ALL), và vận hành sản xuất ổn định bằng **systemd user timer** trên cả máy chủ `x86_64` lẫn thiết bị tài nguyên thấp `ARM64` (như SmartBox 2).

---

## Mục lục

1. [Tính năng chính](#1-tính-năng-chính)
2. [Tổng quan Kiến trúc](#2-tổng-quan-kiến-trúc)
3. [Kiến trúc Đa Engine: Rust vs Playwright](#3-kiến-trúc-đa-engine-rust-vs-playwright)
4. [Telegram Controller V2](#4-telegram-controller-v2)
5. [Yêu cầu Hệ thống & Tương thích](#5-yêu-cầu-hệ-thống--tương-thích)
6. [Cài đặt](#6-cài-đặt)
7. [Cấu hình](#7-cấu-hình)
8. [Hướng dẫn Sử dụng](#8-hướng-dẫn-sử-dụng)
9. [Triển khai Production với systemd & SmartBox](#9-triển-khai-production-với-systemd--smartbox)
10. [Quản lý Trạng thái & Độ tin cậy](#10-quản-lý-trạng-thái--độ-tin-cậy)
11. [Kiểm thử & Phát triển](#11-kiểm-thử--phát-triển)
12. [Bảo mật & An toàn Vận hành](#12-bảo-mật--an-toàn-vận-hành)
13. [Hướng dẫn Nâng cấp: v2.6.2 → v3.0.0](#13-hướng-dẫn-nâng-cấp-v262--v300)
14. [Trạng thái Dự án & Lộ trình](#14-trạng-thái-dự-án--lộ-trình)
15. [Tài liệu & Tài nguyên](#15-tài-liệu--tài-nguyên)

---

## 1. Tính năng chính

- **Kiến trúc Đa Engine (`rust_wss` & `playwright`):** Chọn engine tường minh theo từng lệnh hoặc cấu hình. Engine **`rust_wss`** (`daily-streak-engine`) giao tiếp trực tiếp qua TikTok Frontier WebSocket / Protobuf không cần trình duyệt Chromium (`~3.1–3.5 MB` binary stripped, `< 25 MiB` peak RSS theo `rust-engine/README.md`). Engine **`playwright`** giữ vai trò tự động hóa trình duyệt cho desktop/laptop, CAPTCHA và kiểm thử DOM observer.
- **Xác minh gửi Fail-Closed:** Phân loại rõ `VERIFIED`, `ACKNOWLEDGED_UNCONFIRMED`, `UNCONFIRMED`, `CONFIRMED_NOT_SENT`, và `SKIPPED`. Không bao giờ coi HTTP 200 là đã gửi thành công; mọi lượt `UNCONFIRMED` đều bị giữ hold và **không bao giờ tự động retry**.
- **Bảo vệ Dry-Run & Chặn Photo Mode (`/photo/`):**
  - Chế độ `--dry-run` chạy kiểm tra thực tế ở chế độ chỉ đọc (session, recipient, streak, `device_id`) nhưng chặn hoàn toàn frame WebSocket/POST mutation (`server_message_id = None`, `send_action_reached = False`).
  - Lớp bảo vệ kép Python + Rust phát hiện và từ chối bài viết Photo Mode / carousel (`/photo/<id>`) trước khi gửi Video Card (`message_type = 8`).
- **Telegram Controller V2 (Hybrid Command + Inline UI):**
  - Phân quyền **RBAC 4 cấp** server-side (`UNAUTHORIZED`, `VIEWER`, `OPERATOR`, `OWNER`), fail-closed khi cấu hình lỗi.
  - **Dynamic Operator Auth:** Đăng nhập tạm thời bằng mật khẩu băm **Argon2id** qua `/login` **chỉ trong chat riêng (private DM)**, timeout idle (`60m`) và tuyệt đối (`12h`), chống brute-force lockout (`5` lần sai / `15m`).
  - **Self-Service Multi-Owner Management:** Khởi tạo Owner đầu tiên bắt buộc qua CLI nội bộ (`streak auth init-owner`); quản lý thêm/gỡ Owner từ Telegram (`/owners`, `/add-owner`, `/remove-owner`) với xác nhận 2 bước và bảo vệ Owner cuối cùng.
  - **`/help` tập trung theo quyền hạn:** Xây dựng từ `command_registry.py`, lọc tự động theo `Role`, tự động chia trang dưới giới hạn Telegram.
- **`VideoHealthManager` (tích hợp trong `rust_wss` và Telegram):** Theo dõi video theo **canonical TikTok video ID** với 4 trạng thái (`HEALTHY`, `SUSPECT`, `QUARANTINED`, `RECOVERING`), nhận diện riêng lỗi `SERVICE_609_ACK_STATUS_3`, tự động cách ly video lỗi lặp lại và dừng an toàn khi không còn video khỏe mạnh.
- **Quản lý `UNCONFIRMED` 3 cấp độ:** Bảo toàn vĩnh viễn lịch sử gốc trong `AttemptStore` và lưu quyết định xử lý tại sidecar `UnconfirmedResolutionStore`. Hỗ trợ: cá nhân (`/unconfirmed resolve`), gom theo video (`/unconfirmed groups`), và toàn bộ (`/unconfirmed all` với xác nhận 2 bước + `ForceReply` `CLOSE ALL <N>`). **Không hỗ trợ bulk retry.**
- **Đồng bộ Chu kỳ Ngày & Chống gửi trùng:** Đối chiếu `DailyStateStore`, `RunHistoryStore`, `AttemptStore`, và `UnconfirmedResolutionStore` (cô lập theo UID, ngăn lỗi rollover deadlock sau `MANUALLY_CLOSED_UNKNOWN` đồng thời chặn gửi trùng trong ngày `closed_for_date`).
- **Nhận diện Người nhận Neo theo UID & Tự sửa Username:** Sử dụng TikTok UID bất biến (`0:1:<min_uid>:<max_uid>`) và tự động cập nhật username đã đổi kèm sao lưu cấu hình atomic.
- **Khám phá & Lưu trữ `device_id` An toàn:** Hệ thống 5 tầng ưu tiên trong `session_context.py`, lưu `device_context.json` (`0600`) gắn với SHA-256 fingerprint của tài khoản đang đăng nhập.
- **Báo cáo Trung thực & Quan sát:** Gắn `operation_id`, `RunOutcome`, và `SkipReason` cho mỗi lượt chạy; lệnh `/run-details [operation_id]` hiển thị rõ từng người nhận; thông báo phân biệt rõ `0` gửi thành công (`ALL_SKIPPED_NO_DELIVERY`) với hoàn tất gửi thật.
- **Chẩn đoán, Sao lưu & Vận hành 24/7:** `streak doctor --json`, `HealthChecker` (10 thành phần), `LogReader` tự động che bí mật, `BackupManager` tạo bản `.tar.gz` atomic kèm SHA-256, khóa đơn tiến trình `ControllerLock` (`fcntl.flock`) và `RunLock` (`send.lock`).

---

## 2. Tổng quan Kiến trúc

Hệ thống tách biệt rõ **control plane** (luôn chạy, nhận lệnh từ Telegram/CLI/TUI), **scheduler** (`daily-streak.timer` trên Linux production hoặc `streak daemon` legacy), **core state/safety layer** (khóa, pause, state, history, video health, unconfirmed holds) và **dual execution engines** (`rust_wss` hoặc `playwright`).

```mermaid
flowchart TB
    subgraph Control["Control Planes"]
        CLI["streak CLI"]
        TUI["Textual TUI"]
        TG["Telegram Controller V2<br/>(ControllerLock · AuthManager · HealthChecker)"]
    end

    subgraph Sched["Scheduling"]
        TIMER["systemd daily-streak.timer<br/>(Production Primary)"]
        SVC["daily-streak.service<br/>(Type=oneshot)"]
        DAEMON["streak daemon<br/>(Legacy Internal Scheduler)"]
    end

    subgraph Core["Shared Core & Safety Layer"]
        FACTORY["DaemonRunner / create_sender()"]
        LOCKS["RunLock (send.lock) · PauseStore"]
        STORES["DailyStateStore · RunHistoryStore · AttemptStore<br/>UnconfirmedResolutionStore · VideoHealthManager"]
        NOTIFY["Notifier · LogReader · BackupManager"]
    end

    subgraph Engines["Dual Delivery Engines (Explicit Selection Only)"]
        RUST_ADAPT["RustTikTokAdapter<br/>(rust_wss)"]
        RUST_BIN["daily-streak-engine<br/>(JSON-Lines IPC over stdin/stdout)"]
        PW["TikTokSender<br/>(playwright Chromium)"]
    end

    subgraph External["External Services"]
        TT_WS["TikTok Frontier WSS<br/>im-ws-sg.tiktok.com/ws/v2"]
        TT_API["TikTok IM / Passport HTTP API"]
        TG_API["Telegram Bot API"]
    end

    CLI --> FACTORY
    TUI --> FACTORY
    TG <--> TG_API
    TG --> FACTORY
    TG --> STORES
    TG --> NOTIFY
    TIMER --> SVC --> FACTORY
    DAEMON --> FACTORY

    FACTORY --> LOCKS
    FACTORY --> STORES
    FACTORY --> RUST_ADAPT
    FACTORY --> PW

    RUST_ADAPT <--> RUST_BIN
    RUST_BIN --> TT_WS
    RUST_BIN --> TT_API
    PW --> TT_API
    PW --> TT_WS
```

### Tách biệt giữa Scheduled Sender và Telegram Controller

- **`daily-streak.service` (`Type=oneshot`):** Do `daily-streak.timer` kích hoạt theo lịch (mặc định `00:00:00`). Tiến trình chạy một lượt gửi, cập nhật trạng thái/lịch sử, rồi kết thúc sạch sẽ.
- **`daily-streak-telegram-controller.service` (`Type=simple`):** Tiến trình nền luôn hoạt động để lắng nghe Telegram long-polling, kiểm tra sức khỏe (`telegram-heartbeat.json` mỗi 30 giây), quản lý phiên Operator, xử lý hold `UNCONFIRMED`, bật/tắt `daily-streak.timer` qua allowlist (`ALLOWED_SYSTEMD_UNITS`), và kích hoạt lượt gửi thủ công qua `RunLock`.

---

## 3. Kiến trúc Đa Engine: Rust vs Playwright

### Luồng chọn Engine & Gửi tin Fail-Closed (Rust WSS)

```mermaid
flowchart LR
    SEL["resolve_engine()<br/>1. --engine CLI<br/>2. TUI session override<br/>3. DAILY_STREAK_ENGINE<br/>4. config.engine.mode<br/>5. config.runtime.engine<br/>6. default: playwright"]
    SEL -->|"rust_wss (alias: rust)"| PRE["Preflight & Guards<br/>device_id · session · Photo Guard<br/>VideoHealthManager"]
    SEL -->|"playwright"| PWS["TikTokSender<br/>Chromium + DOM Observer"]
    PRE -->|"dry_run = true"| DRY["SKIPPED<br/>0 WS frames sent"]
    PRE -->|"Valid video card"| WS["Frontier WSS Frame<br/>Service 5 / ImEnvelope 100<br/>Service 609 (aweType:800)"]
    WS --> ACK{"ACK Match<br/>seq_id · cid · mid"}
    ACK -->|"Zero-byte error<br/>or pre-send reject"| CNS["CONFIRMED_NOT_SENT"]
    ACK -->|"Ambiguous transport<br/>or Service 609 err"| UNC["UNCONFIRMED<br/>(Hold · No Auto-Retry)"]
    ACK -->|"ACK ok"| POLL["Poll IM History (4x)<br/>500ms..2000ms backoff"]
    POLL -->|"Found in history"| VER["VERIFIED"]
    POLL -->|"Not seen yet"| AUNC["ACKNOWLEDGED_UNCONFIRMED<br/>(Hold · No Auto-Retry)"]
```

### So sánh `rust_wss` và `playwright`

| Tiêu chí | `rust_wss` (alias: `rust`) | `playwright` |
|---|---|---|
| Binary / Runtime | `daily-streak-engine` (`~3.1–3.5 MB` stripped) | Chromium / Chrome + Playwright |
| Bộ nhớ Peak RSS | `< 25 MiB` (theo `rust-engine/README.md`) | `~350+ MiB` |
| Cần trình duyệt / `DISPLAY` | Không | Có (trừ khi chạy headless) |
| Gửi Native Video Card (`type 8`, `aweType: 800`) | Có (Frontier WSS + Protobuf) | Có (DOM automation) |
| Quét hộp thư & Resolve UID | Có (Rust IPC `get_by_user_combo` + profile API) | Có (DOM scraper) |
| Đối soát lịch sử tin nhắn | Có (`get_by_conversation` + combo fallback) | Có (DOM observer) |
| `VideoHealthManager` tích hợp khi gửi | **Có** | **Chưa tích hợp** (chỉ `rust_adapter.py` + Telegram) |
| Hỗ trợ văn bản thuần / raw URL fallback | Không | Có (tùy chọn `allow_raw_url_fallback`) |
| Hỗ trợ `--observer-live-test` & xử lý CAPTCHA | Không | Có |
| Phù hợp nhất cho | Server Linux, ARM64 / SmartBox 2, chạy 24/7 | Desktop/laptop, debug DOM, CAPTCHA |

### Các tác vụ chạy thuần Rust (`daily-streak-engine`)

Giao tiếp với Python qua **JSON-Lines IPC** trên `stdin`/`stdout` (toàn bộ `tracing` log xuất ra `stderr`), gồm 11 lệnh: `ping`, `shutdown`, `check_session`, `validate_context` (`check_context`), `check_ws`, `resolve_recipients`, `read_streaks`, `get_messages`, `scan_conversations` (`discover_recipients`), `get_conversations_page`, và `send_message` (`send_video_card`).

1. **Xác thực phiên (`account.rs`, `session.rs`):** Đọc cookie định dạng mảng Playwright, `storageState` hoặc key-value map; xác minh qua `GET https://www.tiktok.com/passport/web/account/info/?aid=1988`.
2. **Khám phá hộp thư & Hydration hồ sơ (`conversation.rs`, `recipient.rs`):** Phân trang `POST https://im-api-sg.tiktok.com/v1/message/get_by_user_combo` (tối đa `250` trang, phát hiện vòng lặp cursor), lọc hội thoại 1-1 `0:1:*` và hydrate theo cụm `50` UID qua `GET https://www.tiktok.com/tiktok/v1/im/user/profile/?aid=1988&user_ids=...`.
3. **Canonical Conversation ID:** Sắp xếp số học hai UID 64-bit theo mẫu `0:1:<smaller_uid>:<larger_uid>`.
4. **Gửi Native Video Card qua Frontier WebSocket (`websocket.rs`, `frontier.rs`, `im_envelope.rs`, `message.rs`, `ack.rs`):**
   - Gateway: `wss://im-ws-sg.tiktok.com/ws/v2` (`Origin: https://www.tiktok.com`, `Sec-WebSocket-Protocol: binary, base64, pbbp2`, kiểm tra `ttwid` 4 phần, không đưa `device_id` vào query string).
   - Khung ngoài `FrontierFrame`: Service **`5`**, Method **`10004`**, payload Protobuf.
   - Envelope trong `ImEnvelope`: Service **`100`**, Method **`10004`**, `sdk_version="1.8.5"`, `inbox_type=3`.
   - Payload `SendMessageRequest` bọc **Service 609** trong Field **`100`** (`message_type=8`, JSON `content` chứa `aweType: 800` & `itemId`, `client_message_id` UUIDv4).
   - Đối soát ACK theo `seq_id`, outer header `code == "0"`, `ImAckEnvelope.status_code == 0`, khớp chính xác `client_message_id`, `server_message_id > 0`, và `s609.status_code == 0`.
5. **Đối soát lịch sử sau gửi (`delivery.rs`):** Poll 4 lần (`500ms, 1000ms, 1500ms, 2000ms`) qua `get_by_conversation` (fallback có giới hạn sang `get_by_user_combo`) để xác nhận `VERIFIED`.
6. **Bảo vệ Dry-Run & Photo Mode:** Ngăn phát khung WS khi `dry_run=true` và từ chối nội dung `/photo/` hoặc `video_item_id` không phải số nguyên.

### Những tác vụ vẫn cần Playwright / Chromium hoặc công cụ bên ngoài

- **Xuất cookie / đăng nhập TikTok ban đầu:** Không engine nào tự động đăng nhập bằng username/password; cookie (`sessionid`/`sessionid_ss` và `ttwid`) phải được xuất từ trình duyệt.
- **Chế độ gửi `playwright`:** Khi cấu hình `engine.mode = "playwright"` (mặc định legacy nếu bỏ trống trường này).
- **Xử lý CAPTCHA tương tác** và **`streak send --observer-live-test`** (chỉ chạy với Playwright).
- **Quét/resolve người nhận qua DOM** khi ở chế độ `playwright`.
- **Trích xuất `device_id` từ `storageState.json`** (tùy chọn khi `device_context.json`/cookie/config chưa có `device_id`).
- *Lưu ý riêng cho `refresh-streaks`:* Lệnh `streak recipients refresh-streaks` dùng **Python HTTP (`ApiStreakReader`, không cần trình duyệt)** làm mặc định, hoặc **Android ADB (`adb`)** khi cấu hình thiết bị Android.

### Quy tắc Chọn Engine & Không có Automatic Fallback

- Thứ tự ưu tiên xác định tại `daily_streak/delivery_engine.py:resolve_engine`: `--engine` CLI → TUI session override → `DAILY_STREAK_ENGINE` → `config.engine.mode` → `config.runtime.engine` → mặc định code `playwright` *(trong khi `config.example.json` đặt sẵn `"rust_wss"` cho máy chủ/production)*.
- **KHÔNG có tự động fallback từ `rust_wss` sang `playwright`:** Chuyển đổi engine luôn mang tính thủ công và tường minh (qua `--engine`, biến môi trường `DAILY_STREAK_ENGINE`, `streak settings --engine <mode>`, hoặc TUI). Nếu chọn `rust_wss` nhưng thiếu binary `daily-streak-engine`, hệ thống báo lỗi rõ ràng thay vì âm thầm mở Chromium.

### Giới hạn hiện tại của Rust Engine

1. Chỉ hỗ trợ **Native Video Card (`message_type=8`, `aweType: 800`)** — từ chối text thuần, raw URL và Photo Mode (`/photo/`).
2. Yêu cầu đầy đủ `sessionid`/`sessionid_ss`, `ttwid` 4 phần hợp lệ, và `device_id` (`MISSING_SESSION_CONTEXT` nếu thiếu).
3. Các endpoint TikTok Web IM đang cố định vùng SG (`im-ws-sg.tiktok.com` / `im-api-sg.tiktok.com`).
4. Không có trình giải CAPTCHA hay quan sát DOM.
5. `VideoHealthManager` hiện chỉ gắn trong `RustTikTokAdapter` (chưa gắn vào `TikTokSender` của Playwright).

---

## 4. Telegram Controller V2

Telegram Controller V2 (`streak telegram-controller`) dùng `python-telegram-bot>=21.0` long-polling với `allowed_updates=["message", "callback_query"]`, khóa đơn tiến trình `ControllerLock` (`fcntl.flock` trên `data/telegram-controller.lock`), nhịp tim `data/telegram-heartbeat.json` (mỗi 30s), `ConfirmationManager` (token dùng một lần hết hạn sau `60s`, gắn chặt với `(actor_id, chat_id, target, action)`), và `ThreadSafeCancellationToken` cho `/cancel-run` an toàn tại ranh giới recipient.

### Mô hình Phân quyền (RBAC)

| Vai trò | Nguồn cấp quyền | Phạm vi |
|---|---|---|
| `UNAUTHORIZED` | Ngoài nhóm vận hành / cấu hình lỗi (fail-closed) | Không phản hồi trong group; trong DM chỉ `/whoami`, `/login`, `/help` |
| `VIEWER` | Thành viên hợp lệ của group hoặc `authorized_users.viewers` | Chỉ đọc trạng thái, lịch sử, video, hold `UNCONFIRMED` |
| `OPERATOR` | Phiên động qua `/login <mật_khẩu>` trong **DM riêng** (hoặc danh sách tĩnh `operators`) | Chạy/hủy gửi, `/retry`, `/run-details`, `/pause`, `/resume`, `/scheduler-start`, `/logs`, làm mới streak |
| `OWNER` | Numeric Telegram User ID trong `authorized_users.owners` | Toàn quyền: `/stop`, `/scheduler-stop`, `/backup`, reset video health, quản lý `UNCONFIRMED`, quản lý Owner |

- **Khởi tạo Owner đầu tiên:** Chỉ thực hiện cục bộ qua OS CLI: `streak --config config.json auth init-owner <telegram_user_id>` (từ chối nếu đã có Owner).
- **Mật khẩu Operator động:** Băm bằng **Argon2id** (`m=19456 KiB, t=3, p=1`), `/login` bị từ chối trong group, phiên mặc định `60m` idle / `12h` tuyệt đối, khóa `15m` sau `5` lần sai. Đổi mật khẩu qua `streak auth set-password` thu hồi ngay mọi phiên Operator đang mở.

### Nhóm Lệnh Chính (xem đầy đủ tại `command_registry.py`)

| Nhóm | Lệnh tiêu biểu | Quyền tối thiểu |
|---|---|---|
| Tổng quan | `/start`, `/menu`, `/help`, `/status` (`/dashboard`), `/last`, `/next`, `/health`, `/version` | `VIEWER` (`/help`: public DM) |
| Gửi & Điều phối | `/run`, `/cancel-run`, `/retry @username`, `/run-details [operation_id]`, `/failed` | `OPERATOR` (`/failed`: `VIEWER`) |
| Tiến độ & Lịch sử | `/history`, `/recipients`, `/streaks` *(nút làm mới: `OPERATOR`)* | `VIEWER` |
| Sức khỏe Video | `/videos`, `/video-health` *(reset sức khỏe 2 bước: `OWNER`)* | `VIEWER` |
| Quản lý `UNCONFIRMED` | `/unconfirmed`, `/unconfirmed stats`, `/unconfirmed <id>` (`VIEWER`); `manage`, `groups`, `all`, `resolve <id>` | `OWNER` cho thao tác xử lý |
| Hệ thống & Log | `/logs` (`OPERATOR`), `/backup` (`OWNER`, xác nhận 60s) | `OPERATOR` / `OWNER` |
| Điều khiển Scheduler | `/pause`, `/resume`, `/scheduler-start` (`OPERATOR`); `/stop`, `/scheduler-stop` (`OWNER`) | `OPERATOR` / `OWNER` |
| Xác thực & Phiên | `/whoami` (ALL), `/login <pass>` (DM only), `/session`, `/logout` (`VIEWER`) | Theo từng lệnh |
| Quản lý Owner | `/owners`, `/add-owner <id>`, `/remove-owner <id>` (xác nhận 2 bước, bảo vệ Owner cuối) | `OWNER` |

> **Chi tiết đầy đủ & ma trận callback:** Xem [docs/TELEGRAM_COMMANDS.md](docs/TELEGRAM_COMMANDS.md), [docs/PERMISSION_MATRIX.md](docs/PERMISSION_MATRIX.md), [docs/OWNER_BOOTSTRAP.md](docs/OWNER_BOOTSTRAP.md), [docs/OPERATOR_PASSWORD_GUIDE.md](docs/OPERATOR_PASSWORD_GUIDE.md), và [docs/VIDEO_FAILOVER_AND_UNCONFIRMED_MANAGEMENT.md](docs/VIDEO_FAILOVER_AND_UNCONFIRMED_MANAGEMENT.md).

---

## 5. Yêu cầu Hệ thống & Tương thích

| Nền tảng / Thành phần | Yêu cầu | Ghi chú |
|---|---|---|
| **Linux `x86_64` & `ARM64`** | Ubuntu/Debian/Armbian, `systemd --user` | **Nền tảng production chính đã kiểm chứng** (kể cả SmartBox 2 RAM hạn chế) |
| **Python** | `>= 3.10` (đã kiểm chứng trên `3.13`) | Core: `APScheduler>=3.10.4`, `playwright>=1.45.0` |
| **Rust Toolchain** | Edition `2021`, `cargo` | Chỉ cần khi build `daily-streak-engine`; dùng `rustls` (không cần OpenSSL) |
| **Cross-compile ARM64** | `aarch64-linux-gnu-gcc` | Dùng khi biên dịch từ host `x86_64` cho `aarch64-unknown-linux-gnu` |
| **macOS / Windows** | Desktop Playwright mode | **Lưu ý POSIX:** `fcntl.flock` được import trực tiếp trong Telegram Controller V2, `VideoHealthManager` và `UnconfirmedResolutionStore`, nên các thành phần này yêu cầu POSIX (Linux/macOS; người dùng Windows nên chạy qua **WSL**) |

### Optional Extras (`pyproject.toml`)

| Extra | Gói cài đặt | Mục đích |
|---|---|---|
| `telegram` | `python-telegram-bot>=21.0`, `argon2-cffi>=23.1.0` | Telegram Controller V2 & Dynamic Operator Auth |
| `tui` | `textual>=0.58` | Giao diện terminal tương tác `streak tui` |
| `desktop` | `plyer>=2.1.0` | Thông báo desktop |
| `windows` | `pywin32>=306` | Hỗ trợ bổ sung trên Windows |
| `test` | `pytest>=8.0.0`, `pytest-asyncio>=0.23.0`, ... | Chạy bộ kiểm thử tự động |

---

## 6. Cài đặt

### 6.1. Cài đặt Python package trong virtual environment

```bash
python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -e ".[telegram,tui]"
```

Nếu cài từ release wheel v3.0.0:

```bash
python3 -m venv .venv
.venv/bin/pip install --no-cache-dir daily_streak_tool-3.0.0-py3-none-any.whl "python-telegram-bot>=21.0" "argon2-cffi>=23.1.0"
```

Chỉ cài Chromium khi dùng chế độ `playwright`:

```bash
.venv/bin/playwright install chromium
```

### 6.2. Build Rust Native Engine (`rust_wss`)

Trên máy host (`x86_64` hoặc `ARM64` native):

```bash
cd rust-engine
cargo build --release
```

Cross-compile cho `ARM64` (`aarch64-unknown-linux-gnu`, yêu cầu `aarch64-linux-gnu-gcc`):

```bash
cd rust-engine
cargo build --release --target aarch64-unknown-linux-gnu
```

**Thứ tự tìm binary `daily-streak-engine` (`daily_streak/rust_adapter.py:resolve_rust_engine_binary`):**
1. Tham số tường minh (`custom_path`)
2. Biến môi trường `DAILY_STREAK_ENGINE_BIN`
3. `config.engine.binary_path` *(khóa chuẩn)*
4. `config.rust.binary_path` *(alias tương thích ngược)*
5. `<config_dir>/daily-streak-engine` → `~/staging/daily-streak-engine` → `<repo>/rust-engine/target/release/daily-streak-engine` → `<repo>/rust-engine/target/aarch64-unknown-linux-gnu/release/daily-streak-engine` → `<repo>/rust-engine/target/debug/daily-streak-engine` → `~/.local/bin`, `~/bin`, `<sys.prefix>/bin` → `PATH`

*(Nếu đường dẫn ở bước 1–4 được khai báo tường minh nhưng không tồn tại hoặc không có quyền thực thi, hệ thống sẽ báo lỗi ngay lập tức — không âm thầm fallback sang binary khác.)*

### 6.3. Khởi tạo cấu hình, session & kiểm tra sẵn sàng

```bash
cp config.example.json config.json
chmod 600 config.json
mkdir -p session data
chmod 700 session data
# Đặt cookie TikTok đã xuất vào session/cookies.json rồi chạy:
chmod 600 session/cookies.json

# Khám phá/lưu device_id an toàn và kiểm chứng 5 bước (không gửi tin nhắn)
.venv/bin/streak --config config.json session recover-device
.venv/bin/streak --config config.json session validate

# Kiểm tra sức khỏe cấu hình ngoại tuyến
.venv/bin/streak --config config.json doctor --json

# Khởi tạo Owner đầu tiên và (tùy chọn) bật mật khẩu Operator động
.venv/bin/streak --config config.json auth init-owner <YOUR_TELEGRAM_USER_ID>
.venv/bin/streak --config config.json auth set-password --enable
```

Xem thêm tại [docs/INSTALLATION.md](docs/INSTALLATION.md).

---

## 7. Cấu hình

Mẫu chuẩn đầy đủ nằm tại [config.example.json](config.example.json). Các nhóm khóa chính:

| Khóa cấu hình | Mô tả | Mặc định (`config.example.json`) |
|---|---|---|
| `engine.mode` | Delivery engine: `"rust_wss"` hoặc `"playwright"` (tùy chọn thêm `engine.binary_path`) | `"rust_wss"` |
| `schedule` | `time` (`"HH:MM"`), `timezone` (IANA TZ), `run_on_start` (bool) | `"00:00"`, `"Asia/Ho_Chi_Minh"`, `false` |
| `cookie_file` | Đường dẫn tới file cookie TikTok JSON | `"session/cookies.json"` |
| `tiktok` | Thời gian chờ/delay (`message_delay_seconds`, timeouts, `headless`, `message_format`, `allow_raw_url_fallback`, `recipient_retries`, `low_memory_mode`) | `headless: true`, `[8, 18]` |
| `runtime` | `run_lock_stale_seconds` (thời gian coi `send.lock` là stale) | `21600` (6 giờ) |
| `recipients` | Danh sách `{ "name", "username" }` (tùy chọn `uid`, `conversation_id`, `display_name`) | Ví dụ mẫu |
| `videos` | Danh sách URL video TikTok hợp lệ (tránh `/photo/`) | Ví dụ mẫu |
| `video_health` | `enabled`, `cooldown_hours`, `quarantine_threshold`, `max_same_recipient_fallbacks`, `preflight_enabled` | `true`, `6.0`, `2`, `1`, `false` |
| `telegram` | `enabled`, `bot_token`, `chat_id`, `commands_enabled`, `authorized_users.{owners,operators,viewers}`, `operator_auth` | `enabled: false` |
| `daemon` | `service_backend` (`"systemd"` / `"process"`), `systemd_service`, `systemd_scope` | `"systemd"`, `"daily-streak.service"`, `"user"` |
| `android` | `device_id`, `adb_path` (chỉ dùng cho tùy chọn đọc streak qua ADB) | `null`, `"adb"` |

### Ví dụ cấu hình tối giản (dữ liệu giả lập an toàn)

```json
{
  "engine": { "mode": "rust_wss" },
  "schedule": { "time": "00:00", "timezone": "Asia/Ho_Chi_Minh", "run_on_start": false },
  "cookie_file": "session/cookies.json",
  "recipients": [{ "name": "Example Friend", "username": "example_tiktok_user" }],
  "videos": ["https://www.tiktok.com/@example/video/1234567890123456789"],
  "video_health": { "enabled": true, "cooldown_hours": 6.0, "quarantine_threshold": 2, "max_same_recipient_fallbacks": 1, "preflight_enabled": false },
  "telegram": {
    "enabled": true,
    "bot_token": "PASTE_BOT_TOKEN_HERE",
    "chat_id": "-1000000000000",
    "commands_enabled": true,
    "authorized_users": { "owners": [], "operators": [], "viewers": [] }
  }
}
```

### Biến môi trường được mã Python đọc thực tế

| Biến môi trường | Chức năng |
|---|---|
| `DAILY_STREAK_ENGINE` | Ghi đè engine (`rust_wss`, `playwright`, `rust`) |
| `DAILY_STREAK_ENGINE_BIN` | Chỉ định đường dẫn binary `daily-streak-engine` |
| `DAILY_STREAK_DATA_DIR` | Ghi đè thư mục lưu trữ runtime (ưu tiên cao nhất) |
| `TIKTOK_DEVICE_ID` / `DAILY_STREAK_DEVICE_ID` | Nguồn fallback legacy khi khám phá `device_id` ban đầu |
| `XDG_STATE_HOME` / `LOCALAPPDATA` | Xác định thư mục state mặc định theo hệ điều hành |
| `DISPLAY` | Kiểm tra hiển thị Linux khi `tiktok.headless = false` |

> **Lưu ý bảo mật quan trọng:** `telegram.bot_token` hiện **chỉ được đọc từ `config.json`** (không đọc từ biến môi trường `TELEGRAM_BOT_TOKEN`). Luôn đặt quyền `chmod 600 config.json` và không bao giờ commit `config.json` lên Git.

---

## 8. Hướng dẫn Sử dụng

### Các cờ toàn cục (Global Flags)

- `streak --version` — In phiên bản (`daily-streak-tool 3.0.0`).
- `streak --config <path>` — Chỉ định file cấu hình (mặc định `config.json`).
- `streak --account <name>` / `-a <name>` — Chạy theo tài khoản riêng biệt (`accounts/<name>/`).
- `streak --engine {rust_wss,playwright,rust}` — Ghi đè engine cho riêng lần chạy hiện tại.
- `streak --verbose` — Ghi log debug ra `stderr`.

### Tham chiếu Lệnh `streak` CLI

| Lệnh | Mô tả |
|---|---|
| `streak status [--json]` | Xem trạng thái ngày hôm nay, lịch tiếp theo, engine đang dùng và `data_dir`. |
| `streak doctor [--json] [--check-browser]` | Chẩn đoán toàn diện ngoại tuyến (Python, config, video, cookies, `session_context`, Rust engine, cô lập browser). |
| `streak send [--dry-run] [--recipient <user\|uid>] [--video <url>] [--force] [--override-unresolved] [--observer-live-test] [--json]` | Gửi batch hoặc kiểm tra dry-run. (`--observer-live-test` chỉ dùng với `playwright`.) |
| `streak history [--limit N] [--json]` | Xem lịch sử các lượt chạy từ `history.jsonl`. |
| `streak recipients list [--show-streaks] [--json]` | Liệt kê danh sách người nhận đã cấu hình. |
| `streak recipients scan [--json]` | Quét hội thoại DM thực tế (Rust IPC ở `rust_wss`, DOM ở `playwright`). |
| `streak recipients resolve [--json]` | Resolve UID và tự động sửa username đã đổi (neo theo UID). |
| `streak recipients refresh-streaks [--device <serial>] [--json]` | Đọc mới chuỗi streak (Python HTTP hoặc Android ADB). |
| `streak videos list [--json]` | Liệt kê danh sách video đã cấu hình. |
| `streak messages list [--recipient <user\|uid>] [--conversation-id <cid>] [--limit N] [--json]` | Đọc lịch sử tin nhắn DM qua Rust IPC. |
| `streak messages check [--recipient <user\|uid>] [--all] [--json]` | Đối soát kết quả gửi thực tế với lịch sử DM. |
| `streak session inspect [--json]` | Kiểm tra cookie, trạng thái đăng nhập, nguồn `device_id` (đã che) và `device_context.json`. |
| `streak session recover-device [--device-id <ID>] [--json]` | Khám phá và lưu `device_context.json` (`0600`) gắn với account fingerprint. |
| `streak session validate [--json]` | Xác thực 5 bước từ cookie đến Rust IPC `validate_context` (không gửi tin). |
| `streak settings [--engine {rust_wss,playwright,rust}] [--show] [--json]` | Xem hoặc lưu cố định `engine.mode` trong `config.json`. |
| `streak auth init-owner <id> \| list-owners \| set-password [--enable]` | Khởi tạo Owner đầu tiên, xem danh sách Owner, hoặc đặt/xoay vòng mật khẩu Operator Argon2id. |
| `streak accounts list \| create \| status \| start \| stop \| logs` | Quản lý cấu hình và trạng thái đa tài khoản. |
| `streak tui` | Mở giao diện Textual TUI tương tác (chọn người nhận, quét inbox, xem trạng thái). |
| `streak telegram-controller` | Khởi chạy bot Telegram Controller V2 (long-polling). |
| `streak daemon [--status \| --stop] [--json]` | Chạy hoặc kiểm tra legacy internal daemon scheduler. |

**Mã thoát (Exit Codes):** `0` thành công, `1` có lỗi gửi hoặc `UNCONFIRMED`, `2` lỗi cấu hình/CLI/auth, `3` lỗi runtime/phụ thuộc/doctor fail, `130` bị ngắt (`SIGINT`).

---

## 9. Triển khai Production với systemd & SmartBox

Kiến trúc khuyến nghị trên Linux (`x86_64` và `ARM64` / SmartBox) sử dụng **user-level systemd** để tách rời scheduler và controller:

- **Controller luôn chạy:** Mẫu có sẵn trong repo tại [systemd/daily-streak-telegram-controller.service](systemd/daily-streak-telegram-controller.service).
- **Scheduled sender (`oneshot` + `timer`):** Không cần giữ tiến trình Python/Chromium thường trực giữa các ngày. Tạo hai unit sau trong `~/.config/systemd/user/`:

**Ví dụ `~/.config/systemd/user/daily-streak.service`:**
```ini
[Unit]
Description=Daily Streak Tool - Scheduled Sender
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
TimeoutStartSec=900
WorkingDirectory=%h/daily-streak-tool
Environment=PYTHONUNBUFFERED=1
ExecStart=%h/daily-streak-tool/.venv/bin/streak --config %h/daily-streak-tool/config.json send
```

**Ví dụ `~/.config/systemd/user/daily-streak.timer`:**
```ini
[Unit]
Description=Daily Streak Tool - Daily Trigger

[Timer]
OnCalendar=*-*-* 00:00:00
Persistent=false
Unit=daily-streak.service

[Install]
WantedBy=timers.target
```

Kích hoạt và kiểm tra:

```bash
systemctl --user daemon-reload
systemctl --user enable --now daily-streak.timer daily-streak-telegram-controller.service
loginctl enable-linger "$USER"   # Cho phép user services chạy khi không có phiên SSH

systemctl --user status daily-streak.timer daily-streak-telegram-controller.service
journalctl --user -u daily-streak-telegram-controller.service -n 50
journalctl --user -u daily-streak.service -n 50
```

> **Phân biệt với legacy daemon:** Các file [systemd/daily-streak-daemon.service](systemd/daily-streak-daemon.service) và [systemd/daily-streak-daemon@.service](systemd/daily-streak-daemon@.service) chạy `streak daemon` dài hạn (APScheduler nội bộ) cho mô hình legacy/multi-account. Trên production hiện đại, **`daily-streak.timer` là scheduler chính**; `/pause` và `/resume` quản lý `daemon-pause.json` mà không tắt timer, còn `/scheduler-start` / `/scheduler-stop` điều khiển trực tiếp `daily-streak.timer`.

### Theo dõi sức khỏe, Sao lưu & Rollback

- **Health check:** Lệnh `/health` trên Telegram kiểm tra tối đa 10 thành phần (Controller PID, Heartbeat `<60s`, Telegram Polling, Timer, Sender Service, Rust binary, Cookies, Data Dir, `send.lock`, `daemon-pause.json`).
- **Sao lưu:** Lệnh `/backup` (`OWNER`) tạo bản `backups/backup_[<account>_]<timestamp>.tar.gz` atomic (`0600`) kèm mã băm SHA-256 (mặc định giữ 5 bản gần nhất).
- **Rollback:** Dừng controller service → khôi phục `ExecStart` về release venv trước → `systemctl --user daemon-reload` → khởi động lại controller. Không cần đụng tới `daily-state.json`, `history.jsonl` hay `AttemptStore`.

---

## 10. Quản lý Trạng thái & Độ tin cậy

Mặc định trên Linux, `<data_dir>` nằm tại `$XDG_STATE_HOME/daily-streak-tool` hoặc `~/.local/state/daily-streak-tool` (có thể ghi đè bằng `DAILY_STREAK_DATA_DIR`; đa tài khoản dùng `<data_dir>/accounts/<name>`).

| Tệp / Thư mục | Vai trò | Cơ chế an toàn |
|---|---|---|
| `daily-state.json` | Trạng thái hoàn tất theo từng ngày (`logical_date`) | Ghi atomic + `fsync`, đối chiếu với `history.jsonl` |
| `history.jsonl` | Nhật ký từng lượt chạy (`operation_id`, `outcome`, `results`) | JSON Lines, ghi atomic |
| `observer_attempt_*.json` | Bản ghi chi tiết từng lần thử gửi (`AttemptStore`) | **Bất biến** (không bao giờ sửa/xóa bản `UNCONFIRMED` gốc) |
| `unconfirmed-resolutions.json` | Sidecar lưu quyết định đối soát / `MANUALLY_CLOSED_UNKNOWN` / `RETRY_CONSUMED` | `0600`, `RLock` + `fcntl.flock`, fail-closed |
| `unconfirmed-audit.jsonl` | Nhật ký append-only cho mọi thao tác cá nhân và bulk | `0600`, append-only |
| `video-health.json` | Trạng thái `HEALTHY`/`SUSPECT`/`QUARANTINED`/`RECOVERING` theo canonical video ID | `0600`, `RLock` + `fcntl.flock`, lưu 50 sự kiện gần nhất |
| `send.lock` | Khóa loại trừ giữa các lượt gửi (`RunLock`) | `O_CREAT \| O_EXCL`, token sở hữu, stale recovery |
| `daemon-pause.json` | Trạng thái tạm dừng bền vững (`PauseStore`) | Kiểm tra trước lượt gửi và ở ranh giới từng người nhận |
| `telegram-controller.lock` | Khóa đơn tiến trình của Telegram Controller (`ControllerLock`) | `fcntl.flock(LOCK_EX \| LOCK_NB)`, chống PID-reuse |
| `telegram-heartbeat.json` | Nhịp tim controller (PID, timestamp, uptime) | Cập nhật mỗi 30 giây |
| `telegram-auth-audit.jsonl` | Nhật ký kiểm toán RBAC, đăng nhập và quản lý Owner | `0600`, tự xoay vòng (`256 KiB` × `5`) |
| `backups/backup_*.tar.gz` | Bản sao lưu cấu hình, `data/` và `session/` | `0700` dir, `0600` file, SHA-256 |
| `<cookie_dir>/device_context.json` | `device_id` đã xác thực gắn với SHA-256 account fingerprint | `0600`, ghi atomic + `fsync` |

**Nguyên tắc chống gửi trùng & rollover chu kỳ ngày:**
- Một người nhận đã `success` trong ngày hoặc có hold `UNCONFIRMED` chưa được giải quyết sẽ tự động bị bỏ qua (trừ khi Owner xác thực đối soát hoặc dùng cờ tường minh `--override-unresolved`).
- Khi Owner đóng hold bằng `CLOSE WITHOUT RETRY` (`MANUALLY_CLOSED_UNKNOWN`), lịch sử gốc được giữ nguyên, `closed_for_date` chặn gửi trùng **trong cùng ngày**, nhưng khi sang chu kỳ ngày mới, `RunHistoryStore` đối chiếu theo `timestamp` và **cô lập theo UID** để không gây kẹt rollover (deadlock).

---

## 11. Kiểm thử & Phát triển

### Lệnh kiểm thử chuẩn

```bash
# 1. Toàn bộ Python test suite (tự động xử lý Playwright driver qua tests/conftest.py)
.venv/bin/python -m pytest -q

# Đảm bảo không còn tiến trình IPC Rust bị rò rỉ
pgrep -fa daily-streak-engine | grep -v "pgrep -fa" || echo "Clean"

# 2. Rust unit & integration tests + Clippy nghiêm ngặt
cd rust-engine
cargo test
cargo clippy --all-targets -- -D warnings
cargo build --release

# 3. Kiểm tra CLI và giao tiếp ngoại tuyến (không gửi TikTok)
cd ..
.venv/bin/python -m daily_streak --version
.venv/bin/streak --config config.json session validate
```

### Kết quả kiểm chứng trên bản chuẩn bị v3.0.0

- **Python test suite:** `872` passed, `1` skipped, `8` subtests passed (`0` failures, `0` tiến trình IPC rò rỉ)
- **Rust test suite (`rust-engine`):** `146` passed (`0` failures, 15 file integration test)
- **Clippy:** `0` warnings (`cargo clippy --all-targets -- -D warnings`)

---

## 12. Bảo mật & An toàn Vận hành

- **Quyền tệp chặt chẽ:** `0600` cho `config.json`, `cookies.json`, `device_context.json`, mọi store/audit JSON; `0700` cho `session/`, `data/`, `backups/`.
- **Không lộ bí mật:** `LogReader` áp dụng `redact_secrets`, `session inspect` che `device_id`, `auth set-password` dùng `getpass` (không lưu vào shell history). Tuyệt đối không commit token, cookie, mật khẩu, hash, UID hay địa chỉ IP nội bộ lên kho mã nguồn.
- **Xác thực & phân quyền cứng:** Server-side RBAC fail-closed, mật khẩu Argon2id, `/login` chỉ nhận trong private DM, khóa tài khoản tạm thời khi thử sai nhiều lần, token xác nhận dùng một lần (`60s`), `ForceReply` (`CLOSE ALL <N>`) cho thao tác đóng hàng loạt.
- **Bảo vệ hệ thống:** `SystemdSchedulerAdapter` chỉ cho phép unit nằm trong `ALLOWED_SYSTEMD_UNITS` (`daily-streak.timer`, `daily-streak.service`) với `shell=False` và timeout `5s`.
- **An toàn giao vận:** Không bao giờ tự động retry trạng thái `UNCONFIRMED`; không hỗ trợ bulk retry.

---

## 13. Hướng dẫn Nâng cấp: v2.6.2 → v3.0.0

### Thay đổi quan trọng về metadata phiên bản

- Ở bản **v2.6.2 RC1**, Git tag là `v2.6.2-rc.1` nhưng metadata đóng gói Python vẫn giữ `2.4.0rc1` và Cargo là `2.4.0-rc.1`.
- Ở **v3.0.0**, toàn bộ version được hợp nhất thành **`3.0.0`**:
  - Python wheel: `daily_streak_tool-3.0.0-py3-none-any.whl`
  - `streak --version`: `daily-streak-tool 3.0.0`
  - Telegram `/version`: hiển thị động `v3.0.0` từ `daily_streak.__version__`
  - Rust binary: `daily-streak-engine v3.0.0`

### Tương thích ngược

Cấu hình `config.json`, dữ liệu `daily-state.json`, `history.jsonl`, `observer_attempt_*.json`, `unconfirmed-resolutions.json`, `video-health.json`, `device_context.json`, danh sách Owner và Argon2id password hash từ v2.4–v2.6.2 đều **tương thích ngược** (không cần migrate thủ công).

### Các bước nâng cấp an toàn

1. **Sao lưu đầy đủ trước khi nâng cấp** (`config.json`, `session/`, `data/`, systemd units).
2. **Cài đặt wheel v3.0.0** vào **cả** sender venv và controller venv (nếu tách riêng hai venv):
   ```bash
   venv/bin/pip install --no-cache-dir daily_streak_tool-3.0.0-py3-none-any.whl
   ```
   *(Nên kiểm chứng bước chuyển metadata gói từ `2.4.0rc1` → `3.0.0` trên môi trường staging trước khi triển khai production.)*
3. **Build lại binary `daily-streak-engine`** (nếu muốn đồng bộ version binary `3.0.0`; giao thức IPC không thay đổi phá vỡ).
4. **Kiểm tra cấu hình & quyền Owner (chỉ đọc):**
   ```bash
   venv/bin/streak --config config.json --version
   venv/bin/streak --config config.json auth list-owners
   venv/bin/streak --config config.json doctor --json
   ```
5. **Khởi động lại chỉ Telegram Controller:**
   ```bash
   systemctl --user restart daily-streak-telegram-controller.service
   ```
6. **Xác nhận sau khởi động:** kiểm tra `/version`, `/status`, `/health`, `/videos`, và `telegram-heartbeat.json`.

Chi tiết rollback và các tình huống migration xem tại [docs/UPGRADE_AND_MIGRATION.md](docs/UPGRADE_AND_MIGRATION.md).

---

## 14. Trạng thái Dự án & Lộ trình

### Phân biệt kiểm thử tự động & kiểm chứng vận hành thực tế

- **Kiểm thử tự động (Offline Regression):** Xác minh trên source chuẩn bị v3.0.0 bằng toàn bộ Python pytest suite, Rust integration tests và Clippy (`-D warnings`).
- **Kiểm chứng vận hành thực tế (Mốc lịch sử V2.6.2, `2026-12-24`):** Trên môi trường SmartBox ARM64 production, chu kỳ ngày `2026-12-24` đạt **`19/19` người nhận hoàn tất** (`15` lượt gửi xác minh mới trong lượt chạy thủ công + `4` người nhận đã hoàn tất trước đó trong cùng ngày; `0` lỗi, `0` `UNCONFIRMED`, `0` lần chọn video đang `QUARANTINED`). *Đây là số liệu kiểm chứng vận hành lịch sử, tách biệt hoàn toàn với số lượng unit/integration test tự động.*

### Lộ trình tiếp theo (Roadmap)

- Đưa `VideoHealthManager` vào `TikTokSender` (`playwright`) để đồng bộ đầy đủ với `rust_wss`.
- Mở rộng đầy đủ giao diện đa tài khoản cho Textual TUI và Telegram Controller.
- Chuẩn hóa và theo dõi (track) template generic `systemd/daily-streak.service` và `systemd/daily-streak.timer` dùng `%h/...`.

---

## 15. Tài liệu & Tài nguyên

| Tài liệu | Nội dung |
|---|---|
| [CHANGELOG.md](CHANGELOG.md) | Lịch sử thay đổi chi tiết qua từng phiên bản |
| [config.example.json](config.example.json) | Mẫu cấu hình chuẩn an toàn cho bản v3.0.0 |
| [docs/INSTALLATION.md](docs/INSTALLATION.md) | Hướng dẫn cài đặt chi tiết |
| [docs/UPGRADE_AND_MIGRATION.md](docs/UPGRADE_AND_MIGRATION.md) | Hướng dẫn nâng cấp, tương thích ngược và rollback |
| [docs/TELEGRAM_COMMANDS.md](docs/TELEGRAM_COMMANDS.md) | Danh mục đầy đủ lệnh Telegram Controller V2 |
| [docs/PERMISSION_MATRIX.md](docs/PERMISSION_MATRIX.md) | Ma trận phân quyền RBAC & callback |
| [docs/OWNER_BOOTSTRAP.md](docs/OWNER_BOOTSTRAP.md) | Khởi tạo Owner đầu tiên & quản lý Multi-Owner |
| [docs/OPERATOR_PASSWORD_GUIDE.md](docs/OPERATOR_PASSWORD_GUIDE.md) | Thiết lập & xoay vòng mật khẩu Operator Argon2id |
| [docs/VIDEO_FAILOVER_AND_UNCONFIRMED_MANAGEMENT.md](docs/VIDEO_FAILOVER_AND_UNCONFIRMED_MANAGEMENT.md) | Cơ chế `VideoHealthManager` & quản lý `UNCONFIRMED` |
| [rust-engine/README.md](rust-engine/README.md) | Kiến trúc nội bộ, build và giao thức IPC của `daily-streak-engine` |
| [systemd/daily-streak-telegram-controller.service](systemd/daily-streak-telegram-controller.service) | Unit systemd cho Telegram Controller |
| [systemd/daily-streak-daemon.service](systemd/daily-streak-daemon.service) | Unit systemd legacy internal daemon |
| [systemd/daily-streak-daemon@.service](systemd/daily-streak-daemon@.service) | Unit template legacy multi-account daemon |
| [LICENSE](LICENSE) | Giấy phép mã nguồn |
