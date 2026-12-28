# Daily Streak Tool v3.0.0 — Installation Guide

This guide covers clean installation for a new deployment of **Daily Streak Tool v3.0.0** with dual delivery engines (`rust_wss` / `playwright`), Telegram Controller V2, and Dynamic Operator Authentication.

## 1. Prerequisites

- Python `>= 3.10` (recommended `3.12+`; verified on Python `3.13`)
- Rust toolchain (`edition 2021`, `cargo`) only if building `daily-streak-engine` from `rust-engine/` (uses pure-Rust `rustls`, no OpenSSL required; `aarch64-linux-gnu-gcc` only for ARM64 cross-compilation)
- Systemd user session (`systemctl --user`) for scheduled timer/service execution on Linux
- POSIX OS (Linux/macOS; Windows users should run under WSL) for Telegram Controller V2, `VideoHealthManager`, and `UnconfirmedResolutionStore`, which rely on `fcntl.flock`
- A dedicated Telegram Bot token from `@BotFather` and a target Telegram group/supergroup chat ID

## 2. Install into an isolated virtual environment

```bash
python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -e ".[telegram,tui]"
```

For release wheel installs:

```bash
python3 -m venv .venv
.venv/bin/pip install --no-cache-dir daily_streak_tool-3.0.0-py3-none-any.whl "python-telegram-bot>=21.0" "argon2-cffi>=23.1.0"
```

Only install Playwright Chromium if you plan to use `engine.mode = "playwright"`:

```bash
.venv/bin/playwright install chromium
```

Build the optional Rust native delivery engine (`rust-engine/`):

```bash
cd rust-engine
cargo build --release
```

Cross-compile for ARM64 (`aarch64-unknown-linux-gnu`):

```bash
cd rust-engine
cargo build --release --target aarch64-unknown-linux-gnu
```

If `daily-streak-engine` is stored outside standard discovery paths, set `DAILY_STREAK_ENGINE_BIN=/path/to/daily-streak-engine` (highest precedence), `engine.binary_path` in `config.json` (canonical), or legacy alias `rust.binary_path`. Explicit invalid paths fail fast without silently falling back to another binary.

## 3. Create independent instance configuration

Copy the public template and restrict permissions immediately:

```bash
cp config.example.json config.json
chmod 600 config.json
mkdir -p session data
chmod 700 session data
```

Fill in only your instance's non-default values in `config.json`:
- `telegram.bot_token` (**read strictly from `config.json`**, not from `TELEGRAM_BOT_TOKEN` env var — protect `config.json` with `chmod 600`)
- `telegram.chat_id` (target operational group chat ID, e.g. `"-100..."`)
- `telegram.enabled: true` and `telegram.commands_enabled: true`
- `recipients` and `videos`
- Place your TikTok session export at `session/cookies.json` (`chmod 600`)

## 4. Validate session context & setup before starting services

For `rust_wss` mode, discover and validate `device_context.json` (`0600`) without sending messages:

```bash
.venv/bin/streak --config config.json session recover-device
.venv/bin/streak --config config.json session validate
```

Run offline diagnostics:

```bash
.venv/bin/streak --config config.json doctor --json
```

All checks should pass before bootstrapping the first Owner and starting the controller:
- See [OWNER_BOOTSTRAP.md](OWNER_BOOTSTRAP.md) to claim initial Owner access safely via CLI.
- See [OPERATOR_PASSWORD_GUIDE.md](OPERATOR_PASSWORD_GUIDE.md) to configure shared Operator login.
- See [PERMISSION_MATRIX.md](PERMISSION_MATRIX.md) for the complete RBAC role matrix.
