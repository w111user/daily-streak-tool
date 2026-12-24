# Telegram Controller V2 — Ma trận Phân quyền (RBAC) — v2.6.2 RC1

Tất cả lệnh Telegram và `CallbackQuery` đều thực thi **kiểm tra quyền server-side tại thời điểm chạy**. Menu và `/help` tự động lọc theo quyền, nhưng việc ẩn nút bấm không bao giờ thay thế kiểm tra authorization phía server.

## Vai trò (Roles)

| Vai trò | Nguồn xác thực | Thời hạn |
|---|---|---|
| `UNAUTHORIZED` | Ngoài chat vận hành (trừ `/login` trong chat riêng) hoặc cấu hình lỗi (fail-closed) | N/A |
| `VIEWER` | Thành viên hợp lệ của nhóm vận hành hoặc danh sách `viewers` | Read-only mặc định |
| `OPERATOR` | Phiên động qua `/login` trong chat riêng (hoặc danh sách tĩnh `operators`) | Tạm thời (`60m` idle / `12h` tuyệt đối) |
| `OWNER` | Numeric Telegram User ID trong `telegram.authorized_users.owners` (ưu tiên cao hơn `OPERATOR`) | Vĩnh viễn đến khi bị gỡ |

## Ma trận Lệnh & Callback

| Lệnh / Tính năng | Callback liên quan | Quyền tối thiểu | Ghi chú |
|---|---|---|---|
| `/whoami` | — | **ALL** (`UNAUTHORIZED`+) | Hiển thị ID, Chat ID và vai trò; không làm mới phiên |
| `/login <mật_khẩu>` | — | DM eligible | **Chỉ chat riêng (private DM)**; từ chối trong group |
| `/help` | — | `UNAUTHORIZED` (private) / `VIEWER` | Lọc theo vai trò từ `command_registry.py` |
| `/session`, `/logout` | — | `VIEWER` | Kiểm tra hoặc thu hồi phiên Operator |
| `/start`, `/menu` | `menu:*`, `page:*` | `VIEWER` | Onboarding menu theo quyền (không bật daemon ở chế độ systemd v2) |
| `/status` (`/dashboard`), `/health`, `/history`, `/last`, `/recipients`, `/videos`, `/video-health`, `/failed`, `/next`, `/version` | `menu:*`, `videos:*`, `history:*` | `VIEWER` | Read-only; `/status` đọc trực tiếp `daily-streak.timer` |
| `/streaks` | `menu:streaks` | `VIEWER` | Xem dữ liệu streak đã lưu |
| `/unconfirmed`, `/unconfirmed stats`, `/unconfirmed <attempt_id>` | `unconf_page:*`, `unconf_detail:*` | `VIEWER` | Read-only |
| Làm mới streak | `streaks_refresh` | `OPERATOR` | Quét lại streak TikTok (an toàn với lock) |
| `/run`, `/cancel-run` | `run_confirm:*`, `run_cancel:*`, `run_cancel_active` | `OPERATOR` | Token dùng 1 lần (60s) |
| `/run-details [operation_id]` | — | `OPERATOR` | Chi tiết từng recipient và lý do `SKIPPED` |
| `/retry @username` | `retry_select:*`, `retry_confirm:*`, `retry_cancel:*` | `OPERATOR` | Chỉ `confirmed_not_sent`, ràng buộc UID, kiểm tra lại sau lock |
| `/pause`, `/resume`, `/scheduler-start` | `scheduler_pause`, `scheduler_resume`, `scheduler_start` | `OPERATOR` | `PauseStore` và bật `daily-streak.timer` |
| `/logs` | `menu:logs` | `OPERATOR` | Tail log đã che bí mật |
| `/stop`, `/scheduler-stop` | `stop_confirm:*`, `stop_cancel:*` | `OWNER` | Xác nhận 60s để dừng `daily-streak.timer` |
| `/backup` | `backup_confirm:*` | `OWNER` | Tạo bản sao lưu cấu hình & dữ liệu |
| Reset Video Health | `vh_reset_preview:*`, `vh_reset_confirm:*` | `OWNER` | Xác nhận 2 bước |
| `/unconfirmed manage`, `/unconfirmed groups`, `/unconfirmed all`, `/unconfirmed resolve <attempt_id>` | `unconf_grp_*`, `unconf_all_*`, `unconf_close_*`, `unconf_retry_*` | `OWNER` | Xác nhận 2 bước + `ForceReply` cho `CLOSE ALL <N>`; không có bulk retry |
| `/owners`, `/add-owner`, `/remove-owner` | `owner_add_confirm:*`, `owner_remove_confirm:*` | `OWNER` | Xác nhận 2 bước, bảo vệ Owner cuối cùng, ghi audit |

Xem danh mục lệnh chi tiết tại [TELEGRAM_COMMANDS.md](TELEGRAM_COMMANDS.md).
