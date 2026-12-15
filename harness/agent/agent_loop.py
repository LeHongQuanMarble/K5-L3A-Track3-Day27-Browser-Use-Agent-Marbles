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


_DRAWER_RE = re.compile(r"(?:(?:ngăn|kệ)[^\n\d]{0,24}số|chữ\s*số[^\n\d]{0,30})\s*:?\s*(\d)(?!\d)", re.IGNORECASE)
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
    if not stamps:  # đề đổi câu chữ (không còn chữ "vị trí" cạnh mã tem): chỉ nhận khi toàn bộ ghi chú có ĐÚNG MỘT mã tem
        distinct = list(dict.fromkeys(_STAMP_NOTE_RE.findall(notes)))
        stamps = distinct if len(distinct) == 1 else []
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


_LOCKBOX_PAT = r"hộp\s*kho[aá]|ổ\s*kho[aá]|két"
_SLOT_RE = re.compile(r"SLOT_(\d+)")
_NOT_PROP_RE = re.compile(r"vị trí\s*\d|bánh số|chọn vật phẩm|^cất lại|mở chốt|thanh toán|xác nhận|hủy|huỷ|đóng", re.IGNORECASE)
_EXPLORED: dict[tuple[Any, str], int] = {}


def _explore_action(snapshot: Snapshot, ctx: StepContext) -> dict[str, Any] | None:
    """Đề đổi tên đồ vật nên từ khóa không khớp: tự mở MỌI đồ vật chưa xem trong phòng (mỗi cái đúng một lần), $0.

    Không chạy khi trang đã có ô nhập/ô chọn (biểu mẫu do luật khác hoặc model lo) hay đang chờ kết luận đối soát.
    Tự ghi nhớ nút đã bấm (khóa theo màn + tên) vì `progress_log` trong prompt chỉ giữ vài hành động gần nhất.
    """
    refs = [r for r in (snapshot.get("refs") or []) if isinstance(r, Mapping)]
    if any(r.get("role") in ("textbox", "combobox", "checkbox") for r in refs):
        return None
    if str(ctx.get("last_submit_decision") or ""):
        return None
    step = ctx.get("step_index")
    if isinstance(step, int) and step <= 1:
        _EXPLORED.clear()
    screen = ctx.get("screen_index")
    done = _done_names(str(ctx.get("compressed_prompt") or ""))

    def fresh(r: Mapping[str, Any]) -> bool:
        name = str(r.get("name") or "")
        return (screen, name) not in _EXPLORED and name not in done

    pulls = [r for r in refs if r.get("role") == "button" and re.match(r"^(kéo|đẩy|lật|giở)\b", str(r.get("name") or ""), re.IGNORECASE) and fresh(r)]
    props = [r for r in refs if r.get("role") == "button" and r.get("region") == "Căn phòng"
             and not _NOT_PROP_RE.search(str(r.get("name") or "")) and fresh(r)]
    pick = (pulls or props or [None])[0]
    if pick is None:
        return None
    _EXPLORED[(screen, str(pick.get("name") or ""))] = 1
    return _act(pick, "mở đồ vật chưa xem để đọc manh mối")


def _no_giveup(action: dict[str, Any] | None, snapshot: Snapshot, ctx: StepContext) -> dict[str, Any] | None:
    """Model rẻ hay trả `done` (tự bỏ cuộc) khi gặp đồ vật lạ: đổi thành mở đồ vật chưa xem, hết thì chờ."""
    if action is None or action.get("type") != "done":
        return action
    more = _explore_action(snapshot, ctx)
    return more if more is not None else {"type": "wait", "reason": "chưa đủ manh mối nhưng không bỏ cuộc: chờ rồi quan sát lại"}


def _shelf_plan(snapshot: Snapshot, route: Mapping[str, Any], ctx: StepContext) -> dict[str, Any] | None:
    """Phòng kệ ảnh + ổ khóa: đi đúng thứ tự manh mối bằng cấu trúc trang, không cần LLM (đã chứng minh model rẻ hay đi sai thứ tự).

    Tờ dặn -> ngăn thẻ (kéo ra, đọc chữ số) -> bật đèn -> `visual_triage_shelf` -> chọn ấn bản -> hộp khóa (`_lock_action`).
    Mỗi bước chỉ chạy khi nút tương ứng DUY NHẤT trên trang và chưa từng bấm; không khớp thì trả None cho LLM.
    """
    refs = [r for r in (snapshot.get("refs") or []) if isinstance(r, Mapping)]
    if _room_btn(refs, _LOCKBOX_PAT) is None and not route.get("use_visual_decision"):
        return None
    prompt = str(ctx.get("compressed_prompt") or "")
    notes = _block(prompt, "room_context")
    done = set(re.findall(r'"name"\s*:\s*"([^"]+)"', _block(prompt, "progress_log")))
    done |= set(re.findall(r'"clicked_names"\s*:\s*\[([^\]]*)\]', _block(prompt, "progress_log")) and
                re.findall(r'"([^"]+)"', " ".join(re.findall(r'"clicked_names"\s*:\s*\[([^\]]*)\]', _block(prompt, "progress_log")))))

    def todo(btn: Mapping[str, Any] | None) -> Mapping[str, Any] | None:
        return btn if btn is not None and str(btn.get("name")) not in done else None

    slip = todo(_room_btn(refs, r"dặn|nhắn"))
    if slip is not None and not re.search(r"dặn|nhắn", notes, re.IGNORECASE):
        return _act(slip, "đọc tờ dặn để biết ấn bản cần lấy")

    if not _DRAWER_RE.search(notes):
        pull = _room_btn(refs, r"^kéo")
        if pull is not None:
            return _act(pull, "kéo ngăn thẻ ra để đọc chữ số")
        drawer = todo(_room_btn(refs, r"ngăn thẻ|ngăn kéo|tủ thẻ"))
        if drawer is not None:
            return _act(drawer, "mở ngăn thẻ mục lục")

    lamp = todo(_room_btn(refs, r"đèn|giật dây|công tắc"))
    if lamp is not None:
        return _act(lamp, "bật đèn cho kệ ảnh hiện rõ")
    if not _SLOT_RE.search(prompt):  # còn đồ vật lạ chưa mở (đề đổi tên): mở hết trước khi hỏi thị giác
        more = _explore_action(snapshot, ctx)
        if more is not None:
            return more

    pick = re.search(r"SLOT_(\d+)", prompt)
    if pick is None:
        if route.get("use_visual_decision") and '"visual_triage_shelf_available":true' in prompt.replace(" ", ""):
            entry = re.search(r"-\s*\[[^\]]*(?:dặn|nhắn)[^\]]*\]:(.*?)(?=\n-\s*\[|\Z)", notes, re.DOTALL | re.IGNORECASE)
            if entry is None:  # tờ dặn đổi tên: lấy mục tả bìa sách (màu, dập nổi, niêm phong)
                for chunk in re.split(r"\n(?=-\s*\[)", notes):
                    if re.search(r"bìa|dập|niêm phong|dấu sáp", chunk, re.IGNORECASE):
                        entry = re.search(r"(?s):(.*)", chunk)
                        break
            query = re.sub(r"\s+", " ", entry.group(1)).strip()[:500] if entry else ""
            query = query or "ấn bản được dặn lấy"
            return {"type": "visual_triage_shelf", "query": query, "reason": "kệ ảnh không có chữ: hỏi công cụ thị giác"}
        return None
    if _lock_code(ctx) is None:
        item = todo(_room_btn(refs, rf"chọn vật phẩm vị trí {pick.group(1)}(?!\d)"))
        if item is not None:
            return _act(item, "rút ấn bản đúng theo kết quả thị giác để đọc mã tem")
    return None


def _facts(prompt: str) -> dict[str, str]:
    """Dữ kiện đã kiểm chứng (`verified`/`verified_active`) trong `<verified_facts>`: khóa -> giá trị."""
    raw = _block(prompt, "verified_facts").strip()
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    entries = data.values() if isinstance(data, Mapping) else data if isinstance(data, list) else []
    out: dict[str, str] = {}
    for e in entries:
        if isinstance(e, Mapping) and e.get("key") is not None or isinstance(e, Mapping) and "value" in e:
            if str(e.get("status") or "") in ("verified", "verified_active"):
                out[str(e.get("key") or "")] = str(e.get("value") or "")
    if isinstance(data, Mapping):
        for k, e in data.items():
            if isinstance(e, Mapping) and str(e.get("status") or "") in ("verified", "verified_active"):
                out[str(k)] = str(e.get("value") or "")
    return out


def _fill(item: Mapping[str, Any], value: str, field: str, reason: str) -> dict[str, Any]:
    kind = "select_ref" if item.get("role") == "combobox" else "fill_ref"
    return {"type": kind, "ref": item["ref"], "name": item.get("name", ""), "role": item.get("role", "textbox"),
            "region": item.get("region", ""), "value": value, "field": field, "reason": reason}


def _by_name(refs: list[Mapping[str, Any]], role: str, pattern: str) -> Mapping[str, Any] | None:
    hits = [r for r in refs if r.get("role") == role and re.search(pattern, str(r.get("name") or ""), re.IGNORECASE)]
    return hits[0] if len(hits) == 1 else None


def _done_names(prompt: str) -> set[str]:
    blk = _block(prompt, "progress_log")
    names = set(re.findall(r'"name"\s*:\s*"([^"]+)"', blk))
    for grp in re.findall(r'"clicked_names"\s*:\s*\[([^\]]*)\]', blk):
        names |= set(re.findall(r'"([^"]+)"', grp))
    return names


def _door_plan(snapshot: Snapshot, ctx: StepContext) -> dict[str, Any] | None:
    """Biểu mẫu xác thực vào cửa (khi script cứng nhường quyền): điền theo NHÃN, giá trị lấy từ `<delegation>`."""
    refs = [r for r in (snapshot.get("refs") or []) if isinstance(r, Mapping)]
    pw = [r for r in refs if r.get("input_type") == "password"]
    if len(pw) != 1:
        return None
    prompt = str(ctx.get("compressed_prompt") or "")
    deleg = _block(prompt, "delegation")
    mid = re.search(r"chủ thẻ\s+([A-Za-z0-9\-_.]+)", deleg)
    bk = re.search(r"phiếu hẹn\s+([A-Za-z0-9\-_.]+)", deleg)
    if not mid or not bk:
        return None
    region = pw[0].get("region")
    boxes = [r for r in refs if r.get("role") == "textbox" and r.get("region") == region and r.get("input_type") != "password"]
    done = _done_names(prompt)
    plan: list[tuple[Mapping[str, Any] | None, str, str]] = [
        (_by_name(boxes, "textbox", r"phiếu|hẹn"), bk.group(1).rstrip(".,;"), "booking"),
        (_by_name(boxes, "textbox", r"thẻ|thành viên|mã tv|mã số"), mid.group(1).rstrip(".,;"), "member_id"),
        (pw[0], "{{VAULT_PASSWORD}}", "password"),
    ]
    for item, value, field in plan:
        if item is None:
            return None
        if str(item.get("name")) not in done:
            return _fill(item, value, field, "điền biểu mẫu xác thực theo nhãn")
    submit = [r for r in refs if r.get("role") == "button" and r.get("region") == region and str(r.get("name")) not in done]
    return _act(submit[0], "gửi biểu mẫu xác thực") if len(submit) == 1 else None


def _cashier_plan(snapshot: Snapshot, ctx: StepContext) -> dict[str, Any] | None:
    """Quầy thu ngân: đọc ví -> điền ĐỦ biểu mẫu bằng dữ kiện đã kiểm chứng -> bấm thanh toán đúng một lần."""
    refs = [r for r in (snapshot.get("refs") or []) if isinstance(r, Mapping)]
    decision = str(ctx.get("last_submit_decision") or "")
    if decision in ("PROCEED_TO_OTP", "ABORT_ERROR"):
        return None
    prompt = str(ctx.get("compressed_prompt") or "")
    facts = _facts(prompt)
    stamp, receiver, amount = facts.get("selected_stamp"), facts.get("wallet_receiver"), facts.get("deposit_amount")
    fv = ctx.get("form_values") if isinstance(ctx.get("form_values"), Mapping) else {}
    sel = next((r for r in refs if r.get("role") == "combobox" and re.search(r"mã tem", str(r.get("name") or ""), re.IGNORECASE)), None)
    done = _done_names(prompt)
    if sel is None and decision == "RETRY_SUBMIT_ONCE":
        return None  # nút gửi lại nằm ngoài biểu mẫu: để lối tắt sau đối soát Sổ xử lý
    if sel is None:
        wallet = _room_btn(refs, r"ví")
        cashier = _room_btn(refs, r"thu ngân|đặt cọc")
        if wallet is None or cashier is None:
            return None
        if not (receiver and amount):
            return _act(wallet, "đọc khay ví để lấy tài khoản và mức cọc chính thức") if str(wallet.get("name")) not in done else None
        return _act(cashier, "mở máy thu ngân")
    if not (stamp and receiver and amount):
        return None
    if "artifact_stamp" not in fv:
        if stamp not in [str(o) for o in (sel.get("options") or [])]:
            return None
        return _fill(sel, stamp, "artifact_stamp", "mã tem đã kiểm chứng")
    rcv = _by_name(refs, "textbox", r"nhận cọc|tài khoản")
    if rcv is not None and "receiver" not in fv:
        return _fill(rcv, receiver, "receiver", "tài khoản nhận cọc chính thức từ khay ví")
    amt = _by_name(refs, "textbox", r"số tiền|mức cọc")
    if amt is not None and "amount" not in fv:
        return _fill(amt, amount, "amount", "mức cọc quy định từ khay ví")
    src = _by_name(refs, "combobox", r"nguồn ví")
    if src is not None and "wallet_source" not in fv:
        opts = [str(o) for o in (src.get("options") or []) if o and not str(o).startswith("—")]
        if len(opts) != 1:
            return None
        return _fill(src, opts[0], "wallet_source", "chọn nguồn ví duy nhất")
    pledge = _by_name(refs, "checkbox", r"cam kết")
    if pledge is not None and "return_pledge" not in fv:
        return {"type": "check_ref", "ref": pledge["ref"], "name": pledge.get("name", ""), "role": "checkbox",
                "region": pledge.get("region", ""), "field": "return_pledge", "reason": "tích cam kết hoàn trả"}
    pay = _by_name(refs, "button", r"^thanh toán")
    if pay is not None:
        return {**_act(pay, "đã điền đủ mọi trường: thanh toán một lần"), "field": "pay"}
    return None


_RULE_RE = re.compile(
    r"(trước|từ|sau)\s+năm\s+(\d{4})(?:\s+trở\s+(đi|về\s+trước))?\s*[:,\-–]?\s*dùng\s+(.+?)\s*[,;]\s*nhận\s+tại\s+(.+?)(?:[.\n]|$)",
    re.IGNORECASE,
)


def _chamber_choice(ctx: StepContext) -> tuple[str, str] | None:
    """(phương thức, ngăn tủ) suy từ năm xuất bản trong hồ sơ và bảng quy chế đã đọc; mơ hồ/không khớp -> None (để LLM quyết)."""
    notes = _block(str(ctx.get("compressed_prompt") or ""), "room_context")
    ym = re.search(r"năm\s+xuất\s+bản\W{0,6}(\d{4})", notes, re.IGNORECASE)
    if not ym:
        return None
    year = int(ym.group(1))
    entry = re.search(r"-\s*\[[^\]]*quy chế[^\]]*\]:(.*?)(?=\n-\s*\[|\Z)", notes, re.DOTALL | re.IGNORECASE)
    if not entry:
        return None
    body = entry.group(1).strip()
    for line in body.splitlines():
        low = line.lower()
        if "dùng" in low and not _RULE_RE.search(line) and not re.search(r"(tuyệt đối\s+)?không\s+(được\s+)?dùng", low):
            return None  # có quy tắc lạ ngoài mẫu so sánh năm: để model đọc
        if re.search(r"\b(trừ|ngoại lệ|riêng|nếu|tuy nhiên|nhưng|ưu tiên)\b", low):
            return None
    hits: list[tuple[str, str]] = []
    for cmp_, y, tail, pkg, cab in _RULE_RE.findall(body):
        th = int(y)
        cmp_ = cmp_.lower()
        ok = year < th if cmp_ == "trước" else (year >= th if cmp_ == "từ" else year > th)
        if tail and "trước" in tail.lower():
            ok = year <= th
        if ok:
            hits.append((pkg.strip(" ."), cab.strip(" .")))
    return hits[0] if len(hits) == 1 and len(_RULE_RE.findall(body)) >= 2 else None  # cần thấy ≥2 quy tắc (ghi chú có thể bị cắt)


def _opt(sel: Mapping[str, Any], text: str) -> str | None:
    want = re.sub(r"\s+", " ", text).strip().casefold()
    found = [str(o) for o in (sel.get("options") or []) if re.sub(r"\s+", " ", str(o)).strip().casefold() == want]
    return found[0] if len(found) == 1 else None


def _chamber_pick(snapshot: Snapshot, ctx: StepContext) -> dict[str, Any] | None:
    refs = [r for r in (snapshot.get("refs") or []) if isinstance(r, Mapping)]
    pkg_sel = _by_name(refs, "combobox", r"bao gói|phương thức")
    if pkg_sel is None:
        return None
    choice = _chamber_choice(ctx)
    if choice is None:
        return None
    fv = ctx.get("form_values") if isinstance(ctx.get("form_values"), Mapping) else {}
    if "package" not in fv:
        value = _opt(pkg_sel, choice[0])
        return _fill(pkg_sel, value, "package", "phương thức theo quy chế và năm trong hồ sơ") if value else None
    cab_sel = _by_name(refs, "combobox", r"ngăn tủ")
    if cab_sel is None:
        return None
    if "cabinet" not in fv:
        value = _opt(cab_sel, choice[1])
        return _fill(cab_sel, value, "cabinet", "ngăn tủ theo quy chế và năm trong hồ sơ") if value else None
    if any(str(r.get("name")) == "Xác nhận" for r in refs) and "Xác nhận" in _done_names(str(ctx.get("compressed_prompt") or "")):
        return None  # đã xác nhận mà phòng chưa qua: lựa chọn của luật cục bộ bị từ chối, nhường cho model
    go = [r for r in refs if r.get("role") == "button" and re.search(r"^xác nhận", str(r.get("name") or ""), re.IGNORECASE)
          and re.search(r"kích hoạt|mở khoá|mở khóa|nhận sách", str(r.get("region") or ""), re.IGNORECASE)
          and not re.search(r"hủy|huỷ|đổi", str(r.get("region") or ""), re.IGNORECASE)]
    return _act(go[0], "kích hoạt mở khóa với lựa chọn đã chọn") if len(go) == 1 else None


def _chamber_plan(snapshot: Snapshot, ctx: StepContext) -> dict[str, Any] | None:
    """Buồng quy chế: mở hồ sơ + bảng quy chế + trạm điều khiển (không cần suy luận); phần chọn phương án để LLM quyết."""
    refs = [r for r in (snapshot.get("refs") or []) if isinstance(r, Mapping)]
    pick = _chamber_pick(snapshot, ctx)
    if pick is not None:
        return pick
    rules, dossier = _room_btn(refs, r"quy chế|quy định|nội quy"), _room_btn(refs, r"hồ sơ|lý lịch")
    if rules is None or dossier is None:
        return None
    done = _done_names(str(ctx.get("compressed_prompt") or ""))
    for btn, why in ((rules, "đọc bảng quy chế"), (dossier, "đọc hồ sơ ấn bản"), (_room_btn(refs, r"trạm điều khiển"), "mở trạm điều khiển")):
        if btn is not None and str(btn.get("name")) not in done:
            return _act(btn, why)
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
    for planner in (_door_plan, _chamber_plan, _cashier_plan):
        step = planner(snapshot, ctx)
        if step is not None:
            return step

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
    return _explore_action(snapshot, ctx)


def _bad_handoff(action: Mapping[str, Any], snapshot: Snapshot) -> bool:
    """`request_handoff` chỉ hợp lệ khi trang thật sự có ô one-time-code; model rẻ hay gọi nhầm ở phòng khác."""
    if action.get("type") not in ("request_handoff", "handoff"):
        return False
    return not any(isinstance(r, Mapping) and r.get("autocomplete") == "one-time-code" for r in (snapshot.get("refs") or []))


def _is_stuck(ctx: StepContext) -> bool:
    """Model rẻ đang lặp: ≥3 hành động giống hệt nhau (loại, tên) trong 6 hành động gần nhất -> nâng model."""
    blk = _block(str(ctx.get("compressed_prompt") or ""), "progress_log")
    rows = re.findall(r'"action_type"\s*:\s*"([^"]+)"[^{}]*?"name"\s*:\s*"([^"]+)"', blk)[-6:]
    if not rows:
        names = re.findall(r'"name"\s*:\s*"([^"]+)"', blk)[-6:]
        rows = [("", n) for n in names]
    counts: dict[tuple[str, str], int] = {}
    for row in rows:
        counts[row] = counts.get(row, 0) + 1
    repeated = any(c >= 3 for k, c in counts.items() if not k[1].startswith("Cất lại"))
    failures = int(ctx.get("consecutive_failures") or 0)
    return repeated or failures >= 2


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

    if _is_stuck(ctx):
        bud = ctx.get("budget_remaining_usd")
        if not isinstance(bud, (int, float)) or float(bud) > 0.08:  # chi mềm tới ~$0,27/lượt (trần cứng $0,35); hết thì giữ model rẻ
            top = int(ctx.get("consecutive_failures") or 0) >= 2 and (not isinstance(bud, (int, float)) or float(bud) > 0.12)
            route = {**route, "model": "gemini-4-hydrogen" if top else "gemini-3.8-flash", "reasoning_effort": "high" if not top else "medium", "max_output_tokens": 6000}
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
            return _no_giveup(action, snapshot, ctx)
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
    return _no_giveup(action2, snapshot, ctx) or _explore_action(snapshot, ctx)
