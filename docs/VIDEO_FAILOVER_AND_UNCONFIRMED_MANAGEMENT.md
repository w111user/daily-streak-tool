# V2.5 — Automatic Video Failover & UNCONFIRMED Management

## 1. Automatic Video Failover & Video Health Monitor

State file: `data/video-health.json` (`0o600`, atomic writes, `RLock` + `fcntl.flock`).

Configuration (`config.json`):
```json
"video_health": {
  "enabled": true,
  "cooldown_hours": 6.0,
  "quarantine_threshold": 2,
  "max_same_recipient_fallbacks": 1,
  "preflight_enabled": false
}
```

### Health States
- `HEALTHY`: eligible for random selection among healthy candidates.
- `SUSPECT`: avoided for the remainder of the current run after 1 definitive video rejection.
- `QUARANTINED`: excluded from selection until cooldown expires and recovery probe confirms availability.
- `RECOVERING`: transient recovery state pending probe result.

### `Service 609 ACK status code nonzero: 3`
- Delivery outcome for the affected recipient remains `UNCONFIRMED` (never auto-retried on the same recipient).
- Classified with dedicated fingerprint `SERVICE_609_ACK_STATUS_3`: marks the canonical video ID `SUSPECT` immediately, avoids it for subsequent recipients, and promotes to `QUARANTINED` after 2 independent recipients encounter the rejection.
- General DNS, network, session, and recipient errors do **not** quarantine videos.

### Telegram Commands
- `/videos` — lists configured videos with `HEALTHY` / `SUSPECT` / `QUARANTINED` / `RECOVERING` badges.
- `/video-health` — health summary & recent transitions (Owner receives two-step reset buttons).

## 2. Telegram UNCONFIRMED Management

Sidecar store: `data/unconfirmed-resolutions.json` (`0o600`, atomic, `RLock` + `fcntl.flock`, fail-closed).
Audit log: `data/unconfirmed-audit.jsonl` (append-only, `0o600`).

Original `observer_attempt_*.json` records are **never** modified or deleted.

### Commands & RBAC

| Command / Action | Viewer | Operator | Owner |
|---|:---:|:---:|:---:|
| `/unconfirmed` (paginated list) | Read-only | Read-only | Read-only |
| `/unconfirmed <attempt_id>` | Read-only | Read-only | Read-only |
| `/unconfirmed stats` | Read-only | Read-only | Read-only |
| `/unconfirmed resolve <attempt_id>` | Denied | Denied | Allowed |
| `A. RECONCILE` (read-only verify) | Denied | Denied | Allowed |
| `B. CLOSE WITHOUT RETRY` (2-step) | Denied | Denied | Allowed |
| `C. AUTHORIZE ONE RETRY` (2-step, 60s token) | Denied | Denied | Allowed |

No bulk clear or bulk retry actions exist.

### Resolution Semantics
- **RECONCILE**: runs read-only verification; `verified` writes authoritative `AttemptStore.save_manual_verification(...)`; `confirmed_not_sent` records disposition without mutating original attempt; `inconclusive` preserves `UNCONFIRMED`.
- **CLOSE WITHOUT RETRY**: records `MANUALLY_CLOSED_UNKNOWN` with `closed_for_date`, preserves original `UNCONFIRMED` record permanently, creates no retry authorization, and blocks same-day accidental resend.
- **AUTHORIZE ONE RETRY**: displays duplicate-delivery warning, requires 60s single-use token bound to `(owner_id, chat_id, recipient_uid, attempt_id, action)`, re-reconciles immediately before dispatch (aborts and marks `VERIFIED` if positive delivery evidence appears), consumes single retry authorization atomically, executes via existing `RunLock` + `PauseStore` + `AttemptStore` safeguards with `linked_attempt_id`, and never permits automatic retry if the new attempt also ends `UNCONFIRMED`.
