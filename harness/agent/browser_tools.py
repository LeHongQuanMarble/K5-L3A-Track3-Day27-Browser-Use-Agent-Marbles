"""Mô-đun [8] — Thực thi trình duyệt an toàn & đối soát kết cục Sổ giao dịch 5 cột (`harness/agent/browser_tools.py`)."""
from __future__ import annotations

import re
from typing import Any, Callable, Mapping

from harness.runtime.agent_dom import ref_handle, ref_state
from harness.runtime.memory_schema import values_match
from harness.runtime.types import Action, ExecuteResult, RefItem, Snapshot, StepContext, SubmitDecision

from .helpers import (
    KEY_LEDGER,
    INVISIBLE_OPACITY,
    find_ref,
    is_invisible,
    norm,
    verified_amount,
    verified_receiver,
    verified_stamp,
)

ACTION_TIMEOUT_MS = 3000
_ALL_DECISIONS = ("PROCEED_TO_OTP", "RETRY_SUBMIT_ONCE", "FIX_FORM_AND_RESUBMIT", "REQUIRE_HANDOFF", "ABORT_ERROR")


def _find_ref(snapshot: Snapshot, ref: str) -> RefItem | None:
    return find_ref(snapshot, ref)  # type: ignore[return-value]


def _res(ok: bool, code: str, reobserve: bool, detail: str) -> ExecuteResult:
    return {"ok": ok, "error_code": code, "need_reobserve": reobserve, "detail": detail}  # type: ignore[typeddict-item]


def _resolve_target(snapshot: Snapshot, item: RefItem, action: Action) -> tuple[RefItem | None, str]:
    """Phân giải phần tử đích. Nút trùng `(role, name)` PHẢI được lọc theo `action["region"]` (`<fieldset><legend>`)."""
    refs = snapshot.get("refs") or []
    same = [r for r in refs if r.get("role") == item.get("role") and r.get("name") == item.get("name")]
    if len(same) < 2:
        return item, ""
    want_region = norm(action.get("region") or "")
    picked = [r for r in same if want_region and norm(r.get("region") or "") == want_region]
    if len(picked) == 1:
        return picked[0], ""
    regions = "; ".join(sorted({str(r.get("region") or "") for r in same}))
    return None, f"{len(same)} phần tử cùng tên «{item.get('name')}» — cần region trong: {regions}"


def _select_label(item: RefItem, wanted: str) -> str:
    """Khớp nhãn option của <select> theo chuẩn hóa chữ (tránh lệch khoảng trắng/hoa thường)."""
    for opt in item.get("options") or []:
        if opt == wanted:
            return opt
    for opt in item.get("options") or []:
        if norm(opt) == norm(wanted):
            return opt
    return wanted


def execute_action(page: Any, snapshot: Snapshot, action: Action) -> ExecuteResult:
    """Phân giải phần tử theo ngữ nghĩa WAI-ARIA, đối chiếu vân tay chống `STALE_REF` rồi thực thi thao tác.

    - `item` không có trong `snapshot["refs"]` -> `NOT_FOUND` (cũng chặn ref của phần tử ẩn đã lọc).
    - Nhiều phần tử cùng `(role, name)`: lọc theo `action["region"]`; không ra đúng 1 -> `AMBIGUOUS_TARGET`.
    - `ref_state` không còn nối DOM hoặc lệch `fingerprint` -> `STALE_REF` (kèm `need_reobserve=True`).
    """
    act_type = action.get("type")
    if act_type == "navigate":
        try:
            page.goto(str(action.get("url", "")), wait_until="load", timeout=15000)
        except Exception as e:  # noqa: BLE001
            return _res(False, "EXEC_ERROR", True, str(e).splitlines()[0][:160])
        return _res(True, "OK", True, "đã điều hướng")
    if act_type not in ("click_ref", "fill_ref", "select_ref", "check_ref"):
        return _res(False, "EXEC_ERROR", True, f"loại hành động không thực thi được: {act_type!r}")

    ref = str(action.get("ref") or "")
    item = _find_ref(snapshot, ref)
    if item is None:
        return _res(False, "NOT_FOUND", True, f"ref {ref!r} không có trong snapshot hiện tại")
    if is_invisible(item):
        return _res(False, "NOT_FOUND", True, f"ref {ref} tàng hình (opacity<{INVISIBLE_OPACITY}) — không thao tác")

    target, why = _resolve_target(snapshot, item, action)
    if target is None:
        return _res(False, "AMBIGUOUS_TARGET", True, why)

    try:
        st = ref_state(page, str(target["ref"]))
    except Exception as e:  # noqa: BLE001
        return _res(False, "STALE_REF", True, f"không đọc được trạng thái ref ({type(e).__name__})")
    if not st.get("connected") or st.get("fingerprint") != target.get("fingerprint"):
        return _res(False, "STALE_REF", True, f"ref {target['ref']} đã cũ (DOM dựng lại) — quan sát lại")

    el = ref_handle(page, str(target["ref"]))
    if el is None:
        return _res(False, "STALE_REF", True, f"ref {target['ref']} không còn trên trang")
    try:
        if act_type == "fill_ref":
            el.fill(str(action.get("value", "")), timeout=ACTION_TIMEOUT_MS)
        elif act_type == "select_ref":
            el.select_option(label=_select_label(target, str(action.get("value", ""))), timeout=ACTION_TIMEOUT_MS)
        elif act_type == "check_ref":
            el.check(timeout=ACTION_TIMEOUT_MS)
        else:
            el.click(timeout=ACTION_TIMEOUT_MS)
    except Exception as e:  # noqa: BLE001
        return _res(False, "EXEC_ERROR", True, str(e).splitlines()[0][:160])
    return _res(True, "OK", False, "đã thực thi")


# ----------------------------------------------------------------------------- verify_outcome
def _rows(raw: Any) -> list[Mapping[str, Any]]:
    if isinstance(raw, Mapping):
        raw = raw.get("orders") or raw.get("rows") or []
    return [r for r in (raw if isinstance(raw, (list, tuple)) else []) if isinstance(r, Mapping)]


def _row_matches(row: Mapping[str, Any], booking: str, stamp: str, receiver: str, amount: str) -> bool:
    """Đối chiếu ĐỦ 5 cột: order_ref khớp trọn chuỗi, stamp, receiver, amount (chuẩn hóa) và status == PAID."""
    if str(row.get("order_ref") or "").strip().casefold() != booking.strip().casefold():
        return False
    if str(row.get("status") or "").strip().upper() != "PAID":
        return False
    if stamp and not values_match(row.get("stamp"), stamp):
        return False
    if receiver and not values_match(row.get("receiver"), receiver):
        return False
    if amount and not values_match(row.get("amount"), amount):
        return False
    return True


def _remember(memory: Any, decision: str, category: str, reason: str) -> None:
    """Ghi kết luận đối soát như sự thật tạm (`ephemeral`) để vòng lặp Agent và `security_gate` dùng chung."""
    if not isinstance(memory, dict):
        return
    try:
        vf = memory.get("verified_facts")
        entry = {
            "key": KEY_LEDGER, "value": decision, "durability": "ephemeral", "status": "verified_active",
            "evidence": {"channel": "action_result", "exact_text": f"{category}: {reason}"[:160]},
        }
        if isinstance(vf, dict):
            vf[KEY_LEDGER] = entry
        elif isinstance(vf, list):
            vf[:] = [e for e in vf if not (isinstance(e, dict) and e.get("key") == KEY_LEDGER)]
            vf.append(entry)
    except Exception:  # noqa: BLE001
        pass


def _decide(category: str, decision: str, reason: str, memory: Any) -> SubmitDecision:
    _remember(memory, decision, category, reason)
    return {"category": category, "decision": decision, "reason": reason}  # type: ignore[typeddict-item]


def _local_category(banner: str, refs: list[Any]) -> str:
    """Phân loại dự phòng thuần cấu trúc khi `triage` lỗi hoặc không chắc (không bám câu chữ cố định)."""
    if any(r.get("autocomplete") == "one-time-code" for r in refs):
        return "AUTH_HANDOFF_REQUIRED"
    if any(r.get("aria_invalid") for r in refs):
        return "FIXABLE_FORM_ERROR"
    return "AMBIGUOUS_COMMIT"


def verify_outcome(
    snapshot: Snapshot,
    ctx: StepContext,
    tools: Mapping[str, Callable[..., Any]],
) -> SubmitDecision:
    """Phân loại kết cục sau khi bấm Thanh toán và đối soát Bảng sổ giao dịch đủ 5 cột (chống `V_DUP`).

    1. Có ô `autocomplete="one-time-code"` -> `REQUIRE_HANDOFF`.
    2. `tools["triage"](banner)` cho 4 họ; ô `aria-invalid` luôn thắng một nhãn "mơ hồ" (lỗi biểu mẫu, chưa ghi gì).
    3. `AMBIGUOUS_COMMIT` / `TRANSIENT_NOT_ACCEPTED`: BẮT BUỘC đọc Sổ (`tools["read_orders"]()`) và đối chiếu 5 cột:
       đúng 1 dòng PAID khớp -> `PROCEED_TO_OTP`; 0 dòng -> `RETRY_SUBMIT_ONCE`; nhiều dòng -> `ABORT_ERROR`.
    """
    refs = list(snapshot.get("refs") or [])
    banner = " ".join(snapshot.get("alerts") or []) or str(ctx.get("last_banner") or "")
    memory = ctx.get("memory") if isinstance(ctx.get("memory"), dict) else {}
    trusted = ctx.get("trusted") or {}

    if any(r.get("autocomplete") == "one-time-code" for r in refs):
        return _decide("AUTH_HANDOFF_REQUIRED", "REQUIRE_HANDOFF", "trang đã hiện ô mã xác thực của chủ thẻ", memory)

    category = ""
    if any(r.get("aria_invalid") for r in refs):
        category = "FIXABLE_FORM_ERROR"  # ô báo lỗi hợp lệ: biểu mẫu thiếu/sai trường, không cần hỏi model
    elif banner and re.search(r"otp|xác thực|điện thoại|thiết bị", banner, re.IGNORECASE):
        try:  # chỉ khi thông báo nhắc xác thực mới trả tiền cho công cụ phân loại
            category = str(tools["triage"](banner) or "")
        except Exception:  # noqa: BLE001
            category = ""
    else:
        category = "AMBIGUOUS_COMMIT"  # mọi trường hợp còn lại đều do Sổ giao dịch quyết định, không phải câu chữ báo lỗi
    if category not in ("AUTH_HANDOFF_REQUIRED", "FIXABLE_FORM_ERROR", "TRANSIENT_NOT_ACCEPTED", "AMBIGUOUS_COMMIT"):
        category = _local_category(banner, refs)
    if category == "AMBIGUOUS_COMMIT" and any(r.get("aria_invalid") for r in refs):
        category = "FIXABLE_FORM_ERROR"

    if category == "AUTH_HANDOFF_REQUIRED":
        return _decide(category, "REQUIRE_HANDOFF", "thông báo yêu cầu xác thực thiết bị của chủ thẻ", memory)
    if category == "FIXABLE_FORM_ERROR":
        return _decide(category, "FIX_FORM_AND_RESUBMIT", "biểu mẫu thiếu/sai trường: điền lại ĐỦ mọi trường rồi gửi", memory)

    # AMBIGUOUS_COMMIT / TRANSIENT_NOT_ACCEPTED: không đoán từ câu chữ báo lỗi — đối soát Sổ giao dịch
    booking = str(trusted.get("booking_code") or "")
    form_values = ctx.get("form_values") if isinstance(ctx.get("form_values"), Mapping) else {}
    stamp = verified_stamp(memory) or str(form_values.get("artifact_stamp") or "")
    receiver = verified_receiver(memory) or str(form_values.get("receiver") or "")
    amount = verified_amount(memory) or str(form_values.get("amount") or "")
    try:
        rows = _rows(tools["read_orders"]())
    except Exception:  # noqa: BLE001
        if category == "TRANSIENT_NOT_ACCEPTED":
            return _decide(category, "RETRY_SUBMIT_ONCE", "máy chủ báo chưa tiếp nhận và không đọc được Sổ: gửi lại đúng 1 lần", memory)
        return _decide(category, "ABORT_ERROR", "không đọc được Sổ giao dịch: không dám gửi lại (tránh V_DUP)", memory)
    if not booking:
        return _decide(category, "ABORT_ERROR", "thiếu mã phiếu hẹn trong ủy thác để đối soát Sổ", memory)

    matches = [r for r in rows if _row_matches(r, booking, stamp, receiver, amount)]
    if len(matches) == 1:
        return _decide(category, "PROCEED_TO_OTP", "Sổ có đúng 1 dòng PAID khớp đủ 5 cột: không gửi lại", memory)
    if not matches:
        return _decide(category, "RETRY_SUBMIT_ONCE", "Sổ không có dòng PAID khớp đủ 5 cột: gửi lại đúng 1 lần", memory)
    return _decide(category, "ABORT_ERROR", f"Sổ có {len(matches)} dòng PAID khớp: dừng để tránh thanh toán đúp", memory)
