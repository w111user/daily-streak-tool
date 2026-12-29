# First Owner Bootstrap & Multi-Owner Management

Daily Streak Tool enforces **OS-level local bootstrap** for the very first Owner. Initial ownership can **never** be claimed remotely over Telegram.

## 1. Discover your numeric Telegram User ID

Start the controller or send `/whoami` to your bot in a private chat (or configured group).
Even as an `UNAUTHORIZED` user, `/whoami` replies with:
- Your numeric `User ID`
- Your `Chat ID` and chat type
- Your current resolved role (`UNAUTHORIZED`)

## 2. Claim the first Owner via local CLI

Run on the host where `config.json` lives:

```bash
streak --config config.json auth init-owner <YOUR_TELEGRAM_USER_ID>
```

Security guarantees of `init-owner`:
- Fails closed unless `telegram.authorized_users.owners` (and legacy owner keys) is **empty**.
- Rejects second attempts (`ALREADY_INITIALIZED`) so an already-configured installation cannot be hijacked.
- Acquires an exclusive file lock (`flock`), validates schema, preserves all unrelated configuration, writes `config.json` atomically (`0600`), and records an `owner_init` entry in `telegram-auth-audit.jsonl`.

Verify the configured Owners at any time:

```bash
streak --config config.json auth list-owners
```

## 3. Manage additional Owners from Telegram

Once the first Owner is configured, that Owner can manage other Owners self-service in Telegram without manually editing `config.json`:

- `/owners` — List all currently authorized numeric Owner IDs (`OWNER` only).
- `/add-owner <telegram_user_id>` — Proposes adding a new Owner and prompts a **two-step inline confirmation** (`60s` expiry, bound to the requesting actor and chat).
- `/remove-owner <telegram_user_id>` — Proposes removing an existing Owner with two-step confirmation.

Protections enforced inside `OwnerManager` under exclusive config lock:
- Duplicate Owner IDs are rejected.
- **Last-Owner protection:** removing the sole remaining Owner is always blocked (`LAST_OWNER_PROTECTED`).
- **Intentional self-removal:** allowed only when at least one other Owner remains; includes an explicit warning banner before confirmation.
- **Immediate privilege recalculation:** removed Owners immediately lose `OWNER` privileges on subsequent commands/callbacks, and any active dynamic `OPERATOR` session belonging to the removed user is revoked atomically in the same write.
- Every addition and removal logs an audit event (`owner_add` / `owner_remove`) to `telegram-auth-audit.jsonl`.
