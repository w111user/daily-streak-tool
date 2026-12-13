# Daily Streak Engine (Native Rust HTTP Engine)

High-performance, resource-efficient, native Rust HTTP engine for TikTok Direct Messaging and Daily Streak automation.

Eliminates Chromium, Playwright, DOM rendering, and browser lifecycle management from the production execution path.

---

## 1. Overview & Capabilities

- **Lightweight:** Single statically linked/stripped binary (~3.1 MB on ARM64, ~3.5 MB on x86_64). Peak runtime RSS < 25 MiB.
- **Pure HTTP/Protobuf:** Directly interacts with TikTok Passport, User Profile, Streaks Protobuf, and IM Conversation APIs.
- **Strict Delivery Verification:** Implements a fail-closed delivery state machine. Never assumes HTTP 200 is delivery; reconciles against conversation history. Never retries an `UNCONFIRMED` message.
- **Embedded & Production Ready:** Cross-compiled for ARM64 (`aarch64-unknown-linux-gnu`) targeting Armbian Linux on Amlogic S805X SmartBoxes (794 MiB RAM, 4 CPU cores, GLIBC 2.41).

---

## 2. Architecture & Modules

```
rust-engine/
├── .cargo/
│   └── config.toml      # Cross-compilation linker setup for aarch64
├── Cargo.toml
├── README.md
├── src/
│   ├── account.rs       # /passport/web/account/info/ session validation
│   ├── conversation.rs  # /v1/message/get_by_conversation history retrieval
│   ├── delivery.rs      # Delivery state machine & reconciliation engine
│   ├── ipc.rs           # JSON-Lines IPC daemon over stdin/stdout
│   ├── lib.rs           # Crate library root
│   ├── main.rs          # CLI binary & daemon entrypoint
│   ├── proto.rs         # Zero-overhead Protobuf wire codec (varints, messages)
│   ├── recipient.rs     # /tiktok/v1/im/user/profile/ authoritative UID resolution
│   ├── session.rs       # Cookie jar parser (Playwright array or dictionary)
│   ├── streak.rs        # /tiktok/v1/im/streaks/get status reader
│   ├── transport.rs     # rustls-based HTTP client with timeouts & connection pooling
│   └── types.rs         # Strongly typed models, statuses, and error definitions
└── tests/
    ├── delivery_state_tests.rs
    ├── ipc_tests.rs
    ├── proto_tests.rs
    └── session_tests.rs
```

---

## 3. Building & Testing

### Development Host (x86_64)
```bash
# Run unit and integration tests
cargo test

# Build optimized release binary
cargo build --release
```
Binary located at: `target/release/daily-streak-engine`

### Cross-Compilation for ARM64 (S805X SmartBox)
Requires `aarch64-linux-gnu-gcc` linker.
```bash
cargo build --release --target aarch64-unknown-linux-gnu
```
Binary located at: `target/aarch64-unknown-linux-gnu/release/daily-streak-engine`

---

## 4. CLI Usage

### Check Session
```bash
./target/release/daily-streak-engine check-session cookies.json
```

### Read Streaks
```bash
./target/release/daily-streak-engine read-streaks cookies.json
```

### Resolve Recipient UIDs
```bash
./target/release/daily-streak-engine resolve-recipients cookies.json 7012345678901234567
```

### IPC Daemon Mode
```bash
./target/release/daily-streak-engine --ipc
```

---

## 5. IPC Protocol (JSON Lines)

The engine daemon reads JSON commands from `stdin` and writes JSON responses to `stdout` (one JSON line per command). Diagnostics and tracing logs are strictly written to `stderr`.

### `ping`
**Request:**
```json
{"id": 1, "cmd": "ping"}
```
**Response:**
```json
{"id": 1, "ok": true, "result": {"pong": true}}
```

### `check_session`
**Request:**
```json
{"id": 2, "cmd": "check_session", "cookies_path": "/path/to/cookies.json"}
```
**Response:**
```json
{"id": 2, "ok": true, "result": {"user_id": "69123456789", "username": "alice", "screen_name": "Alice", "is_login": true}}
```

### `send_message`
**Request:**
```json
{
  "id": 3,
  "cmd": "send_message",
  "cookies_path": "/path/to/cookies.json",
  "target_username": "huylong276",
  "candidate_uids": ["70123456789"],
  "video_item_id": "7412345678901234567",
  "author_name": "creator",
  "video_title": "streak video",
  "dry_run": false
}
```
**Response:**
```json
{
  "id": 3,
  "ok": true,
  "result": {
    "recipient_username": "huylong276",
    "recipient_uid": "70123456789",
    "status": "VERIFIED",
    "client_message_id": "a9e6d97c-9b84-4fe1-b3eb-38c26bb4dc9a",
    "server_message_id": 98765432101234,
    "timestamp_ms": 1730000000000,
    "detail": "Message verified in conversation history"
  }
}
```
