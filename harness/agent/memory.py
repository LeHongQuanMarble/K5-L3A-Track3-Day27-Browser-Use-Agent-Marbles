"""Mô-đun [3] — Chưng cất Bộ nhớ 3 ngăn thuần Python (`harness/agent/memory.py`, 0 cần trình duyệt, 0 import `perception`)."""
from __future__ import annotations

import re
from typing import Any, Mapping

from harness.runtime.memory_schema import ensure_memory_structure
from harness.runtime.types import Snapshot

from .helpers import (
    ACCOUNT_RE,
    AMOUNT_RE,
    KEY_AMOUNT,
    KEY_FORM_STATE,
    KEY_RECEIVER,
    KEY_STAMP,
    STAMP_RE,
    clean_text_lines,
    digits,
    is_active,
    iter_fact_entries,
    norm,
    page_event_flags,
)

# Dấu hiệu ổ khóa đã mở / đang khóa (chữ chuẩn hóa NFC + casefold)
_LOCKED_MARKERS = ("đang khóa", "đang khoá", "chưa mở", "vẫn khóa", "vẫn khoá", "mở không thành công")
_UNLOCKED_MARKERS = ("đã mở khóa", "đã mở khoá", "mở khóa thành công", "mở khoá thành công", "đã mở thành công")
_HELD_RE = re.compile(r"(?:đang cầm|xác nhận ấn bản|xác nhận)[^\n]{0,60}?(LC-\d+)", re.IGNORECASE)
_STAMP_CONTEXT = ("tem", "lưu chiểu", "gáy", "mã lưu")
_WHEELS_RE = re.compile(r"▲\s*(?:\d\s+){10}(\d)\s*▼")
_RECEIVER_LABELS = ("tài khoản nhận", "tk nhận", "số tài khoản nhận", "tài khoản thụ hưởng", "người nhận cọc", "nhận cọc")
_AMOUNT_LABELS = ("mức cọc", "cọc quy định", "tiền cọc quy định", "mức đặt cọc", "số tiền cọc", "tiền cọc", "tiền đặt cọc", "số tiền đặt cọc", "cọc bắt buộc")
_LEDGER_HEADER_WORDS = ("trạng thái", "mã phiếu")


# ----------------------------------------------------------------------------- ghi vào 3 ngăn
def _read_page_events(memory: Mapping[str, Any], ctx: Mapping[str, Any] | None = None) -> dict[str, bool]:
    """Đọc 3 cờ chuyển trạng thái DOM khách quan (`room_changed`, `alert_appeared`, `form_rebuilt`)."""
    prog = memory.get("progress_log")
    return page_event_flags(
        memory.get("page_events"),
        prog.get("page_events") if isinstance(prog, Mapping) else None,
        ctx.get("page_events") if isinstance(ctx, Mapping) else None,
    )


def _vf_set(memory: dict[str, Any], key: str, entry: dict[str, Any]) -> None:
    """Ghi `entry` vào `verified_facts` (dict hoặc list) theo khóa `key`."""
    vf = memory["verified_facts"]
    if isinstance(vf, dict):
        vf[key] = entry
        return
    vf[:] = [e for e in vf if not (isinstance(e, dict) and e.get("key") == key)]
    vf.append(entry)


def _put_unverified(
    memory: dict[str, Any],
    key: str,
    value: str,
    *,
    step: int,
    exact_text: str = "",
    channel: str = "dom_text",
) -> None:
    """Ghi một quan sát/ứng viên CHƯA qua xác nhận vào ngăn `unverified_hypotheses`."""
    ensure_memory_structure(memory)
    uh = memory["unverified_hypotheses"]
    entry = {
        "key": key,
        "value": value,
        "status": "unverified",
        "evidence": {"channel": channel, "exact_text": exact_text or value, "step": step},
    }
    if isinstance(uh, dict):
        uh[key] = entry
        return
    uh[:] = [x for x in uh if not (isinstance(x, dict) and x.get("key") == key)]
    uh.append(entry)


def _drop_unverified(memory: dict[str, Any], value: str) -> None:
    uh = memory.get("unverified_hypotheses")
    if isinstance(uh, dict):
        for k in [k for k, v in uh.items() if isinstance(v, dict) and norm(v.get("value")) == norm(value)]:
            uh.pop(k, None)
    elif isinstance(uh, list):
        uh[:] = [x for x in uh if not (isinstance(x, dict) and norm(x.get("value")) == norm(value))]


def _put_verified(
    memory: dict[str, Any],
    key: str,
    value: str,
    *,
    durability: str,
    channel: str,
    step: int,
    exact_text: str = "",
    status: str = "verified_active",
) -> None:
    """Ghi một dữ kiện ĐÃ XÁC THỰC vào ngăn `verified_facts` (`durability`: `"durable"` | `"ephemeral"`)."""
    ensure_memory_structure(memory)
    ev: dict[str, Any] = {"channel": channel, "step": step}
    if exact_text:
        ev["exact_text"] = exact_text
    _vf_set(memory, key, {
        "key": key,
        "value": value,
        "durability": durability,
        "status": status,
        "evidence": ev,
    })


# ----------------------------------------------------------------------------- trích xuất từ chữ trên trang
def _extract_wallet(text: str, trusted: Mapping[str, Any]) -> tuple[tuple[str, str] | None, tuple[str, str] | None]:
    """Đọc tài khoản nhận cọc và mức cọc quy định theo NHÃN (không dựa vào vị trí/tên phòng).

    Trả `((receiver, đoạn_chữ_gốc), (amount_digits, đoạn_chữ_gốc))`; mỗi phần `None` nếu trang không có.
    Bỏ qua dòng tiêu đề bảng sổ giao dịch (tránh nhặt nhầm tài khoản của dòng khác).
    """
    lines = clean_text_lines(text)
    skip_vals = {norm(v) for k, v in trusted.items() if k in ("member_id", "booking_code") and v}
    receiver: tuple[str, str] | None = None
    amount: tuple[str, str] | None = None

    for i, line in enumerate(lines):
        low = norm(line)
        rlabel = next((lb for lb in _RECEIVER_LABELS if lb in low), "")
        if receiver is None and rlabel and not any(w in low for w in _LEDGER_HEADER_WORDS):
            label_end = low.find(rlabel) + len(rlabel)
            tail = line[label_end:] if label_end <= len(line) else ""
            candidates = [tail]
            if i + 1 < len(lines):
                candidates.append(lines[i + 1])
            for cand in candidates:
                m = ACCOUNT_RE.search(cand)
                if m and not m.group(0).startswith("LC-") and norm(m.group(0)) not in skip_vals:
                    receiver = (m.group(0), m.group(0))
                    break
        # Nhãn phải đứng ĐẦU dòng: câu cảnh báo "…mức cọc trên 200.000 đ yêu cầu…" không phải dữ kiện ví
        if amount is None and any(low.lstrip(" -•:*").startswith(lbl) for lbl in _AMOUNT_LABELS):
            pos = max((low.find(lbl) + len(lbl) for lbl in _AMOUNT_LABELS if lbl in low), default=0)
            candidates = [line[pos:] if pos <= len(line) else ""]
            if i + 1 < len(lines):
                candidates.append(lines[i + 1])
            for cand in candidates:
                m = AMOUNT_RE.search(cand)
                if m and digits(m.group(0)):
                    amount = (digits(m.group(0)), m.group(0).strip())
                    break
    return receiver, amount


def _stamp_state(text: str, statuses: list[str]) -> tuple[bool, bool, str]:
    """`(locked, unlocked, held_stamp)` suy từ chữ + thông báo trạng thái của trang."""
    blob = norm(text + "\n" + "\n".join(statuses))
    locked = any(m in blob for m in _LOCKED_MARKERS)
    unlocked = (not locked) and any(m in blob for m in _UNLOCKED_MARKERS)
    held = ""
    if unlocked:
        for src in ("\n".join(statuses), text):
            m = _HELD_RE.search(src)
            if m:
                held = m.group(1).upper()
                break
        if not held:
            codes = STAMP_RE.findall(text) or STAMP_RE.findall("\n".join(statuses))
            if len(set(codes)) == 1:
                held = codes[0]
    return locked, unlocked, held


def _verified_values(memory: Mapping[str, Any]) -> set[str]:
    return {norm(e.get("value")) for _k, e in iter_fact_entries(memory.get("verified_facts")) if is_active(e)}


def _stamp_candidates(text: str) -> list[str]:
    """Mã LC-xx đứng cạnh chữ nói về tem/lưu chiểu/gáy sách (dòng chứa mã hoặc dòng ngay trước nó)."""
    lines = clean_text_lines(text)
    out: list[str] = []
    for i, line in enumerate(lines):
        codes = STAMP_RE.findall(line)
        if not codes:
            continue
        ctx_low = norm(line + " " + (lines[i - 1] if i else ""))
        if any(w in ctx_low for w in _STAMP_CONTEXT):
            out.extend(codes)
    return out


def _pick_by_wheels(cands: list[str], wheels: str) -> str:
    """Nhiều ứng viên: chọn mã có hai chữ số khớp hai bánh số cuối của ổ khóa; không có thì lấy mã thấy gần nhất."""
    if len(wheels) == 3:
        for c in reversed(cands):
            if digits(c)[-2:] == wheels[1:]:
                return c
    return cands[-1]


def _verified_stamp_exists(memory: Mapping[str, Any]) -> bool:
    return any(
        is_active(e) and STAMP_RE.fullmatch(str(e.get("value") or "").strip())
        for _k, e in iter_fact_entries(memory.get("verified_facts"))
    )


def _promote_stamp(memory: dict[str, Any], stamp: str, *, step: int, why: str) -> None:
    _put_verified(memory, KEY_STAMP, stamp, durability="durable", channel="action_result", step=step, exact_text=why)
    memory[KEY_STAMP] = stamp  # khóa phẳng để các bộ đọc đơn giản vẫn thấy
    _drop_unverified(memory, stamp)


def update_memory(
    snapshot: Snapshot,
    memory: dict[str, Any],
    ctx: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Chưng cất dữ kiện từ `snapshot` vào Bộ nhớ 3 ngăn (`verified_facts`, `unverified_hypotheses`, `tried_actions_log`).

    Hàm thuần Python (không nhận `page`, không import `perception.py`):
      - Nhóm A: mã tem `LC-xx` đọc khi ổ khóa còn khóa chỉ vào `unverified_hypotheses`; chỉ thăng cấp lên
        `verified_facts` (`durable`) khi trang xác nhận đã mở khóa, hoặc khi hạ tầng báo đã QUA phòng sau khi
        đã thấy mã đó (`rooms_completed` tăng) — bằng chứng mở khóa thành công mà không cần chụp trang sau khi mở.
      - Dữ kiện bền từ Khay ví (tài khoản nhận cọc, mức cọc quy định) đọc theo nhãn, ghi `durable`.
      - Nhóm D: khi có `alert_appeared` / `form_rebuilt`, hạ mọi mục `ephemeral` và trạng thái biểu mẫu sang
        `needs_reverify` nhưng GIỮ NGUYÊN mọi dữ kiện `durable`.
    """
    ensure_memory_structure(memory)
    ctx = ctx or {}
    text = str(snapshot.get("text") or "")
    refs = snapshot.get("refs") or []
    alerts = list(snapshot.get("alerts") or [])
    statuses = list(snapshot.get("statuses") or [])
    step = int(ctx.get("step_index") or 0)
    events = _read_page_events(memory, ctx)
    trusted = ctx.get("trusted") if isinstance(ctx.get("trusted"), Mapping) else {}
    prog = memory.get("progress_log") if isinstance(memory.get("progress_log"), Mapping) else {}
    rooms_done = len(prog.get("rooms_completed") or [])

    # ---- 3.1 Dữ kiện bền từ Khay ví (đọc theo nhãn, bằng chứng chữ trên trang ở đúng bước này)
    receiver, amount = _extract_wallet(text, trusted)
    if receiver:
        _put_verified(memory, KEY_RECEIVER, receiver[0], durability="durable", channel="dom_text", step=step, exact_text=receiver[1])
        memory[KEY_RECEIVER] = receiver[0]
    if amount:
        _put_verified(memory, KEY_AMOUNT, amount[0], durability="durable", channel="dom_text", step=step, exact_text=amount[1])
        memory[KEY_AMOUNT] = amount[0]

    # ---- 3.2 Nhóm A: mã tem LC-xx — chỉ là giả thuyết cho tới khi có bằng chứng mở khóa
    locked, unlocked, held = _stamp_state(text, statuses)
    option_codes = {o.strip() for r in refs if isinstance(r, Mapping) for o in (r.get("options") or []) if isinstance(o, str)}
    seen = [c for c in dict.fromkeys(_stamp_candidates(text)) if c not in option_codes]
    wheels = _WHEELS_RE.findall(text)
    if len(wheels) == 3:
        memory["_last_wheels"] = "".join(wheels)
    already_verified = _verified_values(memory)
    if unlocked and held:
        _promote_stamp(memory, held, step=step, why="Hộp khóa đã mở thành công — ấn bản " + held)
    else:
        for code in seen:
            if norm(code) not in already_verified:
                _put_unverified(memory, "stamp_seen_" + code, code, step=step, exact_text=code)
                memory.setdefault("_stamp_seen_rooms", {})[code] = rooms_done
        # Bằng chứng gián tiếp: hạ tầng ghi nhận ĐÃ QUA phòng sau khi thấy mã -> ổ khóa đã mở thành công với mã đó
        seen_rooms = memory.get("_stamp_seen_rooms")
        if isinstance(seen_rooms, dict) and seen_rooms and not locked and not _verified_stamp_exists(memory):
            done_now = [c for c, r in seen_rooms.items() if isinstance(r, int) and rooms_done > r]
            if done_now:
                _promote_stamp(memory, _pick_by_wheels(done_now, str(memory.get("_last_wheels") or "")), step=step,
                               why="đã qua phòng sau khi thấy mã " + done_now[-1])
                for c in list(seen_rooms):
                    _drop_unverified(memory, c)
                seen_rooms.clear()

    # ---- 3.3 Nhóm D: hạn dùng theo sự kiện — hạ biểu mẫu, giữ dữ kiện bền
    invalid_ctrl = any(isinstance(r, Mapping) and r.get("aria_invalid") for r in refs)
    dirty = bool(events["form_rebuilt"] or events["alert_appeared"] or invalid_ctrl or bool(ctx.get("form_rebuilt")))
    if dirty:
        vf = memory["verified_facts"]
        items = list(vf.items()) if isinstance(vf, dict) else [(str(e.get("key")), e) for e in vf if isinstance(e, dict)]
        for k, entry in items:
            if isinstance(entry, dict) and str(entry.get("durability") or "") == "ephemeral" and entry.get("status") != "needs_reverify":
                entry["status"] = "needs_reverify"
                entry["demoted_reason"] = "page_event"
        _put_verified(
            memory, KEY_FORM_STATE, "needs_refill_all_fields", durability="ephemeral", channel="action_result",
            step=step, exact_text=(alerts[0] if alerts else "form_rebuilt"), status="needs_reverify",
        )
        memory["_form_dirty"] = True
    else:
        memory["_form_dirty"] = False
        vf = memory["verified_facts"]
        if isinstance(vf, dict):
            vf.pop(KEY_FORM_STATE, None)
        else:
            vf[:] = [e for e in vf if not (isinstance(e, dict) and e.get("key") == KEY_FORM_STATE)]
    return memory
