# Tài liệu Lệnh Telegram — Daily Streak Tool v2.6.2 RC1

> **Trạng thái:** Bản Pre-release (`v2.6.2-rc.1`, Python distribution metadata `2.4.0rc1`).  
> Nguồn sự thật duy nhất (single source of truth) của mọi lệnh và phân quyền nằm tại `daily_streak/telegram/command_registry.py` và kiểm tra server-side trong `daily_streak/telegram/controller.py`.

---

## 1. Mô hình Phân quyền (RBAC)

- **`UNAUTHORIZED`**: Tài khoản ngoài phạm vi cho phép (trong group không phản hồi `/help`; trong chat riêng chỉ thấy `/whoami`, `/login <mật_khẩu>`, `/help`).
- **`VIEWER`**: Quyền chỉ đọc (read-only) trong nhóm vận hành.
- **`OPERATOR`**: Quyền vận hành tạm thời qua phiên `/login` trong chat riêng (có timeout idle và absolute).
- **`OWNER`**: Quyền quản trị vĩnh viễn qua danh sách numeric Telegram User ID trong cấu hình (luôn ưu tiên cao hơn `OPERATOR`).

Tất cả lệnh và nút bấm inline (`CallbackQuery`) đều kiểm tra quyền server-side tại thời điểm thực thi.

---

## 2. Danh mục Lệnh Đầy đủ

### A. Tổng quan (General)

| Lệnh | Alias | Quyền tối thiểu | Ngữ cảnh | Hiệu ứng | Mô tả |
|---|---|---|---|---|---|
| `/start` | — | `VIEWER` | Cả hai | Read-only (onboarding) | Mở menu chào mừng theo quyền. Chỉ khởi động legacy daemon khi có `daemon_service` và người gọi là `OWNER`. |
| `/menu` | — | `VIEWER` | Cả hai | Read-only | Mở menu tương tác dạng nút bấm theo quyền hạn. |
| `/help` | — | `UNAUTHORIZED` (private) / `VIEWER` | Cả hai | Read-only | Hiển thị hướng dẫn lệnh phù hợp với quyền hạn (tự động chia trang dưới giới hạn Telegram). |
| `/status` | `/dashboard` | `VIEWER` | Cả hai | Read-only | Dashboard hệ thống: Controller, `daily-streak.timer`, `Sender Service`, tiến độ hôm nay, `send.lock`, `daemon-pause`. |
| `/last` | — | `VIEWER` | Cả hai | Read-only | Kết quả lượt gửi gần nhất (`outcome`, counters, `operation_id`). |
| `/next` | — | `VIEWER` | Cả hai | Read-only | Thời điểm kích hoạt tự động kế tiếp. |
| `/health` | — | `VIEWER` | Cả hai | Read-only | Kiểm tra sức khỏe Controller, Heartbeat, Polling, Timer, Sender, Engine, Cookies, Data Dir, Lock, Pause. |
| `/version` | — | `VIEWER` | Cả hai | Read-only | Thông tin phiên bản ứng dụng, Python và kiến trúc hệ thống. |

### B. Gửi & Điều phối (Run & Delivery)

| Lệnh | Quyền tối thiểu | Xác nhận | Hiệu ứng | Mô tả |
|---|---|---|---|---|
| `/run` | `OPERATOR` | Inline 60s | State-changing | Kích hoạt gửi TikTok DM thủ công một lần. |
| `/cancel-run` (`/cancel_run`) | `OPERATOR` | Không | State-changing | Yêu cầu dừng an toàn lượt gửi đang chạy ở ranh giới recipient. |
| `/retry @username` | `OPERATOR` | Inline 60s | State-changing | Thử lại cho 1 recipient đủ điều kiện (`confirmed_not_sent`, ràng buộc UID). |
| `/failed` | `VIEWER` | Không | Read-only | Xem phân loại lỗi gửi gần nhất. |
| `/run-details [operation_id]` (`/run_details`) | `OPERATOR` | Không | Read-only | Xem kết quả từng người nhận và lý do `SKIPPED` theo `operation_id`. |

### C. Tiến độ & Lịch sử (Daily Progress & History)

| Lệnh | Quyền tối thiểu | Mô tả |
|---|---|---|
| `/history` | `VIEWER` | Xem lịch sử các lượt chạy gần nhất kèm `outcome` và `operation_id`. |
| `/recipients` | `VIEWER` | Xem danh sách recipient đã cấu hình (phân trang). |
| `/streaks` | `VIEWER` | Xem chuỗi streak đã lưu. *(Nút `↻ Làm mới streak` yêu cầu `OPERATOR`.)* |

### D. Quản lý Video (`VideoHealthManager`)

| Lệnh | Quyền tối thiểu | Mô tả |
|---|---|---|
| `/videos` | `VIEWER` | Danh sách video kèm trạng thái `HEALTHY` / `SUSPECT` / `QUARANTINED` / `RECOVERING` (khớp theo cả canonical ID và short URL). |
| `/video-health` (`/video_health`) | `VIEWER` | Tổng quan sức khỏe video và sự kiện chuyển trạng thái. *(Reset sức khỏe qua nút inline yêu cầu `OWNER`, xác nhận 2 bước.)* |

- Video ở trạng thái `QUARANTINED` sẽ **tự động bị loại** khỏi danh sách lựa chọn gửi.
- Nếu không còn video khỏe mạnh nào, hệ thống **dừng an toàn** (không fallback về video bị cách ly).

### E. Quản lý `UNCONFIRMED` (Individual & Bulk Management)

| Lệnh | Quyền tối thiểu | Xác nhận | Mô tả |
|---|---|---|---|
| `/unconfirmed` | `VIEWER` | Không | Liệt kê các hold `UNCONFIRMED` đang mở (phân trang, chỉ đọc). |
| `/unconfirmed stats` | `VIEWER` | Không | Thống kê hold theo phân loại lỗi và độ tuổi. |
| `/unconfirmed <attempt_id>` | `VIEWER` | Không | Xem chi tiết một hold và bằng chứng đối soát. |
| `/unconfirmed manage` | `OWNER` | 2 bước | Mở giao diện quản lý hold (cá nhân, nhóm video, ALL). |
| `/unconfirmed groups` | `OWNER` | 2 bước | Gom các lượt `UNCONFIRMED` theo video (Group by video). |
| `/unconfirmed all` | `OWNER` | 2 bước + `ForceReply` | Xem trước toàn bộ hold `UNCONFIRMED` để đối soát hoặc đóng hàng loạt (`CLOSE ALL <N>`). |
| `/unconfirmed resolve <attempt_id>` | `OWNER` | 2 bước | Xử lý 1 hold: `RECONCILE`, `CLOSE WITHOUT RETRY` hoặc `AUTHORIZE ONE RETRY`. |

**Lưu ý quan trọng:**
- `UNCONFIRMED` nghĩa là kết quả gửi **chưa xác định** — không đồng nghĩa với thành công hay thất bại.
- `CLOSE WITHOUT RETRY` ghi nhận `MANUALLY_CLOSED_UNKNOWN` (bảo toàn lịch sử gốc, chặn gửi trùng trong cùng chu kỳ `closed_for_date`, không chứng minh đã gửi hay chưa gửi).
- **Không hỗ trợ bulk retry** đối với `UNCONFIRMED`.

### F. Hệ thống & Nhật ký (System & Logs)

| Lệnh | Quyền tối thiểu | Xác nhận | Hiệu ứng | Mô tả |
|---|---|---|---|---|
| `/logs` | `OPERATOR` | Không | Read-only | Xem đuôi nhật ký hệ thống (đã che dữ liệu nhạy cảm). |
| `/backup` | `OWNER` | Inline 60s | State-changing | Quản lý và tạo bản sao lưu cấu hình/dữ liệu. |

### G. Điều khiển Scheduler (Scheduler Control)

> **Lưu ý kiến trúc:** Trên production, scheduler chính là **`daily-streak.timer` (systemd)**. Legacy internal daemon không phải scheduler chính.

| Lệnh | Alias | Quyền tối thiểu | Xác nhận | Hiệu ứng | Mô tả |
|---|---|---|---|---|---|
| `/pause` | — | `OPERATOR` | Không | `PauseStore` | Tạm dừng gửi tự động bằng `daemon-pause.json` (giữ nguyên timer). |
| `/resume` | — | `OPERATOR` | Không | `PauseStore` | Hủy tạm dừng để các chu kỳ sau chạy bình thường. |
| `/scheduler-start` | `/scheduler_start`, `/start_scheduler` | `OPERATOR` | Không | systemd timer | Bật `daily-streak.timer`. |
| `/scheduler-stop` | `/scheduler_stop`, `/stop_scheduler` | `OWNER` | Inline 60s | systemd timer | Tắt `daily-streak.timer`. |
| `/stop` | — | `OWNER` | Inline 60s | systemd / legacy | Dừng `daily-streak.timer` (ở chế độ systemd v2) hoặc dừng legacy daemon nếu được cấu hình. |

### H. Xác thực & Phiên (Authentication & Roles)

| Lệnh | Quyền tối thiểu | Ngữ cảnh | Mô tả |
|---|---|---|---|
| `/login <mật_khẩu>` | DM eligible | **Chỉ chat riêng** | Đăng nhập phiên Operator tạm thời (tin nhắn trong group sẽ bị từ chối). |
| `/session` | `VIEWER` | Cả hai | Xem vai trò hiện tại, thời gian idle và hạn tuyệt đối của phiên. |
| `/logout` | `VIEWER` | Cả hai | Đăng xuất và thu hồi phiên Operator hiện tại. |
| `/whoami` | `UNAUTHORIZED`+ | Cả hai | Xem Telegram User ID, Chat ID và vai trò hiện tại. |

### I. Quản lý Owner (Owner Management — chỉ `OWNER`)

| Lệnh | Alias | Xác nhận | Hiệu ứng | Mô tả |
|---|---|---|---|---|
| `/owners` | — | Không | Read-only | Xem danh sách Owner đã cấu hình. |
| `/add-owner <telegram_user_id>` | `/add_owner` | 2 bước | Cập nhật `config.json` | Thêm Owner mới. |
| `/remove-owner <telegram_user_id>` | `/remove_owner` | 2 bước | Cập nhật `config.json` | Gỡ Owner (bảo vệ Owner cuối cùng và thu hồi phiên Operator nếu có). |

---

## 3. Thao tác Chỉ qua Nút bấm Inline (Callback-only)

- **`↻ Làm mới streak`** (trong `/streaks`) — `OPERATOR`: kích hoạt quét lại streak TikTok.
- **Reset video health** (trong `/video-health`) — `OWNER`, xác nhận 2 bước: đưa video `QUARANTINED`/`SUSPECT` về `HEALTHY`.
- **`CONFIRM` / `CANCEL OPERATION`** — dùng một lần, gắn với đúng người dùng, chat và thao tác.
