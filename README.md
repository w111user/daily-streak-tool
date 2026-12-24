# Daily Streak Tool v2.6.2 RC1 *(Pre-release)*

> **Bản thử nghiệm (Pre-release):** Git tag là `v2.6.2-rc.1`; Python distribution metadata trong `pyproject.toml` giữ `2.4.0rc1` để tương thích với các môi trường đóng gói hiện hữu.

[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)
[![Rust 2021](https://img.shields.io/badge/rust-2021%20edition-orange.svg)](https://www.rust-lang.org/)
[![License: MIT](https://img.shields.io/badge/license-MIT-purple.svg)](LICENSE)
[![Platform: Linux ARM64 / x86_64](https://img.shields.io/badge/platform-Linux%20ARM64%20%7C%20x86__64-lightgrey.svg)]()

**Daily Streak Tool v2.6.2 RC1** là bản phát hành thử nghiệm hợp nhất **Rust Native WebSocket Engine (`rust_wss`)**, **Telegram Controller V2** với phân quyền **RBAC**, **VideoHealthManager**, **Quản lý `UNCONFIRMED` (Individual / Group / ALL + `ForceReply`)**, cơ chế đồng bộ chu kỳ hàng ngày và báo cáo trung thực theo `operation_id`.

### Điểm nổi bật bản v2.6.2 RC1
- **VideoHealthManager**: Theo dõi `HEALTHY`, `SUSPECT`, `QUARANTINED`, `RECOVERING`; tự động loại video `QUARANTINED` và dừng an toàn khi hết video hợp lệ.
- **Quản lý `UNCONFIRMED`**: Xem chi tiết, thống kê, gom theo video (`/unconfirmed groups`), xử lý hàng loạt (`/unconfirmed all`) với xác nhận 2 bước + `ForceReply` (`CLOSE ALL <N>`); không hỗ trợ bulk retry và luôn bảo toàn lịch sử attempt.
- **Scheduler & Recovery**: Hiển thị đúng `daily-streak.timer` (systemd) trên `/status`; sửa lỗi lịch sử `UNCONFIRMED` đã đóng ở chu kỳ cũ tiếp tục chặn các chu kỳ mới; bảo vệ chống gửi trùng trong ngày ở cả Rust và Playwright.
- **Reporting & `/help`**: Phân biệt rõ `SUCCESS`, `FAILED`, `UNCONFIRMED`, `SKIPPED`; bổ sung `/run-details [operation_id]`; thiết kế lại `/help` đầy đủ, lọc theo vai trò (`UNAUTHORIZED`, `VIEWER`, `OPERATOR`, `OWNER`).

### Tài liệu Telegram Controller V2
- **Danh mục lệnh đầy đủ:** [docs/TELEGRAM_COMMANDS.md](docs/TELEGRAM_COMMANDS.md)
- **Ma trận phân quyền RBAC:** [docs/PERMISSION_MATRIX.md](docs/PERMISSION_MATRIX.md)
- **Hướng dẫn cài đặt & phân quyền:** [docs/INSTALLATION.md](docs/INSTALLATION.md), [docs/OWNER_BOOTSTRAP.md](docs/OWNER_BOOTSTRAP.md), [docs/OPERATOR_PASSWORD_GUIDE.md](docs/OPERATOR_PASSWORD_GUIDE.md)
- **Lịch sử thay đổi:** [CHANGELOG.md](CHANGELOG.md)

### Lưu ý an toàn & vận hành
- Sao lưu cấu hình và dữ liệu (`data/`, cookies) trước khi nâng cấp; luôn giữ phương án rollback.
- Không xóa `AttemptStore`, `history.jsonl` hoặc `unconfirmed-resolutions.json` để ép gửi lại.
- `UNCONFIRMED` không đồng nghĩa với gửi thành công hay thất bại; `CLOSE WITHOUT RETRY` chỉ đóng hold cho chu kỳ đó.
- Trên production, `daily-streak.timer` (systemd) là scheduler chính; `/pause` và `/resume` chỉ điều khiển `PauseStore` tạm thời.
- **Không** chạy đồng thời hai tiến trình long-polling trên cùng một bot token hoặc hai scheduler cùng kích hoạt một lượt gửi.

---

## Mục lục / Table of Contents

1. [Tính năng nổi bật / Key Features](#1-tính-năng-nổi-bật--key-features)
2. [Kiến trúc hệ thống / Architecture Overview](#2-kiến-trúc-hệ-thống--architecture-overview)
3. [Các Engine thực thi / Execution Engines](#3-các-engine-thực-thi--execution-engines)
4. [Yêu cầu hệ thống / System Requirements](#4-yêu-cầu-hệ-thống--system-requirements)
5. [Cài đặt & Xây dựng / Installation & Build](#5-cài-đặt--xây-dựng--installation--build)
6. [Cấu hình / Configuration Reference](#6-cấu-hình--configuration-reference)
7. [Tra cứu lệnh CLI / CLI Command Reference](#7-tra-cứu-lệnh-cli--cli-command-reference)
8. [Giao diện dòng lệnh TUI / Textual TUI Reference](#8-giao-diện-dòng-lệnh-tui--textual-tui-reference)
9. [Vận hành Daemon & Scheduler / Daemon & Scheduling](#9-vận-hành-daemon--scheduler--daemon--scheduling)
10. [Điều khiển từ xa qua Telegram / Telegram Remote Controller](#10-điều-khiển-từ-xa-qua-telegram--telegram-remote-controller)
11. [Cơ chế an toàn & Xác thực gửi / Safety & Delivery Invariants](#11-cơ-chế-an-toàn--xác-thực-gửi--safety--delivery-invariants)
12. [Quản lý trạng thái & Reset / State Management & Reset](#12-quản-lý-trạng-thái--reset--state-management--reset)
13. [Kiểm thử & Đảm bảo chất lượng / Testing & Quality Assurance](#13-kiểm-thử--đảm-bảo-chất-lượng--testing--quality-assurance)
14. [Điều khoản sử dụng / Disclaimer](#14-điều-khoản-sử-dụng--disclaimer)

---

## 1. Tính năng nổi bật / Key Features

- **Rust Native WebSocket Engine (`rust_wss`)**: Kết nối trực tiếp vào TikTok Frontier WebSocket Gateway (`wss://frontier-va.tiktokv.com/ws/v2`) bằng giao thức Service 609 và Service 1000/1001 mà không cần mở trình duyệt Chromium.
- **Tiết kiệm tài nguyên vượt trội (<15MB RAM)**: Hoạt động trơn tru 24/7 trên các thiết bị nhúng cấu hình thấp như VNPT SmartBox 2 (ARM64 Amlogic S905X, 1GB RAM) mà không gây áp lực bộ nhớ hay OOM crash.
- **Bảo vệ nội dung gửi (Photo Mode Validation Guard)**: Tự động phân loại định dạng nội dung TikTok URL, chặn sớm các bài đăng định dạng ảnh / carousel (`/photo/`) không tương thích với định dạng Video Card (`message_type=8`), ngăn ngừa lỗi máy chủ Inner IM Status 200001.
- **Định danh hội thoại chuẩn tắc (Canonical Conversation ID)**: Tự động tính toán Conversation ID theo quy tắc số học chuẩn tắc của TikTok `0:1:<min_uid>:<max_uid>`, khắc phục triệt để lỗi phân cấp UID giữa người gửi và người nhận.
- **Quét toàn bộ DM Inbox (Full Inbox Discovery & Hydration)**: Hỗ trợ phân trang vô hạn theo con trỏ máy chủ (cursor-based unconstrained pagination), tự động giải mã hồ sơ (`profile hydration`) cho toàn bộ bạn bè trong hộp thư đến.
- **Textual TUI tương tác cao (`streak tui`)**: Giao diện bảng điều khiển trực quan qua SSH, hỗ trợ quét nhanh danh mục người nhận (phím `c`), chọn lọc tương tác bằng phím Space, và gửi batch tức thì.
- **Cross-Process Run Lock**: Khóa an toàn ngăn chặn xung đột gửi trùng lặp giữa CLI, TUI, Telegram Controller và Daemon.
- **Telegram Remote Controller độc lập**: Tiến trình service chạy ngầm hỗ trợ tra cứu trạng thái, tạm dừng/tiếp tục lịch gửi, và kích hoạt gửi thủ công với bàn phím xác nhận bảo vệ 60 giây.

---

## 2. Kiến trúc hệ thống / Architecture Overview

```text
┌────────────────────────────────────────────────────────────────────────┐
│                        User Interfaces & APIs                          │
├─────────────────┬──────────────────┬─────────────────┬─────────────────┤
│   CLI: streak   │ TUI: streak tui  │ Daemon: daemon  │ Telegram Bot    │
└────────┬────────┴────────┬─────────┴────────┬────────┴────────┬────────┘
         │                 │                  │                 │
         └─────────────────┼──────────────────┼─────────────────┘
                           ▼
┌────────────────────────────────────────────────────────────────────────┐
│                      daily_streak Python Core                          │
├──────────────────────────┬─────────────────────────┬───────────────────┤
│ Config & Paths           │ DailyStateStore & Holds │ RunHistoryStore   │
├──────────────────────────┼─────────────────────────┼───────────────────┤
│ DeliveryEngine Dispatcher│ RecipientResolver       │ Notification Hub  │
└────────────┬─────────────┴─────────────────────────┴───────────────────┘
             │
             ├──────────────────────────────────────────────┐
             ▼ (Default: rust_wss)                          ▼ (Fallback: playwright)
┌────────────────────────────────────────┐      ┌──────────────────────────────┐
│  Rust Engine: daily-streak-engine      │      │ Playwright Browser Engine    │
├────────────────────────────────────────┤      ├──────────────────────────────┤
│ • Line-delimited JSON IPC Server       │      │ • Headless Chromium Instance │
│ • Tokio Async Runtime                  │      │ • DOM DraftJS Composer       │
│ • Frontier WS Client (tokio-tungstenite│      │ • Outgoing Bubble Observer   │
│ • Service 609 IM & Video Card Encoding │      └──────────────────────────────┘
│ • Canonical CID & Profile Hydration    │
└────────────────────────────────────────┘
```

---

## 3. Các Engine thực thi / Execution Engines

Daily Streak Tool hỗ trợ đa cơ chế gửi tin thông qua flag `--engine`:

| Engine | Định danh | Trạng thái | Mô tả & Đặc tính |
| :--- | :--- | :--- | :--- |
| **Rust Native WebSocket** | `rust_wss` | **Mặc định (Khuyến nghị)** | Giao tiếp trực tiếp qua WebSocket `frontier-va.tiktokv.com/ws/v2`. Tiêu thụ <15MB RAM, tốc độ cao, hỗ trợ Video Card nguyên bản (`message_type=8`), ACK status 3 verification. |
| **Playwright Chromium** | `playwright` | Kế thừa / Dự phòng | Mở trình duyệt Chromium ảo hóa DOM gửi tin nhắn qua DraftJS editor. Dùng làm fallback khi cần tương tác trực quan hoặc vượt CAPTCHA phức tạp. |
| **Rust Native HTTP** | `rust` | Kế thừa | Giao tiếp qua endpoint HTTP REST của TikTok DM. |

---

## 4. Yêu cầu hệ thống / System Requirements

- **Hệ điều hành**: Linux (Debian, Ubuntu, Armbian Linux trên ARM64 / x86_64).
- **Python**: Phiên bản `>= 3.10`.
- **Rust Toolchain**: `rustc` & `cargo` `>= 1.80` (chỉ khi cần biên dịch lại mã nguồn `rust-engine`).
- **Phần cứng mục tiêu**:
  - VNPT SmartBox 2 (ARM64 Amlogic S905X, Quad-Core Cortex-A53, 1GB/2GB RAM).
  - Máy chủ Debian/Ubuntu x86_64 hoặc ARM64 VPS.

---

## 5. Cài đặt & Xây dựng / Installation & Build

### Cài đặt gói Python Wheel

```bash
# Cài đặt gói v2.4.0rc1 kèm đầy đủ tính năng (TUI và Telegram)
pip install dist/daily_streak_tool-2.4.0rc1-py3-none-any.whl[tui,telegram]
```

### Biên dịch Rust Engine cho ARM64 (Cross-compile từ x86_64)

```bash
cd rust-engine
cargo build --release --target aarch64-unknown-linux-gnu
# Binary kết quả: target/aarch64-unknown-linux-gnu/release/daily-streak-engine
```

---

## 6. Cấu hình / Configuration Reference

File cấu hình mặc định đặt tại `config.json` (hoặc `~/.config/daily-streak/config.json`):

```json
{
  "execution_engine": "rust_wss",
  "rust_engine_binary": "/usr/local/bin/daily-streak-engine",
  "cookies_file": "cookies.json",
  "schedule": {
    "time": "00:00",
    "timezone": "Asia/Ho_Chi_Minh",
    "run_on_start": false
  },
  "recipients": [
    {
      "username": "example_friend",
      "custom_message": ""
    }
  ],
  "videos": [
    "https://vt.tiktok.com/ZSjXxx1/",
    "https://vt.tiktok.com/ZSjXyy2/"
  ],
  "telegram": {
    "enabled": true,
    "bot_token": "YOUR_BOT_TOKEN",
    "chat_id": "YOUR_CHAT_ID"
  }
}
```

> [!IMPORTANT]
> Toàn bộ URL trong danh sách `videos` phải là video TikTok hợp lệ (chứa `video/<id>`). Không sử dụng URL bài đăng ảnh / Photo Mode carousel (`/photo/<id>`), hệ thống sẽ từ chối gửi để bảo vệ an toàn tài khoản.

---

## 7. Tra cứu lệnh CLI / CLI Command Reference

Lệnh cơ sở: `streak`

| Lệnh | Tùy chọn chính | Ý nghĩa |
| :--- | :--- | :--- |
| `streak --version` | | Hiển thị phiên bản phần mềm (`daily-streak-tool 2.4.0rc1`). |
| `streak status` | `--json` | Kiểm tra trạng thái gửi hôm nay, hàng đợi người nhận, và trạng thái daemon mà không mở mạng. |
| `streak send` | `--force`<br>`--override-unresolved`<br>`--dry-run`<br>`--engine <engine>`<br>`--recipient <username>` | Kích hoạt chu kỳ gửi tin nhắn hàng ngày. |
| `streak tui` | | Mở giao diện tương tác Textual Terminal qua SSH. |
| `streak daemon` | `--status`<br>`--stop`<br>`--json` | Điều khiển hoặc khởi chạy tiến trình daemon tự động theo lịch. |
| `streak history` | `--limit <n>`<br>`--json` | Tra cứu lịch sử các lượt gửi gần nhất. |
| `streak session inspect` | `--json` | Kiểm tra trạng thái xác thực session, device ID, context đã lưu và tính sẵn sàng của IPC. |
| `streak session recover-device` | `--device-id <ID>`<br>`--json` | Tự động phát hiện hoặc khôi phục và lưu bền vững `device_id` vào `device_context.json` (0600 mode) mà không gửi tin nhắn. |
| `streak session validate` | `--json` | Kiểm tra toàn diện 5 bước: cookie, context, resolver, IPC serialization và engine resolution. |
| `streak doctor` | `--json`<br>`--check-browser` | Kiểm tra tính toàn vẹn cấu hình, binary Rust, cookies, session context và môi trường. |
| `streak telegram-controller`| | Chạy tiến trình bot Telegram nhận lệnh điều khiển từ xa. |
| `streak accounts` | `list`, `add`, `use` | Quản lý các profile tài khoản độc lập. |

---

## 8. Giao diện dòng lệnh TUI / Textual TUI Reference

Khởi động giao diện tương tác:
```bash
streak tui
```

### Các phím tắt chính:
- **`s`**: Bắt đầu gửi batch tới các người nhận được chọn (`Send Batch`).
- **`f`**: Buộc gửi lại (`Force Send`) bỏ qua trạng thái đã gửi trong ngày.
- **`c`**: **Full Inbox Discovery** — Quét toàn bộ hộp thư DM, phân trang lấy toàn bộ danh sách hội thoại và hydrate thông tin đại diện.
- **`Space`**: Chọn hoặc bỏ chọn người nhận đang được highlight trong danh mục.
- **`d`**: Bật / Tắt Daemon background.
- **`q`**: Thoát an toàn giao diện TUI.

---

## 9. Vận hành Daemon & Scheduler / Daemon & Scheduling

Daemon chạy ngầm tự động kích hoạt gửi video vào giờ cấu hình (mặc định 00:00 Asia/Ho_Chi_Minh).

### Vận hành qua Systemd (Khuyến nghị trên Server)

File service mẫu: `systemd/daily-streak-daemon.service`

```bash
systemctl --user enable --now daily-streak-daemon
systemctl --user status daily-streak-daemon
```

---

## 10. Điều khiển từ xa qua Telegram / Telegram Remote Controller

Tiến trình `streak telegram-controller` cung cấp khả năng giám sát và vận hành từ xa an toàn:

- `/status`: Báo cáo tình trạng hệ thống, tiến độ hôm nay, trạng thái Daemon.
- `/run`: Yêu cầu gửi thủ công. Bot sẽ gửi bàn phím xác nhận an toàn (hết hạn sau 60s).
- `/pause` & `/resume`: Tạm dừng hoặc tiếp tục lịch chạy tự động.
- `/last` & `/next`: Xem kết quả batch gần nhất và thời điểm kích hoạt tiếp theo.

---

## 11. Cơ chế an toàn & Xác thực gửi / Safety & Delivery Invariants

1. **Strict Content Classification**: Mọi URL đều được phân giải canonical trước khi gửi. Nếu URL chứa định dạng ảnh (`/photo/`), hệ thống hủy gửi ngay từ tầng Python và trả về mã lỗi bảo vệ.
2. **Canonical Conversation ID**: TikTok phân loại hội thoại 1-1 bằng định dạng số học `0:1:<smaller_uid>:<larger_uid>`. Rust engine đảm bảo tính toán chính xác bất kể chiều tương tác.
3. **No Blind Retry**: Không bao giờ thử lại một cách mù quáng nếu bước gửi đã được máy chủ tiếp nhận (Service 609 ACK status 3 hoặc send_action_reached).
4. **State Machine Transitions**: Trạng thái gửi chuyển đổi tuần tự: `UNRESOLVED` -> `SENT` -> `CONFIRMED` / `REJECTED`, ngăn chặn việc gửi trùng lặp.

---

## 12. Quản lý trạng thái & Reset / State Management & Reset

Trạng thái lưu trữ tại thư mục dữ liệu (`~/.local/share/daily-streak` hoặc cấu hình `data_dir`):
- `state.json`: Trạng thái người nhận đã hoàn thành hôm nay.
- `history.jsonl`: Bản ghi chi tiết từng lượt gửi kèm mã giao dịch server.
- `attempts/`: Bản ghi forensic vết gửi của từng yêu cầu.

Khi cần thiết lập lại toàn bộ trạng thái để kiểm thử sạch trước phiên gửi mới:
```bash
python3 execute_phase2e14_reset.py
```

---

## 13. Kiểm thử & Đảm bảo chất lượng / Testing & Quality Assurance

Hệ thống được bảo vệ bởi bộ kiểm thử tự động toàn diện:

```bash
# Kiểm thử toàn bộ 659 Python test cases
uv run --with pytest --with pytest-asyncio --extra tui --extra telegram python -m pytest tests/

# Kiểm thử toàn bộ 114 Rust test cases
cargo test --manifest-path rust-engine/Cargo.toml
```

- **Python Tests**: 659 passed, 0 failed, 1 skipped.
- **Rust Tests**: 114 passed, 0 failed.

---

## 14. Điều khoản sử dụng / Disclaimer

Dự án này phục vụ mục đích nghiên cứu kỹ thuật và tự động hóa cá nhân hợp pháp giữa các người dùng bạn bè thân thiết. Tác giả không chịu trách nhiệm đối với bất kỳ hành vi lạm dụng nào vi phạm Tiêu chuẩn Cộng đồng hoặc Điều khoản Dịch vụ của nền tảng TikTok.
