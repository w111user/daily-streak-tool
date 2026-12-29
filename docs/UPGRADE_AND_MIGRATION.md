# Upgrade & Migration Guide (→ v3.0.0)

## 1. Upgrading from v2.6.2 (`2.4.0rc1` metadata) to v3.0.0

In **v2.6.2 RC1**, the Git tag was `v2.6.2-rc.1` while Python distribution metadata stayed at `2.4.0rc1` and Cargo stayed at `2.4.0-rc.1`. **v3.0.0** unifies all version declarations to **`3.0.0`**:
- Python wheel: `daily_streak_tool-3.0.0-py3-none-any.whl`
- CLI: `streak --version` → `daily-streak-tool 3.0.0`
- Telegram `/version`: renders `Daily Streak Tool v3.0.0 (Telegram Controller v2)` dynamically from `daily_streak.__version__`
- Rust engine: `daily-streak-engine 3.0.0`

### Backward Compatibility with Existing State & `config.json`

All existing runtime files from v2.4–v2.6.2 remain compatible without manual migration:
- `config.json` (including legacy `telegram.owner_id`, `telegram.user_id`, `telegram.authorized_user`, `telegram.authorized_users`, `telegram.operator_auth`, and `video_health`)
- `daily-state.json`, `history.jsonl`, `observer_attempt_*.json` (`AttemptStore`)
- `unconfirmed-resolutions.json`, `unconfirmed-audit.jsonl`, `video-health.json`
- `session/cookies.json` and `session/device_context.json`

When `telegram.operator_auth` is absent, dynamic Operator login defaults to disabled while existing RBAC continues operating normally.

## 2. Step-by-Step Upgrade Procedure

1. **Back up current state and config** (`config.json`, `session/`, `data/`, systemd units).
2. **Install the v3.0.0 release wheel** into **both** the sender virtual environment and controller virtual environment (if split):
   ```bash
   venv/bin/pip install --no-cache-dir daily_streak_tool-3.0.0-py3-none-any.whl
   ```
   *(Verify the `2.4.0rc1` → `3.0.0` wheel metadata transition on staging before rolling out to production.)*
3. **Optionally rebuild `daily-streak-engine`** from `rust-engine/` (`cargo build --release`) so the binary reports `3.0.0`.
4. **Verify version, Owners, and session context** (read-only):
   ```bash
   venv/bin/streak --config config.json --version
   venv/bin/streak --config config.json auth list-owners
   venv/bin/streak --config config.json session validate
   venv/bin/streak --config config.json doctor --json
   ```
   - On a brand-new installation with an empty Owner list, claim the first Owner via `streak --config config.json auth init-owner <telegram_user_id>`.
   - If an Owner already exists, `init-owner` intentionally refuses modification so existing ownership is preserved.
5. **Optionally enable or rotate Dynamic Operator Auth**:
   ```bash
   venv/bin/streak --config config.json auth set-password --enable
   ```
6. **Restart only the controller service** (`daily-streak-telegram-controller.service`). Scheduled sender units (`daily-streak.service`, `daily-streak.timer`), `cookies.json`, `history.jsonl`, and `AttemptStore` do not need destructive changes.

## 3. Rollback Procedure

If an upgrade encounters issues on the controller service:
1. Stop `daily-streak-telegram-controller.service` and confirm zero controller processes remain running.
2. Restore the previous systemd unit file (pointing `ExecStart` back to the prior release venv) and run `systemctl --user daemon-reload`.
3. Optionally disable dynamic auth atomically in `config.json` (`telegram.operator_auth.enabled = false`, `sessions = {}`) without altering `recipients`, `videos`, `daily-state.json`, or `history.jsonl`.
4. Start the restored controller unit and verify `telegram-heartbeat.json` and `telegram-controller.lock` match `MainPID`.
