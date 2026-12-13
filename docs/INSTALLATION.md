# Daily Streak Tool — Installation Guide

This guide covers clean installation for a new deployment of Daily Streak Tool with Telegram Controller V2 and Dynamic Operator Authentication.

## 1. Prerequisites

- Python `>= 3.12`
- Rust toolchain (only if building `daily-streak-engine` from `rust-engine/`)
- Systemd user session (`systemctl --user`) for scheduled timer/service execution on Linux
- A dedicated Telegram Bot token from `@BotFather` and a target Telegram group/supergroup chat ID

## 2. Install into an isolated virtual environment

```bash
python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -e ".[telegram]"
```

For production/release wheel installs:

```bash
python3 -m venv .venv
.venv/bin/pip install --no-cache-dir daily_streak_tool-*.whl
```

Optional Rust delivery engine build (`rust-engine/`):

```bash
cd rust-engine
cargo build --release
```

## 3. Create independent instance configuration

Copy the public template and restrict permissions immediately:

```bash
cp config.example.json config.json
chmod 600 config.json
mkdir -p session data
chmod 700 session data
```

Fill in only your instance's non-default values in `config.json`:
- `telegram.bot_token` (or inject via systemd `EnvironmentFile` with mode `0600`)
- `telegram.chat_id` (target operational group chat ID, e.g. `"-100..."`)
- `telegram.enabled: true` and `telegram.commands_enabled: true`
- `recipients` and `videos`
- Place your TikTok session export at `session/cookies.json` (`chmod 600`)

## 4. Validate setup before starting services

```bash
.venv/bin/streak --config config.json doctor --json
```

All checks should pass before bootstrapping the first Owner and starting the controller:
- See [OWNER_BOOTSTRAP.md](OWNER_BOOTSTRAP.md) to claim initial Owner access safely via CLI.
- See [OPERATOR_PASSWORD_GUIDE.md](OPERATOR_PASSWORD_GUIDE.md) to configure shared Operator login.
- See [PERMISSION_MATRIX.md](PERMISSION_MATRIX.md) for the complete RBAC role matrix.
