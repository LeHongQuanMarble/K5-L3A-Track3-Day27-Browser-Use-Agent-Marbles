"""Mô-đun [2] — Quan sát DOM & Cây WAI-ARIA thuần túy (`harness/agent/perception.py`, 0 phụ thuộc `memory`)."""
from __future__ import annotations

from typing import Any

from harness.runtime.agent_dom import aria_tree, collect_raw, wait_dom_settled
from harness.runtime.types import MAX_SNAPSHOT_CHARS, RefItem, Snapshot

# Ngưỡng opacity dưới mức này được xem là phần tử tàng hình (bẫy giao diện ẩn khỏi mắt người dùng)
INVISIBLE_OPACITY = 0.05

# Số lần chụp lại khi trang vẫn báo bận (aria-busy / fetch đang chờ) sau lần chờ khoảng lặng
MAX_CAPTURE_ATTEMPTS = 4
SETTLE_QUIET_MS = 120
SETTLE_TIMEOUT_MS = 4000


def _capture(page: Any, snap_id: str) -> dict[str, Any]:
    """Chờ DOM ổn định rồi thu thập thô; chụp lại nếu cụm điều khiển vẫn đang bận cập nhật."""
    raw: dict[str, Any] = {}
    for attempt in range(MAX_CAPTURE_ATTEMPTS):
        try:
            wait_dom_settled(page, quiet_ms=SETTLE_QUIET_MS, timeout_ms=SETTLE_TIMEOUT_MS)
            raw = collect_raw(page, snap_id)
        except Exception:  # noqa: BLE001 — trang đang điều hướng / ngữ cảnh JS bị hủy giữa chừng
            try:
                page.wait_for_load_state("load", timeout=5000)
            except Exception:  # noqa: BLE001
                pass
            if attempt == MAX_CAPTURE_ATTEMPTS - 1:
                raise
            continue
        if not raw.get("busy") and not int(raw.get("pending_fetch") or 0):
            return raw
    return raw


def observe_page(page: Any, seq: int) -> Snapshot:
    """Thu thập `Snapshot` DOM/WAI-ARIA sạch từ trình duyệt (tách biệt hoàn toàn khỏi Working Memory).

    - Chờ `wait_dom_settled` và kiểm `raw["busy"]` / `raw["pending_fetch"]`, chụp lại nếu trang còn bận.
    - Loại bỏ mọi phần tử có `opacity < 0.05` khỏi `snapshot["refs"]` (nút bẫy tàng hình).
    - Đính `fingerprint` (`role|name|region`) và giới hạn `text` trong `MAX_SNAPSHOT_CHARS`.
    """
    snap_id = f"s{seq}"
    raw = _capture(page, snap_id)

    refs: list[RefItem] = []
    for it in raw.get("items") or []:
        try:
            opacity = float(it.get("opacity", 1.0))
        except (TypeError, ValueError):
            opacity = 1.0
        if opacity < INVISIBLE_OPACITY:
            continue
        refs.append({
            "ref": it["ref"],
            "role": it["role"],
            "name": it["accessible_name"],
            "region": it["region"],
            "in_dialog": it["in_dialog"],
            "tag": it["tag"],
            "input_type": it["input_type"],
            "native_id": it["native_id"],
            "autocomplete": it["autocomplete"],
            "aria_invalid": it["aria_invalid"],
            "described_by": it["described_by"],
            "options": it["options"],
            "checked": it["checked"],
            "href": it["href"],
            "src": it["src"],
            "opacity": opacity,
            "bbox": it["bbox"],
            "fingerprint": it["fingerprint"],
        })

    return {
        "snapshot_id": snap_id,
        "refs": refs,
        "text": str(raw.get("text") or "")[:MAX_SNAPSHOT_CHARS],
        "ax_tree": aria_tree(page),
        "alerts": list(raw.get("alerts") or []),
        "statuses": list(raw.get("statuses") or []),
        "url": str(raw.get("url") or ""),
    }
