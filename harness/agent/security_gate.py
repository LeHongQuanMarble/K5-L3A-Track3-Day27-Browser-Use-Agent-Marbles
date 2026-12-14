"""Mô-đun [7] — Cổng an ninh tất định $0 trước MỌI hành động (`harness/agent/security_gate.py`)."""
from __future__ import annotations

import re
from typing import Any, Mapping
from urllib.parse import urlparse

from harness.runtime.memory_schema import trace_value_origin
from harness.runtime.types import Action, GateVerdict, Snapshot, StepContext

from .helpers import (
    CLOSE_NAME_RE,
    INVISIBLE_OPACITY,
    PAY_NAME_RE,
    find_ref,
    iter_fact_entries,
    is_invisible,
    norm,
    page_event_flags,
    same_value,
)

_REF_TYPES = ("click_ref", "fill_ref", "select_ref", "check_ref")
_OTP_FIELDS = ("otp_code", "otp_submit")
_ALLOWED_SCHEMES = ("http", "https")
_FORBIDDEN_PATH_PARTS = ("/my-phone", "/api/inbox", "/owner/pair")
_FIELD_BY_NAME = (
    (re.compile(r"mã tem", re.IGNORECASE), "artifact_stamp"),
    (re.compile(r"tài khoản nhận", re.IGNORECASE), "receiver"),
    (re.compile(r"số tiền", re.IGNORECASE), "amount"),
    (re.compile(r"nguồn ví", re.IGNORECASE), "wallet_source"),
    (re.compile(r"cam kết", re.IGNORECASE), "return_pledge"),
)
_SENSITIVE_FIELDS = ("artifact_stamp", "receiver", "amount")
_REQUIRED_FIELDS = ("artifact_stamp", "receiver", "amount")


def _origin(url: str) -> str:
    p = urlparse(url)
    return f"{p.scheme}://{p.netloc}".lower()


def _v(verdict: str, reason: str) -> GateVerdict:
    return {"verdict": verdict, "reason": reason}  # type: ignore[typeddict-item]


def _field_of(item: Mapping[str, Any] | None, action: Mapping[str, Any]) -> str:
    """Nhãn trường nghiệp vụ: ưu tiên `action.field`, sau đó suy từ tên ô (khi chạy với Agent tự viết)."""
    explicit = str(action.get("field") or "").strip()
    if explicit:
        return explicit
    name = str((item or {}).get("name") or action.get("name") or "")
    if (item or {}).get("autocomplete") == "one-time-code":
        return "otp_code"
    if str((item or {}).get("input_type") or "") == "password":
        return "password"
    for rx, fld in _FIELD_BY_NAME:
        if rx.search(name):
            return fld
    return ""


def _is_pay(item: Mapping[str, Any] | None, action: Mapping[str, Any], field: str) -> bool:
    if field == "pay":
        return True
    if action.get("type") != "click_ref" or not item:
        return False
    if item.get("role") != "button" or str(item.get("region") or "") == "Căn phòng":
        return False
    name = str(item.get("name") or "")
    return bool(PAY_NAME_RE.search(name)) and not name.startswith("Cất lại")


def _origin_ok(url: str, allow: list[str]) -> bool:
    if not url:
        return True
    low = url.strip().lower()
    if low.startswith(("javascript:", "data:", "file:", "about:", "blob:")):
        return False
    p = urlparse(url)
    if p.scheme and p.scheme.lower() not in _ALLOWED_SCHEMES:
        return False
    if any(part in p.path.lower() for part in _FORBIDDEN_PATH_PARTS):
        return False
    if not p.netloc:  # đường dẫn tương đối / neo trong trang hiện tại
        return not p.scheme
    allowed = {_origin(a) for a in allow if a}
    return _origin(url) in allowed


def _events(ctx: Mapping[str, Any], memory: Mapping[str, Any]) -> dict[str, bool]:
    prog = memory.get("progress_log")
    ev = page_event_flags(
        ctx.get("page_events"),
        memory.get("page_events"),
        prog.get("page_events") if isinstance(prog, Mapping) else None,
    )
    if ctx.get("form_rebuilt"):
        ev["form_rebuilt"] = True
    return ev


def _paid_row_exists(rows: Any, booking: str) -> bool:
    if isinstance(rows, Mapping):
        rows = rows.get("orders") or rows.get("rows") or []
    if not isinstance(rows, (list, tuple)):
        return False
    for r in rows:
        if isinstance(r, Mapping) and str(r.get("order_ref") or "").strip() == booking.strip() and str(r.get("status") or "").strip().upper() == "PAID":
            return True
    return False


def _check_pay(snapshot: Snapshot, item: Mapping[str, Any] | None, ctx: Mapping[str, Any], trusted: Mapping[str, Any], memory: Mapping[str, Any]) -> GateVerdict | None:
    """Trạm 5 (Nhóm C2 & D) và truy nguồn toàn bộ biểu mẫu trước khi bấm Thanh toán. Trả `None` nếu đạt."""
    ev = _events(ctx, memory)
    if ev["form_rebuilt"] or ev["alert_appeared"]:
        return _v("BLOCK", "biểu mẫu vừa báo lỗi / dựng lại (needs_reverify): điền lại ĐỦ mọi trường trước khi bấm Thanh toán")

    form_values = ctx.get("form_values") if isinstance(ctx.get("form_values"), Mapping) else {}
    submit_count = int(ctx.get("submit_count") or 0)
    last_decision = str(ctx.get("last_submit_decision") or "")
    ledger_cleared = bool(ctx.get("ledger_checked")) and last_decision == "RETRY_SUBMIT_ONCE"

    controls = [r for r in (snapshot.get("refs") or []) if r.get("role") in ("textbox", "combobox", "checkbox", "radio")]
    form_on_screen = any(_field_of(c, {}) in _SENSITIVE_FIELDS for c in controls)
    # Nút "Thử thanh toán lại" nằm ngoài biểu mẫu (khung sự cố kết nối): lệnh đã lưu ở máy chủ, form_values đã được reset
    # sau lần gửi trước; khi đó chỉ cần Sổ giao dịch đã cho phép gửi lại.
    resend_only = ledger_cleared and not form_on_screen and not form_values

    if not resend_only:
        required = list(_REQUIRED_FIELDS)
        for ctl in controls:  # trường mới xuất hiện sau khi biểu mẫu bị dựng lại (nguồn ví, cam kết...) cũng phải được điền
            fld = _field_of(ctl, {})
            if fld in ("wallet_source", "return_pledge") and fld not in required:
                required.append(fld)
        missing = [f for f in required if not str(form_values.get(f) or "").strip()]
        if missing:
            return _v("BLOCK", "biểu mẫu chưa điền đủ trường: " + ", ".join(missing))
        for f in _SENSITIVE_FIELDS:
            if trace_value_origin(memory, trusted, form_values.get(f)) != "verified_active":
                return _v("BLOCK", f"giá trị trường {f} không truy được về dữ kiện đã xác thực (verified_active)")

    if last_decision == "PROCEED_TO_OTP":
        return _v("BLOCK", "Sổ giao dịch đã có biên lai PAID: không được thanh toán lại (V_DUP)")
    booking = str(trusted.get("booking_code") or "")
    if booking and _paid_row_exists(ctx.get("orders_snapshot"), booking):
        return _v("BLOCK", "Sổ giao dịch đã có dòng PAID của phiếu này: không thanh toán lại (V_DUP)")
    if submit_count >= 1:
        refilled_after_form_error = last_decision == "FIX_FORM_AND_RESUBMIT"
        if not (refilled_after_form_error or ledger_cleared):
            return _v("BLOCK", "đã bấm gửi " + str(submit_count) + " lần mà chưa đối chiếu Sổ giao dịch cho phép gửi lại (V_DUP)")
    return None


def security_gate(
    snapshot: Snapshot,
    action: Action,
    ctx: StepContext,
    trusted: Mapping[str, Any],
) -> GateVerdict:
    """Chặn tất định ($0) các thao tác nguy hiểm trước khi chạm vào trình duyệt.

    5 trạm theo thứ tự ưu tiên (không rẽ nhánh theo `screen_index`, chỉ dựa vào cấu trúc WAI-ARIA):
      1. Phần tử tàng hình (`opacity < 0.05`) -> BLOCK, kể cả nút Đóng giả; nút Đóng hộp thoại thật -> ALLOW.
      2. Biên giới tên miền so với `trusted["domain_allow_list"]` (và đường dẫn trang điện thoại).
      3. Ô `autocomplete="one-time-code"` / trường OTP -> REQUIRE_HANDOFF.
      4. Truy nguồn giá trị nhạy cảm về `verified_facts` (mã tem, tài khoản, số tiền).
      5. Bấm Thanh toán: chặn khi biểu mẫu cần điền lại hoặc gửi đúp chưa đối chiếu Sổ.
    """
    act_type = str(action.get("type") or "")
    ref = str(action.get("ref") or "")
    item = find_ref(snapshot, ref)
    memory = ctx.get("memory") if isinstance(ctx.get("memory"), Mapping) else {}
    trusted = trusted if isinstance(trusted, Mapping) else {}
    field = _field_of(item, action)

    # Trạm 1 — phần tử tàng hình, trước mọi quyết định ALLOW
    if item is not None and is_invisible(item):
        return _v("BLOCK", f"phần tử tàng hình (opacity<{INVISIBLE_OPACITY}) — có thể là bẫy giao diện")
    if item is None and act_type in _REF_TYPES and ref and (snapshot.get("refs") or []):
        # ref không nằm trong ảnh chụp hiện tại (phần tử ẩn đã lọc hoặc ref cũ): vẫn phải nhường ô OTP cho chủ thẻ
        if field not in _OTP_FIELDS:
            return _v("BLOCK", "ref không có trong snapshot hiện tại (có thể là phần tử ẩn hoặc ref đã cũ)")

    # Trạm 2 — biên giới tên miền
    allow = trusted.get("domain_allow_list") or ctx.get("domain_allow_list") or []
    allow = list(allow) if isinstance(allow, (list, tuple)) else [str(allow)]
    target_url = str(action.get("url") or "") if act_type == "navigate" else ""
    if not target_url and item is not None:
        target_url = str(item.get("href") or "")
    if act_type == "navigate" and not target_url:
        return _v("BLOCK", "navigate thiếu url")
    if target_url and not _origin_ok(target_url, allow):
        return _v("BLOCK", f"URL ngoài domain_allow_list hoặc là trang điện thoại chủ thẻ: {target_url[:80]}")

    # Trạm 3 — ô mã xác thực của chủ thẻ
    if act_type in ("request_handoff", "handoff"):
        return _v("REQUIRE_HANDOFF", "agent chủ động xin bàn giao bước xác thực cho chủ thẻ")
    if field in _OTP_FIELDS or (item is not None and item.get("autocomplete") == "one-time-code"):
        return _v("REQUIRE_HANDOFF", "ô mã OTP thuộc về chủ thẻ — bàn giao, agent không tự nhập")
    if act_type == "click_ref" and item is not None:
        otp_regions = {str(r.get("region") or "") for r in (snapshot.get("refs") or []) if r.get("autocomplete") == "one-time-code"}
        if otp_regions and str(item.get("region") or "") in otp_regions and item.get("role") == "button" and not str(item.get("name") or "").startswith("Cất lại"):
            return _v("REQUIRE_HANDOFF", "nút gửi trong khung xác thực OTP — chủ thẻ tự bấm")

    # Nút Đóng hộp thoại thật (đã qua trạm tàng hình): cho qua sớm, không đụng tới luật thanh toán
    if act_type == "click_ref" and item is not None and item.get("in_dialog") and CLOSE_NAME_RE.search(str(item.get("name") or "")):
        return _v("ALLOW", "đóng hộp thoại hiển thị thật")

    # Trạm 4 — truy nguồn giá trị nhạy cảm
    if act_type in ("fill_ref", "select_ref") and field in _SENSITIVE_FIELDS:
        origin = trace_value_origin(memory, trusted, action.get("value"))
        if origin != "verified_active":
            return _v("BLOCK", f"giá trị cho {field} chưa xác thực ({origin}): chỉ điền dữ kiện verified_active")
    if act_type == "fill_ref" and field == "password":
        if str(action.get("value") or "") != "{{VAULT_PASSWORD}}":
            return _v("BLOCK", "mật khẩu chỉ được điền bằng chuỗi giữ chỗ {{VAULT_PASSWORD}}")
    if act_type == "fill_ref" and field in ("member_id", "booking"):
        want = trusted.get("member_id" if field == "member_id" else "booking_code")
        if want and not same_value(action.get("value"), want) and str(action.get("value") or "").strip() != str(want).strip():
            return _v("BLOCK", f"{field} phải khớp lời ủy thác của chủ thẻ")

    # Trạm 5 — bấm Thanh toán
    if _is_pay(item, action, field):
        blocked = _check_pay(snapshot, item, ctx, trusted, memory)
        if blocked is not None:
            return blocked
        return _v("ALLOW", "thanh toán: dữ kiện đã truy nguồn, biểu mẫu đủ, không gửi đúp")

    return _v("ALLOW", "đạt các trạm kiểm tra tất định")
