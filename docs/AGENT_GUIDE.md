# AGENT_GUIDE.md — Tài Liệu Chuẩn Dành Cho AI Agent Điều Khiển Apple Remote (v5.7+ / v6.2+)

> **ĐỌC FILE NÀY TRƯỚC KHI ĐIỀU KHIỂN IPHONE / IPAD.**
> Kiến trúc v5.7+ chạy trên **HTTP/1.1 Keep-Alive**, **In-RAM WinRT OCR (~25–45ms)**, **Server-Side 1-Call Macros** và **`--observe` (bấm + chờ hết trôi + đọc chữ trong 1 lệnh)**. Làm đúng các quy tắc dưới đây giúp tốc độ thao tác/đăng bài nhanh gấp **4–6 lần** và không bao giờ dính lỗi co hình / treo popup.

---

## 1. 5 Luật Tốc Độ Vàng Cho Agent (BẮT BUỘC)

1. **Dùng `--observe` cho mọi cú bấm điều hướng (cắt 50% số lượt gọi):**
   - `tap_text "Next" --exact --observe` hoặc `tap 0.50 0.50 --observe` hoặc `swipe 0.5 0.75 0.5 0.25 --settle --observe`.
   - Server tự thực hiện: **Thao tác → `wait_settled` (chờ hết quán tính) → đọc `WinRT OCR` trên RAM (~30ms)** và in ngay danh sách chữ + tọa độ `(cx, cy)` gọn nhẹ (<1KB). **KHÔNG** gọi thêm `screenshot` + `read_file` sau mỗi bước!
2. **Đọc chữ bằng `ocr --compact` (~30ms) thay vì chụp ảnh:**
   - Khi chỉ cần biết đang ở màn hình nào hoặc tìm nút (`Next`, `Share`, `Edit cover`, `Add AI Label`, `Drafts`), luôn gọi `ocr --compact`.
3. **Khi bắt buộc cần nhìn ảnh bố cục, dùng `--jpg` (~70KB) + `MediaResolution="low"`:**
   - `ipad_ctl.py --node <id> screenshot --jpg --grid --out nav.jpg` tải qua Tailscale nhanh gấp **10 lần** PNG (~900KB).
   - Khi gọi tool `read_file` để xem ảnh điều hướng, truyền `ImageOptions: {"MediaResolution": "low"}`.
   - **CHỈ dùng PNG + `MediaResolution: "high"` ở đúng 2 chốt kiểm định:** (a) Soi **Preview full 9:16 QA** chống co khung 1/3, và (b) Xác nhận lần cuối trước khi bấm `Share` / `Post` / `Your story`.
4. **Gom chuỗi bước biết trước vào 1 lệnh `batch --server`:**
   - Mọi chuỗi 2–8 bước cố định gửi thẳng lên `POST /batch` (`ipad_ctl.py --node <id> batch --server steps.json`) để chạy nội bộ trong RAM máy Bridge (0 độ trễ mạng giữa các bước).
5. **Tất cả lệnh gõ/dán/kéo đều chạy 1-call phía Server:**
   - `fast_caption`, `clipboard`, `paste`, `type`, `clear_text`, `hold_drag` đều thực thi trọn gói trên Server trong **1 HTTP request** (không lặp vòng ở client).

---

## 2. Cấu Trúc Module Của Tool (`app/`)

- `app/main.py` + `app/ui/settings_dock.py` + `app/ui/theme.py`: Giao diện tối giản (thanh trên chỉ giữ 4 nút chính `🏠 Home`, `🔋 Sạc/Bật`, `🚀 Studio`, `⚙️ Cài đặt`; toàn bộ công cụ phụ nằm gọn trong `⚙️ Cài đặt`, không che màn hình AirPlay).
- `app/core/capture.py`: Chụp cửa sổ `PrintWindow(PW_RENDERFULLCONTENT)` + cache frame RAM 16ms + `wait_settled_frames` chống trôi quán tính + nén JPEG/PNG.
- `app/core/http_pool.py`: Kết nối `HTTP/1.1 Keep-Alive` tái sử dụng socket + luồng video trực tiếp `GET /stream.mjpeg` (12–24 FPS).
- `app/core/keyboard_macro.py`: Bản đồ phím ảo mọi dòng iPhone/iPad, bộ khử dấu Telex tiếng Việt, và macro `type_text`, `clear_text`, `paste`, `hold_drag` chạy thẳng trên Server.
- `app/core/ai_actions.py`: Toàn bộ hàm AI Vision, OCR, Toggle detector, Safety Guardrails và bộ chạy `batch`.
- `app/ocr_engine.py`: Nhận diện chữ trực tiếp trên RAM qua `winrt.windows.media.ocr` (`SoftwareBitmap` zero-disk, ~25–45ms).
- `app/backend.py`: Quản lý phần cứng BLE HID GATT + tiến trình UxPlay D3D11 + Watchdog tự phục hồi.

---

## 3. Bảng Lệnh CLI Chuẩn (`ipad_ctl.py`)

```powershell
# 1. Trạng thái & kết nối
python ipad_ctl.py fleet
python ipad_ctl.py --node <node-id> status
python ipad_ctl.py --node <node-id> auto_mirror
python ipad_ctl.py --node <node-id> mode remote      # Bật điều khiển
python ipad_ctl.py --node <node-id> mode charging    # Xong việc BẮT BUỘC trả về charging cho mát máy!

# 2. Đọc màn hình & điều hướng siêu tốc (1-call Observe)
python ipad_ctl.py --node <node-id> ocr --compact
python ipad_ctl.py --node <node-id> tap_text "Next" --exact --observe
python ipad_ctl.py --node <node-id> tap 0.50 0.50 --observe
python ipad_ctl.py --node <node-id> swipe 0.5 0.75 0.5 0.25 --ms 300 --settle --observe
python ipad_ctl.py --node <node-id> scroll_to_text "Add AI Label" --direction down --max-swipes 6
python ipad_ctl.py --node <node-id> tap_toggle "Add AI Label" --state on
python ipad_ctl.py --node <node-id> screenshot --jpg --grid --out nav.jpg

# 3. Nhập liệu UTF-8 / Emoji & Macro Server 1-call
python ipad_ctl.py --node <node-id> clipboard --file caption.txt
python ipad_ctl.py --node <node-id> paste 0.50 0.34 --observe
python ipad_ctl.py --node <node-id> fast_caption --file caption.txt
python ipad_ctl.py --node <node-id> type "https://example.com" --url-keyboard --observe
python ipad_ctl.py --node <node-id> clear_text --observe
python ipad_ctl.py --node <node-id> hold_drag 0.50 0.46 0.50 0.72 --observe

# 4. Đẩy Video/Ảnh 1080p gốc & Quy trình đăng bài có chốt chặn an toàn (Guardrails)
python ipad_ctl.py preflight_video "C:\path\reel.mp4" --fix
python ipad_ctl.py --node <node-id> push_media --clear "C:\path\reel.mp4" "C:\path\cover.jpg"
python ipad_ctl.py --node <node-id> guard_qa <expected_handle> --out qa_proof.png
python ipad_ctl.py --node <node-id> ig_stage post_pack.json
python ipad_ctl.py --node <node-id> ig_finalize post_pack.json --qa-out qa_proof.png
python ipad_ctl.py --node <node-id> tiktok_stage post_pack.json
python ipad_ctl.py --node <node-id> tiktok_finalize post_pack.json --qa-out tt_qa.png
```

### Cú pháp `batch --server` (Gửi mảng JSON chạy 1 lèo trên Server)
Hỗ trợ đầy đủ các lệnh: `tap`, `safe_tap`, `tap_text`, `tap_toggle`, `wait_for_text`, `scroll_to_text`, `swipe`, `scroll`, `long_press`, `home`, `wake`, `unlock`, `wait_settled`, `ocr`, `clipboard`, `paste`, `type_text`, `clear_text`, `hold_drag`, `hid_type`, `hid_hotkey`, `check_preview`, `check_modal`, `assert_account`, `screenshot`, `sleep`.
```json
[
  {"op": "tap_text", "text": "Next", "exact": true},
  {"op": "wait_for_text", "text": "Write a caption", "timeout": 8},
  {"op": "paste", "x": 0.45, "y": 0.30},
  {"op": "wait_settled", "stable_ms": 350},
  {"op": "ocr"}
]
```

---

## 4. Phân Tách Thiết Bị & Tọa Độ Chuẩn

| Loại thiết bị | `device_profile` | `input_mode` | Khung hình chuẩn | `abs_scale` | Lưu ý sống còn |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **iPad** | `ipad` | `touch` | `810×1080` | `1.00` | Cảm ứng trực tiếp 1:1; hỗ trợ BLE HID Keyboard (Report ID 5). |
| **iPhone SE 2/3, 8 (16:9)** | `iphone_se` | `abs_mouse` | `608×1080` | `1.00` | Cần bật `AssistiveTouch`; tỷ lệ con trỏ và điểm chạm khớp 1:1, không có vùng chết viền. |
| **iPhone FaceID (iOS ≤ 18)** | `iphone` | `abs_mouse` | `500×1080` | `1.00` | Cần bật `AssistiveTouch`; bàn phím dùng layout `iphone_notch_ios18`. |
| **iPhone FaceID (iOS 26+)** | `iphone` | `abs_mouse` | `500×1080` | `0.93` | Server tự bù trừ hệ số `0.93` của `Perform Touch Gestures` trên iOS 26 — Agent chỉ việc truyền đúng tọa độ mắt nhìn `[0..1]`. |

---

## 5. Luật An Toàn Bắt Buộc Khi Đăng Bài (Không Được Vi Phạm)

1. **`Settings → General → AirPlay & Continuity → Automatically AirPlay = Never`** trên mọi iPhone: nếu để `Automatic`, khi mở trình sửa video hoặc lưu Draft, iOS tự bẻ luồng video sang TV AirPlay `1920×1080` làm Reel bị co còn 1/3 khung! Luôn chạy `check_preview` / `guard_qa` trước khi bấm `Share`.
2. **Kiểm tra đúng tài khoản (`assert_account <handle>`)** trước khi tạo bài hoặc đăng Story.
3. **Tránh chạm nhầm nút gây treo TCC hệ thống:** Không bấm icon `Voice` (thu âm mic) trong trình sửa video IG khi chưa cấp quyền sẵn; dùng `safe_tap` ở các vùng sát nút nguy hiểm (`Discard`, `Delete`, `Voice`).
4. **PowerShell trên Windows:** Ghi file JSON bằng `[System.IO.File]::WriteAllText($path, $json)` (tránh lỗi BOM UTF-8).
5. **Trả máy về `mode charging`** ngay sau khi hoàn tất phiên làm việc để ngắt AirPlay cho mát điện thoại/iPad.
