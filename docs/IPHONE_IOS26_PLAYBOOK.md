# iPhone iOS 26 (`abs_mouse`) Onboarding & 18-Pitfall Playbook

Tài liệu đồng bộ trực tiếp trong repo `apple-remote` để mọi máy PC / phiên AI sau khi cắm thiết bị Apple mới không lặp lại bất kỳ lỗi thực chiến nào đã xử lý ngày 13–14/12/2026.

## A. Checklist 6 Bước Khi Cắm Thiết Bị Mới (New iPhone / iPad)
1. **Đặt máy mới vào cùng mạng Wi-Fi LAN với PC Bridge** *(từ v5.5 có **Khóa BLE HID riêng từng máy**, **không cần tắt Bluetooth máy cũ** khi đổi cáp qua lại; chỉ tắt BT máy cũ nếu lần đầu ghép đôi mới tinh bị kẹt).*
2. **Pair BLE HID `<Tên máy PC của bạn>`:** xác nhận `ipad_ctl.py --target iphone status` trả đủ `hid_reports: {'1': 1, '2': 1, '3': 1, '4': 1}`. Nếu kẹt pair, `Forget This Device` trên iPhone + xóa trong Windows Bluetooth rồi pair lại.
3. **Bật đủ 4 cài đặt AssistiveTouch (1 lần duy nhất cho mỗi iPhone iOS 18–26):**
   - `Settings → Accessibility → Touch → AssistiveTouch = ON`
   - `AssistiveTouch → Perform Touch Gestures = ON` (`abs_scale_x = abs_scale_y = 0.93`)
   - `AssistiveTouch → Devices → <Tên máy PC>`: **`Button 2 = Home`**, **`Button 3 = Control Center`** *(tuyệt đối không đổi Button 3 sang `Hold and Drag`!)*
   - Nâng `Display & Brightness → Auto-Lock` lên `5 Minutes` / `Never` khi chạy tác vụ dài để tránh rớt AirPlay sau 60s.
4. **Kiểm tra bàn phím máy mới:** xem là `VI EN` (Telex) hay `EN` (English US). Ưu tiên để `EN` nếu máy chuyên đăng kênh US.
5. **Chạy 3 lệnh smoke-test:** `screenshot --grid` (>20KB, không đen `6,224 bytes`), `home` (ăn ở cú bấm 1), `scroll 3 --steps 4` (cuộn mượt bằng Mouse Wheel Report ID 1).
6. **Cài đặt Instagram bắt buộc:** bật `Save story to archive = ON` (`Profile → + → Highlights → Manage archive settings`) trước khi đăng Story/Highlight; luôn soi username & avatar đúng kênh đích trước khi đăng.

## B. 18 Lỗi Thực Chiến Đã Giải Quyết Triệt Để
1. **Passcode bị nuốt số đầu (`8989` → `989`):** Chờ `1.4–1.5s` sau `wake`, chờ **`2.6–2.8s`** sau `home` cho animation mật khẩu hiện hẳn, rồi bấm từng số cách nhau **`0.70–0.75s`** (`hold_ms = 110`). Đã vá cứng trong `app/backend.py` (`_unlock_async`).
2. **Lệch chạm 7% trên iOS 26 `Perform Touch Gestures`:** Đã bù server-side `abs_scale_x = abs_scale_y = 0.93` trong `app/backend.py` — client truyền đúng tọa độ lưới `0..1`.
3. **Vùng chết 7% mép dưới/phải (`x > 0.928` hoặc `y > 0.928`):** Không chạm được thanh URL đáy Safari (`0.935`) → dùng Chrome; không chạm được nút Emoji (`0.948`) → dùng QuickType bar (`0.615`) hoặc để chủ máy gắn sau; thanh đáy IG bấm ở `y = 0.918..0.925`, nút `X` trên phải bấm `x = 0.905`.
4. **Nút nổi AssistiveTouch (`(0.89, 0.30)`) che toggle bên phải:** Bấm mép trái toggle (`x = 0.805`) thay vì tâm phải.
5. **Button 2/3 trên iOS 26 `abs_mouse` ăn trên Report ID 3 (`abs_mouse_click`):** Đã sửa trong `app/backend.py`.
6. **Bridge minimized → ảnh chụp đen `6,224 bytes`:** Khôi phục không cướp chuột bằng `ShowWindow(hwnd, 4)` (`SW_SHOWNOACTIVATE`) trước khi chụp ảnh.
7. **Auto-Lock 60s ngắt AirPlay (`HTTP 409`):** Giữ nhịp thao tác `< 45s`; nếu đã khóa thì mở khóa chậm 1 lần + `auto_mirror`, không bấm mù lặp lại.
8. **Bàn phím Telex `VI EN` & gõ quá nhanh:** Luôn dùng `--delay-ms 300 --hold-ms 85`, xóa chữ bằng `clear_text --hold-ms 1800`. Đã vá `escape_vietnamese_telex` trong `ipad_ctl.py` chỉ thoát digraph khi `valid_vn_onset = True` (hết lỗi `Feedback → Feeedback`).
9. **Chặn Paste chéo app iOS 16–26 & vị trí nút Paste:** Bong bóng `Paste` hiện **bên dưới** ô URL (`(0.145, 0.258)`). Nếu iOS chặn Paste từ app ngoài sau khi khởi động lại IG → dùng `type --url-keyboard --delay-ms 300` (chắc chắn 100%).
10. **Windows không chép thẳng ảnh vào Camera Roll iPhone qua USB:** Gửi Telegram lưu hàng loạt là nhanh nhất; nếu dùng LAN HTTP server trên Chrome iPhone thì nhớ bấm `Continue to site` (`y = 0.85`) vượt cảnh báo HTTPS-First.
11. **KHÔNG kéo Instagram Story Sticker bằng AssistiveTouch:** Bị iOS 26 + IG chặn cứng. Thiết kế sẵn khe Link Sticker trống ở chính giữa ảnh `1080×1920` tại **`y_img = 960px` (`y = 878..1042px`)** → IG tự thả khớp 100%, 0 lần kéo!
12. **Bug Instagram phóng to ảnh Story 300% + mất thanh `Your story`:** Do IG chạy ngầm trước lúc nối lại AirPlay `500×1080`. Dừng ngay, nhờ chủ máy vuốt tắt hẳn IG trong đa nhiệm rồi mở lại (2 giây).
13. **Tooltip `Tap for more` & thời gian đợi sau `Your story`:** Chờ `>= 2.2s` sau `Done` gắn Link Sticker trước khi bấm `Your story (0.24, 0.922)`; chờ `>= 4.8s` sau `Your story` cho IG quay hẳn về Profile.
14. **Push notification banner ở đỉnh (`y = 0.08..0.14`) gây tự chuyển nick cá nhân:** Bỏ qua `[x]` của `Suggested audio` (tự ẩn); luôn kiểm tra avatar trên nút `Your story` trước khi đăng.
15. **CẤM tạo Highlight từ trình xem `Your story` đang phát 5s:** Luôn bật `Save story to archive = ON` và tạo Highlight từ **bảng lưới tĩnh** (`Profile → + (0.075, 0.08) → Highlights (0.30, 0.81)`), tạo theo thứ tự ngược phải → trái.
16. **CẤM `long_press` vòng tròn Highlight trên Profile:** `UIContextMenu` làm AirPlay nhảy `1920×1080` và treo cứng `d3d11videosink` (`16,770 bytes` đứng im). Luôn chạm thường mở Highlight → `... More (0.89, 0.918)` → `Edit highlight (0.55, 0.565)`. Nếu lỡ treo → `home` + `restart_airplay` + `auto_mirror`.
17. **PowerShell 5.1 BOM & `Invoke-WebRequest` treo vô hạn:** Ghi batch JSON bằng `[System.IO.File]::WriteAllText` (`ipad_ctl.py` đã hỗ trợ `utf-8-sig`); không chạy `Invoke-WebRequest` thiếu `-UseBasicParsing`.
18. **Chống bấm mù trên ảnh cũ & dừng đúng lúc:** Luôn chụp xác nhận trước các nút quan trọng (`Your story`, `Done`, `Remove`); khi gặp giới hạn vật lý của iOS/HID (vuốt tắt app đa nhiệm, gửi ảnh Tele, emoji `y=0.948`), dừng ngay và báo chủ máy 1 câu cực rõ!

## C. Bổ Sung Profile `iphone_se` (16:9 `608×1080` — iPhone SE 2/3) & Apple Remote Mesh v2 (14/12/2026)
- **Khác biệt phần cứng giữa iPhone FaceID (`iphone`, `500×1080`) và iPhone SE Home Button (`iphone_se`, `608×1080`):**
  - `iphone_se` có **`abs_scale = 1.00`** (KHÔNG bị lệch 7% như iPhone 11 Pro `0.93`, KHÔNG có vùng chết mép dưới/phải `> 0.928` — chạm thẳng Safari `0.935`, `VPN` `0.945`, chữ `T` `0.975`).
  - Layout bàn phím dọc 16:9 của `iphone_se`: `R1..R4 = 0.720 / 0.795 / 0.870 / 0.955` (`123 = 0.075`, `Backspace = 0.93`, `Space = 0.55`, `Go = 0.90`). `ipad_ctl.py type` và `clear_text` tự nhận diện layout từ `/status` (`device_profile == "iphone_se"` hoặc `video_size == "608x1080"`).
  - Control Center SE 2: `mirror_btn = (0.40, 0.39)`, `mirror_row1 = (0.50, 0.495)` (ưu tiên hàng 2 để né LG TV hàng 1 `0.42` trên LAN công ty), `mirror_row2 = (0.50, 0.42)`, `dismiss_tap = (0.50, 0.85)` ×2 chạm.
- **Mạng lưới đa máy (`app/fleet.json`) & Media Inbox LAN (`:18766`) + USB AFC (`pymobiledevice3`):**
  - Quét toàn bộ dàn máy qua Tailscale: `python ipad_ctl.py fleet`.
  - Điều khiển bất kỳ node nào: `python ipad_ctl.py --node home-ipad ...` hoặc `--node work-iphone ...`.
  - Đẩy hàng loạt ảnh/video vào Camera Roll iPhone (kể cả đang bật Shadowrocket US VPN): `python ipad_ctl.py --node work-iphone push_media --clear <files...>` → 1 chạm Apple Shortcut **`Sync Media`** tải từ `http://<LAN_IP>:18766/media/manifest.json?pending=1` (0 cảnh báo HTTPS-First của Chrome). `app/media_inbox.py` hỗ trợ cả `pymobiledevice3` sync cũ lẫn async 6.x+.

## D. Nâng Cấp Onboarding 1-Shot v5.3 (16/12/2026 — 1 Lần Nối AirPlay, Log Real-Time)
- **3 lỗi gây rớt AirPlay nhiều lần khi cắm máy mới đã được vá dứt điểm:**
  1. **Deadlock BLE HID khi máy cũ bám GATT (`hid_subscribed: 2`):** `ble_hid_poc.py` có timeout `1.5s` cho `notify_value_async` + API `GET /diagnostics/bt` (`ipad_ctl.py bt_diag`) phát hiện xung đột Bluetooth trước khi chạy.
  2. **Không cần sửa `config.json` & restart Bridge khi đổi iPhone:** `POST /devices/upsert` (`ipad_ctl.py device_register`) + tự động khớp nóng `profile` / `abs_scale` theo `ipad_model` & `video_size` (`iPhone11,*` / iOS <= 18 → `abs_scale=1.0`, `iPhone12,8` SE → `iphone_se 1.0`, FaceID iOS 26+ → `0.93`) ngay trong RAM.
  3. **Watchdog đá `uxplay` sớm lúc mới nối màn hình khóa:** Nâng ngưỡng RTSP khởi tạo lên `25s` và tự gửi 1 nhịp `BLE wake` ở giây thứ `6s` ép máy đẩy keyframe H.264.
- **Lệnh Onboarding tự động 7 bước kèm log trạng thái (`app/onboard_workflow.py`):**
  ```powershell
  # 1. Pre-flight nhanh (~1s): kiểm USB Apple, xung đột BT, HID, AirPlay, link iCloud Shortcut
  python ipad_ctl.py --node work-iphone onboard --preflight-only

  # 2. Chạy trọn gói 7 bước (sau khi người dùng đã ghép BT + bật AssistiveTouch + nối PC-AutoPost 1 lần)
  python ipad_ctl.py --node work-iphone onboard --pin <PASSCODE> --platform tiktok

  # 3. Xem log trạng thái real-time / lịch sử & lưu link iCloud cài Shortcut 1 chạm (5 giây/máy)
  python ipad_ctl.py --node work-iphone onboard_status
  python ipad_ctl.py --node work-iphone shortcut_links --sync-media "https://www.icloud.com/shortcuts/..."
  ```
- **Bàn phím URL iOS 18 (`iphone_notch_ios18`):** Đã đo chuẩn trên iPhone XS Max (`iPhone11,6`, `500×1080`, `abs_scale=1.0`): `r1..r4 = 0.700 / 0.760 / 0.825 / 0.885`, trang `123` URL đặt `:` tại `(0.41, 0.825)`, `.` tại `(0.34, 0.885)`, `/` tại `(0.50, 0.885)` (không cần nhảy thoát `123` khi gõ IP).
- **Đồng bộ UI 1-Chạm (v5.4 — 0 cần gõ lệnh):** Mở App PC **Apple Remote** → bấm **`🚀 Cài Máy Mới`** (mở thẳng `http://127.0.0.1:18768/app#setup`) → nhập PIN nếu có → bấm **`🚀 Bắt Đầu Cài Tự Động`** (chạy nền qua `POST /hub/api/onboard_start`, tự cập nhật tiến độ 7 bước mỗi 1.5s, có nút **Dừng** `POST /hub/api/onboard_stop`). Toàn bộ log lưu tại `app/onboard_logs/*.json`, đồng bộ lên `device_setup.json` và hiển thị gọn trên cả PC (`:18768/app`) lẫn điện thoại (`:18766/app`).

## E. Nâng Cấp v5.5 — Tự Đổi Máy Khi Rút/Cắm Cáp & Khóa Bluetooth Riêng (16/12/2026)
- **Khóa BLE HID riêng từng máy (`ble_hid_poc.py`):**
  - Trích xuất trực tiếp BLE address từ `GattSubscribedClient.session.device_id` và lọc bỏ các phiên `CLOSED` còn sót.
  - Gửi báo cáo chuột/chạm **duy nhất** tới đúng chiếc iPhone đang chọn qua WinRT `notify_value_for_subscribed_client_async(value, client)` (timeout `1.5s`).
  - Máy cũ để Bluetooth ON cạnh bên **không bị bấm nhầm**, không kéo treo GATT và không còn báo xung đột `has_conflict` khi `ble_isolated == True`.
- **Tự động ngắt/đổi khi rút & cắm cáp USB (`app/backend.py`, `auto_usb_hotswap = true`):**
  - Đọc serial USB vật lý duy nhất (`extract_apple_usb_serials()`, lọc bỏ interface phụ `&MI_`) của từng iPhone.
  - **Rút cáp quá 3 giây:** tự chuyển chế độ `charging` để ngắt chiếu máy cũ, không bám phiên AirPlay treo.
  - **Cắm cáp máy khác quá 1 giây:** tự khớp `usb_serial` trong `saved_devices` → tự đổi `profile` / `abs_scale` + khóa `ble_addr` riêng + tự bật lại chế độ `remote` (nếu máy mới chưa lưu thì tự ghi nhớ `usb_serial` & `ble_addr` ngay khi có 1 máy duy nhất).
  - An toàn 100% với **iPad kết nối không dây** (không có lịch sử `usb_serial` sẽ không bao giờ bị ngắt nhầm).
- **Đổi nhanh không cần rút cáp:** chọn trực tiếp trong menu dropdown đầu App PC (`app/main.py`) hoặc bấm tên máy trong mục **`📡 Các Máy Đang Kết Nối`** trên Studio (`http://127.0.0.1:18768/app#setup`).
