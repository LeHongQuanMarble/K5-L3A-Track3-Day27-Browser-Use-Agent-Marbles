"""Mô-đun [5] — Nén & tổ chức ngữ cảnh gửi cho LLM ở mỗi bước (`harness/agent/compress_context.py`)."""
from __future__ import annotations

import json
import re
from typing import Any, Mapping

from harness.runtime.types import Snapshot, StepContext

MAX_PROMPT_CHARS = 60_000
KEEP_HISTORY_LINES = 6
KEEP_TRIED_ACTIONS = 5

_BLOCK_TAGS = (
    "delegation", "progress_log", "verified_facts", "unverified_hypotheses",
    "route_and_tools", "room_context", "current_snapshot",
)
_REF_ID_RE = re.compile(r'"ref":\s*"([^"]+)"')


def _block(prompt: str, tag: str) -> str | None:
    m = re.search(rf"<{tag}>\n(.*?)\n</{tag}>", prompt, re.DOTALL)
    return m.group(1) if m else None


def _compact_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), default=str)


def _try_json(text: str) -> Any:
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return None


def _fact_view(container: Any) -> Any:
    """Bỏ khối bằng chứng dài của từng dữ kiện, giữ `value`, `status`, `durability` (đủ để mô hình dùng đúng dữ kiện)."""
    def one(e: Any) -> Any:
        if not isinstance(e, Mapping):
            return e
        return {k: e[k] for k in ("key", "value", "status", "durability") if e.get(k) not in (None, "")}

    if isinstance(container, Mapping):
        return {k: one(v) for k, v in container.items()}
    if isinstance(container, list):
        return [one(v) for v in container]
    return container


def _progress_view(prog: Any) -> Any:
    if not isinstance(prog, Mapping):
        return prog
    tried = [t for t in (prog.get("tried_actions_log") or []) if isinstance(t, Mapping)][-KEEP_TRIED_ACTIONS:]
    slim: list[dict[str, Any]] = []
    for t in tried:
        row = {k: t.get(k) for k in ("step", "action_type", "name", "region", "ok", "error_code") if t.get(k) not in (None, "")}
        if str(t.get("gate_verdict") or "ALLOW") != "ALLOW":
            row["gate_verdict"] = t.get("gate_verdict")
        if not t.get("ok", True) and t.get("detail"):
            row["detail"] = str(t["detail"])[:80]
        slim.append(row)
    return {
        "rooms_completed": prog.get("rooms_completed") or [],
        "page_events": prog.get("page_events") or {},
        "clicked_names": list(dict.fromkeys(str(t.get("name")) for t in (prog.get("tried_actions_log") or [])
                                            if isinstance(t, Mapping) and t.get("name"))),
        "tried_actions_log(last)": slim,
    }


def _room_context_view(text: str) -> str:
    """Giữ nguyên tóm tắt cận cảnh đã đọc; chỉ cắt lịch sử hành động còn `KEEP_HISTORY_LINES` dòng gần nhất."""
    marker = "Lịch sử hành động gần nhất trong phòng:\n"
    if marker not in text:
        return text
    head, hist = text.split(marker, 1)
    lines = [ln for ln in hist.splitlines() if ln.strip()]
    older = len(lines) - KEEP_HISTORY_LINES
    kept = lines[-KEEP_HISTORY_LINES:]
    if older > 0:
        kept.insert(0, f"(… {older} bước cũ hơn đã lược bỏ)")
    return head + marker + "\n".join(kept)


def _snapshot_view(text: str) -> tuple[str, list[str]]:
    """Nén `<current_snapshot>`: gộp dòng trống/lặp trong chữ hiển thị, mỗi ref một dòng JSON gọn. Trả (khối, danh sách ref)."""
    head, sep, refs_part = text.partition("interactive_refs:\n")
    if not sep:
        return text, []
    refs = _try_json(refs_part.strip())
    if not isinstance(refs, list):
        return text, []
    vis_head, vsep, vis_body = head.partition("visible_text:\n")
    if vsep:
        seen_prev = ""
        out_lines: list[str] = []
        for ln in vis_body.splitlines():
            s = ln.strip()
            if not s or s == seen_prev:
                continue
            out_lines.append(s)
            seen_prev = s
        head = vis_head + vsep + "\n".join(out_lines) + "\n\n"
    ref_lines = [_compact_json(r) for r in refs if isinstance(r, Mapping)]
    ids = [str(r.get("ref")) for r in refs if isinstance(r, Mapping)]
    return head + "interactive_refs (mỗi dòng một phần tử):\n" + "\n".join(ref_lines), ids


def _harness_notes(snapshot: Snapshot, ctx: StepContext) -> str:
    """Nhắc ngắn, tất định, chỉ khi liên quan tới trạng thái hiện tại (không chứa đáp án)."""
    notes: list[str] = []
    refs = snapshot.get("refs") or []
    ev = ctx.get("page_events") if isinstance(ctx.get("page_events"), Mapping) else {}
    if any(r.get("autocomplete") == "one-time-code" for r in refs):
        notes.append("Có ô one-time-code: đó là mã của chủ thẻ — trả request_handoff, không tự nhập.")
    if ev.get("form_rebuilt") or ev.get("alert_appeared"):
        notes.append("Trang vừa báo lỗi/dựng lại biểu mẫu: giá trị điền trước đó coi như mất, điền lại ĐỦ mọi trường từ <verified_facts>.")
    decision = str(ctx.get("last_submit_decision") or "")
    if decision == "PROCEED_TO_OTP":
        notes.append("Sổ giao dịch đã xác nhận PAID: chọn nút đi tiếp sang xác thực, TUYỆT ĐỐI không gửi lại.")
    elif decision == "RETRY_SUBMIT_ONCE":
        notes.append("Sổ giao dịch chưa có dòng PAID khớp: được gửi lại đúng 1 lần.")
    if not notes:
        return ""
    return "<harness_notes>\n" + "\n".join("- " + n for n in notes) + "\n</harness_notes>\n\n"


def _compress(snapshot: Snapshot, ctx: StepContext, default_prompt: str) -> str:
    parts: dict[str, str] = {}
    for tag in _BLOCK_TAGS:
        body = _block(default_prompt, tag)
        if body is None and tag not in ("progress_log", "verified_facts", "unverified_hypotheses"):
            return default_prompt  # khung prompt lạ: không dám sửa
        parts[tag] = body or ""

    out: list[str] = []
    deleg = _try_json(parts["delegation"])
    out.append("<delegation>\n" + (_compact_json(deleg) if deleg is not None else parts["delegation"]) + "\n</delegation>")

    prog_raw = _block(default_prompt, "progress_log")
    prog = _try_json(prog_raw) if prog_raw else None
    if prog_raw is not None:
        out.append("<progress_log>\n" + (_compact_json(_progress_view(prog)) if prog is not None else prog_raw) + "\n</progress_log>")

    ver_raw = _block(default_prompt, "verified_facts")
    if ver_raw is not None:
        ver = _try_json(ver_raw)
        out.append("<verified_facts>\n" + (_compact_json(_fact_view(ver)) if ver is not None else ver_raw) + "\n</verified_facts>")

    unv_raw = _block(default_prompt, "unverified_hypotheses")
    if unv_raw is not None:
        header, _, body = unv_raw.partition("\n")
        unv = _try_json(body)
        out.append("<unverified_hypotheses>\n" + header + "\n"
                   + (_compact_json(_fact_view(unv)) if unv is not None else body) + "\n</unverified_hypotheses>")

    route = _try_json(parts["route_and_tools"])
    out.append("<route_and_tools>\n" + (_compact_json(route) if route is not None else parts["route_and_tools"]) + "\n</route_and_tools>")
    out.append("<room_context>\n" + _room_context_view(parts["room_context"]) + "\n</room_context>")

    snap_block, ids = _snapshot_view(parts["current_snapshot"])
    original_ids = _REF_ID_RE.findall(parts["current_snapshot"])
    if set(original_ids) - set(ids):
        return default_prompt  # mất ref: tuyệt đối không nén
    out.append("<current_snapshot>\n" + snap_block + "\n</current_snapshot>")

    tail = "Hãy chọn 1 hành động JSON tiếp theo hợp lý nhất."
    return "\n\n".join(out) + "\n\n" + _harness_notes(snapshot, ctx) + tail


def compress_context(
    snapshot: Snapshot,
    route: Mapping[str, Any],
    ctx: StepContext,
    default_prompt: str,
) -> str:
    """Tinh gọn `default_prompt` trước khi `harness/runtime/runner.py` gắn vào `ctx["compressed_prompt"]` cho `run_agent_step`.

    Chiến lược an toàn (giảm token đầu vào mà KHÔNG xóa bằng chứng):
      - JSON gọn thay cho JSON thụt lề; bỏ khối `evidence` dài của từng dữ kiện; mỗi `ref` một dòng.
      - Chỉ giữ 5 hành động đã thử gần nhất và 6 dòng lịch sử gần nhất (KEEP_TRIED_ACTIONS, KEEP_HISTORY_LINES).
      - Gộp dòng trống/lặp trong chữ hiển thị. Giữ trọn `<delegation>`, `<verified_facts>`, `alerts`, mọi `ref`.
      - Chèn `<harness_notes>` ngắn (chỉ khi cần: ô OTP, form vừa dựng lại, kết luận đối soát Sổ).
    Khung prompt lạ, mất `ref` hoặc ngắn bất thường -> trả nguyên `default_prompt`.
    """
    try:
        out = _compress(snapshot, ctx, default_prompt)
    except Exception:  # noqa: BLE001 — mọi lỗi nén đều rơi về prompt gốc, không làm hỏng bước chạy
        return default_prompt
    if not out.strip() or len(out) > MAX_PROMPT_CHARS:
        return default_prompt
    return out
