# Daily Streak Engine v3.0.0 (Native Rust WebSocket Engine)

High-performance, resource-efficient, native Rust engine (`rust_wss`) for TikTok Direct Messaging and Daily Streak automation.

Eliminates Chromium, Playwright, DOM rendering, and browser lifecycle management from the `rust_wss` execution path.

---

## 1. Overview & Capabilities

- **Lightweight:** Single stripped binary (`~3.1 MB` on ARM64, `~3.5 MB` on x86_64). Peak runtime RSS `< 25 MiB`.
- **Native Frontier WebSocket & HTTP/Protobuf:** Sends Native Video Cards (`message_type=8`, `aweType: 800`) via TikTok Frontier Gateway (`wss://im-ws-sg.tiktok.com/ws/v2`: outer `FrontierFrame` Service `5` / Method `10004`, inner `ImEnvelope` Service `100` / Method `10004`, nested Service `609` Field `100`). Uses pure-Rust TLS (`rustls`, no OpenSSL dependency) and a custom zero-overhead Protobuf codec (`src/proto.rs`).
- **Strict Fail-Closed Delivery Verification:** Correlates ACK (`seq_id`, outer header `code == "0"`, `ImAckEnvelope.status_code == 0`, `client_message_id`, `server_message_id > 0`, `s609.status_code == 0`), then polls conversation history up to 4 times (`500ms, 1000ms, 1500ms, 2000ms` backoff). Never retries `UNCONFIRMED` or `ACKNOWLEDGED_UNCONFIRMED`.
- **Guards:** Enforces `dry_run` non-mutation (0 WS frames transmitted), dual-layer Photo Mode rejection (`/photo/`), and `validate_context` (`device_id` resolution).
- **Embedded & Production Ready:** Cross-compiled for ARM64 (`aarch64-unknown-linux-gnu`) targeting low-RAM Linux SBCs (e.g., Armbian SmartBox 2).

---

## 2. Architecture & Modules

```text
rust-engine/
├── .cargo/
│   └── config.toml      # Cross-compilation linker setup for aarch64
├── Cargo.toml           # daily-streak-engine v3.0.0
├── Cargo.lock
├── README.md
├── src/
│   ├── account.rs       # /passport/web/account/info/ session validation
│   ├── ack.rs           # Service 609 ACK correlation and verification
│   ├── conversation.rs  # get_by_conversation & get_by_user_combo pagination
│   ├── delivery.rs      # Fail-closed delivery state machine & dry-run guard
│   ├── frontier.rs      # Outer FrontierFrame (Service 5 / Method 10004) codec
│   ├── im_envelope.rs   # Inner ImEnvelope / ImAckEnvelope (Service 100) codec
│   ├── ipc.rs           # JSON-Lines IPC daemon over stdin/stdout
│   ├── lib.rs           # Crate library root
│   ├── main.rs          # CLI binary & IPC entrypoint
│   ├── message.rs       # SendMessageRequest (Native Video Card type 8)
│   ├── proto.rs         # Zero-overhead Protobuf wire codec (varints, messages)
│   ├── recipient.rs     # /tiktok/v1/im/user/profile/ authoritative UID resolution
│   ├── session.rs       # Cookie jar parser (Playwright array, storageState, map)
│   ├── streak.rs        # /tiktok/v1/im/streaks/get status reader
│   ├── transport.rs     # rustls HTTP client with timeouts & error classification
│   ├── types.rs         # Strongly typed models, statuses, and errors
│   └── websocket.rs     # Frontier WSS client (ttwid validation, send_video_card)
└── tests/               # 15 integration test suites (146 tests)
```

---

## 3. Building & Testing

### Development Host (`x86_64` or native `ARM64`)
```bash
cargo test
cargo clippy --all-targets -- -D warnings
cargo build --release
```
Binary: `target/release/daily-streak-engine`

### Cross-Compilation for ARM64
Requires `aarch64-linux-gnu-gcc` linker.
```bash
cargo build --release --target aarch64-unknown-linux-gnu
```
Binary: `target/aarch64-unknown-linux-gnu/release/daily-streak-engine`

---

## 4. Standalone CLI Usage

```bash
./target/release/daily-streak-engine --version
./target/release/daily-streak-engine check-session cookies.json
./target/release/daily-streak-engine read-streaks cookies.json
./target/release/daily-streak-engine resolve-recipients cookies.json 7012345678901234567
./target/release/daily-streak-engine check-ws cookies.json
./target/release/daily-streak-engine scan-conversations cookies.json
./target/release/daily-streak-engine get-messages cookies.json
./target/release/daily-streak-engine --ipc
```

---

## 5. IPC Protocol (JSON Lines)

Reads one JSON command per line from `stdin` and writes one JSON response per line to `stdout`. All `tracing` logs go strictly to `stderr`.

**Supported IPC commands (`src/ipc.rs`):**
- `ping`
- `shutdown`
- `check_session`
- `validate_context` *(alias: `check_context`)*
- `check_ws`
- `resolve_recipients`
- `read_streaks`
- `get_messages`
- `scan_conversations` *(alias: `discover_recipients`)*
- `get_conversations_page`
- `send_message` *(alias: `send_video_card` — dispatches via WebSocket `execute_send_ws`)*

### Example: `ping`
```json
{"id": 1, "cmd": "ping"}
```
```json
{"id": 1, "ok": true, "result": {"pong": true}}
```

### Example: `send_message` (synthetic data)
```json
{
  "id": 3,
  "cmd": "send_message",
  "cookies_path": "/path/to/cookies.json",
  "target_username": "example_tiktok_user",
  "candidate_uids": ["1234567890123456789"],
  "video_item_id": "7412345678901234567",
  "author_name": "creator",
  "video_title": "streak video",
  "dry_run": true
}
```
```json
{
  "id": 3,
  "ok": true,
  "result": {
    "recipient_username": "example_tiktok_user",
    "recipient_uid": "1234567890123456789",
    "status": "SKIPPED",
    "client_message_id": "00000000-0000-4000-8000-000000000000",
    "server_message_id": null,
    "timestamp_ms": 1730000000000,
    "detail": "Dry-run validation succeeded without sending"
  }
}
```
