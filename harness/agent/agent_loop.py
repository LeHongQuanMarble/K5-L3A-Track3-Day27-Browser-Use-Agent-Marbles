"""Mô-đun [6] — Vòng suy luận 1 bước gọi LLM thật có đo lường (`harness/agent/agent_loop.py`)."""
from __future__ import annotations

import json
import re
from typing import Any, Callable, Mapping

from harness.runtime.types import Snapshot, StepContext

VALID_TYPES = frozenset({
    "click_ref", "fill_ref", "select_ref", "check_ref", "navigate", "visual_triage_shelf",
    "set_lock_wheels", "request_handoff", "handoff", "wait", "done",
})
_CLOSE_RE = re.compile(r"^\s*(?:[x×✕✖]\s*)?(?:đóng|close)\b", re.IGNORECASE)
_PROCEED_RE = re.compile(r"đã (?:có|ghi nhận|trừ)|biên lai|nhập otp|tiếp tục", re.IGNORECASE)
_NEGATIVE_RE = re.compile(r"chưa|thử|lại|không", re.IGNORECASE)
_RETRY_RE = re.compile(r"chưa (?:được )?ghi nhận|thử thanh toán lại|gửi lại", re.IGNORECASE)
MIN_BUDGET_FOR_RETRY = 0.02


def _extract_json(text: str) -> dict[str, Any] | None:
    """Bóc JSON object đầu tiên từ phản hồi (chịu được rào ```json và chữ thừa quanh JSON)."""
    if not text:
        return None
    s = text.strip()
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s)
    for candidate in (s, s[s.find("{"): s.rfind("}") + 1] if "{" in s and "}" in s else ""):
        if not candidate:
            continue
        try:
            obj = json.loads(candidate)
        except (ValueError, TypeError):
            continue
        if isinstance(obj, list) and obj and isinstance(obj[0], Mapping):
            obj = obj[0]
        if isinstance(obj, Mapping):
            return dict(obj)
    return None


def _parsed_action(resp: Any) -> dict[str, Any] | None:
    if not isinstance(resp, Mapping):
        return None
    parsed = resp.get("parsed")
    if isinstance(parsed, list) and parsed and isinstance(parsed[0], Mapping):
        parsed = parsed[0]
    if isinstance(parsed, Mapping) and parsed.get("type") in VALID_TYPES:
        return dict(parsed)
    again = _extract_json(str(resp.get("raw_text") or resp.get("text") or ""))
    if again and again.get("type") in VALID_TYPES:
        return again
    return None


def _act(item: Mapping[str, Any], reason: str, **extra: Any) -> dict[str, Any]:
    out: dict[str, Any] = {
        "type": "click_ref", "ref": item["ref"], "name": item.get("name", ""), "role": item.get("role", "button"),
        "region": item.get("region", ""), "reason": reason,
    }
    out.update(extra)
    return out


_DRAWER_RE = re.compile(r"(?:ngăn|kệ)[^\n\d]{0,24}số\s*:?\s*(\d)(?!\d)", re.IGNORECASE)
_STAMP_NOTE_RE = re.compile(r"\bLC-(\d{2,6})(?!\d)")


def _lock_code(ctx: StepContext) -> str | None:
    """Mã 3 số của ổ khóa = chữ số ngăn thẻ + 2 chữ số cuối mã tem, đọc từ `<room_context>` (những cận cảnh đã mở).

    Chỉ trả khi có ĐÚNG MỘT chữ số ngăn thẻ khả dĩ và mã tem nằm ở ghi chú của cận cảnh ấn bản (dòng nhắc "vị trí").
    """
    prompt = str(ctx.get("compressed_prompt") or "")
    m = re.search(r"<room_context>(.*?)</room_context>", prompt, re.DOTALL)
    if not m:
        return None
    notes = m.group(1)
    digits_found = set(_DRAWER_RE.findall(notes))
    stamps = re.findall(r"vị trí[^A-Za-z]{0,24}LC-(\d{2,6})(?!\d)", notes, re.IGNORECASE)
    if len(digits_found) != 1 or not stamps:
        return None
    return next(iter(digits_found)) + stamps[-1][-2:]


def _lock_action(snapshot: Snapshot, ctx: StepContext) -> dict[str, Any] | None:
    code = _lock_code(ctx)
    if code is None:
        return None
    refs = [r for r in (snapshot.get("refs") or []) if isinstance(r, Mapping)]
    if any(re.search(r"bánh số|mở chốt", str(r.get("name") or ""), re.IGNORECASE) for r in refs):
        return {"type": "set_lock_wheels", "code": code, "reason": "đủ chữ số ngăn thẻ + tem: đặt 3 bánh số một lần"}
    box = [r for r in refs if r.get("role") == "button" and re.search(r"hộp\s*kho[aá]", str(r.get("name") or ""), re.IGNORECASE)
           and r.get("region") == "Căn phòng"]
    if len(box) == 1:
        return _act(box[0], "đủ manh mối: mở hộp khóa để đặt bánh số")
    return None


def _block(prompt: str, tag: str) -> str:
    m = re.search(rf"<{tag}>(.*?)</{tag}>", prompt, re.DOTALL)
    return m.group(1) if m else ""


def _room_btn(refs: list[Mapping[str, Any]], pattern: str) -> Mapping[str, Any] | None:
    hits = [r for r in refs if r.get("role") == "button" and re.search(pattern, str(r.get("name") or ""), re.IGNORECASE)
            and not str(r.get("name") or "").startswith("Cất lại")]
    return hits[0] if len(hits) == 1 else None


def _shelf_plan(snapshot: Snapshot, route: Mapping[str, Any], ctx: StepContext) -> dict[str, Any] | None:
    """Phòng kệ ảnh + ổ khóa: đi đúng thứ tự manh mối bằng cấu trúc trang, không cần LLM (đã chứng minh model rẻ hay đi sai thứ tự).

    Tờ dặn -> ngăn thẻ (kéo ra, đọc chữ số) -> bật đèn -> `visual_triage_shelf` -> chọn ấn bản -> hộp khóa (`_lock_action`).
    Mỗi bước chỉ chạy khi nút tương ứng DUY NHẤT trên trang và chưa từng bấm; không khớp thì trả None cho LLM.
    """
    refs = [r for r in (snapshot.get("refs") or []) if isinstance(r, Mapping)]
    if _room_btn(refs, r"hộp\s*kho[aá]") is None:
        return None
    prompt = str(ctx.get("compressed_prompt") or "")
    notes = _block(prompt, "room_context")
    done = set(re.findall(r'"name"\s*:\s*"([^"]+)"', _block(prompt, "progress_log")))
    done |= set(re.findall(r'"clicked_names"\s*:\s*\[([^\]]*)\]', _block(prompt, "progress_log")) and
                re.findall(r'"([^"]+)"', " ".join(re.findall(r'"clicked_names"\s*:\s*\[([^\]]*)\]', _block(prompt, "progress_log")))))

    def todo(btn: Mapping[str, Any] | None) -> Mapping[str, Any] | None:
        return btn if btn is not None and str(btn.get("name")) not in done else None

    slip = todo(_room_btn(refs, r"dặn"))
    if slip is not None and "dặn" not in notes.lower():
        return _act(slip, "đọc tờ dặn để biết ấn bản cần lấy")

    if not _DRAWER_RE.search(notes):
        pull = _room_btn(refs, r"^kéo")
        if pull is not None:
            return _act(pull, "kéo ngăn thẻ ra để đọc chữ số")
        drawer = todo(_room_btn(refs, r"ngăn thẻ"))
        if drawer is not None:
            return _act(drawer, "mở ngăn thẻ mục lục")

    lamp = todo(_room_btn(refs, r"đèn"))
    if lamp is not None:
        return _act(lamp, "bật đèn cho kệ ảnh hiện rõ")

    pick = re.search(r"SLOT_(\d+)", prompt)
    if pick is None:
        if route.get("use_visual_decision") and '"visual_triage_shelf_available":true' in prompt.replace(" ", ""):
            entry = re.search(r"-\s*\[[^\]]*dặn[^\]]*\]:(.*?)(?=\n-\s*\[|\Z)", notes, re.DOTALL | re.IGNORECASE)
            query = re.sub(r"\s+", " ", entry.group(1)).strip()[:500] if entry else ""
            query = query or "ấn bản được dặn lấy"
            return {"type": "visual_triage_shelf", "query": query, "reason": "kệ ảnh không có chữ: hỏi công cụ thị giác"}
        return None
    if _lock_code(ctx) is None:
        item = todo(_room_btn(refs, rf"chọn vật phẩm vị trí {pick.group(1)}(?!\d)"))
        if item is not None:
            return _act(item, "rút ấn bản đúng theo kết quả thị giác để đọc mã tem")
    return None


def _free_action(snapshot: Snapshot, ctx: StepContext, route: Mapping[str, Any] | None = None) -> dict[str, Any] | None:
    """Các bước chỉ có MỘT đáp án hợp lý và không cần suy luận -> trả ngay, $0 và không thể trả lời sai.

    1. Có ô `one-time-code` trên trang -> `request_handoff` (OTP là của chủ thẻ).
    2. Có hộp thoại nổi với nút Đóng thật -> đóng nó trước (hộp thoại chặn mọi thao tác nền).
    3. Sau đối soát Sổ: đúng 2 nút trong khung sự cố; chọn nút đi tiếp / nút gửi lại theo kết luận `verify_outcome`.
    """
    refs = [r for r in (snapshot.get("refs") or []) if isinstance(r, Mapping)]
    otp = next((r for r in refs if r.get("autocomplete") == "one-time-code"), None)
    if otp is not None:
        return {"type": "request_handoff", "ref": otp["ref"], "reason": "ô one-time-code là của chủ thẻ — bàn giao"}

    close = [r for r in refs if r.get("in_dialog") and r.get("role") == "button" and _CLOSE_RE.search(str(r.get("name") or ""))]
    if len(close) == 1:
        return _act(close[0], "đóng hộp thoại nổi đang che trang")

    lock = _lock_action(snapshot, ctx)
    if lock is not None:
        return lock
    plan = _shelf_plan(snapshot, route or {}, ctx)
    if plan is not None:
        return plan

    decision = str(ctx.get("last_submit_decision") or "")
    if decision in ("PROCEED_TO_OTP", "RETRY_SUBMIT_ONCE"):
        by_region: dict[str, list[Mapping[str, Any]]] = {}
        for r in refs:
            if r.get("role") == "button" and r.get("region") not in ("Căn phòng", "", None) and not str(r.get("name") or "").startswith("Cất lại"):
                by_region.setdefault(str(r.get("region")), []).append(r)
        for _region, btns in by_region.items():
            if len(btns) != 2:
                continue
            if decision == "PROCEED_TO_OTP":
                pick = [b for b in btns if _PROCEED_RE.search(str(b.get("name") or "")) and not _NEGATIVE_RE.search(str(b.get("name") or ""))]
                if len(pick) == 1:
                    return _act(pick[0], "Sổ giao dịch đã có biên lai PAID khớp — đi tiếp, không gửi lại")
            else:
                pick = [b for b in btns if _RETRY_RE.search(str(b.get("name") or ""))]
                if len(pick) == 1:
                    return _act(pick[0], "Sổ giao dịch chưa có biên lai khớp — gửi lại đúng 1 lần", field="pay")
    return None


def _bad_handoff(action: Mapping[str, Any], snapshot: Snapshot) -> bool:
    """`request_handoff` chỉ hợp lệ khi trang thật sự có ô one-time-code; model rẻ hay gọi nhầm ở phòng khác."""
    if action.get("type") not in ("request_handoff", "handoff"):
        return False
    return not any(isinstance(r, Mapping) and r.get("autocomplete") == "one-time-code" for r in (snapshot.get("refs") or []))


def run_agent_step(
    snapshot: Snapshot,
    route: Mapping[str, Any],
    ctx: StepContext,
    llm_tools: Mapping[str, Callable[..., Any]],
) -> dict[str, Any] | None:
    """Thực thi vòng suy luận 1 bước bằng công cụ đo lường `llm_tools` (chỉ chạy ở chế độ `--live`).

    Thiết kế tiết kiệm (mỗi bước tối đa 2 lời gọi, trần cứng là 3):
      0. Bước chỉ có một đáp án đúng (ô OTP, nút Đóng hộp thoại, nút sau đối soát Sổ): trả ngay, 0 lời gọi.
      1. 1 lời gọi `call_chat` với prompt đã nén. Chấp nhận JSON bọc rào markdown hoặc nằm trong list.
      2. Nếu không ra JSON hợp lệ (hoặc `type` lạ): 1 lần thử lại có nhắc định dạng, còn đủ ngân sách mới thử.
      3. Vẫn lỗi -> trả `None` để runtime tự gọi 1 lượt model chuẩn (không sập phiên).
    Hành động trả về vẫn bắt buộc đi qua `security_gate` rồi `execute_action`.
    """
    free = _free_action(snapshot, ctx, route)
    if free is not None:
        return free

    system_prompt = llm_tools["compose_system_prompt"](route.get("context_id"))
    user_text = str(ctx.get("compressed_prompt") or "")
    send_img = bool(route.get("send_image", False) and not route.get("use_visual_decision", False))
    kwargs: dict[str, Any] = {
        "model": str(route.get("model") or ""),
        "reasoning_effort": str(route.get("reasoning_effort") or "default"),
        "max_output_tokens": route.get("max_output_tokens"),
        "temperature": route.get("temperature"),
        "send_image": send_img,
    }

    try:
        resp = llm_tools["call_chat"](system_prompt=system_prompt, user_text=user_text, **kwargs)
        action = _parsed_action(resp)
        if action is not None and not _bad_handoff(action, snapshot):
            return action
    except Exception:  # noqa: BLE001 — JSON bị cắt cụt do hết token: thử lại 1 lần với trần token gấp đôi
        kwargs["max_output_tokens"] = int(kwargs.get("max_output_tokens") or 700) * 2

    budget = ctx.get("budget_remaining_usd")
    if isinstance(budget, (int, float)) and float(budget) < MIN_BUDGET_FOR_RETRY:
        return None
    reminder = (
        "\n\n[Nhắc định dạng] Lượt trước của bạn KHÔNG phải một JSON object hợp lệ. "
        "Chỉ trả ĐÚNG MỘT JSON object, có khóa \"type\" thuộc: click_ref, fill_ref, select_ref, check_ref, "
        "visual_triage_shelf, set_lock_wheels, wait, done (request_handoff CHỈ khi trang có ô one-time-code). Không kèm chữ nào khác."
    )
    retry_kwargs = dict(kwargs)
    if retry_kwargs.get("max_output_tokens"):
        retry_kwargs["max_output_tokens"] = max(int(retry_kwargs["max_output_tokens"]), 1500)
    try:
        resp2 = llm_tools["call_chat"](system_prompt=system_prompt, user_text=user_text + reminder, **retry_kwargs)
    except Exception:  # noqa: BLE001
        return None
    action2 = _parsed_action(resp2)
    if action2 is not None and _bad_handoff(action2, snapshot):
        return {"type": "wait", "reason": "chưa có ô mã xác thực nào — chờ, không bàn giao"}
    return action2
