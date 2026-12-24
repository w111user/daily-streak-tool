"""Single source of truth for Telegram Controller v2 commands and role-aware /help."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from daily_streak.telegram.auth import Role

TELEGRAM_SAFE_PAGE_CHARS = 3800


@dataclass(frozen=True, slots=True)
class CommandSpec:
    """Authoritative metadata for one registered Telegram command or subcommand."""

    command: str
    syntax: str
    description_vi: str
    min_role: Role
    section: str
    aliases: tuple[str, ...] = ()
    chat_context: str = "Cả group và chat riêng"
    effect: str = "Read-only"
    confirmation: str = "Không"
    public_unauthorized: bool = False
    is_subcommand: bool = False
    callback_note: str = ""


SECTION_TITLES: tuple[tuple[str, str], ...] = (
    ("general", "A. Tổng quan (General)"),
    ("delivery", "B. Gửi & Điều phối (Run & Delivery)"),
    ("history", "C. Tiến độ & Lịch sử (Daily Progress & History)"),
    ("videos", "D. Quản lý Video (Video Management)"),
    ("unconfirmed", "E. Quản lý UNCONFIRMED"),
    ("system", "F. Hệ thống & Nhật ký (System & Logs)"),
    ("scheduler", "G. Điều khiển Scheduler (Scheduler Control)"),
    ("auth", "H. Xác thực & Phiên (Authentication & Roles)"),
    ("owners", "I. Quản lý Owner (Owner Management)"),
)

SECTION_NOTES: dict[str, str] = {
    "videos": (
        "Trạng thái: `HEALTHY` (bình thường), `SUSPECT` (nghi ngờ), "
        "`QUARANTINED` (tự động loại khỏi lựa chọn gửi), `RECOVERING` (đang phục hồi). "
        "Owner có thể reset thủ công qua nút bấm inline xác nhận 2 bước."
    ),
    "unconfirmed": (
        "`UNCONFIRMED` = chưa rõ đã gửi hay chưa (không phải thành công hay thất bại). "
        "`CLOSE WITHOUT RETRY` chỉ đóng hold, không chứng minh đã gửi/chưa gửi. "
        "Hành động hàng loạt yêu cầu xác nhận 2 bước + `ForceReply` (`CLOSE ALL <N>`). Không có bulk retry."
    ),
    "scheduler": (
        "Scheduler chính trên production là `daily-streak.timer` (systemd). "
        "`/pause` và `/resume` chỉ điều khiển `PauseStore` tạm thời, không tắt timer. "
        "Legacy internal daemon không phải scheduler chính trên production."
    ),
    "auth": (
        "`/login` chỉ dùng trong chat riêng (private DM) để tạo phiên Operator tạm thời. "
        "Owner được cấu hình bằng numeric Telegram User ID và luôn có quyền cao hơn Operator."
    ),
    "owners": (
        "Tất cả thay đổi Owner yêu cầu xác nhận 2 bước bằng callback token dùng một lần "
        "và luôn bảo vệ Owner cuối cùng."
    ),
}

# Every primary command maps 1-to-1 with CommandHandler / Regex handlers in controller.py.
COMMAND_REGISTRY: tuple[CommandSpec, ...] = (
    # A. General
    CommandSpec(
        command="start",
        syntax="/start",
        description_vi="Mở menu chào mừng theo quyền (không bật daemon ở chế độ systemd v2).",
        min_role=Role.VIEWER,
        section="general",
        effect="Read-only (onboarding) / Legacy daemon (Owner nếu có daemon_service)",
        callback_note="Mở Main Menu inline",
    ),
    CommandSpec(
        command="menu",
        syntax="/menu",
        description_vi="Mở menu tương tác dạng nút bấm theo quyền hạn.",
        min_role=Role.VIEWER,
        section="general",
        callback_note="menu:*",
    ),
    CommandSpec(
        command="help",
        syntax="/help",
        description_vi="Xem hướng dẫn lệnh phù hợp với quyền hạn hiện tại.",
        min_role=Role.VIEWER,
        section="general",
        public_unauthorized=True,
    ),
    CommandSpec(
        command="status",
        syntax="/status",
        aliases=("dashboard",),
        description_vi="Dashboard hệ thống: Controller, `daily-streak.timer`, tiến độ hôm nay và khóa gửi.",
        min_role=Role.VIEWER,
        section="general",
        callback_note="menu:dashboard",
    ),
    CommandSpec(
        command="last",
        syntax="/last",
        description_vi="Kết quả lượt gửi gần nhất (outcome, counters và `operation_id`).",
        min_role=Role.VIEWER,
        section="general",
    ),
    CommandSpec(
        command="next",
        syntax="/next",
        description_vi="Xem thời điểm kích hoạt tự động kế tiếp.",
        min_role=Role.VIEWER,
        section="general",
        callback_note="menu:next",
    ),
    CommandSpec(
        command="health",
        syntax="/health",
        description_vi="Kiểm tra sức khỏe Controller, Heartbeat, Polling, Scheduler, Sender và Engine.",
        min_role=Role.VIEWER,
        section="general",
        callback_note="menu:health",
    ),
    CommandSpec(
        command="version",
        syntax="/version",
        description_vi="Xem thông tin phiên bản, Python và kiến trúc hệ thống.",
        min_role=Role.VIEWER,
        section="general",
        callback_note="menu:version",
    ),
    # B. Run & Delivery
    CommandSpec(
        command="run",
        syntax="/run",
        description_vi="Kích hoạt gửi thủ công một lần (xác nhận inline 60 giây).",
        min_role=Role.OPERATOR,
        section="delivery",
        effect="State-changing (gửi TikTok DM)",
        confirmation="Inline 60s",
        callback_note="run_confirm:* / run_cancel:*",
    ),
    CommandSpec(
        command="cancel_run",
        syntax="/cancel-run",
        aliases=("cancel-run",),
        description_vi="Yêu cầu dừng an toàn lượt gửi đang chạy ở ranh giới recipient.",
        min_role=Role.OPERATOR,
        section="delivery",
        effect="State-changing (hủy lượt đang chạy)",
        callback_note="run_cancel_active",
    ),
    CommandSpec(
        command="retry",
        syntax="/retry @username",
        description_vi="Thử lại cho recipient đủ điều kiện (`confirmed_not_sent`, ràng buộc UID).",
        min_role=Role.OPERATOR,
        section="delivery",
        effect="State-changing (gửi lại 1 recipient)",
        confirmation="Inline 60s",
        callback_note="retry_confirm:* / retry_cancel:*",
    ),
    CommandSpec(
        command="failed",
        syntax="/failed",
        description_vi="Xem phân loại lỗi gửi gần nhất (chỉ đọc).",
        min_role=Role.VIEWER,
        section="delivery",
        callback_note="menu:failed",
    ),
    CommandSpec(
        command="run_details",
        syntax="/run-details [operation_id]",
        aliases=("run-details",),
        description_vi="Xem kết quả từng người nhận và lý do `SKIPPED` theo `operation_id`.",
        min_role=Role.OPERATOR,
        section="delivery",
    ),
    # C. Daily Progress & History
    CommandSpec(
        command="history",
        syntax="/history",
        description_vi="Xem lịch sử các lượt chạy gần nhất kèm `outcome` và `operation_id`.",
        min_role=Role.VIEWER,
        section="history",
        callback_note="menu:history",
    ),
    CommandSpec(
        command="recipients",
        syntax="/recipients",
        description_vi="Xem danh sách recipient đã cấu hình (phân trang).",
        min_role=Role.VIEWER,
        section="history",
        callback_note="menu:recipients",
    ),
    CommandSpec(
        command="streaks",
        syntax="/streaks",
        description_vi="Xem chuỗi streak TikTok đã lưu (nút làm mới trực tiếp yêu cầu Operator).",
        min_role=Role.VIEWER,
        section="history",
        callback_note="streaks_refresh (Operator)",
    ),
    # D. Video Management
    CommandSpec(
        command="videos",
        syntax="/videos",
        description_vi="Xem danh sách video và trạng thái `HEALTHY` / `SUSPECT` / `QUARANTINED`.",
        min_role=Role.VIEWER,
        section="videos",
        callback_note="menu:videos",
    ),
    CommandSpec(
        command="video_health",
        syntax="/video-health",
        aliases=("video-health",),
        description_vi="Tổng quan VideoHealthManager và nút reset sức khỏe (reset: chỉ Owner).",
        min_role=Role.VIEWER,
        section="videos",
        callback_note="vh_reset_preview:* (Owner, 2 bước)",
    ),
    # E. UNCONFIRMED Management
    CommandSpec(
        command="unconfirmed",
        syntax="/unconfirmed",
        description_vi="Liệt kê các hold `UNCONFIRMED` đang mở (phân trang, chỉ đọc).",
        min_role=Role.VIEWER,
        section="unconfirmed",
        callback_note="unconf_page:*",
    ),
    CommandSpec(
        command="unconfirmed_stats",
        syntax="/unconfirmed stats",
        description_vi="Thống kê hold `UNCONFIRMED` theo phân loại lỗi và độ tuổi.",
        min_role=Role.VIEWER,
        section="unconfirmed",
        is_subcommand=True,
    ),
    CommandSpec(
        command="unconfirmed_detail",
        syntax="/unconfirmed <attempt_id>",
        description_vi="Xem chi tiết một hold `UNCONFIRMED` và bằng chứng đối soát.",
        min_role=Role.VIEWER,
        section="unconfirmed",
        is_subcommand=True,
    ),
    CommandSpec(
        command="unconfirmed_manage",
        syntax="/unconfirmed manage",
        description_vi="Mở giao diện quản lý hold (cá nhân, nhóm video, ALL).",
        min_role=Role.OWNER,
        section="unconfirmed",
        effect="State-changing (qua xác nhận)",
        confirmation="2 bước",
        is_subcommand=True,
    ),
    CommandSpec(
        command="unconfirmed_groups",
        syntax="/unconfirmed groups",
        description_vi="Gom các lượt `UNCONFIRMED` theo video (Group by video).",
        min_role=Role.OWNER,
        section="unconfirmed",
        effect="State-changing (Bulk RECONCILE / CLOSE)",
        confirmation="2 bước",
        is_subcommand=True,
    ),
    CommandSpec(
        command="unconfirmed_all",
        syntax="/unconfirmed all",
        description_vi="Xem trước toàn bộ hold `UNCONFIRMED` để đối soát hoặc đóng hàng loạt.",
        min_role=Role.OWNER,
        section="unconfirmed",
        effect="State-changing (Bulk RECONCILE / CLOSE)",
        confirmation="2 bước + ForceReply `CLOSE ALL <N>`",
        is_subcommand=True,
    ),
    CommandSpec(
        command="unconfirmed_resolve",
        syntax="/unconfirmed resolve <attempt_id>",
        description_vi="Xử lý 1 hold: `RECONCILE`, `CLOSE WITHOUT RETRY` hoặc `AUTHORIZE ONE RETRY`.",
        min_role=Role.OWNER,
        section="unconfirmed",
        effect="State-changing",
        confirmation="2 bước",
        is_subcommand=True,
    ),
    # F. System & Logs
    CommandSpec(
        command="logs",
        syntax="/logs",
        description_vi="Xem đuôi nhật ký hệ thống (đã che dữ liệu nhạy cảm).",
        min_role=Role.OPERATOR,
        section="system",
        callback_note="menu:logs",
    ),
    CommandSpec(
        command="backup",
        syntax="/backup",
        description_vi="Quản lý và tạo bản sao lưu cấu hình/dữ liệu.",
        min_role=Role.OWNER,
        section="system",
        effect="State-changing (tạo file backup)",
        confirmation="Inline 60s",
        callback_note="backup_confirm:*",
    ),
    # G. Scheduler Control
    CommandSpec(
        command="pause",
        syntax="/pause",
        description_vi="Tạm dừng gửi tự động bằng `PauseStore` (giữ nguyên systemd timer).",
        min_role=Role.OPERATOR,
        section="scheduler",
        effect="State-changing (ghi `daemon-pause.json`)",
        callback_note="scheduler_pause",
    ),
    CommandSpec(
        command="resume",
        syntax="/resume",
        description_vi="Hủy tạm dừng để các chu kỳ tiếp theo chạy bình thường.",
        min_role=Role.OPERATOR,
        section="scheduler",
        effect="State-changing (xóa `daemon-pause.json`)",
        callback_note="scheduler_resume",
    ),
    CommandSpec(
        command="scheduler_start",
        syntax="/scheduler-start",
        aliases=("start_scheduler", "scheduler-start"),
        description_vi="Bật `daily-streak.timer` (systemd).",
        min_role=Role.OPERATOR,
        section="scheduler",
        effect="State-changing (systemd timer)",
        callback_note="scheduler_start",
    ),
    CommandSpec(
        command="scheduler_stop",
        syntax="/scheduler-stop",
        aliases=("stop_scheduler", "scheduler-stop"),
        description_vi="Tắt `daily-streak.timer` (yêu cầu xác nhận 60 giây).",
        min_role=Role.OWNER,
        section="scheduler",
        effect="State-changing (systemd timer)",
        confirmation="Inline 60s",
        callback_note="stop_confirm:*",
    ),
    CommandSpec(
        command="stop",
        syntax="/stop",
        description_vi="Dừng `daily-streak.timer` (xác nhận 60s) hoặc dừng legacy daemon nếu có.",
        min_role=Role.OWNER,
        section="scheduler",
        effect="State-changing",
        confirmation="Inline 60s (systemd mode)",
        callback_note="stop_confirm:*",
    ),
    # H. Authentication & Roles
    CommandSpec(
        command="login",
        syntax="/login <mật_khẩu>",
        description_vi="Đăng nhập phiên Operator tạm thời (chỉ trong chat riêng).",
        min_role=Role.VIEWER,
        section="auth",
        chat_context="Chỉ chat riêng (private DM)",
        effect="State-changing (tạo phiên)",
        public_unauthorized=True,
    ),
    CommandSpec(
        command="session",
        syntax="/session",
        description_vi="Xem vai trò hiện tại, thời gian idle và hạn tuyệt đối của phiên.",
        min_role=Role.VIEWER,
        section="auth",
    ),
    CommandSpec(
        command="logout",
        syntax="/logout",
        description_vi="Đăng xuất và thu hồi phiên Operator hiện tại.",
        min_role=Role.VIEWER,
        section="auth",
        effect="State-changing (thu hồi phiên)",
        public_unauthorized=False,
    ),
    CommandSpec(
        command="whoami",
        syntax="/whoami",
        description_vi="Xem Telegram User ID, Chat ID và quyền hạn hiện tại.",
        min_role=Role.UNAUTHORIZED,
        section="auth",
        public_unauthorized=True,
    ),
    # I. Owner Management
    CommandSpec(
        command="owners",
        syntax="/owners",
        description_vi="Xem danh sách Owner đã cấu hình.",
        min_role=Role.OWNER,
        section="owners",
    ),
    CommandSpec(
        command="add_owner",
        syntax="/add-owner <telegram_user_id>",
        aliases=("add-owner",),
        description_vi="Thêm Owner mới (xác nhận 2 bước).",
        min_role=Role.OWNER,
        section="owners",
        effect="State-changing (cập nhật config.json)",
        confirmation="2 bước",
        callback_note="owner_add_confirm:*",
    ),
    CommandSpec(
        command="remove_owner",
        syntax="/remove-owner <telegram_user_id>",
        aliases=("remove-owner",),
        description_vi="Gỡ Owner (bảo vệ Owner cuối cùng, thu hồi phiên Operator).",
        min_role=Role.OWNER,
        section="owners",
        effect="State-changing (cập nhật config.json)",
        confirmation="2 bước",
        callback_note="owner_remove_confirm:*",
    ),
)

CALLBACK_ONLY_ACTIONS: tuple[tuple[str, str, Role], ...] = (
    ("Làm mới streak (button)", "Quét lại streak TikTok từ nút `↻ Làm mới streak` trong `/streaks`.", Role.OPERATOR),
    ("Reset video health (button)", "Đưa video `QUARANTINED`/`SUSPECT` về `HEALTHY` (xác nhận 2 bước).", Role.OWNER),
    ("Xác nhận / hủy thao tác (button)", "Các nút `CONFIRM` / `CANCEL OPERATION` gắn token dùng một lần.", Role.OPERATOR),
)


def primary_registered_commands() -> set[str]:
    """Return all top-level command names and aliases (without subcommands)."""
    names: set[str] = set()
    for spec in COMMAND_REGISTRY:
        if spec.is_subcommand:
            continue
        names.add(spec.command)
        names.update(spec.aliases)
    return names


def _visible_specs(role: Role, *, pilot_read_only: bool = False) -> list[CommandSpec]:
    if role == Role.UNAUTHORIZED:
        return [spec for spec in COMMAND_REGISTRY if spec.public_unauthorized]
    effective_role = Role.VIEWER if pilot_read_only else role
    return [spec for spec in COMMAND_REGISTRY if effective_role >= spec.min_role]


def _split_blocks_into_pages(header: str, blocks: Iterable[str], max_chars: int) -> list[str]:
    pages: list[str] = []
    current = header
    for block in blocks:
        candidate = f"{current}\n\n{block}" if current else block
        if len(candidate) <= max_chars:
            current = candidate
        else:
            if current:
                pages.append(current)
            # Guard against a single oversized block
            if len(block) <= max_chars:
                current = block
            else:
                chunk = ""
                for line in block.splitlines():
                    nxt = f"{chunk}\n{line}" if chunk else line
                    if len(nxt) <= max_chars:
                        chunk = nxt
                    else:
                        if chunk:
                            pages.append(chunk)
                        chunk = line[:max_chars]
                current = chunk
    if current:
        pages.append(current)
    return pages


def render_help_pages(
    role: Role,
    *,
    pilot_read_only: bool = False,
    max_chars: int = TELEGRAM_SAFE_PAGE_CHARS,
) -> list[str]:
    """Render mobile-readable, role-filtered Vietnamese /help pages within Telegram limits."""
    if role == Role.UNAUTHORIZED:
        header = (
            "🤖 *Daily Streak Tool — Trợ giúp (Chưa xác thực)*\n"
            "Bạn chưa được cấp quyền truy cập nhóm vận hành. "
            "Các lệnh công khai khả dụng:"
        )
        lines = [
            f"• `{spec.syntax}` — {spec.description_vi}"
            for spec in _visible_specs(Role.UNAUTHORIZED)
        ]
        lines.append("\n_Lưu ý: Không gửi mật khẩu trong nhóm công khai._")
        return [f"{header}\n\n" + "\n".join(lines)]

    effective_role = Role.VIEWER if pilot_read_only else role
    header_lines = [
        f"🤖 *Daily Streak Tool — Hướng dẫn lệnh (`{effective_role.name}`)*"
    ]
    if pilot_read_only:
        header_lines.append("🔒 *Chế độ:* `PRODUCTION — READ-ONLY PILOT` _(các thao tác thay đổi tạm khóa)_")
    header = "\n".join(header_lines)

    visible = _visible_specs(role, pilot_read_only=pilot_read_only)
    blocks: list[str] = []
    for section_key, section_title in SECTION_TITLES:
        specs = [s for s in visible if s.section == section_key]
        if not specs:
            continue
        sec_lines = [f"*{section_title}*"]
        for spec in specs:
            sec_lines.append(f"• `{spec.syntax}` — {spec.description_vi}")
        note = SECTION_NOTES.get(section_key)
        if note and (section_key != "owners" or effective_role >= Role.OWNER):
            sec_lines.append(f"_{note}_")
        blocks.append("\n".join(sec_lines))

    visible_cb = [item for item in CALLBACK_ONLY_ACTIONS if effective_role >= item[2]]
    if visible_cb:
        cb_lines = ["*Thao tác chỉ qua nút bấm (Menu inline)*"]
        for label, desc, _ in visible_cb:
            cb_lines.append(f"• *{label}:* {desc}")
        blocks.append("\n".join(cb_lines))

    pages = _split_blocks_into_pages(header, blocks, max_chars=max_chars)
    if len(pages) > 1:
        total = len(pages)
        pages = [f"{page}\n\n_(Trang {idx}/{total})_" for idx, page in enumerate(pages, 1)]
    return pages


def render_help_text(role: Role, *, pilot_read_only: bool = False) -> str:
    """Return combined /help text (used by legacy callers/tests)."""
    return "\n\n".join(render_help_pages(role, pilot_read_only=pilot_read_only, max_chars=100_000))
