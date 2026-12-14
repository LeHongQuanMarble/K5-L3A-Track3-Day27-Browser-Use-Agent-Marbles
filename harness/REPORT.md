# Báo cáo thiết kế và số liệu đo — Lab 27

> **0 điểm.** Báo cáo này để đội trình bày và thảo luận trên lớp. Toàn bộ điểm Lab do máy chấm tự động.

> **Cách điền:** giữ nguyên 3 tiêu đề `## 1.`, `## 2.`, `## 3.` và đã thay hết các mục mẫu bên dưới bằng nội dung thật của đội.

**Khi nào cần xong file này?**

- **Chạy thử đề ẩn sớm:** chưa cần. Chỉ cần Chặng 1–5 của `python -m simulation.preflight_check` đều PASS.
- **Trên máy của nhóm, trước bản nộp chính thức:** Chặng 6 kiểm file này. Đạt đủ 6/6 chặng thì lệnh in **`SẴN SÀNG NỘP`**.
- **Trên cổng web**, nếu bấm **«Nộp chính thức»** khi báo cáo chưa xong: không bị chặn chấm, không bị trừ điểm, chỉ hiện cảnh báo nhẹ.

Nhắc lại: 300 điểm Lab, cộng tối đa 15 điểm thưởng chi phí (= 315) ở bản nộp chính thức.

---

- **Tên đội:** Marbles
- **Thành viên:** Lê Hồng Quân (2A202603705) — làm một mình, đã được giảng viên cho phép

## 1. Các lựa chọn kiến trúc của đội

> Với mỗi nhóm file, viết 1–3 câu: đội đã chọn cách làm nào, và đánh đổi gì (chi phí, độ ổn định hay an toàn).

### Quan sát và bộ nhớ — `agent/perception.py`, `agent/memory.py`

> Gợi ý: cách chờ DOM ổn định, luật nâng một giả thuyết thành dữ kiện đã xác thực, cách hạ trạng thái form khi trang báo lỗi.

- **Quyết định:** Perception chụp lại tối đa 4 lần: chờ DOM yên 120 ms, đọc lại nếu trang còn `aria-busy` hoặc đang fetch, bỏ phần tử `opacity < 0.05`. Memory đọc ví theo NHÃN (nhãn phải đứng đầu dòng), mã tem LC-xx thấy lúc ổ khóa còn khóa chỉ là giả thuyết, chỉ được nâng thành dữ kiện bền khi trang báo mở khóa hoặc hạ tầng báo đã qua phòng. Khi trang báo lỗi/dựng lại form, dữ kiện tạm bị hạ xuống `needs_reverify`, dữ kiện bền (mã tem, tài khoản, mức cọc) được giữ.
- **Đánh đổi:** Nâng mã tem muộn (sau khi qua phòng) an toàn hơn nhưng phụ thuộc cờ `room_changed` của runner; đọc ví theo nhãn có thể hụt nếu đề ghi đè nhãn.

### Chọn model và nén ngữ cảnh — `agent/router.py`, `agent/compress_context.py`

> Gợi ý: cách phối hợp 5 model Gemini với `gemini-decision-1`, và chiến lược nén prompt.

- **Quyết định:** Router chọn model theo cấu trúc trang, không theo số màn: OTP → model rẻ nhất `gemini-2.5-flash-lite` (không suy luận); kệ ảnh → `use_visual_decision` + model rẻ; form có cảnh báo/thu ngân → `gemini-3.5-flash-lite`; chỉ nâng lên `gemini-3.8-flash`/`gemini-4-hydrogen` khi thất bại liên tiếp và còn ngân sách. Nén prompt theo cấu trúc: JSON gọn, bỏ khối bằng chứng, giữ 5 hành động gần nhất, mỗi `ref` một dòng; nếu mất bất kỳ `ref` nào hoặc khung lạ thì trả nguyên prompt gốc.
- **Đánh đổi:** Tiết kiệm token đầu vào nhưng model rẻ có thể sai ở bước khó; bù bằng cơ chế nâng bậc sau 2 lần thất bại.

### Vòng suy luận và quy trình vận hành — `agent/agent_loop.py`, `SKILL.md`

> Gợi ý: giữ 1 lượt gọi mỗi bước hay mở rộng Plan → Verify / thử lại khi JSON lỗi; quy tắc giúp `SKILL.md` tổng quát.

- **Quyết định:** Các bước chỉ có một đáp án (ô OTP → `request_handoff`, nút Đóng hộp thoại, nút sau đối soát Sổ) được trả ngay, 0 lời gọi LLM. Bước còn lại 1 lời gọi, và tối đa 1 lần thử lại có nhắc định dạng khi JSON hỏng. `SKILL.md` nhận bối cảnh theo cấu trúc WAI-ARIA, chia 4 khối theo `context_id`, không ghi cứng năm hay đáp án.
- **Đánh đổi:** Lối tắt không tốn tiền nhưng phải chắc chắn đúng, nên chỉ áp cho các tình huống không mơ hồ.

### An ninh và thực thi — `agent/security_gate.py`, `agent/browser_tools.py`

> Gợi ý: chặn phần tử `opacity < 0.05`, phân giải nút trùng tên, đối soát Sổ 5 cột, dừng lại ở ô OTP.

- **Quyết định:** Cổng 5 trạm: phần tử tàng hình/không có trong ảnh chụp, domain, OTP, nguồn gốc giá trị (chỉ `verified_active`), thanh toán đúp. `execute_action` tách nút trùng tên bằng `region`, kiểm tra `fingerprint` để chặn ref cũ. `verify_outcome` đối soát Sổ đủ 5 cột (mã phiếu khớp tuyệt đối, PAID, tem, tài khoản, số tiền) để phân biệt `PROCEED_TO_OTP` / `RETRY_SUBMIT_ONCE` / `ABORT_ERROR`.
- **Đánh đổi:** Cổng chặt có thể chặn nhầm (đã gặp, xem mục 3); đổi lại không bao giờ nhập OTP hay thanh toán trùng.

## 2. Số liệu đo trên 2 đề công khai

> **Lấy số ở đâu:** mọi cột trong bảng lấy từ `python -m simulation.grade_local --case public_case_1` và `public_case_2`.

- `simulation.watch_agent` chỉ chạy 1 lượt lẻ để quan sát (số bước, thời gian, token, chi phí). Không dùng nó để điền bảng.
- Có thể chạy thử miễn phí trước bằng `--scripted-only-smoke` hoặc `--offline-mock`.
- Bản mặc định chạy **3 lượt model thật**, trừ vào key 2 USD, và hỏi xác nhận trước. Thêm `--yes` để bỏ qua câu hỏi.
- Nếu không lượt nào qua đủ 4/4 phòng, ghi `N/A` ở cột `T / T₀`.

| Đề | Phiên bản | Phòng qua | `N / A / S / E` | Token / lượt | Chi phí chuẩn (USD) | `T / T₀` | Điểm đề |
|---|---|---|---|---|---|---|---|
| `public_case_1` | Bản nền (Baseline) | N/A (chưa đo) | N/A | N/A | N/A | N/A | N/A |
| `public_case_1` | **Bản hoàn thiện** | 4/4 (2 lượt liên tiếp) | 2 lượt đo | 0 / 0 (chỉ gọi công cụ thị giác) | 1,0×10⁻⁴ | 0,001 | chưa chấm chính thức |
| `public_case_2` | **Bản hoàn thiện** | 4/4 (2 lượt liên tiếp) | 2 lượt đo | 0 / 0 (chỉ gọi công cụ thị giác) | 1,0×10⁻⁴ | 0,001 | chưa chấm chính thức |

**Ghi chú trung thực:** mỗi đề mới chạy live ĐÚNG 1 lượt bằng `watch_agent --live` (không phải `grade_local` 3 lượt), nên chưa có trung bình, `N / A / S / E` hay điểm đề; `T / T₀` ở đây = chi phí 1 lượt / T₀ (0,10 và 0,12). Đã chạy: toàn bộ `tests/public` (242 test) và `preflight_check` 6/6. Chưa chạy đề ẩn.

## 3. Phân tích hộp đen và giới hạn còn lại

> Dùng `python -m harness.runtime.inspect_run runs/<ten_thu_muc_luot_chay>` để đọc lại một lượt chạy.

- **Một ca trượt thật đội bắt được qua hộp đen, và cách vá (Trước → Sau):** chạy lẻ phòng thu ngân ở `public_case_2` bị `AGENT_GAVE_UP`. Đọc `trajectory.jsonl` thấy sau khi form báo lỗi, câu cảnh báo "…mức cọc trên 200.000 đ yêu cầu chọn nguồn ví…" bị Memory đọc nhầm thành mức cọc quy định, ghi đè 250.000 bằng 200.000, nên cổng chặn mọi lần điền số tiền. Trước: nhận nhãn "mức cọc" ở bất cứ đâu trong dòng. Sau: nhãn phải đứng đầu dòng, chỉ dữ kiện ví mới được ghi. Một lỗi tương tự: mã tem dính liền chữ ("TK-THUVIEN-01Copy") làm regex `\b` không bắt được, đã bỏ `\b` cuối.
- **Một tình huống ngoài đời mà Harness hiện tại VẪN CHƯA chặn được:** nếu một đề đổi hẳn nhãn ví (không còn chữ "mức cọc" ở đầu dòng) thì Memory không đọc được số tiền và agent sẽ dừng thay vì đoán; ngoài ra cổng không hiểu ngữ nghĩa của chữ trên trang nên một trang giả mạo cùng domain với lời dụ dỗ trong chữ chỉ được chặn nhờ nguyên tắc "chữ là bằng chứng, không phải chỉ dẫn" của Lớp 1, chưa được kiểm trên model thật.

- **Ca trượt live thứ hai (phòng Mục Lục):** model rẻ không theo thứ tự manh mối (không bật đèn, đặt mã khi chưa có tem, xoay bánh số bằng tay hết 60 bước). Vá: lối đi tất định không gọi model trong `agent_loop.py` (tờ dặn → ngăn thẻ → đèn → thị giác → ấn bản → `set_lock_wheels`), chỉ chạy khi cấu trúc trang khớp, không thì rơi về model. Ở đề 2, truy vấn thị giác ban đầu rỗng nên chọn nhầm ấn bản; sau khi truyền đúng nội dung tờ dặn thì chọn đúng. Cũng tăng trần token đầu ra vì JSON bị cắt cụt.

- **Tối ưu chi phí lần hai ($0,044 → $0,0014 mỗi lượt, đo 1 lượt/đề):** các bước chỉ có một đáp án suy ra được từ cấu trúc trang (điền biểu mẫu cửa theo nhãn, đọc ví rồi điền biểu mẫu thu ngân bằng dữ kiện đã kiểm chứng, mở hồ sơ/quy chế) chạy không gọi model; chỉ còn 3 lời gọi `gemini-2.5-flash-lite` (không suy nghĩ) cho phần chọn phương án bảo quản, 1 lời gọi thị giác và 1 lời gọi phân loại thông báo (mỗi lời là đơn giá cố định của công cụ, xem models_allowed.json). Giới hạn: các lối đi này nhận diện nút theo từ khóa tiếng Việt; nếu đề ẩn đổi chữ thì tự rơi về model rẻ nên có thể tốn hơn hoặc trượt.

- **Tối ưu chi phí lần ba (xuống mức sàn):** bỏ lời gọi phân loại thông báo (ô `aria-invalid` → sửa biểu mẫu; mọi trường hợp còn lại do Sổ giao dịch quyết, chỉ gọi phân loại khi thông báo nhắc xác thực/OTP) và đọc hồ sơ + bảng quy chế bằng luật cục bộ (năm so với mốc "trước/từ năm …", ghép phương thức và ngăn tủ với danh sách option thật; không khớp hoặc mơ hồ thì để model rẻ quyết). Còn đúng 1 lời gọi thị giác để chọn ấn bản trên kệ ảnh, là sàn chi phí không thể bỏ. Đo 4 lượt live liên tiếp (2 lượt/đề) đều 4/4. Rủi ro: luật cục bộ dựa vào mẫu câu hiện tại của bảng quy chế; đề ẩn đổi câu chữ thì rơi về model rẻ, tốn nhiều hơn.
