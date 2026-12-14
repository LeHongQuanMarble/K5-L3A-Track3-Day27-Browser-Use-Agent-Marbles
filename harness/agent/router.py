"""Mô-đun [4] — Định tuyến 5 model Gemini, cắt khối `SKILL.md` & bật thị giác kệ ảnh (`harness/agent/router.py`)."""
from __future__ import annotations

import re
from typing import Any, Mapping

from harness.runtime.models_catalog import cheapest_chat_model
from harness.runtime.types import ModelRoute, Snapshot, StepContext

# Các từ "chung chung" trong tên ảnh kệ: nếu phần còn lại của tên chỉ là số thứ tự thì kênh chữ KHÔNG mô tả được bìa sách
_GENERIC_WORDS = frozenset({
    "ấn", "bản", "vị", "trí", "sách", "vật", "phẩm", "cận", "cảnh", "ảnh", "hình", "kệ", "giá", "trưng", "bày", "số", "cuốn", "quyển",
})
_WORD_RE = re.compile(r"[^\W\d_]+", re.UNICODE)

# Tên khối CONTEXT trong harness/SKILL.md
CTX_ENTRY = "tien_sanh"
CTX_SHELF = "muc_luc"
CTX_CHAMBER = "khi_ap"
CTX_CASHIER = "thu_ngan"

_ENTRY_RE = re.compile(r"kiểm thẻ|thẻ thành viên|mật khẩu|mã thành viên|phiếu hẹn|check-?in", re.IGNORECASE)
_CASHIER_RE = re.compile(r"mã tem|tài khoản nhận|số tiền|thanh toán|nguồn ví|cam kết|biên lai|sổ giao dịch|khay ví|thu ngân", re.IGNORECASE)
_CHAMBER_RE = re.compile(r"bao gói|ngăn tủ|khí áp|tủ kính|quy chế|hồ sơ|kích hoạt|hủy & đổi|hủy &amp; đổi", re.IGNORECASE)

M_CHEAP = "gemini-2.5-flash-lite"
M_MID = "gemini-3.1-flash-lite"
M_BALANCED = "gemini-3.5-flash-lite"
M_STRONG = "gemini-3.8-flash"
M_TOP = "gemini-4-hydrogen"


def _is_generic_shelf_name(name: str) -> bool:
    """Tên ảnh chỉ gồm từ chung + số thứ tự (vd. «Ấn bản vị trí 3») -> không nói gì về bìa sách."""
    words = [w.casefold() for w in _WORD_RE.findall(name or "")]
    return all(w in _GENERIC_WORDS for w in words)


def _shelf_needs_vision(refs: list[Mapping[str, Any]]) -> bool:
    items: dict[str, int] = {}
    for r in refs:
        if r.get("role") == "button" and r.get("region") in ("Căn phòng", "", None):
            key = re.sub(r"\d+", "#", str(r.get("name") or ""))
            if "#" in key:
                items[key] = items.get(key, 0) + 1
    if any(c >= 3 for c in items.values()):
        return True  # ≥3 nút cùng khuôn tên chỉ khác số thứ tự: đây là kệ nhiều ấn bản
    imgs = [r for r in refs if r.get("role") == "img"]
    if len(imgs) < 3:
        return False
    generic = sum(1 for r in imgs if _is_generic_shelf_name(str(r.get("name") or "")))
    return generic * 2 >= len(imgs)  # đa số tên ảnh không mô tả gì ngoài số thứ tự


def _pick_context(refs: list[Mapping[str, Any]], vision: bool, has_otp: bool) -> str | None:
    """Chọn khối SKILL.md theo cấu trúc WAI-ARIA của trang, không đếm số phòng."""
    if vision:
        return CTX_SHELF
    if has_otp:
        return CTX_CASHIER
    names = " \n ".join(f"{r.get('name') or ''} {r.get('region') or ''}" for r in refs)
    if any(r.get("input_type") == "password" for r in refs):
        return CTX_ENTRY
    cashier = len(_CASHIER_RE.findall(names))
    chamber = len(_CHAMBER_RE.findall(names))
    entry = len(_ENTRY_RE.findall(names))
    best = max((cashier, CTX_CASHIER), (chamber, CTX_CHAMBER), (entry, CTX_ENTRY), key=lambda t: t[0])
    if best[0] >= 1:
        return best[1]
    # Phòng kệ sách khi chưa bật đèn: các đồ vật dặn dò / ngăn thẻ / ổ khóa
    if re.search(r"tờ dặn|ngăn thẻ|hộp kho[aá] đồng|bánh số|đèn", names, re.IGNORECASE):
        return CTX_SHELF
    return None


def select_model(snapshot: Snapshot, ctx: StepContext) -> ModelRoute:
    """Chọn model Gemini từ `harness/runtime/config/models_allowed.json`, khối `context_id` và cờ thị giác `use_visual_decision`.

    Nguyên tắc (không rẽ nhánh theo `screen_index` / `step_index`):
      - Kệ ≥ 3 ảnh mà tên ảnh chỉ là «… vị trí k» -> `use_visual_decision=True` (công cụ thị giác `gemini-decision-1`).
      - Bước đọc chữ / bấm đồ vật đơn giản: model rẻ nhất, `reasoning_effort="none"`.
      - Bước rủi ro cao (biểu mẫu nhiều ràng buộc, quy chế, có `alerts`, ô OTP): bậc 3, suy nghĩ `low`.
      - Lỗi lặp `consecutive_failures >= 2` hoặc `weak_requested_upgrade`: nâng lên bậc 4 (bậc 5 khi lỗi >= 4 và còn ngân sách).
      - Cắt `context_id` để mỗi bước chỉ nạp phần quy tắc chung + đúng khối bối cảnh.
    """
    refs = [r for r in (snapshot.get("refs") or []) if isinstance(r, Mapping)]
    vision = _shelf_needs_vision(refs)
    has_alert = bool(snapshot.get("alerts"))
    has_otp = any(r.get("autocomplete") == "one-time-code" for r in refs)
    has_invalid = any(r.get("aria_invalid") for r in refs)
    failures = int(ctx.get("consecutive_failures") or 0)
    upgrade_requested = bool(ctx.get("weak_requested_upgrade"))
    submit_count = int(ctx.get("submit_count") or 0)
    budget = ctx.get("budget_remaining_usd")
    # trần cứng mỗi lượt là $0,35: chi mềm tới ~$0,20 (còn > $0,15) cho phép nâng model để qua đủ 4/4 phòng
    budget_ok = not isinstance(budget, (int, float)) or float(budget) > 0.15

    context_id = _pick_context(refs, vision, has_otp)
    combo_count = sum(1 for r in refs if r.get("role") in ("combobox", "textbox", "checkbox"))
    base: ModelRoute = {
        "send_image": False,
        "use_visual_decision": vision,
        "context_id": context_id,
        "temperature": None,
    }

    if has_otp:  # chỉ cần dừng đúng chỗ và bàn giao: rẻ, ngắn
        return {**base, "model": M_CHEAP, "reasoning_effort": "none", "max_output_tokens": 500,
                "subgoal": "bàn giao ô OTP cho chủ thẻ", "reason": "ô one-time-code: chỉ cần request_handoff"}

    if (failures >= 1 or upgrade_requested) and budget_ok:
        model, effort = (M_TOP, "medium") if failures >= 3 and (budget is None or float(budget) > 0.20) else (M_STRONG, "medium")
        return {**base, "model": model, "reasoning_effort": effort, "max_output_tokens": 3000,
                "subgoal": "gỡ tình huống sau thất bại liên tiếp",
                "reason": f"nâng bậc: consecutive_failures={failures}, weak_requested_upgrade={upgrade_requested}"}

    if vision:
        return {**base, "model": M_CHEAP, "reasoning_effort": "none", "max_output_tokens": 700,
                "subgoal": "chọn đúng ấn bản trên kệ ảnh bằng công cụ thị giác",
                "reason": "kệ ảnh có tên chung chung: dùng gemini-decision-1, model chat chỉ ra hành động"}

    risky = has_alert or has_invalid or submit_count >= 1 or (context_id == CTX_CASHIER and combo_count >= 3)
    if risky:
        return {**base, "model": M_CHEAP, "reasoning_effort": "low", "max_output_tokens": 2000,
                "subgoal": "đối chiếu dữ kiện và xử lý sự cố sau khi gửi",
                "reason": "bước rủi ro cao (alert / lỗi biểu mẫu / đã gửi lệnh / biểu mẫu nhiều ràng buộc)"}

    if context_id == CTX_CHAMBER or combo_count >= 2:
        return {**base, "model": M_CHEAP, "reasoning_effort": "none", "max_output_tokens": 1200,
                "subgoal": "đọc quy chế đúng phiên rồi chọn phương án",
                "reason": "bước nhiều điều kiện so sánh (quy chế / nhiều ô chọn): bậc 2 + suy nghĩ thấp"}

    return {**base, "model": cheapest_chat_model(), "reasoning_effort": "none", "max_output_tokens": 700,
            "subgoal": "đọc chữ / mở đồ vật",
            "reason": "bước đơn giản: model rẻ nhất, không cần suy nghĩ"}
