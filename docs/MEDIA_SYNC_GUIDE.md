# Apple Remote Mesh v2 — Hướng dẫn Mạng lưới & Đẩy Ảnh/Video vào iPhone (kể cả bật VPN)

## 1. Kiến trúc Mạng lưới điện thoại (Phone Mesh)
Mỗi máy PC Windows (cắm 1 iPhone hoặc 1 iPad qua Bluetooth + Wi-Fi LAN) chạy đúng 1 bản `Apple Remote` ở chế độ **`Bridge`**. Toàn bộ các node nối với nhau qua **Tailscale**, khai báo trong `app/fleet.json` (tự tạo từ `app/fleet.example.json`):

```json
[
  { "id": "home-ipad",   "name": "iPad · Home PC",      "bridge_url": "http://100.64.0.10:18765", "profile": "ipad" },
  { "id": "work-iphone", "name": "iPhone · Office PC",  "bridge_url": "http://100.64.0.11:18768", "profile": "iphone" }
]
```

- **Trên giao diện App (`app/main.py`):** Bấm nút **`🕸 Mesh`** trên thanh tiêu đề để xem tường nhiều màn hình live cùng lúc (giữ nguyên Bridge cục bộ đang chạy không bị ngắt), bấm vào bất kỳ máy nào để phóng to điều khiển, hoặc dùng tab **`Mạng lưới`** để thêm/xóa máy, `Mirror All`, `Sạc All`, `📤 Đẩy media`.
- **Trên CLI (`ipad_ctl.py`):**
  ```powershell
  python ipad_ctl.py fleet
  python ipad_ctl.py --node work-iphone status
  python ipad_ctl.py --node home-ipad screenshot --grid
  python ipad_ctl.py fleet-add iphone-vpn2 http://100.x.x.x:18765 --name "iPhone VPN #2" --profile iphone
  ```

---

## 2. Đẩy ảnh / video nguyên gốc vào Camera Roll iPhone (2 chế độ: LAN Shortcut & USB xuyên VPN)

### Bước 1 — Đẩy file từ bất kỳ PC nào lên Media Inbox của Bridge (không cần SSH/SCP)
- **Từ App GUI:** Bấm **`📤 Đẩy media`** (hoặc `📤 Chọn file đẩy LAN` / `🔌 Đẩy USB` trong tab `Mạng lưới`).
- **Từ CLI / AI:**
  ```powershell
  # Đẩy cả lô 11 ảnh/video lên đúng con iPhone đích qua HTTP Tailscale (0 cần SSH):
  python ipad_ctl.py --node work-iphone push_media --clear C:\pack\01.jpg C:\pack\02.jpg C:\pack\reel.mp4

  # Xem danh sách hàng đợi & link manifest cho Shortcut:
  python ipad_ctl.py --node work-iphone media_status
  ```

### Bước 2A — Cách ưu tiên (LAN + VPN Bypass LAN): Tạo 1 lần Apple Shortcut `Sync Media` (4 khối)
Mở app **Shortcuts** trên iPhone/iPad → bấm `+` → đặt tên **`Sync Media`** → ghim ra Home Screen *(1 chạm kéo sạch cả lô 10–20 ảnh/video vào thẳng Photos, 0 cảnh báo HTTPS-First của Chrome!)*:

1. **Get Contents of URL** → `http://<LAN_IP_BRIDGE>:18766/media/manifest.json?pending=1`
   *(hoặc mở `http://<LAN_IP_BRIDGE>:18766/media/shortcut` trên iPhone để copy sẵn đúng IP!)*
2. **Get Dictionary Value** → Key: `urls`
3. **Repeat with Each** *(bên trong vòng lặp)*:
   - **Get Contents of URL** → `Repeat Item`
   - **Save to Photo Album** → `Recents`
4. **Get Contents of URL** → `http://<LAN_IP_BRIDGE>:18766/media/ack` *(báo ngược về PC biết đã lưu đủ vào Photos!)*

> **Lưu ý khi iPhone bật VPN nuôi IG:** Bật **Allow Local Network / Bypass LAN** (`192.168.0.0/16`) trong app VPN (sing-box, Shadowrocket, Potatso…) để IG vẫn 100% IP Mỹ còn AirPlay + Shortcut `Sync Media` chạy tốc độ mạng nội bộ siêu nhanh.

### Bước 2B — Cách dự phòng xuyên MỌI VPN 100% qua dây cáp USB (không cần Wi-Fi/LAN)
Nếu con iPhone dùng app VPN không cho bypass LAN:
1. Cài 1 lần `pip install pymobiledevice3` trên PC Bridge đang cắm cáp USB với iPhone, và cài app **VLC** (hoặc **Chrome**) trên iPhone.
2. Đẩy file thẳng qua dây cáp USB:
   ```powershell
   python ipad_ctl.py --node work-iphone push_media --usb C:\pack\01.jpg C:\pack\reel.mp4
   ```
   File sẽ ghi thẳng vào `On My iPhone → VLC → AppleRemoteInbox` qua dây USB (miễn nhiễm 100% với VPN).
3. Trên iPhone tạo 1 lần Shortcut **`Import USB`** (3 khối):
   - **Get Contents of Folder** → chọn `On My iPhone / VLC / AppleRemoteInbox`
   - **Save to Photo Album** → `Recents`
   - **Delete Files** *(Delete Immediately = ON)* → dọn sạch thư mục tạm.
