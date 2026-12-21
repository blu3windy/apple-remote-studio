# Apple Remote Studio v6.1 (macOS + Windows)

Công cụ điều khiển iPhone / iPad **không cần jailbreak, không cần Xcode/WDA**, tích hợp **Remote Studio Web App** (PC/Mac Command Center + iPhone Home Screen PWA), **OCR cục bộ siêu nhanh** (Apple Vision / Windows WinRT), **Media Inbox 1 chạm**, **Tailscale Direct API** và **Tự động cập nhật 1 chạm từ GitHub**.

---

## ⬇️ TẢI NGAY BỘ CÀI ĐẶT CHÍNH THỨC (v6.1.2 — Bấm là tải luôn!)

| Máy bạn đang dùng | Bấm nút để tải trực tiếp (không cần mở Assets) | Cách mở |
|---|---|---|
| **🍎 macOS** *(MacBook / iMac / Mac mini — M1/M2/M3/M4 & Intel)* | [![Tải cho macOS](https://img.shields.io/badge/🍎_TẢI_BẢN_MAC_(.DMG)-163_MB-0A84FF?style=for-the-badge)](https://github.com/blu3windy/apple-remote-studio/releases/download/v6.1.2/Apple-Remote-Studio-6.1.2.dmg)<br>**[👉 Bấm tải Apple-Remote-Studio-6.1.2.dmg](https://github.com/blu3windy/apple-remote-studio/releases/download/v6.1.2/Apple-Remote-Studio-6.1.2.dmg)** | Mở `.dmg` → kéo **Apple Remote.app** vào **Applications** |
| **🪟 Windows PC** *(Windows 10 / 11)* | [![Tải cho Windows](https://img.shields.io/badge/🪟_TẢI_BẢN_WINDOWS_(.ZIP)-323_KB-16A34A?style=for-the-badge)](https://github.com/blu3windy/apple-remote-studio/releases/download/v6.1.2/Apple-Remote-Studio-6.1.2-Windows.zip)<br>**[👉 Bấm tải Apple-Remote-Studio-6.1.2-Windows.zip](https://github.com/blu3windy/apple-remote-studio/releases/download/v6.1.2/Apple-Remote-Studio-6.1.2-Windows.zip)** | Giải nén → chạy `pip install -r requirements-windows.txt` → mở **`iPad-Remote.bat`** |

> 💡 **Cài đúng 1 lần duy nhất:** Về sau có phiên bản mới chỉ cần bấm nút **`⬆️ Update`** góc trên bên phải App là tự cập nhật trong 3 giây (hoặc xem tất cả các bản tại [Releases](https://github.com/blu3windy/apple-remote-studio/releases/latest)).

---

## 1. Yêu cầu hệ thống (System Requirements)

### Trên macOS (Khuyên dùng bản `.dmg` cài 1 lần)
- **Hệ điều hành:** macOS 11+ (cả chip **Apple Silicon M1/M2/M3/M4** lẫn **Intel x86_64**).
- **Chế độ `iPhone Mirroring (0đ)` (Khuyên dùng):**
  - **macOS 15.0 Sequoia trở lên** trên Mac **Apple Silicon** hoặc **Intel có chip Apple T2** (MacBook Pro 2018–2020, iMac Pro, Mac mini 2018...).
  - **iPhone chạy iOS 18+**, đăng nhập cùng Apple ID với máy Mac, bật Wi-Fi + Bluetooth, và **khóa màn hình iPhone** khi điều khiển.
- **Chế độ `USB ESP32-S3` / `Điều Khiển Từ Xa`:** Chạy được trên mọi máy macOS 11+ (không cần chung Apple ID).
- **Không cần cài thêm gì:** File `.dmg` đã đóng gói sẵn **Python 3.12 (x86_64 + arm64)**, **FFmpeg / FFprobe**, **Pillow**, **PySerial** và **PyObjC** (Apple Vision / Quartz / Cocoa).

### Trên Windows 10 / 11
- **Hệ điều hành:** Windows 10 (1903+) hoặc Windows 11.
- **Python:** Python 3.10 – 3.12 (`python.org`, tích chọn *Add Python to PATH*).
- **Phần cứng:** Card Bluetooth hỗ trợ **BLE Peripheral (Bluetooth 4.0+ LE)** để giả lập chuột/bàn phím Bluetooth cho iPhone/iPad (0 đồng).
- **Tùy chọn:** **FFmpeg** (trong PATH, dùng để kiểm chuẩn & tự chuyển video iOS-Safe) và **UxPlay** (để nhận màn hình AirPlay).

---

## 2. Cài đặt 1 lần dùng mãi mãi

### A. Trên macOS (`.dmg` Universal — Kéo thả 30 giây)
1. Vào mục **[Releases](../../releases/latest)** → tải file **`Apple-Remote-Studio-6.1.2.dmg`**.
2. Mở file `.dmg` → kéo **`Apple Remote.app`** thả vào thư mục **`Applications`**.
3. Lần đầu mở App: vào **Applications → Chuột phải `Apple Remote` → Open** *(nếu macOS chặn nhà phát triển chưa ký, mở System Settings → Privacy & Security → bấm **Open Anyway**)*.
4. Trình duyệt tự mở **`http://127.0.0.1:18765/app#setup`**:
   - Bấm nút **🔓 Mở & Bật Accessibility (Trợ năng)** và **🎥 Mở & Bật Screen Recording (Ghi màn hình)**.
   - Gạt **ON** cho **Apple Remote** (nếu macOS hiện thêm dòng **`python3`** thì gạt **ON** luôn).
   - Quay lại web bấm nút xanh **`🔄 Áp Dụng & Kiểm Tra Quyền`** → App tự khởi động lại trong 2 giây và báo **`✅ Đủ quyền — Sẵn sàng`**.
5. **Cập nhật về sau:** Bấm nút **`⬆️ Update`** ở góc trên cùng bên phải App — App tự tải code mới nhất từ GitHub và khởi động lại, **giữ nguyên 100% dữ liệu & cài đặt**.

### B. Trên Windows (`.zip` hoặc `git clone`)
1. Vào mục **[Releases](../../releases/latest)** → tải **`Apple-Remote-Studio-6.1.2-Windows.zip`** và giải nén (hoặc `git clone https://github.com/blu3windy/apple-remote-studio.git`).
2. Cài thư viện 1 lần duy nhất:
   ```powershell
   pip install -r requirements-windows.txt
   ```
3. Chạy App: bấm đúp **`iPad-Remote.bat`** (hoặc chạy dòng lệnh):
   ```powershell
   python -X utf8 app\main.py --mode bridge
   ```
4. Hỗ trợ sẵn **Per-Client BLE HID Isolation** (khóa Bluetooth riêng từng iPhone, đổi máy không cần tắt Bluetooth máy cũ) và **Zero-Touch USB Hot-Swap** (rút cáp >3s tự ngắt, cắm cáp máy mới >1s tự nhận).

---

## 3. Hướng dẫn sử dụng nhanh

### Giao diện Web Studio (Không cần gõ lệnh)
- **Trên máy tính (Mac / PC):** `http://127.0.0.1:18765/app`
  - **Tab `📱 Cài Máy Mới`:** Kiểm tra quyền macOS, đổi chế độ điều khiển (`iPhone Mirroring` / `ESP32-S3` / `Remote Client`), bấm test Home iPhone, quản lý dàn máy (Fleet) & cài đặt máy mới.
  - **Tab `📦 Đăng Bài`:** Tạo bài đăng (Video MP4, Cover 3:4, Caption, Hashtags), kiểm tra chuẩn iOS-Safe, gửi sang điện thoại 1 chạm & dựng Draft.
  - **Tab `📈 Kênh & Bio`:** Quản lý danh sách kênh IG/TikTok, kiểm tra link Bio sống/chết và lưu chỉ số Traffic.
- **Trên iPhone / iPad (Home Screen Mini App):** Mở Safari trên iPhone truy cập **`http://<IP-LAN-may-tinh>:18766/app`** → bấm **Chia sẻ → Thêm vào Màn hình chính** để lấy Media, copy Caption UTF-8/Emoji, kiểm tra IP Mỹ và tick Checklist ngay trên điện thoại.
- **Điều khiển từ xa qua Tailscale:** Nếu máy Mac/PC cài Tailscale, API tự bind trực tiếp tại **`http://<Tailscale-IP>:18765`** (không cần mở port router hay SSH tunnel).

### Điều khiển bằng dòng lệnh (`ipad_ctl.py`) & HTTP API (cho AI Agent / Script)
```bash
# Kiểm tra trạng thái & quyền máy
python ipad_ctl.py --url http://127.0.0.1:18765 status

# Chụp màn hình & chạy OCR cục bộ (Apple Vision / WinRT)
python ipad_ctl.py --url http://127.0.0.1:18765 shot out.png
python ipad_ctl.py --url http://127.0.0.1:18765 ocr
```

Một số HTTP API quan trọng trên cổng `:18765`:
- `GET /status` — trạng thái thiết bị, quyền macOS, IP Tailscale, độ phân giải.
- `GET /screenshot?fmt=jpg&q=80` — chụp màn hình trực tiếp từ RAM (`quartz_mem` ~110ms trên Mac, `PrintWindow` trên Win).
- `GET /ocr?fresh=1` — chạy OCR cục bộ (tiếng Việt + tiếng Anh) trả tọa độ chuẩn hóa `[0..1]`.
- `POST /open_app` — `{"name": "Facebook", "observe": true}` mở app trên iPhone qua Spotlight (macOS).
- `POST /tap`, `POST /tap_text`, `POST /swipe`, `POST /scroll`, `POST /home` — hỗ trợ cờ `"observe": true` để tự chờ dừng quán tính (pixel-diff) + trả luôn kết quả OCR trong 1 request.
- `POST /hid_type` — gõ phím cứng ANSI (cho Spotlight/URL) hoặc dán UTF-8/Emoji qua clipboard (`"method": "auto" | "keys" | "clipboard"`).
- `POST /guard/ensure_awake` — tự phát hiện & bấm *"Kết nối"* / *"Tiếp tục"* khi `iPhone Mirroring` tạm dừng.
- `POST /clipboard`, `POST /media/upload`, `GET /media/status` — đồng bộ Clipboard UTF-8 và gửi file ảnh/video vào Photos.

---

## 4. Cấu trúc mã nguồn (Source Code)

```text
apple-remote-studio/
├── app/
│   ├── ai_server.py            # HTTP API Server (:18765) + Studio Hub + Media Inbox (:18766)
│   ├── studio_hub.py           # Backend Web App (Queue, Preflight, Fleet, Bio check, PWA)
│   ├── studio_app.html         # Giao diện PC/Mac Studio + iPhone Home-Screen PWA
│   ├── macos_mirroring.py      # Driver macOS iPhone Mirroring (quartz_mem, scroll-wheel, ANSI keys, Aqua pasteboard)
│   ├── macos_backend.py        # MacRemoteEngine (full HTTP API parity + pixel-diff settle + awake watchdog)
│   ├── macos_headless.py       # Entrypoint nền cho Apple Remote.app
│   ├── backend.py              # Windows RemoteEngine (BLE HID + AirPlay UxPlay + USB Hot-Swap)
│   ├── ocr_engine.py           # Apple Vision OCR (macOS) + WinRT OCR (Windows) + Toggle detector
│   ├── safety_guards.py        # Chống bấm nhầm nút nguy hiểm, popup hệ thống, kiểm khung Preview 9:16 & vùng US
│   ├── onboard_workflow.py     # Quy trình kiểm tra & cài đặt thiết bị song ngữ Việt/Anh
│   ├── ig_workflow.py          # Quy trình chuẩn hóa & dựng Draft Instagram Reels
│   ├── tiktok_workflow.py      # Quy trình kiểm môi trường US & dựng Draft TikTok
│   ├── video_preflight.py      # Kiểm tra & chuyển mã video chuẩn iOS-Safe (FFmpeg)
│   ├── esp32_hid.py            # Driver giao tiếp mạch USB Bluetooth ESP32-S3
│   ├── updater.py              # 1-Click GitHub Auto-Updater (Releases + main tarball OTA)
│   └── test_*.py               # Bộ 56 unit tests + Privacy Audit guard
├── macos/
│   ├── build_dmg.sh            # Script tự build Universal .dmg (Intel x86_64 + Apple Silicon arm64)
│   ├── launcher.sh             # Launcher tích hợp trong Apple Remote.app
│   ├── DOC-TRUOC-KHI-MO.txt    # Hướng dẫn nhanh đi kèm trong file .dmg
│   └── install_from_git.command
├── firmware/
│   └── esp32_s3_hid/           # Firmware Arduino cho mạch USB BLE HID ESP32-S3 (~120k)
├── docs/
│   ├── IPHONE_IOS26_PLAYBOOK.md
│   └── MEDIA_SYNC_GUIDE.md
├── ipad_ctl.py                 # CLI điều khiển từ xa qua LAN / Tailscale
├── iPad-Remote.bat             # Launcher Windows 1 chạm
├── requirements-macos.txt
└── requirements-windows.txt
```

---

## 5. Tự build file `.dmg` từ mã nguồn (trên máy Mac)

```bash
git clone https://github.com/blu3windy/apple-remote-studio.git
cd apple-remote-studio
chmod +x macos/build_dmg.sh
bash macos/build_dmg.sh
# File đầu ra: dist/macos/Apple-Remote-Studio-<version>.dmg (Universal x86_64 + arm64)
```

---

## 6. Dữ liệu riêng & Bảo mật

Mọi cấu hình cá nhân, danh sách máy và tài khoản kênh **luôn lưu cục bộ** và bị `.gitignore` chặn đẩy lên Git:
- **Windows:** `app/config.json`, `app/fleet.json`, `app/account_registry.json`, `app/device_setup.json`, `app/post_packs/`.
- **macOS (`.app`):** `~/Library/Application Support/Apple Remote Studio/data/`.
- Mã nguồn đi kèm test tự động `test_zero_private_project_leaks` để đảm bảo repo public không bao giờ lọt thông tin cá nhân.
