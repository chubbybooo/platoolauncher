# Minecraft Modpack Sync & SFTP World Backup

โปรเจกต์ Python สำหรับจัดการซิงค์ Modpack เกม Minecraft ระหว่างฝั่งผู้ดูแลเซิร์ฟเวอร์ (Admin) และผู้เล่น (Client) พร้อมระบบสำรองข้อมูลโลก (World Backup) ผ่าน SFTP แบบ Recursive

## โครงสร้างโปรเจกต์

```text
Platoolauncher/
├── admin/
│   ├── admin_config.example.json   # ตัวอย่างไฟล์ตั้งค่าสำหรับ Admin
│   ├── admin_config.json           # ไฟล์ตั้งค่าจริง (ไม่ถูก commit ขึ้น Git)
│   └── admin_tool.py               # CLI สำหรับสร้าง manifest.json และ Backup โลกผ่าน SFTP
├── client/
│   ├── client_gui.py               # GUI สำหรับผู้เล่น (CustomTkinter + ThreadPoolExecutor)
│   └── settings.json               # ถูกสร้างอัตโนมัติเพื่อจำโฟลเดอร์ .minecraft และ URL
├── tests/
│   └── test_project.py             # ชุดทดสอบอัตโนมัติ (unittest)
├── requirements.txt                # รายการแพ็กเกจ Python ที่ต้องใช้
└── README.md
```

## การติดตั้งไลบรารี

```bash
pip install -r requirements.txt
```

---

## การใช้งานฝั่ง Admin (`admin/admin_tool.py`)

1. เปิดไฟล์ [admin_config.json](admin/admin_config.json) (หรือคัดลอกจาก [admin_config.example.json](admin/admin_config.example.json)) แล้วแก้ไขค่าต่าง ๆ:
   - `source_dir`: โฟลเดอร์ต้นทางที่เก็บ `mods/`, `config/`, `resourcepacks/` (ค่าเริ่มต้น `../modpack_source`)
   - `manifest_output`: ตำแหน่งที่จะบันทึก `manifest.json` (ค่าเริ่มต้น `../manifest.json`)
   - `base_url`: URL พื้นฐานสำหรับดาวน์โหลดไฟล์ (เช่น GitHub Raw URL `https://raw.githubusercontent.com/<USER>/<REPO>/main/modpack_source`)
   - `sftp`: ข้อมูลเชื่อมต่อ SFTP (`host`, `port`, `username`, `password`, `remote_worlds`, `backup_dir`)

2. รันโปรแกรมฝั่ง Admin:

```bash
python admin/admin_tool.py
```

### โหมด 1: Build Manifest (`manifest.json`)
- สแกนไฟล์ทั้งหมดใน `modpack_source` แบบ Recursive และคำนวณค่า **SHA-256**
- สร้างไฟล์ `manifest.json` ตามโครงสร้าง `{"version": "...", "files": [{"path": "...", "hash": "...", "url": "..."}]}`
- **ข้อควรระวังเรื่องขนาดไฟล์บน GitHub (100 MB Limit):**
  - GitHub จำกัดขนาดไฟล์เดี่ยวไว้ไม่เกิน **100 MB**
  - โดยทั่วไปไฟล์ `.jar` ของม็อดจะมีขนาดเล็กกว่านี้มาก แต่หากใส่ Resource Pack หรือไฟล์แผนที่ขนาดเกิน 100 MB ลงใน `modpack_source` จะทำให้ `git push` ไม่ผ่าน
  - โปรแกรมจะแจ้งเตือน `[WARNING]` ทันทีหากตรวจพบไฟล์ขนาดเกิน 100 MB แนะนำให้นำไฟล์ใหญ่ไปฝากที่ Git LFS, Cloudflare R2 หรือเว็บโฮสต์อื่นแทน

### โหมด 2: Backup World via SFTP
- เชื่อมต่อเซิร์ฟเวอร์ด้วย `paramiko` ตามค่าใน `admin_config.json`
- ดาวน์โหลดโฟลเดอร์ `/world` (รวมถึง `/world_nether` และ `/world_the_end` ถ้ามีบนเซิร์ฟเวอร์) แบบ **Recursive** ดึงครบทั้งไฟล์และโฟลเดอร์ย่อยทั้งหมด (เช่น `region/`, `playerdata/`, `data/`)
- จัดเก็บลงโฟลเดอร์ `./backups/world_YYYY-MM-DD_HH-MM`

---

## การใช้งานฝั่ง Client (`client/client_gui.py`)

```bash
python client/client_gui.py
```

- **เลือกโฟลเดอร์ `.minecraft`:** กดปุ่ม "เลือกโฟลเดอร์" เพื่อเลือกตำแหน่งเกม ระบบจะบันทึกค่าลง `settings.json` ให้อัตโนมัติ
- **อัปเดตม็อด (Sync Mods):**
  - ดึง `manifest.json` จาก URL ที่กำหนด
  - ดาวน์โหลดเฉพาะไฟล์ที่ยังไม่มีในเครื่องหรือค่า SHA-256 ไม่ตรง โดยใช้ `ThreadPoolExecutor(max_workers=5)` โหลดพร้อมกัน 5 ไฟล์
  - ลบไฟล์ส่วนเกินภายในโฟลเดอร์ที่ manifest ดูแล (เช่น `mods/`, `config/`, `resourcepacks/`) ยกเว้นไฟล์หรือโฟลเดอร์ที่อยู่ใน `ignore_list` (เช่น `options.txt`, `shaderpacks`, `saves`, `screenshots`)
  - แสดง Progress Bar รายชื่อไฟล์ที่กำลังดำเนินการ และแจ้งเตือนสรุปผลเมื่อเสร็จสิ้น

---

## วิธีแพ็ก `client_gui.py` เป็นไฟล์ `.exe` ตัวเดียวด้วย PyInstaller

ติดตั้ง dependencies ให้ครบก่อน แล้วรันคำสั่งนี้จากโฟลเดอร์หลักของโปรเจกต์:

```bash
pyinstaller --noconsole --onefile --name "MinecraftModpackSync" --collect-all customtkinter client/client_gui.py
```

### คำอธิบาย Options ที่สำคัญ
- `--noconsole`: ซ่อนหน้าต่าง Command Prompt สีดำเวลาผู้เล่นเปิดโปรแกรม GUI
- `--onefile`: รวมทุกอย่าง (Python + ไลบรารี) เป็นไฟล์ `.exe` ตัวเดียว
- `--name "MinecraftModpackSync"`: ตั้งชื่อไฟล์ผลลัพธ์เป็น `MinecraftModpackSync.exe`
- `--collect-all customtkinter`: **สำคัญมาก** เพื่อแพ็กไฟล์ธีม ฟอนต์ และ asset ภายในของ CustomTkinter เข้าไปใน `.exe` ด้วย (หากไม่ใส่ โปรแกรมอาจเปิดไม่ขึ้นเมื่อส่งให้เครื่องอื่น)

เมื่อคำสั่งทำงานเสร็จ สามารถนำไฟล์ `dist/MinecraftModpackSync.exe` ไปแจกจ่ายให้ผู้เล่นได้เลย โดยไฟล์ `settings.json` จะถูกสร้างไว้ข้าง ๆ ไฟล์ `.exe` โดยอัตโนมัติ
