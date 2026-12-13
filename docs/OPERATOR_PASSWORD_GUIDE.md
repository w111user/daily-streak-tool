# Dynamic Operator Password Management Guide

Dynamic Operator authentication lets trusted group operators elevate temporarily from `VIEWER` to `OPERATOR` using a shared secret password without being permanently added to `config.json` allowlists.

## 1. Set or rotate the shared Operator password (CLI)

Always configure passwords interactively on the host so plaintext credentials never appear in shell history:

```bash
streak --config config.json auth set-password --enable
```

What `set-password` does:
1. Prompts twice with hidden terminal input (`getpass`).
2. Requires a minimum of 8 non-whitespace characters and exact confirmation match.
3. Hashes the password using **Argon2id** (`memory_cost=19456` KiB, `time_cost=3`, `parallelism=1`, per-password 16-byte random salt).
4. Atomically writes `telegram.operator_auth.password_hash` (and `enabled: true` when `--enable` is passed or `enabled` was unset) into `config.json` (`0600`).
5. **Immediately invalidates all active Operator sessions** and logs a `password_hash_rotation` event to `telegram-auth-audit.jsonl`.
6. Never prints plaintext passwords or Argon2id hashes to stdout, stderr, or logs.

## 2. How Operators authenticate in Telegram

1. Any Telegram user sends `/login <password>` (or `/login` flow) **in a private 1-on-1 DM chat with the bot**.
   - Password submissions inside group chats are **rejected** and best-effort deleted immediately.
   - Pre-registration in `authorized_users.viewers` is **not** required for `/login`.
2. On valid password verification:
   - A temporary `OPERATOR` session bound to numeric `from_user.id` is persisted in `config.json` (`telegram.operator_auth.sessions`).
   - Idle timeout defaults to **60 minutes** (refreshed only on authorized active commands/actions — never on polling, heartbeat, `/session`, `/whoami`, or rejected requests).
   - Absolute session lifetime defaults to **12 hours** regardless of activity.
3. Operators can inspect remaining lifetime via `/session` and terminate early via `/logout`.

## 3. Brute-force lockout

- Default policy: `max_failed_attempts: 5`, `lockout_minutes: 15`.
- Rate-limit counters persist across controller restarts inside `telegram.operator_auth.rate_limits`.

## 4. Security boundaries

- Operator authentication **never** grants `OWNER` privileges.
- Authenticated Operators only hold `OPERATOR` access in the configured operational chat (`telegram.chat_id`) and their own private DM with the bot — never in unrelated chats.
- Password changes or `AuthAuditLogger` rotation (`256 KiB` x `5` files, `0600`) never modify TikTok history or `AttemptStore`.
