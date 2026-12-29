# Daily Streak Tool v3.0.0 — Automatic Video Failover & UNCONFIRMED Management

> Tài liệu mô tả hợp nhất cơ chế `VideoHealthManager` (giới thiệu từ V2.5) và quản lý `UNCONFIRMED` 3 cấp độ (V2.5–V2.6.2) trong **Daily Streak Tool v3.0.0**. `VideoHealthManager` hiện tích hợp trực tiếp vào `RustTikTokAdapter` (`rust_wss`) và các lệnh Telegram `/videos`, `/video-health`.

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

No bulk retry action exists; bulk `CLOSE WITHOUT RETRY` requires explicit 2-step + `ForceReply` confirmation as described in Section 3 below.

### Resolution Semantics
- **RECONCILE**: runs read-only verification; `verified` writes authoritative `AttemptStore.save_manual_verification(...)`; `confirmed_not_sent` records disposition without mutating original attempt; `inconclusive` preserves `UNCONFIRMED`.
- **CLOSE WITHOUT RETRY**: records `MANUALLY_CLOSED_UNKNOWN` with `closed_for_date`, preserves original `UNCONFIRMED` record permanently, creates no retry authorization, and blocks same-day accidental resend.
- **AUTHORIZE ONE RETRY**: displays duplicate-delivery warning, requires 60s single-use token bound to `(owner_id, chat_id, recipient_uid, attempt_id, action)`, re-reconciles immediately before dispatch (aborts and marks `VERIFIED` if positive delivery evidence appears), consumes single retry authorization atomically, executes via existing `RunLock` + `PauseStore` + `AttemptStore` safeguards with `linked_attempt_id`, and never permits automatic retry if the new attempt also ends `UNCONFIRMED`.

## 3. V2.6 — Bulk UNCONFIRMED Management, Video Grouping & ALL Operations

Three management levels are available through `/unconfirmed` (`Manage UNCONFIRMED`):

1. **Individual attempts** — `/unconfirmed resolve <attempt_id>` (retains `RECONCILE`, `CLOSE WITHOUT RETRY`, `AUTHORIZE ONE RETRY`).
2. **Group by video** — `/unconfirmed groups`: groups ALL active `UNCONFIRMED` attempts across every page by canonical TikTok video ID (normalizing short URLs via `data/video-health.json` + `resolve_canonical_video_id`, keeping distinct videos separate, and placing records with missing video metadata into `Unknown video`).
3. **ALL UNCONFIRMED** — `/unconfirmed all`: covers every eligible active `UNCONFIRMED` attempt across all pages and all video groups (excluding `VERIFIED`, `CONFIRMED_NOT_SENT`, and previously closed records).

### V2.6 Permission Matrix

| Feature | Viewer | Operator | Owner |
|---|:---:|:---:|:---:|
| View UNCONFIRMED list & stats | Yes | Yes | Yes |
| View video groups & group details (direct subcommand) | Yes | Yes | Yes |
| View ALL warning preview (direct subcommand; no confirm token) | Yes | Yes | Yes |
| Reconcile group / Reconcile ALL | No | No | Yes |
| Close group / Close ALL (`CLOSE ALL <N>`) | No | No | Yes |
| Authorize individual one-time retry | No | No | Yes |
| Bulk retry (group or ALL) | Never | Never | Never |

> **Lưu ý về hiển thị `/help`:** Trong `command_registry.py`, các subcommand `/unconfirmed manage`, `/unconfirmed groups`, `/unconfirmed all`, và `/unconfirmed resolve <attempt_id>` được phân nhóm hiển thị cho **`OWNER`** (vì mọi hành động thay đổi trạng thái đều yêu cầu quyền `OWNER`). Kiểm tra quyền thực tế vẫn chạy server-side tại thời điểm nhận lệnh và callback.

### Confirmation & Stale-Selection Protection
- Every bulk confirmation token is single-use, expires after **60 seconds**, and binds `(owner_id, chat_id, action, scope, canonical_video_id, exact attempt_ids)`.
- **ALL closure** requires a multi-step flow: warning preview → `CONTINUE` → `CLOSE WITHOUT RETRY — ALL` → exact final phrase `CLOSE ALL <N>` (computed dynamically).
- Before any mutation, locks (`_bulk_op_lock`, `RunLock`, `fcntl.flock`) are acquired/checked and the live eligible attempt set is compared against the preview snapshot. Any dataset drift invalidates the confirmation and requires a fresh preview.

### Bulk Audit & Partial Failure Handling
- Bulk operations append structured `bulk_unconfirmed_operation` events to `data/unconfirmed-audit.jsonl` (`0o600`), recording `operation_id`, `actor_id`, `chat_id`, `action`, `scope`, `canonical_video_id`, `requested_count`, `processed_count`, `closed_attempt_ids`, `reconciled_results`, `skipped_attempts`, `failed_attempts`, and `confirmation_result`.
- Each attempt is processed independently so one failure does not corrupt unrelated records; skipped and failed items are explicitly reported.
- Original `observer_attempt_*.json` files remain permanently unchanged as `UNCONFIRMED`.
- Same-day resend protection (`MANUALLY_CLOSED_UNKNOWN`) blocks accidental duplicate sends while unrelated recipients continue normally.
