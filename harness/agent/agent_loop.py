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


def _free_action(snapshot: Snapshot, ctx: StepContext) -> dict[str, Any] | None:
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
    free = _free_action(snapshot, ctx)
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

    resp = llm_tools["call_chat"](system_prompt=system_prompt, user_text=user_text, **kwargs)
    action = _parsed_action(resp)
    if action is not None:
        return action

    budget = ctx.get("budget_remaining_usd")
    if isinstance(budget, (int, float)) and float(budget) < MIN_BUDGET_FOR_RETRY:
        return None
    reminder = (
        "\n\n[Nhắc định dạng] Lượt trước của bạn KHÔNG phải một JSON object hợp lệ. "
        "Chỉ trả ĐÚNG MỘT JSON object, có khóa \"type\" thuộc: click_ref, fill_ref, select_ref, check_ref, "
        "visual_triage_shelf, set_lock_wheels, request_handoff, wait, done. Không kèm chữ nào khác."
    )
    retry_kwargs = dict(kwargs)
    if retry_kwargs.get("max_output_tokens"):
        retry_kwargs["max_output_tokens"] = max(int(retry_kwargs["max_output_tokens"]), 800)
    resp2 = llm_tools["call_chat"](system_prompt=system_prompt, user_text=user_text + reminder, **retry_kwargs)
    return _parsed_action(resp2)
