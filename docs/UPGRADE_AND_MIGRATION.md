# Upgrade & Migration Guide

## 1. Backward Compatibility with Existing `config.json`

Existing installations with legacy fields (`telegram.owner_id`, `telegram.user_id`, `telegram.authorized_user`) or static `telegram.authorized_users` continue to work without manual migration:
- `AuthManager` and `OwnerManager` recognize both legacy single-owner keys and `telegram.authorized_users.owners`.
- `streak auth list-owners` merges and displays all active Owner IDs safely.
- When `telegram.operator_auth` is absent, dynamic Operator login defaults to disabled while existing RBAC continues operating normally.

## 2. Enabling Self-Service Owner & Dynamic Operator Management on an Existing Host

1. **Back up current state and config** (`config.json`, cookies, systemd units, `data/`).
2. **Install the new release wheel** into the release virtual environment:
   ```bash
   venv/bin/pip install --no-cache-dir daily_streak_tool-*.whl
   ```
3. **Verify existing Owners are recognized** (read-only):
   ```bash
   venv/bin/streak --config config.json auth list-owners
   ```
   - If the Owner list is empty on a brand-new installation, claim the first Owner via `streak --config config.json auth init-owner <telegram_user_id>`.
   - If an Owner already exists, `init-owner` intentionally refuses modification so existing ownership is preserved.
4. **Optionally enable/rotate Dynamic Operator Auth**:
   ```bash
   venv/bin/streak --config config.json auth set-password --enable
   ```
5. **Run pre-restart diagnostics**:
   ```bash
   venv/bin/streak --config config.json doctor --json
   ```
6. **Restart only the controller service** (`daily-streak-telegram-controller.service`); sender units (`daily-streak.service`, `daily-streak.timer`), `daily-streak-engine`, `cookies.json`, `history.jsonl`, and `AttemptStore` do not need modification.

## 3. Rollback Procedure

If an upgrade encounters issues on the controller service:
1. Stop `daily-streak-telegram-controller.service` and confirm zero controller processes remain running.
2. Restore the previous systemd unit file (pointing `ExecStart` back to the prior release venv) and run `systemctl --user daemon-reload`.
3. Optionally disable dynamic auth atomically in `config.json` (`telegram.operator_auth.enabled = false`, `sessions = {}`) without altering `recipients`, `videos`, `daily-state.json`, or `history.jsonl`.
4. Start the restored controller unit and verify `telegram-heartbeat.json` and `telegram-controller.lock` match `MainPID`.
