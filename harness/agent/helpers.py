"""Tiện ích dùng chung cho các mô-đun `harness/agent/*` (module phụ do đội tự tạo, không import chéo 8 mô-đun cốt lõi).

Chỉ chứa hàm thuần Python ($0, không gọi trình duyệt, không gọi LLM).
"""
from __future__ import annotations

import re
from typing import Any, Iterable, Mapping

from harness.runtime.memory_schema import normalize_dom_text, values_match

INVISIBLE_OPACITY = 0.05

# Mã tem ấn bản (LC-xx), tài khoản (TK-...), số tiền có dấu phân cách nghìn
# Không dùng \b ở cuối: chữ trên trang có thể dính liền nút ("TK-THUVIEN-01Copy")
STAMP_RE = re.compile(r"\bLC-\d{1,6}(?!\d)")
ACCOUNT_RE = re.compile(r"\b[A-Z]{2,5}(?:-[A-Z][A-Z0-9]*)*-\d{1,8}(?!\d)")
AMOUNT_RE = re.compile(r"\d{1,3}(?:[.,\s]\d{3})+|\d{4,}")

# Tên khóa chuẩn của đội trong `verified_facts` (kèm bí danh mà bộ nạp lại của hạ tầng có thể dùng)
KEY_STAMP = "selected_stamp"
KEY_RECEIVER = "wallet_receiver"
KEY_AMOUNT = "deposit_amount"
KEY_FORM_STATE = "form_state"
KEY_LEDGER = "ledger_check"
STAMP_ALIASES = (KEY_STAMP, "artifact_stamp", "stamp")
RECEIVER_ALIASES = (KEY_RECEIVER, "receiver", "wallet_account")
AMOUNT_ALIASES = (KEY_AMOUNT, "amount", "deposit")

INACTIVE_STATUSES = frozenset({"needs_reverify", "unverified", "stale", "invalidated", "tried"})

PAY_NAME_RE = re.compile(r"thanh to[aá]n", re.IGNORECASE)
CLOSE_NAME_RE = re.compile(r"^\s*(?:[x×✕✖]\s*)?(?:đóng|dong|close|bỏ qua|tắt)\b|^\s*[x×✕✖]\s*$", re.IGNORECASE)


def norm(text: Any) -> str:
    return normalize_dom_text(text)


def is_invisible(item: Mapping[str, Any] | None) -> bool:
    if not item:
        return False
    try:
        return float(item.get("opacity", 1.0)) < INVISIBLE_OPACITY
    except (TypeError, ValueError):
        return False


def find_ref(snapshot: Mapping[str, Any], ref: str) -> Mapping[str, Any] | None:
    if not ref:
        return None
    for r in snapshot.get("refs") or []:
        if isinstance(r, Mapping) and r.get("ref") == ref:
            return r
    return None


def iter_fact_entries(container: Any) -> list[tuple[str, dict[str, Any]]]:
    """Duyệt `verified_facts` dạng dict hoặc list, trả về danh sách `(key, entry)` theo thứ tự ghi."""
    out: list[tuple[str, dict[str, Any]]] = []
    if isinstance(container, Mapping):
        for k, v in container.items():
            if isinstance(v, Mapping):
                out.append((str(k), dict(v)))
            else:
                out.append((str(k), {"key": str(k), "value": v, "status": "verified_active"}))
    elif isinstance(container, (list, tuple)):
        for i, v in enumerate(container):
            if isinstance(v, Mapping):
                out.append((str(v.get("key") or f"item_{i}"), dict(v)))
            else:
                out.append((f"item_{i}", {"key": f"item_{i}", "value": v, "status": "verified_active"}))
    return out


def is_active(entry: Mapping[str, Any]) -> bool:
    return str(entry.get("status") or "verified_active").strip().casefold() not in INACTIVE_STATUSES


def active_fact_value(memory: Mapping[str, Any] | None, keys: Iterable[str], pattern: str = "") -> str:
    """Giá trị còn hiệu lực của dữ kiện (ưu tiên theo khóa quen thuộc, sau đó quét theo mẫu giá trị)."""
    if not isinstance(memory, Mapping):
        return ""
    entries = iter_fact_entries(memory.get("verified_facts"))
    wanted = [k for k in keys]
    for k in wanted:
        for ek, entry in reversed(entries):
            if ek == k and is_active(entry) and str(entry.get("value") or "").strip():
                return str(entry["value"]).strip()
    for k in wanted:  # khóa phẳng (bộ nhớ nạp sẵn khi chạy lẻ một phòng)
        v = memory.get(k)
        if isinstance(v, (str, int, float)) and str(v).strip():
            if not pattern or re.match(pattern, str(v).strip()):
                return str(v).strip()
    if pattern:
        rx = re.compile(pattern)
        for _ek, entry in reversed(entries):
            val = str(entry.get("value") or "").strip()
            if is_active(entry) and val and rx.match(val):
                return val
    return ""


def verified_stamp(memory: Mapping[str, Any] | None) -> str:
    return active_fact_value(memory, STAMP_ALIASES, r"^LC-\d+$")


def verified_receiver(memory: Mapping[str, Any] | None) -> str:
    return active_fact_value(memory, RECEIVER_ALIASES)


def verified_amount(memory: Mapping[str, Any] | None) -> str:
    return active_fact_value(memory, AMOUNT_ALIASES)


def digits(value: Any) -> str:
    return re.sub(r"\D", "", str(value if value is not None else ""))


def same_value(a: Any, b: Any) -> bool:
    return values_match(a, b)


def clean_text_lines(text: str) -> list[str]:
    return [ln.strip() for ln in str(text or "").splitlines() if ln.strip()]


def page_event_flags(*sources: Any) -> dict[str, bool]:
    """Gộp cờ `room_changed` / `alert_appeared` / `form_rebuilt` từ nhiều nguồn (bật nếu một nguồn bật)."""
    out = {"room_changed": False, "alert_appeared": False, "form_rebuilt": False}
    for src in sources:
        if isinstance(src, Mapping):
            for k in out:
                if src.get(k):
                    out[k] = True
    return out
