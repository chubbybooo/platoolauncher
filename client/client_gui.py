"""CustomTkinter GUI client for syncing Minecraft modpacks against a remote manifest.json."""

from __future__ import annotations

import hashlib
import json
import os
import sys
import threading
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path, PurePosixPath
from typing import Any, Callable

try:
    import requests
except ImportError:  # pragma: no cover - urllib fallback keeps core sync runnable
    requests = None  # type: ignore[assignment]

try:
    import customtkinter as ctk
    from tkinter import filedialog, messagebox
except ImportError:  # pragma: no cover - checked when launching GUI
    ctk = None  # type: ignore[assignment]
    filedialog = None  # type: ignore[assignment]
    messagebox = None  # type: ignore[assignment]

CHUNK_SIZE = 64 * 1024
DEFAULT_MAX_WORKERS = 5
DEFAULT_MANIFEST_URL = (
    "https://raw.githubusercontent.com/chubbybooo/platoolauncher/main/manifest.json"
)
DEFAULT_IGNORE_LIST = [
    "options.txt",
    "optionsof.txt",
    "optionsshaders.txt",
    "shaderpacks",
    "servers.dat",
    "saves",
    "screenshots",
    "logs",
    "crash-reports",
]


def get_app_dir() -> Path:
    """Return the directory where settings.json should live (works for PyInstaller --onefile)."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def get_default_minecraft_dir() -> str:
    """Return the platform default .minecraft directory path."""
    if os.name == "nt":
        appdata = os.environ.get("APPDATA")
        if appdata:
            return os.path.join(appdata, ".minecraft")
        return str(Path.home() / "AppData" / "Roaming" / ".minecraft")
    if sys.platform == "darwin":
        return str(Path.home() / "Library" / "Application Support" / "minecraft")
    return str(Path.home() / ".minecraft")


def load_settings(settings_path: Path) -> dict[str, Any]:
    """Load client settings.json with sensible defaults."""
    defaults: dict[str, Any] = {
        "minecraft_dir": get_default_minecraft_dir(),
        "manifest_url": DEFAULT_MANIFEST_URL,
        "ignore_list": list(DEFAULT_IGNORE_LIST),
    }
    if not settings_path.exists():
        return defaults

    try:
        with settings_path.open("r", encoding="utf-8") as handle:
            saved = json.load(handle)
        if isinstance(saved, dict):
            defaults.update(saved)
    except (OSError, json.JSONDecodeError):
        pass

    if not isinstance(defaults.get("ignore_list"), list):
        defaults["ignore_list"] = list(DEFAULT_IGNORE_LIST)
    return defaults


def save_settings(settings_path: Path, data: dict[str, Any]) -> None:
    """Persist client settings to settings.json."""
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    with settings_path.open("w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2, ensure_ascii=False)


def calculate_sha256(file_path: Path) -> str:
    """Compute the hexadecimal SHA-256 hash of a local file."""
    digest = hashlib.sha256()
    with file_path.open("rb") as handle:
        while chunk := handle.read(CHUNK_SIZE):
            digest.update(chunk)
    return digest.hexdigest()


def is_ignored(rel_posix_path: str, ignore_list: list[str]) -> bool:
    """Check whether a relative POSIX path matches any entry in ignore_list (case-insensitive)."""
    normalized_path = rel_posix_path.strip("/").lower()
    if not normalized_path:
        return False

    pure = PurePosixPath(normalized_path)
    parts = [part.lower() for part in pure.parts]
    filename = parts[-1]

    for raw_pattern in ignore_list:
        pattern = str(raw_pattern).replace("\\", "/").strip("/").lower()
        if not pattern:
            continue
        if normalized_path == pattern or normalized_path.startswith(f"{pattern}/"):
            return True
        if filename == pattern or pattern in parts:
            return True
    return False


def safe_resolve_path(base_dir: Path, rel_path: str) -> Path:
    """Resolve a manifest relative path under base_dir, rejecting path traversal."""
    normalized = rel_path.replace("\\", "/").lstrip("/")
    if not normalized or normalized.startswith("../") or "/../" in f"/{normalized}/":
        raise ValueError(f"เส้นทางไฟล์ไม่ปลอดภัย: {rel_path}")

    resolved_base = base_dir.resolve()
    resolved_target = (resolved_base / normalized).resolve()
    try:
        resolved_target.relative_to(resolved_base)
    except ValueError as exc:
        raise ValueError(f"เส้นทางไฟล์ออกนอกโฟลเดอร์เป้าหมาย: {rel_path}") from exc
    return resolved_target


def plan_sync(
    minecraft_dir: Path,
    manifest_files: list[dict[str, Any]],
    ignore_list: list[str],
) -> tuple[list[dict[str, Any]], list[Path], int]:
    """Compare local files against manifest entries and determine downloads and deletions."""
    to_download: list[dict[str, Any]] = []
    to_delete: list[Path] = []
    up_to_date = 0

    expected_rel_paths: set[str] = set()
    managed_top_dirs: set[str] = set()

    for entry in manifest_files:
        rel_path = str(entry["path"]).replace("\\", "/").strip("/")
        expected_hash = str(entry["hash"]).strip().lower()
        target_path = safe_resolve_path(minecraft_dir, rel_path)

        expected_rel_paths.add(rel_path.lower())
        if "/" in rel_path:
            managed_top_dirs.add(rel_path.split("/", 1)[0])

        if target_path.is_file():
            local_hash = calculate_sha256(target_path).lower()
            if local_hash == expected_hash:
                up_to_date += 1
                continue

        to_download.append(
            {
                "path": rel_path,
                "hash": expected_hash,
                "url": str(entry["url"]),
                "dest": target_path,
            }
        )

    # Only clean up extra files inside directories managed by the manifest (e.g. mods, config)
    # so unrelated player folders like saves/, versions/, libraries/ are never touched.
    for top_dir_name in sorted(managed_top_dirs):
        managed_root = minecraft_dir / top_dir_name
        if not managed_root.is_dir():
            continue
        if is_ignored(top_dir_name, ignore_list):
            continue

        for root, _, filenames in os.walk(managed_root):
            root_path = Path(root)
            for filename in filenames:
                local_file = root_path / filename
                rel_posix = local_file.relative_to(minecraft_dir).as_posix()
                if is_ignored(rel_posix, ignore_list):
                    continue
                if rel_posix.lower() not in expected_rel_paths:
                    to_delete.append(local_file)

    return to_download, to_delete, up_to_date


def _fetch_manifest(manifest_url: str, timeout: int = 30) -> dict[str, Any]:
    """Download and parse manifest.json from a remote URL."""
    if requests is not None:
        response = requests.get(manifest_url, timeout=timeout)
        response.raise_for_status()
        data = response.json()
    else:
        req = urllib.request.Request(
            manifest_url,
            headers={"User-Agent": "MinecraftModpackSync/1.0"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))

    if not isinstance(data, dict) or not isinstance(data.get("files"), list):
        raise ValueError("รูปแบบไฟล์ manifest.json ไม่ถูกต้อง")
    return data


def download_file(
    url: str,
    dest_path: Path,
    expected_hash: str | None = None,
    timeout: int = 60,
) -> None:
    """Stream-download a file to a temporary .part file, verify SHA-256, and replace atomically."""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = dest_path.with_name(dest_path.name + ".part")
    digest = hashlib.sha256()

    try:
        if requests is not None:
            with requests.get(url, stream=True, timeout=timeout) as response:
                response.raise_for_status()
                with temp_path.open("wb") as handle:
                    for chunk in response.iter_content(chunk_size=CHUNK_SIZE):
                        if not chunk:
                            continue
                        handle.write(chunk)
                        digest.update(chunk)
        else:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "MinecraftModpackSync/1.0"},
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp, temp_path.open("wb") as handle:
                while chunk := resp.read(CHUNK_SIZE):
                    handle.write(chunk)
                    digest.update(chunk)

        if expected_hash is not None:
            actual_hash = digest.hexdigest().lower()
            if actual_hash != expected_hash.strip().lower():
                raise ValueError(
                    f"SHA-256 ไม่ตรงกันสำหรับ {dest_path.name} "
                    f"(expected={expected_hash}, actual={actual_hash})"
                )

        os.replace(temp_path, dest_path)
    except Exception:
        if temp_path.exists():
            try:
                temp_path.unlink()
            except OSError:
                pass
        raise


def _prune_empty_dirs(minecraft_dir: Path, managed_top_dirs: set[str], ignore_list: list[str]) -> None:
    """Remove empty subdirectories created after deleting extra files inside managed folders."""
    for top_dir_name in managed_top_dirs:
        managed_root = minecraft_dir / top_dir_name
        if not managed_root.is_dir() or is_ignored(top_dir_name, ignore_list):
            continue
        for root, dirs, files in os.walk(managed_root, topdown=False):
            root_path = Path(root)
            if root_path == managed_root:
                continue
            rel_posix = root_path.relative_to(minecraft_dir).as_posix()
            if is_ignored(rel_posix, ignore_list):
                continue
            if not any(root_path.iterdir()):
                try:
                    root_path.rmdir()
                except OSError:
                    pass


def run_sync(
    minecraft_dir: Path,
    manifest_url: str,
    ignore_list: list[str],
    on_progress: Callable[[int, int, str], None] | None = None,
    on_log: Callable[[str], None] | None = None,
    max_workers: int = DEFAULT_MAX_WORKERS,
) -> dict[str, Any]:
    """Execute full modpack sync: fetch manifest, parallel download missing/changed, delete extras."""

    def log(msg: str) -> None:
        if on_log is not None:
            on_log(msg)

    def progress(done: int, total: int, current_file: str) -> None:
        if on_progress is not None:
            on_progress(done, total, current_file)

    minecraft_dir.mkdir(parents=True, exist_ok=True)
    log(f"กำลังดึง manifest.json จาก: {manifest_url}")
    manifest = _fetch_manifest(manifest_url)
    version = str(manifest.get("version", "unknown"))
    manifest_files = manifest["files"]

    log(f"พบรายการไฟล์ใน manifest (version: {version}) จำนวน {len(manifest_files)} ไฟล์")
    to_download, to_delete, up_to_date = plan_sync(minecraft_dir, manifest_files, ignore_list)

    log(
        f"ตรวจสอบแล้ว: ตรงกัน {up_to_date} ไฟล์ | "
        f"ต้องโหลด {len(to_download)} ไฟล์ | ต้องลบ {len(to_delete)} ไฟล์"
    )

    total_tasks = len(to_download) + len(to_delete)
    completed = 0
    downloaded = 0
    deleted = 0
    errors: list[str] = []

    if total_tasks == 0:
        progress(1, 1, "ไฟล์ทั้งหมดเป็นเวอร์ชันล่าสุดแล้ว")
    else:
        progress(0, total_tasks, "กำลังเตรียมดาวน์โหลด...")

    if to_download:
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            future_to_item = {
                executor.submit(
                    download_file,
                    item["url"],
                    item["dest"],
                    item["hash"],
                ): item
                for item in to_download
            }

            for future in as_completed(future_to_item):
                item = future_to_item[future]
                rel_path = item["path"]
                completed += 1
                try:
                    future.result()
                    downloaded += 1
                    log(f"[OK] ดาวน์โหลดแล้ว: {rel_path}")
                except Exception as exc:  # noqa: BLE001
                    err_msg = f"{rel_path}: {exc}"
                    errors.append(err_msg)
                    log(f"[ERROR] โหลดไม่สำเร็จ {err_msg}")
                progress(completed, total_tasks, rel_path)

    for extra_path in to_delete:
        completed += 1
        rel_posix = extra_path.relative_to(minecraft_dir).as_posix()
        try:
            extra_path.unlink()
            deleted += 1
            log(f"[DEL] ลบไฟล์ส่วนเกิน: {rel_posix}")
        except OSError as exc:
            err_msg = f"ลบไฟล์ไม่สำเร็จ {rel_posix}: {exc}"
            errors.append(err_msg)
            log(f"[ERROR] {err_msg}")
        progress(completed, total_tasks, rel_posix)

    managed_top_dirs = {
        str(entry["path"]).replace("\\", "/").strip("/").split("/", 1)[0]
        for entry in manifest_files
        if "/" in str(entry["path"]).replace("\\", "/").strip("/")
    }
    _prune_empty_dirs(minecraft_dir, managed_top_dirs, ignore_list)

    return {
        "version": version,
        "downloaded": downloaded,
        "deleted": deleted,
        "up_to_date": up_to_date,
        "errors": errors,
    }


class ModpackUpdaterApp:
    """CustomTkinter desktop GUI for players to sync their .minecraft modpack."""

    def __init__(self) -> None:
        if ctk is None:
            raise RuntimeError(
                "ยังไม่ได้ติดตั้ง customtkinter กรุณารัน: pip install -r requirements.txt"
            )

        ctk.set_appearance_mode("System")
        ctk.set_default_color_theme("blue")

        self.settings_path = get_app_dir() / "settings.json"
        self.settings = load_settings(self.settings_path)
        save_settings(self.settings_path, self.settings)

        self.is_syncing = False

        self.root = ctk.CTk()
        self.root.title("Minecraft Modpack Sync")
        self.root.geometry("680x500")
        self.root.minsize(580, 440)

        self._build_ui()

    def _build_ui(self) -> None:
        self.root.grid_columnconfigure(0, weight=1)
        self.root.grid_rowconfigure(4, weight=1)

        header = ctk.CTkLabel(
            self.root,
            text="Minecraft Modpack Sync",
            font=ctk.CTkFont(size=22, weight="bold"),
        )
        header.grid(row=0, column=0, padx=20, pady=(18, 8), sticky="w")

        # Folder & Manifest URL form
        form_frame = ctk.CTkFrame(self.root)
        form_frame.grid(row=1, column=0, padx=20, pady=8, sticky="ew")
        form_frame.grid_columnconfigure(1, weight=1)

        mc_label = ctk.CTkLabel(form_frame, text="โฟลเดอร์ .minecraft:")
        mc_label.grid(row=0, column=0, padx=(12, 8), pady=(12, 6), sticky="w")

        self.mc_dir_var = ctk.StringVar(value=self.settings.get("minecraft_dir", ""))
        self.mc_dir_entry = ctk.CTkEntry(form_frame, textvariable=self.mc_dir_var)
        self.mc_dir_entry.grid(row=0, column=1, padx=4, pady=(12, 6), sticky="ew")
        self.mc_dir_entry.bind("<FocusOut>", lambda _e: self._save_current_settings())

        self.browse_btn = ctk.CTkButton(
            form_frame,
            text="เลือกโฟลเดอร์",
            width=120,
            command=self._browse_minecraft_dir,
        )
        self.browse_btn.grid(row=0, column=2, padx=(6, 12), pady=(12, 6))

        url_label = ctk.CTkLabel(form_frame, text="Manifest URL:")
        url_label.grid(row=1, column=0, padx=(12, 8), pady=(6, 12), sticky="w")

        self.manifest_url_var = ctk.StringVar(value=self.settings.get("manifest_url", ""))
        self.manifest_url_entry = ctk.CTkEntry(form_frame, textvariable=self.manifest_url_var)
        self.manifest_url_entry.grid(row=1, column=1, columnspan=2, padx=(4, 12), pady=(6, 12), sticky="ew")
        self.manifest_url_entry.bind("<FocusOut>", lambda _e: self._save_current_settings())

        # Sync action button
        self.sync_btn = ctk.CTkButton(
            self.root,
            text="อัปเดตม็อด (Sync Mods)",
            height=42,
            font=ctk.CTkFont(size=15, weight="bold"),
            command=self._start_sync,
        )
        self.sync_btn.grid(row=2, column=0, padx=20, pady=8, sticky="ew")

        # Progress bar & current status
        progress_frame = ctk.CTkFrame(self.root, fg_color="transparent")
        progress_frame.grid(row=3, column=0, padx=20, pady=(4, 6), sticky="ew")
        progress_frame.grid_columnconfigure(0, weight=1)

        self.status_label = ctk.CTkLabel(
            progress_frame,
            text="พร้อมใช้งาน - กดปุ่ม 'อัปเดตม็อด (Sync Mods)' เพื่อเริ่มต้น",
            anchor="w",
        )
        self.status_label.grid(row=0, column=0, sticky="ew", pady=(0, 4))

        self.progress_bar = ctk.CTkProgressBar(progress_frame)
        self.progress_bar.grid(row=1, column=0, sticky="ew")
        self.progress_bar.set(0)

        # Log output box
        self.log_box = ctk.CTkTextbox(self.root, state="disabled", wrap="word")
        self.log_box.grid(row=4, column=0, padx=20, pady=(4, 18), sticky="nsew")

    def _save_current_settings(self) -> None:
        self.settings["minecraft_dir"] = self.mc_dir_var.get().strip()
        self.settings["manifest_url"] = self.manifest_url_var.get().strip()
        save_settings(self.settings_path, self.settings)

    def _browse_minecraft_dir(self) -> None:
        initial = self.mc_dir_var.get().strip() or get_default_minecraft_dir()
        selected = filedialog.askdirectory(
            title="เลือกโฟลเดอร์ .minecraft",
            initialdir=initial if os.path.isdir(initial) else None,
        )
        if selected:
            self.mc_dir_var.set(selected)
            self._save_current_settings()
            self._append_log(f"บันทึกโฟลเดอร์ .minecraft แล้ว: {selected}")

    def _append_log(self, message: str) -> None:
        self.log_box.configure(state="normal")
        self.log_box.insert("end", message + "\n")
        self.log_box.see("end")
        self.log_box.configure(state="disabled")

    def _clear_log(self) -> None:
        self.log_box.configure(state="normal")
        self.log_box.delete("1.0", "end")
        self.log_box.configure(state="disabled")

    def _update_progress(self, done: int, total: int, current_file: str) -> None:
        ratio = min(max(done / total, 0.0), 1.0) if total > 0 else 1.0
        self.progress_bar.set(ratio)
        self.status_label.configure(text=f"กำลังดำเนินการ ({done}/{total}): {current_file}")

    def _set_controls_enabled(self, enabled: bool) -> None:
        state = "normal" if enabled else "disabled"
        self.sync_btn.configure(state=state)
        self.browse_btn.configure(state=state)
        self.mc_dir_entry.configure(state=state)
        self.manifest_url_entry.configure(state=state)

    def _start_sync(self) -> None:
        if self.is_syncing:
            return

        mc_dir_str = self.mc_dir_var.get().strip()
        manifest_url = self.manifest_url_var.get().strip()

        if not mc_dir_str:
            messagebox.showwarning("แจ้งเตือน", "กรุณาเลือกโฟลเดอร์ .minecraft ก่อน")
            return
        if not manifest_url:
            messagebox.showwarning("แจ้งเตือน", "กรุณาระบุ Manifest URL ก่อน")
            return

        self._save_current_settings()
        self.is_syncing = True
        self._set_controls_enabled(False)
        self._clear_log()
        self.progress_bar.set(0)
        self.status_label.configure(text="กำลังเชื่อมต่อและตรวจสอบไฟล์...")

        ignore_list = list(self.settings.get("ignore_list", DEFAULT_IGNORE_LIST))

        worker = threading.Thread(
            target=self._sync_worker,
            args=(Path(mc_dir_str), manifest_url, ignore_list),
            daemon=True,
        )
        worker.start()

    def _sync_worker(
        self,
        minecraft_dir: Path,
        manifest_url: str,
        ignore_list: list[str],
    ) -> None:
        try:
            summary = run_sync(
                minecraft_dir=minecraft_dir,
                manifest_url=manifest_url,
                ignore_list=ignore_list,
                on_progress=lambda d, t, f: self.root.after(0, self._update_progress, d, t, f),
                on_log=lambda msg: self.root.after(0, self._append_log, msg),
                max_workers=DEFAULT_MAX_WORKERS,
            )
            self.root.after(0, self._on_sync_finished, summary, None)
        except Exception as exc:  # noqa: BLE001
            self.root.after(0, self._on_sync_finished, None, exc)

    def _on_sync_finished(
        self,
        summary: dict[str, Any] | None,
        error: Exception | None,
    ) -> None:
        self.is_syncing = False
        self._set_controls_enabled(True)

        if error is not None:
            self.status_label.configure(text="เกิดข้อผิดพลาดระหว่างอัปเดต")
            self._append_log(f"[FATAL] {error}")
            messagebox.showerror("อัปเดตไม่สำเร็จ", f"เกิดข้อผิดพลาด:\n{error}")
            return

        assert summary is not None
        self.progress_bar.set(1.0)
        errors = summary["errors"]
        result_text = (
            f"เวอร์ชัน: {summary['version']}\n"
            f"ดาวน์โหลดสำเร็จ: {summary['downloaded']} ไฟล์\n"
            f"ไฟล์ตรงกันอยู่แล้ว: {summary['up_to_date']} ไฟล์\n"
            f"ลบไฟล์ส่วนเกิน: {summary['deleted']} ไฟล์"
        )

        if errors:
            self.status_label.configure(text=f"เสร็จสิ้น (มีข้อผิดพลาด {len(errors)} ไฟล์)")
            messagebox.showwarning(
                "อัปเดตเสร็จสิ้น (มีบางไฟล์ผิดพลาด)",
                f"{result_text}\nข้อผิดพลาด: {len(errors)} รายการ (ดูรายละเอียดในหน้าต่าง Log)",
            )
        else:
            self.status_label.configure(text="อัปเดต Modpack เสร็จสมบูรณ์!")
            messagebox.showinfo("อัปเดตเสร็จสิ้น", result_text)

    def run(self) -> None:
        """Start the CustomTkinter main event loop."""
        self.root.mainloop()


def main() -> None:
    """Entry point for launching the client GUI."""
    app = ModpackUpdaterApp()
    app.run()


if __name__ == "__main__":
    main()
