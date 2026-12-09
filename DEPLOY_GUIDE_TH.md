# คู่มือ: เอา OpenNVR (Barcode Capture) ขึ้น Git และติดตั้งเครื่องใหม่

เอกสารนี้ใช้กับ Windows 10/11 โดยรันคำสั่งใน **PowerShell** ที่โฟลเดอร์โปรเจกต์
(เช่น `D:\OpenNVR\open-nvr`) ถ้าใช้ CMD จะเขียนไว้กำกับในแต่ละคำสั่ง

## สิ่งที่โปรเจกต์นี้แก้จาก OpenNVR ต้นฉบับ

| ส่วน | ไฟล์ |
|---|---|
| App อ่านบาร์โค้ด (stream / snapshot / recordings, สแกนวิดีโอย้อนหลัง) | `examples/barcode-capture/` |
| สคริปต์ทดสอบอ่านบาร์โค้ดจากกล้อง | `tools/barcode_test/` |
| ค้นหาบาร์โค้ดในหน้า Search, endpoint `POST /internal/app/visits` | `server/routers/app_platform.py`, `server/services/search_*.py`, `server/services/descriptor_store.py` |
| MFA เป็นแบบไม่บังคับ และข้าม MFA ได้ตอนตั้งค่าครั้งแรก | `server/routers/auth.py`, `server/services/mfa_policy.py`, `app/src/views/FirstTimeSetup.tsx` |
| โลโก้ และสีกรอบบาร์โค้ดตามสถานะ | `app/src/components/Logo.tsx`, `app/src/components/VideoPlayer/DetectionOverlay.tsx` |
| สคริปต์ build ใหม่ | `rebuild.cmd`, `rebuild.ps1` |

เพราะ core ถูกแก้ **เครื่องใหม่ต้อง build core เอง** (`rebuild.cmd core`) ใช้ image ทางการอย่างเดียวไม่ได้

**ไม่อยู่ใน Git** (ตั้งใจไม่ใส่):
- `.env`: มีรหัสผ่านและ key ทั้งหมด เครื่องใหม่สร้างของตัวเอง
- `recordings/`: วิดีโอที่บันทึก
- ฐานข้อมูล: ผู้ใช้ กล้อง ค่าของ App และ event
- `tools/barcode_test/captures/`: รูปทดสอบ

---

## ส่วนที่ 1: เอาขึ้น Git (ทำที่เครื่องนี้ครั้งเดียว)

### 1.1 สร้าง repository เปล่า
บน GitHub หรือ GitLab ให้สร้าง repo ใหม่ ตั้งเป็น **Private** และ**ไม่ต้อง**ติ๊ก README หรือ .gitignore
แล้วคัดลอก URL ไว้ เช่น `https://github.com/<บริษัท>/opennvr-barcode.git`

> โฟลเดอร์นี้ clone มาจาก `github.com/open-nvr/open-nvr` ซึ่งเราไม่มีสิทธิ์ push จึงต้องมี repo ของตัวเอง

### 1.2 ตรวจว่าไม่มีไฟล์ลับหลุดเข้าไป
```powershell
cd D:\OpenNVR\open-nvr
git status --short
```
ในรายการต้อง**ไม่มี** `.env`, `.env.bak`, `recordings/` และ `captures/`

### 1.3 Commit
```powershell
git add -A
git commit -m "Barcode capture app, barcode search, optional MFA, local build scripts"
```

### 1.4 ชี้ไปที่ repo ของเรา แล้ว push
```powershell
git remote rename origin upstream
git remote add origin https://github.com/<บริษัท>/opennvr-barcode.git
git push -u origin main
```
`upstream` ยังชี้ไปที่ OpenNVR ต้นฉบับ ไว้ดึงอัปเดตในอนาคต (ดูส่วนที่ 4)

---

## ส่วนที่ 2: ติดตั้งที่เครื่องใหม่

### 2.1 สิ่งที่ต้องมี
- **Docker Desktop** (WSL 2 backend) เปิดค้างไว้
- **Git for Windows**
- **Python 3.11+**: เฉพาะถ้าจะใช้ `tools/barcode_test`
- สเปกเครื่อง: ที่ทดสอบใช้ 16 core โดย App ใช้ประมาณ 3–5 core และ YOLO ใช้ประมาณ 4–5 core

### 2.2 Clone
```powershell
cd D:\
mkdir OpenNVR; cd OpenNVR
git clone https://github.com/<บริษัท>/opennvr-barcode.git open-nvr
cd open-nvr
```

### 2.3 ติดตั้งครั้งแรก (สร้าง `.env`)
```powershell
powershell -ExecutionPolicy Bypass -File .\start.ps1
```
ตัวติดตั้งจะถามคำถามทีละข้อ สร้าง `.env` แล้วเปิดระบบด้วย image ทางการ ครั้งแรกใช้เวลาประมาณ 5–15 นาที

### 2.4 แก้ `.env`
```powershell
notepad .env
```
ค้นหาแต่ละบรรทัดด้วย Ctrl+F แล้วแก้ตามนี้ ถ้าไม่มีบรรทัดนั้นให้เพิ่มท้ายไฟล์

```ini
# App อ่านบาร์โค้ด
OPENNVR_EXAMPLE_PROFILE=barcode-capture
# เติม barcode-capture เข้าไปในรายการเดิม คั่นด้วยจุลภาค เช่น
COMPOSE_PROFILES=barcode-capture,default-apps,app-installer

# ใส่เฉพาะเมื่อพอร์ต 80/443 ถูกโปรแกรมอื่นใช้อยู่
NGINX_HOST_HTTP_PORT=8088
NGINX_HOST_HTTPS_PORT=8443
```
ตรวจว่าพอร์ตว่างหรือไม่ (ถ้าไม่มีผลลัพธ์แปลว่าว่าง):
```powershell
netstat -ano | findstr ":80 :443"
```

### 2.5 Build core ที่แก้แล้ว และเปิดระบบ
```powershell
.\rebuild.cmd core
```
คำสั่งนี้ build `ghcr.io/open-nvr/core:0.1.12-local` ตั้ง `CORE_TAG` ใน `.env` ให้เอง แล้วเปิดระบบใหม่
App `barcode-capture` จะถูก build อัตโนมัติ ครั้งแรกใช้เวลาประมาณ 10–20 นาที

### 2.6 ตรวจว่าทำงาน
```powershell
.\start.ps1 status
docker ps --filter name=opennvr_barcode_capture
docker logs opennvr_barcode_capture --tail 20
```
ใน log ควรเห็นบรรทัด `registered with OpenNVR app registry`

### 2.7 ตั้งค่าครั้งแรกบนเว็บ
1. เปิด **https://localhost:8443** (ถ้าใช้พอร์ตปกติ ใช้ `https://localhost`) แล้วกดยอมรับ certificate
   > ต้องเข้าผ่าน 8443 หรือ 443 เท่านั้น ถ้าเข้าผ่าน 8000 ภาพสดจะไม่ขึ้น (ได้ WHEP 405)
2. ดู setup token:
   ```powershell
   .\start.ps1 token
   ```
3. สร้างบัญชี admin (MFA ข้ามได้)

### 2.8 เพิ่มกล้อง
1. ตั้งกล้อง Hikvision: **Main stream เป็น H.264** เพราะเบราว์เซอร์เล่น H.265 ผ่าน WebRTC ไม่ได้ แนะนำ 2560×1440, 25 fps, CBR 8192 kbps, shutter 1/500
2. เพิ่มกล้องในหน้าเว็บ แนะนำให้สร้าง user บนกล้องที่ดูได้อย่างเดียว ไม่ต้องใช้ admin
3. **ปิด substream** ให้ App อ่านภาพความละเอียดเต็ม ดู id ของกล้องก่อน แล้วสั่ง:
   ```powershell
   docker exec opennvr_db psql -U opennvr_user -d opennvr_db -c "select id,name,substream_url from cameras;"
   docker exec opennvr_db psql -U opennvr_user -d opennvr_db -c "update cameras set substream_url='' where id=<id กล้อง>;"
   ```
   > ต้องเป็นค่าว่าง `''` ห้ามเป็น NULL เพราะระบบจะค้นหา substream กลับมาให้เองตอนเปิดเครื่อง
   > ค่า user ใน `-U` และชื่อฐานข้อมูลใน `-d` ดูจาก `POSTGRES_USER` / `POSTGRES_DB` ใน `.env`

### 2.9 เปิด App Barcode Capture
ไปที่ **App Catalog → Barcode Capture**:
1. เลือกกล้อง แล้วเปิด App
2. กด **Configure** ตั้งค่า:

   | ค่า | แนะนำ |
   |---|---|
   | source | `stream` (อ่านภาพสด) หรือ `recordings` (อ่านจากวิดีโอที่บันทึก ช้ากว่าเวลาจริงประมาณ 2 นาที) |
   | min_length_px | 130 |
   | votes | 2 |
   | decode_workers | 4 |
   | rotate_photos | 180 ถ้าติดตั้งกล้องกลับหัว |
   | read_area | วาดกรอบรอบจุดที่กล่องผ่าน (ทำให้เร็วขึ้นมาก) |
3. อนุญาต **overlay** ของ App เพื่อให้เห็นกรอบบนภาพสด
4. ทดสอบโดยถือกล่องผ่านกล้อง แล้วดูผล:
   - หน้า **Events**
   - หน้า **Search**: พิมพ์ `barcode` หรือ `barcode <เลขโค้ด>`

---

## ส่วนที่ 3: อัปเดตโค้ดในภายหลัง

**เครื่องที่แก้โค้ด:**
```powershell
git add -A
git commit -m "อธิบายสิ่งที่แก้"
git push
```

**เครื่องที่ใช้งาน:**
```powershell
cd D:\OpenNVR\open-nvr
git pull
.\rebuild.cmd core                            # เมื่อแก้ server/ หรือ app/
docker compose up -d --build barcode-capture  # เมื่อแก้ examples/barcode-capture/ หรือ sdk/
```
`docker compose` ใช้ `COMPOSE_FILE` และ `COMPOSE_PROFILES` จาก `.env` จึงไม่ต้องใส่ `-f` เอง

ดู log:
```powershell
docker logs -f opennvr_barcode_capture
docker logs -f opennvr_core
```

กลับไปใช้ image ทางการ (เลิกใช้ core ที่แก้):
```powershell
.\rebuild.cmd official
```

---

## ส่วนที่ 4: ดึงอัปเดตจาก OpenNVR ต้นฉบับ (ถ้าต้องการ)
```powershell
git fetch upstream
git merge upstream/main     # ถ้ามี conflict ให้แก้ก่อน แล้ว commit
.\rebuild.cmd core
git push
```
หลังอัปเดตต้นฉบับ ให้แก้ค่า `$OfficialTag` ใน `rebuild.ps1` ให้ตรงกับเวอร์ชันใหม่ด้วย

---

## ส่วนที่ 5: ย้ายข้อมูลเดิมไปเครื่องใหม่ (ถ้าต้องการ)
ข้อมูลผู้ใช้ กล้อง ค่าของ App และ event อยู่ในฐานข้อมูล ไม่ได้อยู่ใน Git

**เครื่องเดิม:**
```powershell
docker exec opennvr_db pg_dump -U opennvr_user -d opennvr_db -Fc -f /tmp/opennvr.dump
docker cp opennvr_db:/tmp/opennvr.dump .\opennvr.dump
```

**เครื่องใหม่:** ทำหลังขั้น 2.5 และก่อนตั้งค่าบนเว็บ
```powershell
docker cp .\opennvr.dump opennvr_db:/tmp/opennvr.dump
docker exec opennvr_db pg_restore -U opennvr_user -d opennvr_db --clean --if-exists /tmp/opennvr.dump
.\start.ps1 up
```
> ไฟล์ dump มีข้อมูลผู้ใช้และรหัสกล้อง ห้าม commit เข้า Git และควรลบหลังใช้เสร็จ
> key ที่ใช้ถอดรหัสบางค่าอยู่ใน `.env` ของเครื่องเดิม ถ้าหลัง restore รหัสกล้องใช้ไม่ได้ ให้กรอกรหัสกล้องใหม่ในหน้าเว็บ

---

## แก้ปัญหาที่เคยเจอ

| อาการ | สาเหตุ / วิธีแก้ |
|---|---|
| `ports are not available: 80/443` | มีโปรแกรมอื่นใช้พอร์ตอยู่ ตั้ง `NGINX_HOST_HTTP_PORT` / `NGINX_HOST_HTTPS_PORT` ใน `.env` แล้ว `.\start.ps1 up` |
| ภาพสดไม่ขึ้น "codecs not supported" | กล้องส่ง H.265 ให้เปลี่ยน Main stream เป็น **H.264** |
| ภาพสดไม่ขึ้น, WHEP 405 | เข้าผ่านพอร์ต 8000 ให้ใช้ **https://…:8443** |
| กล้องขึ้น 401 แล้วล็อก | ใส่รหัสผิดหลายครั้งจนกล้องล็อก ให้รอหรือรีบูตกล้อง แล้วแก้รหัสให้ถูก |
| App ใช้ substream (ภาพเล็ก อ่านไม่ได้) | ทำข้อ 2.8 ขั้นที่ 3 |
| กรอบบาร์โค้ดเป็นสีแดง "too small" | ลด `min_length_px` หรือวาด read area |
| ช้าหรืออ่านไม่ทัน | วาด read area, เพิ่ม `decode_workers` และลดงานอื่นที่ใช้ CPU |
| `rebuild.cmd` ใน PowerShell ขึ้น error สีแดงทั้งที่ build ผ่าน | PowerShell 5.1 นับข้อความที่ docker เขียนออก stderr เป็น error ให้ดับเบิลคลิก `rebuild.cmd` หรือรันใน CMD แทน |

ทดสอบอ่านบาร์โค้ดโดยไม่ผ่าน OpenNVR (ใช้ CMD):
```bat
cd tools\barcode_test
barcode_test --rtsp "rtsp://viewer:รหัส@<IP กล้อง>:554/Streaming/Channels/101" --show --min-width 130
```
