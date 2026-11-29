# คู่มือติดตั้ง MomentLink บน Windows

## 1. ติดตั้ง Python

ติดตั้ง Python 3.11 ขึ้นไปจาก:

```text
https://www.python.org/downloads/windows/
```

ตอนติดตั้งให้เลือก `Add python.exe to PATH`

## 2. รัน Setup

ดับเบิลคลิก:

```text
setup.bat
```

สคริปต์จะทำงานเหล่านี้:

- ตรวจว่าเครื่องมี Python
- ตรวจ version ของ Python
- สร้าง `.venv`
- ติดตั้ง dependencies
- initialize SQLite
- สร้างโฟลเดอร์พื้นฐาน
- seed system presets
- สร้าง `.env` จาก `.env.example` ถ้ายังไม่มี

ถ้า setup fail หน้าต่างจะค้างไว้และแสดง error ให้ดู

`.env` จะถูกสร้างจาก `.env.example` ในครั้งแรก ค่า `LOCAL_HOST=127.0.0.1` จำกัดการเข้าถึงไว้ที่เครื่องนี้

หากจะเปิดให้เครื่องอื่นใน LAN เข้าได้ ให้กำหนดก่อนเปิดแอป:

```env
LOCAL_HOST=0.0.0.0
ADMIN_PIN=รหัสอย่างน้อย 6 ตัวเลข หรือรหัสผ่านอย่างน้อย 8 ตัวอักษร
ADMIN_SESSION_SECRET=ค่าสุ่มที่ยาวและไม่ซ้ำ (แนะนำ)
```

แอปจะหยุดเริ่มทำงานเมื่อ bind กับ LAN โดยไม่มี `ADMIN_PIN` หรือ PIN ไม่ผ่านเกณฑ์ หากไม่กำหนด `ADMIN_SESSION_SECRET` ระบบจะสุ่มคีย์ใหม่ทุกครั้งที่เริ่มแอปและผู้ดูแลต้อง login ใหม่หลัง restart อย่าส่ง `.env` ให้ผู้อื่น

## 3. เปิด MomentLink

ดับเบิลคลิก:

```text
run.bat
```

Browser จะเปิด:

```text
http://127.0.0.1:8000
```

## 4. สร้าง Event

1. เปิดหน้า `Events`
2. ใส่ชื่อ event, วันที่, preset และ processing settings
3. กด `Create Event`
4. Copy path ใหญ่ของ `INCOMING`
5. กด `Start Event`

## 5. ใช้กับ Canon EOS Utility

MomentLink ไม่ได้ควบคุมกล้อง Canon โดยตรง แต่จะ watch โฟลเดอร์ที่ EOS Utility เซฟไฟล์

1. ต่อกล้องกับเครื่อง
2. เปิด Canon EOS Utility
3. เลือก Remote Shooting
4. ตั้ง Destination Folder เป็นโฟลเดอร์ `INCOMING` ของ event ใน MomentLink
5. กด Start Event ใน MomentLink
6. ถ่ายภาพทดสอบ 1 รูป
7. ตรวจว่า MomentLink detect, backup, process และแสดงรูปได้

## 6. Cloud และ Gallery

Local capture ไม่ต้องใช้อินเทอร์เน็ต

ถ้าต้องการใช้งาน public delivery:

1. Deploy `cloud/` ไป Render, Railway, VPS หรือ platform ที่เหมาะสม
2. ใช้ PostgreSQL หรือ Supabase PostgreSQL
3. Deploy `gallery/` ไป Vercel หรือ static hosting
4. ตั้งค่า `CLOUD_API_URL` และ `PUBLIC_GALLERY_BASE_URL` ใน `.env`

### เพิกถอน OAuth token

ถ้า Google refresh token หรือ client secret เคยอยู่ใน Git history หรือสำเนา repository ให้เปิด [Google Account permissions](https://myaccount.google.com/permissions) แล้วนำสิทธิ์ MomentLink ออก จากนั้นสร้าง OAuth client secret ใหม่ใน Google Cloud Console และอัปเดต `.env` การล้าง Git history ไม่ได้ลบ token ออกจาก clone/fork เดิม จึงต้องเพิกถอน token เสมอ

Refresh token ที่บันทึกใหม่จะถูกเข้ารหัสด้วย Fernet หากเว้น `TOKEN_ENCRYPTION_KEY` แอปจะสร้างคีย์ไว้ที่ `local/data/.token_key`; ต้องสำรองไฟล์นี้อย่างปลอดภัยพร้อมฐานข้อมูล เพราะหากคีย์หายจะอ่าน token ที่เข้ารหัสไว้ไม่ได้

### ตรวจ dependency

```powershell
python -m pip install pip-audit
python -m pip_audit -r local/requirements.txt -r cloud/requirements.txt
python -m pytest local/tests cloud/tests -q
```
