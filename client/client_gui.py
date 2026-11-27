"""PyWebView desktop client (Modrinth-inspired Light Pastel Pink UI) for syncing Minecraft modpacks."""

from __future__ import annotations

import ctypes
import hashlib
import inspect
import json
import os
import subprocess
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
    import webview
except ImportError:  # pragma: no cover - checked when launching GUI
    webview = None  # type: ignore[assignment]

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


def get_resource_path(rel_path: str) -> Path:
    """Resolve bundled UI assets in both dev mode and PyInstaller --onefile (_MEIPASS)."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(getattr(sys, "_MEIPASS")) / rel_path
    return Path(__file__).resolve().parent / rel_path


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
        "last_version": "",
        "theme": "light",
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


def list_installed_mods(minecraft_dir: Path) -> list[dict[str, Any]]:
    """Scan .minecraft/mods for .jar and .jar.disabled files sorted case-insensitively."""
    mods_dir = minecraft_dir / "mods"
    if not mods_dir.is_dir():
        return []

    mods: list[dict[str, Any]] = []
    for entry in mods_dir.iterdir():
        if not entry.is_file():
            continue
        lower_name = entry.name.lower()
        if lower_name.endswith(".jar"):
            mods.append({"name": entry.name, "size": entry.stat().st_size, "enabled": True})
        elif lower_name.endswith(".jar.disabled"):
            mods.append({"name": entry.name, "size": entry.stat().st_size, "enabled": False})
    mods.sort(key=lambda item: item["name"].lower())
    return mods


def toggle_mod_enabled(minecraft_dir: Path, filename: str) -> dict[str, Any]:
    """Toggle a mod between .jar and .jar.disabled inside .minecraft/mods."""
    if not filename or "/" in filename or "\\" in filename or filename in {".", ".."}:
        raise ValueError(f"ชื่อไฟล์ม็อดไม่ถูกต้อง: {filename}")

    mods_dir = (minecraft_dir / "mods").resolve()
    target = (mods_dir / filename).resolve()
    try:
        target.relative_to(mods_dir)
    except ValueError as exc:
        raise ValueError(f"เส้นทางไฟล์ม็อดไม่ถูกต้อง: {filename}") from exc

    if not target.is_file():
        raise FileNotFoundError(f"ไม่พบไฟล์ม็อด: {filename}")

    lower_name = target.name.lower()
    if lower_name.endswith(".jar.disabled"):
        new_name = target.name[:-9]  # strip ".disabled"
        new_enabled = True
    elif lower_name.endswith(".jar"):
        new_name = target.name + ".disabled"
        new_enabled = False
    else:
        raise ValueError(f"รองรับเฉพาะไฟล์ .jar หรือ .jar.disabled: {filename}")

    new_target = mods_dir / new_name
    os.replace(target, new_target)
    return {
        "name": new_target.name,
        "enabled": new_enabled,
        "size": new_target.stat().st_size,
    }


def open_folder_in_explorer(folder: Path) -> None:
    """Open a directory in the OS file explorer, creating it first if needed."""
    folder.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        os.startfile(str(folder))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(folder)])
    else:
        subprocess.Popen(["xdg-open", str(folder)])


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


def fetch_remote_manifest_info(manifest_url: str) -> dict[str, Any]:
    """Fetch remote manifest metadata (version, file count, and optional server news)."""
    data = _fetch_manifest(manifest_url, timeout=15)
    news = data.get("news") if isinstance(data.get("news"), dict) else None
    return {
        "version": str(data.get("version", "")),
        "file_count": len(data.get("files", [])),
        "news": news,
    }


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
        for root, _, _ in os.walk(managed_root, topdown=False):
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
    news = manifest.get("news") if isinstance(manifest.get("news"), dict) else None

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
        "news": news,
    }


def _get_folder_dialog_type() -> Any:
    """Return the pywebview folder dialog constant across v4/v5+."""
    file_dialog = getattr(webview, "FileDialog", None)
    if file_dialog is not None and hasattr(file_dialog, "FOLDER"):
        return file_dialog.FOLDER
    return getattr(webview, "FOLDER_DIALOG", 20)


class ClientApi:
    """JS-Python bridge exposed to the pywebview Client frontend."""

    def __init__(self, settings_path: Path | None = None) -> None:
        self.settings_path = settings_path or (get_app_dir() / "settings.json")
        self.settings = load_settings(self.settings_path)
        save_settings(self.settings_path, self.settings)
        self._window: Any = None
        self._sync_lock = threading.Lock()
        self.is_syncing = False

    def attach_window(self, window: Any) -> None:
        self._window = window

    def _emit_js(self, fn_name: str, payload: Any) -> None:
        if self._window is None:
            return
        try:
            serialized = json.dumps(payload, ensure_ascii=False)
            self._window.evaluate_js(f"window.{fn_name}({serialized})")
        except Exception:  # noqa: BLE001
            pass

    def get_state(self) -> dict[str, Any]:
        mc_dir = Path(self.settings.get("minecraft_dir") or get_default_minecraft_dir())
        mods = list_installed_mods(mc_dir)
        return {
            "settings": self.settings,
            "mods": mods,
            "is_syncing": self.is_syncing,
        }

    def refresh_mods(self) -> list[dict[str, Any]]:
        mc_dir = Path(self.settings.get("minecraft_dir") or get_default_minecraft_dir())
        return list_installed_mods(mc_dir)

    def toggle_mod(self, filename: str) -> dict[str, Any]:
        mc_dir = Path(self.settings.get("minecraft_dir") or get_default_minecraft_dir())
        result = toggle_mod_enabled(mc_dir, filename)
        return {"toggled": result, "mods": list_installed_mods(mc_dir)}

    def browse_minecraft_dir(self) -> dict[str, Any]:
        if self._window is None or webview is None:
            return {"selected": False, "settings": self.settings}
        current = self.settings.get("minecraft_dir", "")
        initial = current if os.path.isdir(current) else get_default_minecraft_dir()
        result = self._window.create_file_dialog(
            _get_folder_dialog_type(),
            directory=initial if os.path.isdir(initial) else "",
        )
        if result and len(result) > 0:
            chosen = str(result[0])
            self.settings["minecraft_dir"] = chosen
            save_settings(self.settings_path, self.settings)
            return {
                "selected": True,
                "minecraft_dir": chosen,
                "mods": list_installed_mods(Path(chosen)),
            }
        return {"selected": False, "minecraft_dir": current}

    def open_minecraft_dir(self) -> dict[str, Any]:
        mc_dir = Path(self.settings.get("minecraft_dir") or get_default_minecraft_dir())
        open_folder_in_explorer(mc_dir)
        return {"ok": True, "path": str(mc_dir)}

    def open_mods_dir(self) -> dict[str, Any]:
        mc_dir = Path(self.settings.get("minecraft_dir") or get_default_minecraft_dir())
        mods_dir = mc_dir / "mods"
        open_folder_in_explorer(mods_dir)
        return {"ok": True, "path": str(mods_dir)}

    def save_config(
        self,
        minecraft_dir: str,
        manifest_url: str,
        ignore_list: list[str] | None = None,
    ) -> dict[str, Any]:
        self.settings["minecraft_dir"] = str(minecraft_dir).strip()
        self.settings["manifest_url"] = str(manifest_url).strip()
        if isinstance(ignore_list, list):
            cleaned = [str(item).strip() for item in ignore_list if str(item).strip()]
            self.settings["ignore_list"] = cleaned if cleaned else list(DEFAULT_IGNORE_LIST)
        save_settings(self.settings_path, self.settings)
        mc_path = Path(self.settings["minecraft_dir"] or get_default_minecraft_dir())
        return {"ok": True, "settings": self.settings, "mods": list_installed_mods(mc_path)}

    def fetch_manifest_info(self) -> dict[str, Any]:
        url = str(self.settings.get("manifest_url", "")).strip()
        if not url:
            return {"ok": False, "error": "ยังไม่ได้ระบุ Manifest URL"}
        try:
            info = fetch_remote_manifest_info(url)
            return {"ok": True, **info}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}

    def set_theme(self, theme: str) -> dict[str, Any]:
        chosen = "dark" if str(theme).strip().lower() == "dark" else "light"
        self.settings["theme"] = chosen
        save_settings(self.settings_path, self.settings)
        return {"ok": True, "theme": chosen}

    def check_updates(self) -> dict[str, Any]:
        mc_dir_str = str(self.settings.get("minecraft_dir", "")).strip()
        url = str(self.settings.get("manifest_url", "")).strip()
        if not url:
            return {"ok": False, "error": "ยังไม่ได้ระบุ Manifest URL"}
        try:
            manifest = _fetch_manifest(url, timeout=15)
            ignore_list = list(self.settings.get("ignore_list", DEFAULT_IGNORE_LIST))
            mc_path = Path(mc_dir_str or get_default_minecraft_dir())
            to_download, to_delete, up_to_date = plan_sync(
                mc_path,
                manifest["files"],
                ignore_list,
            )
            news = manifest.get("news") if isinstance(manifest.get("news"), dict) else None
            return {
                "ok": True,
                "has_updates": bool(to_download or to_delete),
                "to_download": len(to_download),
                "to_delete": len(to_delete),
                "up_to_date": up_to_date,
                "remote_version": str(manifest.get("version", "")),
                "news": news,
            }
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}

    def start_sync(self) -> dict[str, Any]:
        with self._sync_lock:
            if self.is_syncing:
                return {"started": False, "error": "กำลังซิงค์อยู่แล้ว"}
            mc_dir_str = str(self.settings.get("minecraft_dir", "")).strip()
            manifest_url = str(self.settings.get("manifest_url", "")).strip()
            if not mc_dir_str:
                return {"started": False, "error": "กรุณาเลือกโฟลเดอร์ .minecraft ก่อน"}
            if not manifest_url:
                return {"started": False, "error": "กรุณาระบุ Manifest URL ก่อน"}

            self.is_syncing = True
            ignore_list = list(self.settings.get("ignore_list", DEFAULT_IGNORE_LIST))
            thread = threading.Thread(
                target=self._run_sync_worker,
                args=(Path(mc_dir_str), manifest_url, ignore_list),
                daemon=True,
            )
            thread.start()
            return {"started": True}

    def _run_sync_worker(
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
                on_progress=lambda d, t, f: self._emit_js(
                    "onSyncProgress",
                    {"done": d, "total": t, "file": f},
                ),
                on_log=lambda msg: self._emit_js("onSyncLog", {"message": msg}),
                max_workers=DEFAULT_MAX_WORKERS,
            )
            self.settings["last_version"] = str(summary["version"])
            save_settings(self.settings_path, self.settings)
            self._emit_js(
                "onSyncDone",
                {
                    "ok": True,
                    "summary": summary,
                    "mods": list_installed_mods(minecraft_dir),
                    "settings": self.settings,
                },
            )
        except Exception as exc:  # noqa: BLE001
            self._emit_js("onSyncDone", {"ok": False, "error": str(exc)})
        finally:
            self.is_syncing = False


def set_windows_app_id(app_id: str) -> None:
    """Set Windows AppUserModelID so the taskbar displays the custom launcher icon."""
    if os.name != "nt":
        return
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(app_id)
    except Exception:  # noqa: BLE001
        pass


def apply_windows_icon(window_title: str, ico_path: Path) -> None:
    """Apply a .ico file to the Windows window title bar and taskbar button."""
    if os.name != "nt" or not ico_path.exists():
        return
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.FindWindowW(None, window_title)
        if not hwnd:
            return
        image_icon = 1
        lr_loadfromfile = 0x00000010
        lr_defaultsize = 0x00000040
        wm_seticon = 0x0080
        hicon_small = user32.LoadImageW(0, str(ico_path), image_icon, 16, 16, lr_loadfromfile)
        hicon_big = user32.LoadImageW(
            0, str(ico_path), image_icon, 0, 0, lr_loadfromfile | lr_defaultsize
        )
        if hicon_small:
            user32.SendMessageW(hwnd, wm_seticon, 0, hicon_small)
        if hicon_big:
            user32.SendMessageW(hwnd, wm_seticon, 1, hicon_big)
    except Exception:  # noqa: BLE001
        pass


def main() -> None:
    """Entry point for launching the pywebview Client GUI."""
    if webview is None:
        raise RuntimeError(
            "ยังไม่ได้ติดตั้ง pywebview กรุณารัน: python -m pip install -r requirements.txt"
        )

    ui_file = get_resource_path("ui/index.html")
    if not ui_file.exists():
        raise FileNotFoundError(f"ไม่พบไฟล์ UI: {ui_file}")

    ico_file = get_resource_path("ui/icon.ico")
    window_title = "Platoo Launcher - Minecraft Modpack Sync"
    set_windows_app_id("platoo.launcher.client")

    api = ClientApi()
    window = webview.create_window(
        window_title,
        url=ui_file.as_uri(),
        js_api=api,
        width=1120,
        height=720,
        min_size=(900, 600),
        background_color="#FFF9FB",
    )
    api.attach_window(window)
    if ico_file.exists():
        window.events.shown += lambda: apply_windows_icon(window_title, ico_file)

    start_kwargs: dict[str, Any] = {}
    if ico_file.exists() and "icon" in inspect.signature(webview.start).parameters:
        start_kwargs["icon"] = str(ico_file)
    webview.start(**start_kwargs)


if __name__ == "__main__":
    main()
