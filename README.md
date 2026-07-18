# Hermes Agent — Zalo Plugin (v2.1)

Kết nối Zalo với Hermes Agent, hoạt động y hệt Telegram. Hai chế độ:

- **Bot API** (khuyên dùng) — chỉ cần một bot token, không OA, không
  OAuth, không webhook, không HTTPS. Setup ~5 phút.
- **Official Account** (legacy) — cho doanh nghiệp cần OA xác thực,
  thương hiệu riêng, ZNS. Xem mục "Chế độ OA" ở cuối.

---

# HƯỚNG DẪN CÀI ĐẶT (Bot API)

## Bước 1 — Tạo bot Zalo

1. Vào **https://bot.zaloplatforms.com**, đăng nhập bằng Zalo.
2. Tạo bot mới: đặt tên + avatar.
3. Lấy **bot token** dạng `số:chuỗi` (ví dụ `2265736918338940817:xFvc...`).
   Lưu lại — đây là thứ duy nhất cần từ phía Zalo.

## Bước 2 — Cài plugin lên server

Chép thư mục `zalo` vào thư mục plugin của Hermes:

```bash
mkdir -p ~/.hermes/plugins
cp -r zalo ~/.hermes/plugins/zalo

# Xác nhận đủ 3 file
ls ~/.hermes/plugins/zalo/
# Kỳ vọng: __init__.py  adapter.py  plugin.yaml
```

> **Quan trọng:** plugin phải có đủ 3 file này, tên `plugin.yaml`
> (chữ thường) và `__init__.py`. Thiếu `__init__.py` thì Hermes sẽ
> không nạp plugin.

## Bước 3 — Khai báo token

```bash
nano ~/.hermes/.env
```

Thêm dòng (dán token của bạn vào):

```env
ZALO_BOT_TOKEN=2265736918338940817:xFvc...
```

Tùy chọn — cho phép bất kỳ ai nhắn bot (nếu bỏ trống, chỉ user trong
`ZALO_ALLOWED_USERS` mới được trả lời):

```env
ZALO_ALLOW_ALL_USERS=true
# hoặc chỉ định danh sách user_id:
# ZALO_ALLOWED_USERS=3bbc4ac38a8163df3a90,<id_khac>
```

## Bước 4 — Bật plugin (opt-in)

Hermes không tự bật plugin — phải kích hoạt thủ công:

```bash
hermes plugins enable zalo
```

Khi được hỏi **"Allow this plugin to replace built-in tools?"** → chọn
**No** (plugin chỉ gửi/nhận tin, không cần quyền này).

## Bước 5 — Khởi động và kiểm tra

```bash
hermes gateway restart
sleep 3
hermes logs gateway -n 20 | grep -i zalo
```

Kỳ vọng thấy 3 dòng:

```
zalo-bot: authenticated as <tên bot> (id=...)
zalo-bot: long-polling started (getUpdates)
✓ zalo connected
```

## Bước 6 — Nhắn thử

Mở Zalo trên điện thoại, tìm bot vừa tạo, nhắn "Hi". Theo dõi:

```bash
hermes logs gateway -f | grep -iE "zalo|inbound"
```

Thấy `inbound message: platform=zalo ... msg='Hi'` rồi
`response ready: platform=zalo` là **thành công** — bot trả lời ngay
trên Zalo. Bấm `Ctrl+C` để thoát theo dõi.

---

# KHÔNG CẦN

- ❌ Official Account
- ❌ OAuth / access token / refresh token
- ❌ Webhook, domain, HTTPS, chứng chỉ SSL
- ❌ Mở port firewall / Nginx

Long-polling là kết nối **đi ra** (outbound) giống hệt Telegram, nên
server chỉ cần có internet là chạy.

---

# ĐẶC ĐIỂM & GIỚI HẠN (Bot API)

| Mục | Chi tiết |
|---|---|
| Cron / push chủ động | Gửi thẳng qua `sendMessage`, **không giới hạn cửa sổ 48h** như tin OA. Set `ZALO_HOME_CHAT_ID` để nhận báo cáo cron. |
| Độ dài tin | Tối đa 2000 ký tự, tin dài tự cắt. |
| Markdown | Zalo **không** render markdown — plugin đã dặn agent trả plain text. |
| Nhóm | Bot chỉ nhận tin khi được @mention trong nhóm. |
| Đổi endpoint | Nếu Zalo đổi URL Bot API, override bằng `ZALO_BOT_API_BASE` trong `.env` (mặc định `https://bot-api.zapps.me`), không cần sửa code. |
| Webhook mode | Mặc định long-polling. Muốn dùng webhook: set `ZALO_BOT_WEBHOOK_URL` (+ `ZALO_BOT_WEBHOOK_SECRET`) — cần HTTPS công khai. |

---

# XỬ LÝ SỰ CỐ (Bot API)

**Log không có dòng zalo nào sau restart**
→ Plugin chưa nạp. Kiểm tra: `hermes plugins list --plain | grep zalo`
phải ra `enabled`. Nếu không có, xem lại đủ 3 file (`__init__.py`,
`adapter.py`, `plugin.yaml`) trong `~/.hermes/plugins/zalo/`.

**`zalo-bot: getMe failed` hoặc lỗi kết nối**
→ Token sai, hoặc base URL sai. Test token trực tiếp:
```bash
TOKEN=$(grep '^ZALO_BOT_TOKEN=' ~/.hermes/.env | cut -d= -f2-)
curl -s -X POST "https://bot-api.zapps.me/bot${TOKEN}/getMe"
```
Ra `{"ok":true,...}` = token đúng. Nếu timeout/lỗi DNS → kiểm tra lại
URL Bot API trong trang bot.zaloplatforms.com, set `ZALO_BOT_API_BASE`.

**Bot nhận tin nhưng không trả lời / nhắn mà log không có `inbound`**
→ Filter chặn người lạ. Thêm `ZALO_ALLOW_ALL_USERS=true` vào `.env`
rồi `hermes gateway restart`.

**Kiểm tra tin có tới bot không (bỏ qua Hermes)**
```bash
# Dừng Hermes để không tranh update, rồi nhắn 1 tin mới, rồi chạy:
systemctl --user stop hermes-gateway
TOKEN=$(grep '^ZALO_BOT_TOKEN=' ~/.hermes/.env | cut -d= -f2-)
curl -s -X POST "https://bot-api.zapps.me/bot${TOKEN}/getUpdates" \
  -H "Content-Type: application/json" -d '{"timeout":30}'
systemctl --user start hermes-gateway   # nhớ bật lại
```
Ra JSON có `"message"` + text bạn nhắn = tin tới bot OK.
Ra `408 Request timeout` dù đã nhắn = tin chưa tới (kiểm tra đúng bot chưa).

---

# GHI CHÚ KỸ THUẬT (cho người bảo trì)

Zalo Bot API **khác Telegram** ở 2 điểm mà plugin đã xử lý sẵn:
1. `getUpdates` trả HTTP **408 "Request timeout"** khi hàng đợi rỗng
   (không trả mảng rỗng) — plugin coi đây là bình thường.
2. Response `result` là **một object đơn** có `event_name`, **không phải
   mảng và không có `update_id`** — Zalo tự quản lý hàng đợi phía server,
   plugin không dùng cơ chế offset.

Plugin nằm ở `~/.hermes/plugins/zalo/` — an toàn qua các lần nâng cấp
Hermes (khác với đặt trong site-packages).

---

# CHẾ ĐỘ OFFICIAL ACCOUNT (legacy)

Tự kích hoạt khi **không có** `ZALO_BOT_TOKEN` nhưng có đủ OA creds
(`ZALO_APP_ID`, `ZALO_APP_SECRET`, `ZALO_REFRESH_TOKEN`). Dùng khi cần
bot chạy trên OA doanh nghiệp đã xác thực. Các mục 1→8 dưới đây chỉ áp
dụng cho chế độ này.

## 1. Cài plugin

```bash
mkdir -p ~/.hermes/plugins
cp -r zalo ~/.hermes/plugins/zalo
```

Cấu trúc: `~/.hermes/plugins/zalo/{plugin.yaml, adapter.py, __init__.py}`

## 2. Chuẩn bị phía Zalo (developers.zalo.me)

1. **Tạo app**: developers.zalo.me → Tạo ứng dụng mới → liên kết với Zalo OA
   của bạn (OA phải đã xác thực để dùng API gửi tin).
2. **Lấy App ID + App Secret**: trang Cài đặt của app.
3. **Lấy refresh token lần đầu** (OAuth v4):
   - Vào app → Official Account API → cấp quyền cho OA, hoặc dùng
     trang "Công cụ lấy Access Token" trong dev console.
   - Lưu lại `refresh_token` (access token chỉ sống ~25h, refresh token
     ~3 tháng và bị **rotate mỗi lần dùng** — plugin tự lưu token mới
     vào `~/.hermes/zalo/tokens.json`, bạn chỉ cần cung cấp lần đầu).
4. **Cấu hình Webhook**: app → Webhook → URL:
   `https://your-domain.com/zalo/webhook`
   - Đăng ký sự kiện: `user_send_text` (+ image/file nếu muốn).
   - Zalo **bắt buộc HTTPS** — xem bước 4.

## 3. Env vars

```bash
nano ~/.hermes/.env
```

```env
ZALO_APP_ID=your_app_id
ZALO_APP_SECRET=your_app_secret
ZALO_REFRESH_TOKEN=your_initial_refresh_token
# Tùy chọn:
ZALO_WEBHOOK_PORT=8647
ZALO_WEBHOOK_PATH=/zalo/webhook
ZALO_HOME_CHAT_ID=          # user_id nhận cron report
ZALO_ALLOWED_USERS=         # danh sách user_id, phân cách dấu phẩy
ZALO_ALLOW_ALL_USERS=false  # true = ai nhắn OA cũng chat được với agent
```

## 4. HTTPS reverse proxy (Nginx + Let's Encrypt)

```bash
sudo apt install -y nginx certbot python3-certbot-nginx
sudo nano /etc/nginx/sites-available/zalo-webhook
```

```nginx
server {
    server_name your-domain.com;
    location /zalo/webhook {
        proxy_pass http://127.0.0.1:8647/zalo/webhook;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
    }
}
```

```bash
sudo ln -s /etc/nginx/sites-available/zalo-webhook /etc/nginx/sites-enabled/
sudo certbot --nginx -d your-domain.com
sudo nginx -t && sudo systemctl reload nginx
```

**Oracle Cloud**: mở port 443 trong Security List của VCN (Ingress Rule
0.0.0.0/0 → TCP 443) **và** `sudo ufw allow 443/tcp`. Port 8647 KHÔNG
cần mở ra ngoài — chỉ Nginx nội bộ gọi vào.

## 5. Chạy & kiểm tra

```bash
hermes gateway restart
hermes logs gateway -n 50        # tìm dòng "zalo: webhook listening"
hermes status                     # zalo hiện với tag (plugin)
```

Nhắn tin vào OA từ điện thoại → agent phải trả lời. Trong chat gõ
`/platform list` để xem trạng thái adapter.

## 6. ZNS fallback — push chủ động kiểu Telegram

Mặc định, tin CS (miễn phí) chỉ gửi được trong 48h sau tin nhắn cuối của
user. Bật ZNS fallback để cron/push chủ động hoạt động như Telegram:
adapter thử CS trước (miễn phí), nếu fail thì tự chuyển sang ZNS (trả phí,
~200–350đ/tin tùy loại template).

### 6.1. Chuẩn bị phía Zalo

1. **Đăng ký ZNS**: OA phải là loại doanh nghiệp đã xác thực, liên kết
   với tài khoản Zalo Cloud (ZCA) có nạp tiền.
2. **Tạo template**: dev console → ZNS → Tạo template dạng
   "Tùy chỉnh"/"Thông báo" với **một tham số text**, ví dụ nội dung:
   `Hermes Agent: {{message}}`
   → chờ Zalo duyệt (1–2 ngày làm việc). Ghi lại `template_id` và giới
   hạn độ dài tham số được duyệt.
3. ZNS gửi theo **số điện thoại** (định dạng `84xxxxxxxxx`), không phải
   user_id — nên cần map user_id → phone.

### 6.2. Env vars

```env
ZALO_ZNS_FALLBACK=true
ZALO_ZNS_TEMPLATE_ID=123456
ZALO_ZNS_PARAM_KEY=message        # tên tham số trong template
ZALO_ZNS_PARAM_MAX_LEN=200        # theo giới hạn template được duyệt
ZALO_ZNS_DEFAULT_PHONE=84901234567  # số của bạn — nhận cron report
# Map user_id -> phone: JSON inline hoặc đường dẫn file JSON
ZALO_ZNS_PHONE_MAP={"841234567890123456":"84901234567"}
# hoặc: ZALO_ZNS_PHONE_MAP=/home/ubuntu/.hermes/zalo/phones.json
```

### 6.3. Luồng hoạt động

```
send(user_id, text)
  ├─ CS API (miễn phí) ──── OK trong 48h ──→ xong
  └─ fail (hết cửa sổ 48h)
       ├─ ZNS chưa bật/chưa có phone ──→ trả lỗi CS gốc
       └─ ZNS bật + có phone ──→ gửi template (cắt còn PARAM_MAX_LEN ký tự)
```

Áp dụng cho cả `send()` trong gateway lẫn `_standalone_send` của cron —
nghĩa là `hermes cron` giao báo cáo qua Zalo hoạt động y như Telegram,
chỉ khác là tin ngoài 48h bị gói vào template và tính phí.

**Lưu ý ZNS**: nội dung bị Zalo kiểm duyệt theo template — không gửi
được văn bản dài tùy ý như Telegram; tin dài bị cắt còn
`PARAM_MAX_LEN` ký tự. Với báo cáo cron dài, nên để agent tóm tắt
ngắn (hướng dẫn trong cron prompt: "tóm tắt dưới 200 ký tự").

## 7. Giới hạn cần biết

| Giới hạn | Chi tiết |
|---|---|
| Cửa sổ 48h | API CS (miễn phí) chỉ gửi được trong 48h sau tin nhắn cuối của user. Cron push tới user "nguội" sẽ fail — muốn push chủ động phải dùng ZNS trả phí (chưa hỗ trợ). |
| 2000 ký tự | Tin dài hơn sẽ được gateway tự cắt (max_message_length=2000). |
| Không markdown | Zalo không render markdown — platform_hint đã dặn agent trả plain text. |
| Refresh token single-use | KHÔNG xóa `~/.hermes/zalo/tokens.json`. Nếu mất, phải lấy refresh token mới từ dev console. |
| Media inbound | Ảnh/file gửi vào được chuyển thành text note kèm URL để agent tự fetch. |

## 8. Troubleshooting

- **Webhook không nhận sự kiện**: kiểm tra `curl https://your-domain.com/zalo/webhook` trả `ok` (GET); xem lại đăng ký event trong dev console.
- **403 bad signature**: App Secret sai, hoặc Nginx làm thay đổi body. Tạm tắt bằng `ZALO_VERIFY_SIGNATURE=false` để cô lập lỗi (bật lại sau).
- **Send fail "zalo error -216"**: token hỏng và refresh cũng fail → lấy refresh token mới, xóa `tokens.json`, cập nhật `ZALO_REFRESH_TOKEN`, restart.
- **Cron không gửi được**: kiểm tra `ZALO_HOME_CHAT_ID` và user đó có nhắn OA trong 48h chưa.
- **Circuit breaker paused**: `/platform resume zalo` trong chat.
