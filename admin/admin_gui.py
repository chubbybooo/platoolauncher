"""PyWebView desktop Admin GUI (Light Pastel Pink Modrinth style) for managing modpack & backups."""

from __future__ import annotations

import ctypes
import inspect
import json
import os
import shutil
import subprocess
import sys
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

try:
    import webview
except ImportError:  # pragma: no cover - checked when launching GUI
    webview = None  # type: ignore[assignment]

ADMIN_DIR = Path(__file__).resolve().parent
if str(ADMIN_DIR) not in sys.path:
    sys.path.insert(0, str(ADMIN_DIR))

import admin_tool  # noqa: E402


def get_app_dir() -> Path:
    """Return directory containing admin_config.json (works for dev and PyInstaller --onefile)."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return ADMIN_DIR


def get_resource_path(rel_path: str) -> Path:
    """Resolve bundled UI assets in both dev mode and PyInstaller --onefile (_MEIPASS)."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(getattr(sys, "_MEIPASS")) / rel_path
    return ADMIN_DIR / rel_path


def get_default_admin_config() -> dict[str, Any]:
    """Return default admin configuration structure."""
    return {
        "source_dir": "../modpack_source",
        "manifest_output": "../manifest.json",
        "base_url": "https://raw.githubusercontent.com/chubbybooo/platoolauncher/main/modpack_source",
        "theme": "light",
        "news": {
            "title": "ยินดีต้อนรับสู่ Platoo Server!",
            "body": "กดปุ่มอัปเดตม็อดเพื่อรับไฟล์เวอร์ชันล่าสุดก่อนเข้าเล่นได้เลย",
        },
        "sftp": {
            "host": "your.server.ip",
            "port": 22,
            "username": "your_username",
            "password": "your_password",
            "remote_worlds": ["/world", "/world_nether", "/world_the_end"],
            "backup_dir": "../backups",
            "keep_backup_days": 2,
        },
    }


def load_or_create_admin_config(config_path: Path) -> dict[str, Any]:
    """Load admin_config.json, creating a default file if it does not exist yet."""
    defaults = get_default_admin_config()
    if not config_path.exists():
        save_admin_config(config_path, defaults)
        return defaults

    data = admin_tool.load_config(config_path)
    merged = {**defaults, **data}
    merged["news"] = {**defaults["news"], **(data.get("news") or {})}
    merged["sftp"] = {**defaults["sftp"], **(data.get("sftp") or {})}
    return merged


def save_admin_config(config_path: Path, data: dict[str, Any]) -> None:
    """Write admin_config.json safely."""
    config_path.parent.mkdir(parents=True, exist_ok=True)
    with config_path.open("w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2, ensure_ascii=False)


def list_source_files(source_dir: Path) -> list[dict[str, Any]]:
    """List all files inside modpack_source with relative path, size, and >100MB warning flag."""
    if not source_dir.exists():
        return []

    items: list[dict[str, Any]] = []
    for root, _, filenames in os.walk(source_dir):
        root_path = Path(root)
        for name in filenames:
            if name in admin_tool.IGNORED_SOURCE_FILES:
                continue
            full_path = root_path / name
            size_bytes = full_path.stat().st_size
            items.append(
                {
                    "path": full_path.relative_to(source_dir).as_posix(),
                    "size": size_bytes,
                    "oversized": size_bytes > admin_tool.GITHUB_MAX_FILE_SIZE,
                }
            )
    items.sort(key=lambda entry: entry["path"].lower())
    return items


def list_backups(backup_dir: Path) -> list[dict[str, Any]]:
    """List existing world backup directories sorted newest first."""
    if not backup_dir.is_dir():
        return []

    backups: list[dict[str, Any]] = []
    for entry in backup_dir.iterdir():
        if entry.is_dir():
            stat_info = entry.stat()
            backups.append(
                {
                    "name": entry.name,
                    "path": str(entry.resolve()),
                    "modified": datetime.fromtimestamp(stat_info.st_mtime).strftime(
                        "%Y-%m-%d %H:%M"
                    ),
                }
            )
    backups.sort(key=lambda item: item["name"], reverse=True)
    return backups


def open_folder_in_explorer(folder: Path) -> None:
    """Open a local directory in the OS file explorer."""
    folder.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        os.startfile(str(folder))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(folder)])
    else:
        subprocess.Popen(["xdg-open", str(folder)])


def _get_open_dialog_type() -> Any:
    """Return pywebview open-file dialog constant across v4/v5+."""
    file_dialog = getattr(webview, "FileDialog", None)
    if file_dialog is not None and hasattr(file_dialog, "OPEN"):
        return file_dialog.OPEN
    return getattr(webview, "OPEN_DIALOG", 10)


class AdminApi:
    """JS-Python bridge exposed to the pywebview Admin frontend."""

    def __init__(self, base_dir: Path | None = None) -> None:
        self.base_dir = base_dir or get_app_dir()
        self.config_path = self.base_dir / "admin_config.json"
        self.config = load_or_create_admin_config(self.config_path)
        self._window: Any = None
        self._task_lock = threading.Lock()
        self.is_busy = False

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

    def _source_dir(self) -> Path:
        return admin_tool.resolve_path(
            self.base_dir, self.config.get("source_dir", "../modpack_source")
        )

    def _manifest_output(self) -> Path:
        return admin_tool.resolve_path(
            self.base_dir, self.config.get("manifest_output", "../manifest.json")
        )

    def _backup_dir(self) -> Path:
        sftp_cfg = self.config.get("sftp", {})
        return admin_tool.resolve_path(
            self.base_dir, sftp_cfg.get("backup_dir", "../backups")
        )

    def get_state(self) -> dict[str, Any]:
        source_dir = self._source_dir()
        backup_dir = self._backup_dir()
        return {
            "config": self.config,
            "source_files": list_source_files(source_dir),
            "backups": list_backups(backup_dir),
            "source_dir_abs": str(source_dir),
            "manifest_output_abs": str(self._manifest_output()),
            "is_busy": self.is_busy,
        }

    def refresh_files(self) -> dict[str, Any]:
        return {
            "source_files": list_source_files(self._source_dir()),
            "backups": list_backups(self._backup_dir()),
        }

    def add_mod_files(self) -> dict[str, Any]:
        if self._window is None or webview is None:
            return {"added": 0, "source_files": list_source_files(self._source_dir())}

        selected = self._window.create_file_dialog(
            _get_open_dialog_type(),
            allow_multiple=True,
            file_types=("Minecraft Mods (*.jar;*.zip)", "All files (*.*)"),
        )
        if not selected:
            return {"added": 0, "source_files": list_source_files(self._source_dir())}

        mods_dest = self._source_dir() / "mods"
        mods_dest.mkdir(parents=True, exist_ok=True)
        copied = 0
        for raw_file in selected:
            src_path = Path(str(raw_file))
            if src_path.is_file():
                shutil.copy2(src_path, mods_dest / src_path.name)
                copied += 1

        return {"added": copied, "source_files": list_source_files(self._source_dir())}

    def open_source_folder(self) -> dict[str, Any]:
        source_dir = self._source_dir()
        (source_dir / "mods").mkdir(parents=True, exist_ok=True)
        open_folder_in_explorer(source_dir)
        return {"ok": True}

    def open_backup_folder(self, folder_path: str | None = None) -> dict[str, Any]:
        target = Path(folder_path) if folder_path else self._backup_dir()
        open_folder_in_explorer(target)
        return {"ok": True}

    def save_news(self, title: str, body: str) -> dict[str, Any]:
        self.config["news"] = {
            "title": str(title).strip(),
            "body": str(body).strip(),
        }
        save_admin_config(self.config_path, self.config)
        return {"ok": True, "news": self.config["news"]}

    def set_theme(self, theme: str) -> dict[str, Any]:
        chosen = "dark" if str(theme).strip().lower() == "dark" else "light"
        self.config["theme"] = chosen
        save_admin_config(self.config_path, self.config)
        return {"ok": True, "theme": chosen}

    def save_config_form(self, new_config: dict[str, Any]) -> dict[str, Any]:
        self.config["source_dir"] = str(new_config.get("source_dir", "../modpack_source")).strip()
        self.config["manifest_output"] = str(
            new_config.get("manifest_output", "../manifest.json")
        ).strip()
        self.config["base_url"] = str(new_config.get("base_url", "")).strip()

        sftp_in = new_config.get("sftp", {})
        raw_worlds = sftp_in.get("remote_worlds", [])
        if isinstance(raw_worlds, str):
            worlds = [line.strip() for line in raw_worlds.splitlines() if line.strip()]
        else:
            worlds = [str(w).strip() for w in raw_worlds if str(w).strip()]

        self.config["sftp"] = {
            "host": str(sftp_in.get("host", "")).strip(),
            "port": int(sftp_in.get("port", 22) or 22),
            "username": str(sftp_in.get("username", "")).strip(),
            "password": str(sftp_in.get("password", "")),
            "remote_worlds": worlds or ["/world", "/world_nether", "/world_the_end"],
            "backup_dir": str(sftp_in.get("backup_dir", "../backups")).strip(),
            "keep_backup_days": max(1, int(sftp_in.get("keep_backup_days", 2) or 2)),
        }
        save_admin_config(self.config_path, self.config)
        return self.get_state()

    def run_publish(self, push_to_git: bool = True, commit_message: str = "") -> dict[str, Any]:
        with self._task_lock:
            if self.is_busy:
                return {"started": False, "error": "กำลังทำงานอื่นอยู่ กรุณารอสักครู่"}
            if not str(self.config.get("base_url", "")).strip():
                return {"started": False, "error": "กรุณาระบุ base_url ในหน้าตั้งค่าก่อน"}

            self.is_busy = True
            thread = threading.Thread(
                target=self._publish_worker,
                args=(push_to_git, commit_message),
                daemon=True,
            )
            thread.start()
            return {"started": True}

    def _publish_worker(self, push_to_git: bool, commit_message: str) -> None:
        try:
            source_dir = self._source_dir()
            manifest_output = self._manifest_output()
            base_url = str(self.config.get("base_url", "")).strip()
            news = self.config.get("news")

            manifest = admin_tool.build_manifest(
                source_dir=source_dir,
                manifest_output=manifest_output,
                base_url=base_url,
                news=news,
                on_log=lambda msg: self._emit_js("onAdminLog", {"message": msg}),
            )

            git_result = None
            if push_to_git:
                repo_dir = manifest_output.parent
                git_result = admin_tool.git_publish_modpack(
                    repo_dir=repo_dir,
                    commit_message=commit_message or f"Update modpack {manifest['version']}",
                    on_log=lambda msg: self._emit_js("onAdminLog", {"message": msg}),
                )

            self._emit_js(
                "onAdminTaskDone",
                {
                    "ok": True,
                    "task": "publish",
                    "manifest": manifest,
                    "git": git_result,
                    "source_files": list_source_files(source_dir),
                },
            )
        except Exception as exc:  # noqa: BLE001
            self._emit_js(
                "onAdminTaskDone",
                {"ok": False, "task": "publish", "error": str(exc)},
            )
        finally:
            self.is_busy = False

    def run_sftp_backup(self) -> dict[str, Any]:
        with self._task_lock:
            if self.is_busy:
                return {"started": False, "error": "กำลังทำงานอื่นอยู่ กรุณารอสักครู่"}
            self.is_busy = True
            thread = threading.Thread(target=self._backup_worker, daemon=True)
            thread.start()
            return {"started": True}

    def _backup_worker(self) -> None:
        try:
            target = admin_tool.backup_worlds_sftp(
                self.config,
                self.base_dir,
                on_log=lambda msg: self._emit_js("onAdminLog", {"message": msg}),
            )
            self._emit_js(
                "onAdminTaskDone",
                {
                    "ok": True,
                    "task": "backup",
                    "backup_path": str(target),
                    "backups": list_backups(self._backup_dir()),
                },
            )
        except Exception as exc:  # noqa: BLE001
            self._emit_js(
                "onAdminTaskDone",
                {"ok": False, "task": "backup", "error": str(exc)},
            )
        finally:
            self.is_busy = False


def set_windows_app_id(app_id: str) -> None:
    """Set Windows AppUserModelID so the taskbar displays the custom admin icon."""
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
    """Entry point for launching the pywebview Admin GUI."""
    admin_tool.configure_utf8_io()
    if webview is None:
        raise RuntimeError(
            "ยังไม่ได้ติดตั้ง pywebview กรุณารัน: python -m pip install -r requirements.txt"
        )

    ui_file = get_resource_path("ui/index.html")
    if not ui_file.exists():
        raise FileNotFoundError(f"ไม่พบไฟล์ UI: {ui_file}")

    ico_file = get_resource_path("ui/icon.ico")
    window_title = "Platoo Admin - Modpack Publisher & SFTP Backup"
    set_windows_app_id("platoo.launcher.admin")

    api = AdminApi()
    window = webview.create_window(
        window_title,
        url=ui_file.as_uri(),
        js_api=api,
        width=1120,
        height=740,
        min_size=(900, 620),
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
