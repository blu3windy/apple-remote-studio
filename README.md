# Apple Remote Studio v6.0 (Windows + macOS `.dmg`)

Công cụ điều khiển iPhone / iPad **không cần jailbreak**, kèm **Remote Studio** (PC App + iPhone Home Screen PWA), **OCR cục bộ siêu nhanh** (Windows WinRT / macOS Apple Vision), **Media Inbox 1 chạm** và **Tự động cập nhật 1 chạm từ GitHub**.

---

## 1. Cài đặt trên macOS (`.dmg` kéo thả)

1. Vào mục **[Releases](../../releases)** → tải file **`AppleRemote-macOS-arm64.dmg`** (chip Apple Silicon M1/M2/M3/M4) hoặc **`AppleRemote-macOS-x64.dmg`** (Mac Intel).
2. Mở file `.dmg` → kéo **`Apple Remote.app`** vào thư mục **`Applications`**.
3. Lần đầu mở app (nếu macOS hỏi): chuột phải **`Apple Remote.app` → Open** *(hoặc System Settings → Privacy & Security → Open Anyway)*.
4. Bấm nút **🔓 Bật Accessibility** & **🎥 Bật Screen Recording** ngay trong App để cấp quyền 1 lần duy nhất.
5. **Cập nhật bản mới tự động:** Bấm nút **`⬆️ Update`** ngay góc trên App (hoặc trên Studio web `http://127.0.0.1:18765/app`) — không cần gõ lệnh Terminal.

### 3 Chế độ sạch trên macOS (Trust cao, KHÔNG dùng WebDriverAgent/Xcode)
- **📱 iPhone Mirroring (0 đồng, mặc định):** Dùng tính năng iPhone Mirroring chính chủ trên macOS 15+, kết hợp thuật toán **Humanized Pointer** (đường di chuột cong tự nhiên + độ lệch vi mô + nhịp nghỉ giống người thật) + **Apple Vision OCR**. *(Yêu cầu Mac & iPhone chung Apple ID).*
- **🔌 USB ESP32-S3 (Nuôi dàn nhiều iPhone khác Apple ID):** Cắm mạch USB **ESP32-S3** (~120k) nạp sẵn firmware tại [`firmware/esp32_s3_hid/esp32_s3_hid.ino`](firmware/esp32_s3_hid/esp32_s3_hid.ino) → điều khiển mọi iPhone qua chuột Bluetooth phần cứng y hệt Windows (không cần chung Apple ID, không bật Developer Mode).
- **🌐 Điều khiển từ xa (Remote Client):** Ngồi trên Mac điều khiển dàn iPhone/iPad cắm ở PC Windows khác qua Tailscale/LAN.

---

## 2. Cài đặt trên Windows (BLE HID 0 đồng + Tự đổi khi rút/cắm cáp)

- Hỗ trợ đầy đủ **Per-Client BLE HID Isolation** (khóa Bluetooth riêng từng iPhone — đổi máy không cần tắt Bluetooth máy cũ) và **Zero-Touch USB Hot-Swap** (rút cáp >3s tự ngắt chiếu máy cũ, cắm cáp máy khác >1s tự nhận cấu hình & bật Remote).

```powershell
pip install -r requirements-windows.txt
python -X utf8 app\main.py --mode bridge
```

---

## 3. Tự build file `.dmg` ngay trên máy Mac (tùy chọn)

```bash
pip3 install -r requirements-macos.txt pyinstaller
chmod +x macos/build_dmg.sh
./macos/build_dmg.sh
# File đầu ra: dist/macos/AppleRemote-macOS-arm64.dmg
```

Hoặc bấm đúp file **`macos/install_from_git.command`** để tự cài + tự `git pull` mỗi lần mở App.

---

## 4. Cấu hình kênh riêng (không commit lên Git)

Mọi thông tin cá nhân & kênh của bạn đều được lưu cục bộ (và bị `.gitignore` chặn đẩy lên Git):
- `app/config.json` (tạo từ `app/config.bridge.example.json`)
- `app/fleet.json` (tạo từ `app/fleet.example.json`)
- `app/account_registry.json`, `app/channel_profiles.json`, `app/device_setup.json`
- Trên bản macOS `.app` đóng gói sẵn, dữ liệu người dùng tự lưu sạch tại `~/Library/Application Support/AppleRemoteStudio/`.
