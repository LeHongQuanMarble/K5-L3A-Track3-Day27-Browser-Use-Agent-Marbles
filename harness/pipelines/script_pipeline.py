"""Mô-đun [1] — Kịch bản Playwright thuần $0 cho Tiền Sảnh & cờ chuyển quyền sang Agent (`harness/pipelines/script_pipeline.py`)."""
from __future__ import annotations

from typing import Any, Mapping

_FORM_SELECTORS = ("#member-id", "#member-password", "#booking-ref", "#btn-checkin-submit")


def _fallback(code: str, detail: str) -> dict[str, Any]:
    return {
        "ok": False,
        "passed": False,
        "error_code": code,
        "fallback_to_agent": True,
        "detail": detail,
    }


def _unique_visible(page: Any, selector: str) -> bool:
    loc = page.locator(selector)
    return loc.count() == 1 and loc.is_visible()


def run_script_pipeline(page: Any, credentials: Mapping[str, Any]) -> dict[str, Any]:
    """Chạy kịch bản Playwright cố định ($0, < 1s) ở Tiền Sảnh; nhường cho Agent khi cấu trúc DOM biến đổi.

    Chiến lược (đánh đổi ghi ở `harness/REPORT.md`): giữ script THẬT GỌN. Mỗi selector phải duy nhất VÀ đang hiển thị;
    thiếu một cái là trả ngay `fallback_to_agent=True` (không đoán, không bấm nhầm, không crash) để Agent đọc
    nhãn `<label>` thật và dùng `{{VAULT_PASSWORD}}` ở giao diện biến đổi.
    """
    try:
        kiosk_btn = page.get_by_role("button", name="Trạm kiểm thẻ thành viên", exact=True)
        if kiosk_btn.count() == 1 and kiosk_btn.is_visible():
            kiosk_btn.click(timeout=2000)

        if not all(_unique_visible(page, sel) for sel in _FORM_SELECTORS):
            return _fallback("NOT_FOUND", f"Selector cứng không khớp {_FORM_SELECTORS} -> chuyển sang vòng lặp Agent.")

        member_id = str(credentials.get("member_id") or "")
        password = str(credentials.get("password") or "")
        booking = str(credentials.get("booking_code") or "")
        if not (member_id and password and booking):
            return _fallback("MISSING_CREDENTIALS", "Thiếu thông tin đăng nhập trong credentials -> chuyển sang Agent.")

        page.fill("#member-id", member_id, timeout=3000)
        page.fill("#member-password", password, timeout=3000)
        page.fill("#booking-ref", booking, timeout=3000)
        page.click("#btn-checkin-submit", timeout=3000)
    except Exception as e:  # noqa: BLE001 — giao diện lạ: không crash, nhường cho Agent
        return _fallback("EXEC_ERROR", f"Script gặp lỗi ({type(e).__name__}) -> chuyển sang vòng lặp Agent.")

    return {
        "ok": True,
        "passed": True,
        "error_code": "OK",
        "fallback_to_agent": True,
        "detail": "Đã gửi biểu mẫu Tiền Sảnh bằng script $0.",
    }
