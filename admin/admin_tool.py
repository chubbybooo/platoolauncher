"""Admin CLI tool for building modpack manifests and backing up Minecraft worlds via SFTP."""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import shutil
import stat
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

try:
    import paramiko
except ImportError:  # pragma: no cover - handled cleanly at runtime when Mode 2 runs
    paramiko = None  # type: ignore[assignment]

GITHUB_MAX_FILE_SIZE = 100 * 1024 * 1024  # 100 MB single-file limit on GitHub
IGNORED_SOURCE_FILES = {".gitkeep", ".DS_Store", "Thumbs.db"}
CHUNK_SIZE = 64 * 1024
BACKUP_DIR_DATE_PATTERN = re.compile(r"^world_(\d{4}-\d{2}-\d{2})(?:_.*)?$")


def configure_utf8_io() -> None:
    """Ensure stdout/stderr can print Thai text safely on Windows consoles."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except OSError:
                pass


def _safe_print(msg: str) -> None:
    """Print to stdout without failing on non-UTF-8 Windows consoles or --noconsole builds."""
    if sys.stdout is None:
        return
    try:
        print(msg)
    except UnicodeEncodeError:
        enc = getattr(sys.stdout, "encoding", None) or "ascii"
        try:
            print(msg.encode(enc, errors="replace").decode(enc, errors="replace"))
        except Exception:  # noqa: BLE001
            pass
    except OSError:
        pass


def calculate_sha256(file_path: Path) -> str:
    """Compute the hexadecimal SHA-256 digest of a file using 64 KB chunks."""
    digest = hashlib.sha256()
    with file_path.open("rb") as handle:
        while chunk := handle.read(CHUNK_SIZE):
            digest.update(chunk)
    return digest.hexdigest()


def load_config(config_path: Path) -> dict[str, Any]:
    """Load admin JSON configuration or raise a clear error if missing/invalid."""
    if not config_path.exists():
        raise FileNotFoundError(
            f"ไม่พบไฟล์ตั้งค่า: {config_path}\n"
            f"กรุณาคัดลอก admin_config.example.json เป็น admin_config.json แล้วแก้ไขค่าก่อนใช้งาน"
        )
    with config_path.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError(f"รูปแบบไฟล์ตั้งค่าไม่ถูกต้อง: {config_path}")
    return data


def resolve_path(base_dir: Path, raw_path: str) -> Path:
    """Resolve a relative or absolute path against the admin directory."""
    candidate = Path(raw_path)
    if candidate.is_absolute():
        return candidate
    return (base_dir / candidate).resolve()


def build_manifest(
    source_dir: Path,
    manifest_output: Path,
    base_url: str,
    news: dict[str, str] | None = None,
    on_log: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Scan modpack_source recursively, compute SHA-256 hashes, and write manifest.json."""

    def emit(msg: str) -> None:
        _safe_print(msg)
        if on_log is not None:
            on_log(msg)

    if not source_dir.exists():
        source_dir.mkdir(parents=True, exist_ok=True)
        for subfolder in ("mods", "config", "resourcepacks"):
            (source_dir / subfolder).mkdir(parents=True, exist_ok=True)
        emit(f"[INFO] สร้างโฟลเดอร์ {source_dir} พร้อม mods/, config/, resourcepacks/ ให้แล้ว")
        emit("       กรุณานำไฟล์ม็อดและคอนฟิกมาวางในโฟลเดอร์ดังกล่าว แล้วรันโหมดนี้อีกครั้ง")

    clean_base_url = base_url.rstrip("/")
    file_entries: list[dict[str, str]] = []
    oversized_files: list[tuple[str, int]] = []

    all_files: list[Path] = []
    for root, _, filenames in os.walk(source_dir):
        root_path = Path(root)
        for name in filenames:
            if name in IGNORED_SOURCE_FILES:
                continue
            all_files.append(root_path / name)

    for file_path in all_files:
        rel_path = file_path.relative_to(source_dir).as_posix()
        file_size = file_path.stat().st_size
        if file_size > GITHUB_MAX_FILE_SIZE:
            oversized_files.append((rel_path, file_size))

        file_hash = calculate_sha256(file_path)
        file_url = f"{clean_base_url}/{quote(rel_path, safe='/')}"
        file_entries.append(
            {
                "path": rel_path,
                "hash": file_hash,
                "url": file_url,
            }
        )

    file_entries.sort(key=lambda item: item["path"])

    manifest: dict[str, Any] = {
        "version": datetime.now().strftime("%Y-%m-%d_%H-%M-%S"),
        "files": file_entries,
    }
    if news and (news.get("title") or news.get("body")):
        manifest["news"] = {
            "title": str(news.get("title", "")).strip(),
            "body": str(news.get("body", "")).strip(),
            "date": datetime.now().strftime("%Y-%m-%d %H:%M"),
        }

    manifest_output.parent.mkdir(parents=True, exist_ok=True)
    with manifest_output.open("w", encoding="utf-8") as handle:
        json.dump(manifest, handle, indent=2, ensure_ascii=False)

    emit(f"\n[SUCCESS] สร้าง manifest สำเร็จ: {manifest_output}")
    emit(f"  - Version    : {manifest['version']}")
    emit(f"  - Total files: {len(file_entries)}")

    if oversized_files:
        emit("\n[WARNING] พบไฟล์ที่มีขนาดเกิน 100 MB (GitHub Single-File Limit):")
        for rel_path, size_bytes in oversized_files:
            size_mb = size_bytes / (1024 * 1024)
            emit(f"  - {rel_path} ({size_mb:.2f} MB)")
        emit(
            "  * หมายเหตุ: GitHub จำกัดขนาดไฟล์เดี่ยวไม่เกิน 100 MB หาก push ขึ้น GitHub โดยตรง"
            " git push จะไม่ผ่าน กรุณาย้ายไฟล์ใหญ่ไปฝากที่อื่น (เช่น Git LFS, Cloudflare R2 หรือเว็บโฮสต์อื่น)"
        )

    return manifest


def git_publish_modpack(
    repo_dir: Path,
    commit_message: str = "Update modpack",
    on_log: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Stage all changes, commit, and push the modpack repository to GitHub."""

    def emit(msg: str) -> None:
        _safe_print(msg)
        if on_log is not None:
            on_log(msg)

    def run_git(args: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args],
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )

    check_repo = run_git(["rev-parse", "--is-inside-work-tree"])
    if check_repo.returncode != 0:
        raise RuntimeError(
            "โฟลเดอร์โปรเจกต์ยังไม่ได้เชื่อมต่อ Git (ยังไม่มี .git)\n"
            "กรุณารัน git init และ git remote add origin <URL> ก่อนใช้งาน"
        )

    emit("[GIT] กำลังเตรียมไฟล์ทั้งหมด (git add -A)...")
    add_res = run_git(["add", "-A"])
    if add_res.returncode != 0:
        raise RuntimeError(f"git add ล้มเหลว: {add_res.stderr.strip() or add_res.stdout.strip()}")

    status_res = run_git(["status", "--porcelain"])
    if not status_res.stdout.strip():
        emit("[GIT] ไม่พบไฟล์ที่เปลี่ยนแปลง (ทุกอย่างตรงกับบน GitHub แล้ว)")
        return {"pushed": False, "message": "ไม่มีการเปลี่ยนแปลงสำหรับอัปโหลด"}

    msg = commit_message.strip() or f"Update modpack {datetime.now().strftime('%Y-%m-%d %H:%M')}"
    emit(f"[GIT] กำลัง commit: {msg}")
    commit_res = run_git(["commit", "-m", msg])
    if commit_res.returncode != 0:
        raise RuntimeError(
            f"git commit ล้มเหลว: {commit_res.stderr.strip() or commit_res.stdout.strip()}"
        )

    emit("[GIT] กำลังอัปโหลดขึ้น GitHub (git push)...")
    push_res = run_git(["push"])
    if push_res.returncode != 0:
        raise RuntimeError(
            f"git push ล้มเหลว: {push_res.stderr.strip() or push_res.stdout.strip()}"
        )

    emit("[SUCCESS] อัปเดตไฟล์และ Push ขึ้น GitHub สำเร็จแล้ว!")
    return {"pushed": True, "message": "อัปเดตขึ้น GitHub สำเร็จ"}


def download_dir_recursive(
    sftp: Any,
    remote_dir: str,
    local_dir: Path,
    stats: dict[str, Any],
    on_log: Callable[[str], None] | None = None,
) -> None:
    """Recursively download all files and subdirectories (e.g. region, playerdata) via SFTP."""
    local_dir.mkdir(parents=True, exist_ok=True)

    for entry in sftp.listdir_attr(remote_dir):
        remote_path = posixpath.join(remote_dir, entry.filename)
        local_path = local_dir / entry.filename
        mode = entry.st_mode or 0

        if stat.S_ISDIR(mode):
            download_dir_recursive(sftp, remote_path, local_path, stats, on_log=on_log)
        elif stat.S_ISREG(mode):
            try:
                sftp.get(remote_path, str(local_path))
                file_size = getattr(entry, "st_size", 0) or (
                    local_path.stat().st_size if local_path.exists() else 0
                )
                stats["files"] += 1
                stats["bytes"] += file_size
                msg = f"  [DL] {remote_path} -> {local_path}"
                _safe_print(msg)
                if on_log is not None:
                    on_log(msg)
            except Exception as exc:  # noqa: BLE001 - continue backing up remaining files
                error_msg = f"{remote_path}: {exc}"
                stats["errors"].append(error_msg)
                msg = f"  [WARN] ข้ามไฟล์ที่โหลดไม่ได้ ({error_msg})"
                _safe_print(msg)
                if on_log is not None:
                    on_log(msg)


def cleanup_old_backups(
    backup_root: Path,
    keep_days: int = 2,
    on_log: Callable[[str], None] | None = None,
) -> list[str]:
    """Delete backup folders older than the latest `keep_days` distinct backup dates."""
    if keep_days <= 0 or not backup_root.is_dir():
        return []

    def emit(msg: str) -> None:
        _safe_print(msg)
        if on_log is not None:
            on_log(msg)

    dated_dirs: list[tuple[Path, str]] = []
    for entry in backup_root.iterdir():
        if not entry.is_dir():
            continue
        match = BACKUP_DIR_DATE_PATTERN.match(entry.name)
        if match:
            dated_dirs.append((entry, match.group(1)))

    if not dated_dirs:
        return []

    unique_dates = sorted({date_str for _, date_str in dated_dirs}, reverse=True)
    dates_to_keep = set(unique_dates[:keep_days])

    deleted: list[str] = []
    for entry, date_str in sorted(dated_dirs, key=lambda item: item[0].name):
        if date_str in dates_to_keep:
            continue
        try:
            shutil.rmtree(entry)
            deleted.append(entry.name)
            emit(f"[CLEANUP] ลบ Backup เก่าอัตโนมัติ (เก็บไว้ {keep_days} วันล่าสุด): {entry.name}")
        except OSError as exc:
            emit(f"[WARN] ลบ Backup เก่าไม่สำเร็จ ({entry.name}): {exc}")

    return deleted


def backup_worlds_sftp(
    config: dict[str, Any],
    base_dir: Path,
    on_log: Callable[[str], None] | None = None,
) -> Path:
    """Connect to the server via SFTP and recursively download configured world directories."""

    def emit(msg: str) -> None:
        _safe_print(msg)
        if on_log is not None:
            on_log(msg)

    if paramiko is None:
        raise RuntimeError(
            "ยังไม่ได้ติดตั้ง paramiko กรุณารัน: pip install -r requirements.txt"
        )

    sftp_cfg = config.get("sftp", {})
    host = sftp_cfg.get("host", "")
    port = int(sftp_cfg.get("port", 22))
    username = sftp_cfg.get("username", "")
    password = sftp_cfg.get("password", "")
    remote_worlds = sftp_cfg.get("remote_worlds") or [
        "/world",
        "/world_nether",
        "/world_the_end",
    ]
    backup_root = resolve_path(base_dir, sftp_cfg.get("backup_dir", "../backups"))

    if not host or not username:
        raise ValueError("กรุณาระบุ sftp.host และ sftp.username ใน admin_config.json")

    timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M")
    backup_target = backup_root / f"world_{timestamp}"
    backup_target.mkdir(parents=True, exist_ok=True)

    stats: dict[str, Any] = {"files": 0, "bytes": 0, "errors": []}

    ssh = paramiko.SSHClient()
    ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    sftp = None
    try:
        emit(f"\n[INFO] กำลังเชื่อมต่อไปยัง SFTP {username}@{host}:{port} ...")
        ssh.connect(
            hostname=host,
            port=port,
            username=username,
            password=password,
            timeout=30,
        )
        sftp = ssh.open_sftp()

        for remote_world in remote_worlds:
            normalized_remote = "/" + remote_world.strip("/") if remote_world.startswith("/") else remote_world.rstrip("/")
            world_name = posixpath.basename(normalized_remote.rstrip("/")) or "world"

            try:
                sftp.stat(normalized_remote)
            except (FileNotFoundError, OSError):
                emit(f"[SKIP] ไม่พบโฟลเดอร์บนเซิร์ฟเวอร์: {normalized_remote}")
                continue

            emit(f"[INFO] กำลังดาวน์โหลด {normalized_remote} ...")
            download_dir_recursive(
                sftp,
                normalized_remote,
                backup_target / world_name,
                stats,
                on_log=on_log,
            )
    finally:
        if sftp is not None:
            sftp.close()
        ssh.close()

    total_mb = stats["bytes"] / (1024 * 1024)
    emit("\n[SUMMARY] สำรองข้อมูลโลกเสร็จสิ้น")
    emit(f"  - ปลายทาง   : {backup_target}")
    emit(f"  - ไฟล์ที่โหลด: {stats['files']} ไฟล์ ({total_mb:.2f} MB)")
    if stats["errors"]:
        emit(f"  - ข้อผิดพลาด: {len(stats['errors'])} รายการ")
        for err in stats["errors"]:
            emit(f"      * {err}")

    keep_days = int(sftp_cfg.get("keep_backup_days", 2))
    if stats["files"] > 0 and keep_days > 0:
        cleanup_old_backups(backup_root, keep_days=keep_days, on_log=on_log)

    return backup_target


def main() -> None:
    """Interactive CLI menu for admin operations."""
    configure_utf8_io()
    base_dir = Path(__file__).resolve().parent
    config_path = base_dir / "admin_config.json"

    while True:
        print("\n" + "=" * 54)
        print("  Minecraft Modpack & World Backup - Admin Tool")
        print("=" * 54)
        print("  [1] Build Manifest (สร้าง manifest.json)")
        print("  [2] Backup World via SFTP (สำรองข้อมูลโลก)")
        print("  [0] Exit (ออกจากโปรแกรม)")
        print("-" * 54)

        choice = input("เลือกโหมดการทำงาน (0-2): ").strip()

        if choice == "0":
            print("ออกจากโปรแกรมแล้ว")
            break

        try:
            config = load_config(config_path)
        except Exception as exc:  # noqa: BLE001
            print(f"\n[ERROR] {exc}")
            continue

        if choice == "1":
            source_dir = resolve_path(base_dir, config.get("source_dir", "../modpack_source"))
            manifest_output = resolve_path(
                base_dir, config.get("manifest_output", "../manifest.json")
            )
            base_url = config.get("base_url", "")
            if not base_url:
                print("\n[ERROR] กรุณาระบุ base_url ใน admin_config.json")
                continue
            try:
                build_manifest(
                    source_dir,
                    manifest_output,
                    base_url,
                    news=config.get("news"),
                )
            except Exception as exc:  # noqa: BLE001
                print(f"\n[ERROR] สร้าง manifest ไม่สำเร็จ: {exc}")
        elif choice == "2":
            try:
                backup_worlds_sftp(config, base_dir)
            except Exception as exc:  # noqa: BLE001
                print(f"\n[ERROR] สำรองข้อมูลโลกไม่สำเร็จ: {exc}")
        else:
            print("\n[WARN] กรุณาเลือกเมนู 0, 1 หรือ 2 เท่านั้น")


if __name__ == "__main__":
    main()
