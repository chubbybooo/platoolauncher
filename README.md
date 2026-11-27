# Platoo Launcher — Minecraft Modpack Sync & SFTP World Backup

โปรเจกต์ Python สำหรับซิงค์ Modpack เกม Minecraft และสำรองข้อมูลโลกจากเซิร์ฟเวอร์ แยกออกเป็น 2 แอป GUI ธีม **Light Pastel Pink** สไตล์ Modrinth (สร้างด้วย `pywebview` + HTML/CSS/JS) พร้อมเครื่องมือ CLI สำหรับ Admin

## โครงสร้างโปรเจกต์

```text
Platoolauncher/
├── admin/
│   ├── admin_config.example.json   # ตัวอย่างไฟล์ตั้งค่าสำหรับ Admin
│   ├── admin_config.json           # ไฟล์ตั้งค่าจริง (ไม่ถูก commit ขึ้น Git)
│   ├── admin_tool.py               # Core & CLI (Build Manifest / Git Push / SFTP Backup)
│   ├── admin_gui.py                # GUI ฝั่ง Admin (อัปเดต Modpack + Backup โลก)
│   └── ui/index.html               # หน้าตา Light Pastel Pink ฝั่ง Admin
├── client/
│   ├── client_gui.py               # GUI ฝั่งผู้เล่น (Sync Mods + จัดการม็อด + ข่าวสาร)
│   ├── ui/index.html               # หน้าตา Light Pastel Pink ฝั่งผู้เล่น
│   └── settings.json               # สร้างอัตโนมัติเพื่อจำโฟลเดอร์ .minecraft และ URL
├── tests/
│   └── test_project.py             # ชุดทดสอบอัตโนมัติ (unittest)
├── requirements.txt
└── README.md
```

---

## การติดตั้งไลบรารี

```bash
python -m pip install -r requirements.txt
```

---

## การใช้งานฝั่ง Admin (`admin/admin_gui.py` หรือ `admin/admin_tool.py`)

### 1) เปิดแบบโปรแกรม GUI (แนะนำ — อัปเดตง่ายในปุ่มเดียว)
```bash
python admin/admin_gui.py
```
- **หน้าอัปเดต Modpack**: เพิ่มไฟล์ `.jar` เข้า `modpack_source/mods`, แก้ไขข้อความประกาศข่าวสาร (News) ที่จะไปโชว์ฝั่งเพื่อน, แล้วกด **"Build Manifest & Push ขึ้น GitHub"** ปุ่มเดียวจบ
- **หน้า Backup โลก (SFTP)**: กดปุ่ม **"Backup โลกจากเซิร์ฟเวอร์ (SFTP)"** เพื่อดาวน์โหลด `/world`, `/world_nether`, `/world_the_end` แบบ Recursive (ครบทั้ง `region/`, `playerdata/`, `data/`) ลงใน `backups/world_YYYY-MM-DD_HH-MM`
- **หน้าตั้งค่า**: กรอก `base_url` และข้อมูล SFTP (`host`, `port`, `username`, `password`) บันทึกลง `admin_config.json` ได้จากหน้าจอ

> **หมายเหตุเรื่องขนาดไฟล์บน GitHub:** GitHub จำกัดขนาดไฟล์เดี่ยวไม่เกิน **100 MB** หากใส่ไฟล์แผนที่หรือ Resource Pack ขนาดเกิน 100 MB ลงใน `modpack_source` จะทำให้ `git push` ไม่ผ่าน (โปรแกรมจะแจ้งเตือนให้อัตโนมัติ)

### 2) เปิดแบบ CLI (ถ้าต้องการรันใน Terminal)
```bash
python admin/admin_tool.py
```

---

## การใช้งานฝั่งผู้เล่น / Client (`client/client_gui.py`)

```bash
python client/client_gui.py
```
- **หน้าหลัก (Jump in)**: กด **"อัปเดตม็อด (Sync Mods)"** เพื่อดึง `manifest.json`, โหลดเฉพาะไฟล์ที่ขาดหรือ SHA-256 ไม่ตรงด้วย `ThreadPoolExecutor(max_workers=5)`, และลบไฟล์ส่วนเกินยกเว้นรายการใน `ignore_list`
- **แผงด้านขวา (News)**: แสดงสถานะการซิงค์และประกาศข่าวสารจาก `manifest.json`
- **หน้ารายการม็อด**: ค้นหาม็อดใน `.minecraft/mods` และกดสวิตช์เปิด/ปิดม็อด (`.jar` ↔ `.jar.disabled`) ได้ทันที
- **หน้าตั้งค่า**: เลือกและบันทึกโฟลเดอร์ `.minecraft`, `Manifest URL`, และ `Ignore List` ลง `settings.json`

---

## วิธีแพ็กเป็นไฟล์ `.exe` ตัวเดียวด้วย PyInstaller

> **สำคัญ:** เพราะใช้ `pywebview` กับไฟล์ HTML/CSS/JS ต้องใส่ `--add-data` เพื่อแพ็กโฟลเดอร์ `ui` เข้าไปใน `.exe` ด้วยครับ

### 1) แพ็กแอปฝั่งเพื่อน (Client — แจกเพื่อน)
```bash
python -m PyInstaller --noconsole --onefile --name "PlatooLauncher" --icon "platoolauncher-icon.ico" --add-data "client/ui;ui" client/client_gui.py
```
จะได้ไฟล์ **`dist\PlatooLauncher.exe`** สำหรับส่งให้เพื่อน

### 2) แพ็กแอปฝั่งคุณ (Admin — ใช้เองคนเดียว)
```bash
python -m PyInstaller --noconsole --onefile --name "PlatooAdmin" --icon "platoolauncher-icon.ico" --add-data "admin/ui;ui" admin/admin_gui.py
```
จะได้ไฟล์ **`dist\PlatooAdmin.exe`** (เก็บไว้ใช้เองบนเครื่องแอดมิน วางคู่กับ `admin_config.json` หรือให้โปรแกรมสร้างใหม่แล้วกรอกในหน้าตั้งค่า)
