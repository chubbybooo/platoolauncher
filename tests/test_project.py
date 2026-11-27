"""Unit tests for admin_tool and client_gui core logic."""

from __future__ import annotations

import hashlib
import http.server
import json
import os
import socketserver
import stat
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR / "admin"))
sys.path.insert(0, str(ROOT_DIR / "client"))

import admin_gui  # noqa: E402
import admin_tool  # noqa: E402
import client_gui  # noqa: E402


class FakeSFTP:
    """In-memory mock of paramiko SFTPClient for testing recursive directory downloads."""

    def __init__(self, tree: dict[str, dict | bytes], fail_paths: set[str] | None = None) -> None:
        self.tree = tree
        self.fail_paths = fail_paths or set()

    def _lookup(self, remote_path: str) -> dict | bytes:
        parts = [p for p in remote_path.strip("/").split("/") if p]
        node: dict | bytes = self.tree
        for part in parts:
            if not isinstance(node, dict) or part not in node:
                raise FileNotFoundError(remote_path)
            node = node[part]
        return node

    def listdir_attr(self, remote_dir: str) -> list[SimpleNamespace]:
        node = self._lookup(remote_dir)
        if not isinstance(node, dict):
            raise NotADirectoryError(remote_dir)
        entries = []
        for name, child in node.items():
            if isinstance(child, dict):
                entries.append(
                    SimpleNamespace(filename=name, st_mode=stat.S_IFDIR | 0o755, st_size=0)
                )
            else:
                entries.append(
                    SimpleNamespace(filename=name, st_mode=stat.S_IFREG | 0o644, st_size=len(child))
                )
        return entries

    def get(self, remote_path: str, local_path: str) -> None:
        if remote_path in self.fail_paths:
            raise PermissionError(f"Locked file: {remote_path}")
        data = self._lookup(remote_path)
        if not isinstance(data, bytes):
            raise IsADirectoryError(remote_path)
        Path(local_path).write_bytes(data)


class TestAdminTool(unittest.TestCase):
    def test_build_manifest_scans_recursively_and_encodes_urls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "modpack_source"
            (source / "mods").mkdir(parents=True)
            (source / "config").mkdir(parents=True)
            (source / "resourcepacks").mkdir(parents=True)

            mod_file = source / "mods" / "awesome mod.jar"
            cfg_file = source / "config" / "server.toml"
            pack_file = source / "resourcepacks" / "pack.zip"
            gitkeep = source / "mods" / ".gitkeep"

            mod_bytes = b"mod-binary-content"
            cfg_bytes = b"port = 25565\n"
            pack_bytes = b"zip-bytes"

            mod_file.write_bytes(mod_bytes)
            cfg_file.write_bytes(cfg_bytes)
            pack_file.write_bytes(pack_bytes)
            gitkeep.write_bytes(b"")

            manifest_path = root / "manifest.json"
            manifest = admin_tool.build_manifest(
                source,
                manifest_path,
                "https://example.com/modpack_source/",
            )

            self.assertTrue(manifest_path.exists())
            loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(loaded["version"], manifest["version"])
            self.assertEqual(len(loaded["files"]), 3)

            by_path = {item["path"]: item for item in loaded["files"]}
            self.assertNotIn("mods/.gitkeep", by_path)
            self.assertEqual(
                by_path["mods/awesome mod.jar"]["hash"],
                hashlib.sha256(mod_bytes).hexdigest(),
            )
            self.assertEqual(
                by_path["mods/awesome mod.jar"]["url"],
                "https://example.com/modpack_source/mods/awesome%20mod.jar",
            )
            self.assertEqual(
                by_path["config/server.toml"]["hash"],
                hashlib.sha256(cfg_bytes).hexdigest(),
            )

    def test_build_manifest_warns_on_files_over_100mb(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "modpack_source"
            (source / "resourcepacks").mkdir(parents=True)
            big_file = source / "resourcepacks" / "huge_pack.zip"
            big_file.write_bytes(b"0" * 2048)

            manifest_path = root / "manifest.json"
            with patch.object(admin_tool, "GITHUB_MAX_FILE_SIZE", 1024):
                with patch("builtins.print") as mock_print:
                    admin_tool.build_manifest(
                        source,
                        manifest_path,
                        "https://example.com/modpack_source",
                    )

            printed_text = "\n".join(
                " ".join(str(arg) for arg in call.args) for call in mock_print.call_args_list
            )
            self.assertIn("100 MB", printed_text)
            self.assertIn("resourcepacks/huge_pack.zip", printed_text)

    def test_build_manifest_includes_news_when_provided(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "modpack_source"
            (source / "mods").mkdir(parents=True)
            (source / "mods" / "a.jar").write_bytes(b"abc")
            manifest_path = root / "manifest.json"

            manifest = admin_tool.build_manifest(
                source,
                manifest_path,
                "https://example.com/modpack_source",
                news={"title": "Patch 1.1", "body": "Added new mods"},
            )
            self.assertEqual(manifest["news"]["title"], "Patch 1.1")
            self.assertEqual(manifest["news"]["body"], "Added new mods")
            self.assertIn("date", manifest["news"])

    def test_download_dir_recursive_downloads_nested_world_and_handles_locked_file(self) -> None:
        fake_tree = {
            "world": {
                "level.dat": b"level-data",
                "session.lock": b"locked",
                "region": {
                    "r.0.0.mca": b"region-bytes-00",
                    "sub": {
                        "nested.dat": b"deep-nested",
                    },
                },
                "playerdata": {
                    "player-uuid.dat": b"player-inventory",
                },
            }
        }
        fake_sftp = FakeSFTP(fake_tree, fail_paths={"/world/session.lock"})
        stats = {"files": 0, "bytes": 0, "errors": []}

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "world"
            admin_tool.download_dir_recursive(fake_sftp, "/world", target, stats)

            self.assertEqual((target / "level.dat").read_bytes(), b"level-data")
            self.assertEqual((target / "region" / "r.0.0.mca").read_bytes(), b"region-bytes-00")
            self.assertEqual((target / "region" / "sub" / "nested.dat").read_bytes(), b"deep-nested")
            self.assertEqual(
                (target / "playerdata" / "player-uuid.dat").read_bytes(),
                b"player-inventory",
            )
            self.assertFalse((target / "session.lock").exists())
            self.assertEqual(stats["files"], 4)
            self.assertEqual(len(stats["errors"]), 1)
            self.assertIn("/world/session.lock", stats["errors"][0])

    def test_cleanup_old_backups_keeps_two_latest_dates_and_never_wipes_all(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            backup_root = Path(tmp)
            # 4 distinct dates (plus 2 backups on newest date) and 1 non-matching manual folder
            for name in (
                "world_2026-11-20_10-00",
                "world_2026-11-21_12-00",
                "world_2026-11-25_09-00",
                "world_2026-11-26_18-00",
                "world_2026-11-26_22-00",
                "custom_manual_save",
            ):
                (backup_root / name).mkdir()

            deleted = admin_tool.cleanup_old_backups(backup_root, keep_days=2)
            self.assertEqual(
                set(deleted),
                {"world_2026-11-20_10-00", "world_2026-11-21_12-00"},
            )
            remaining = {p.name for p in backup_root.iterdir()}
            self.assertEqual(
                remaining,
                {
                    "world_2026-11-25_09-00",
                    "world_2026-11-26_18-00",
                    "world_2026-11-26_22-00",
                    "custom_manual_save",
                },
            )

            # Even if the remaining 2 dates are very old, never delete all backups
            old_root = Path(tmp) / "very_old"
            old_root.mkdir()
            (old_root / "world_2025-01-01_10-00").mkdir()
            (old_root / "world_2025-01-05_10-00").mkdir()
            self.assertEqual(admin_tool.cleanup_old_backups(old_root, keep_days=2), [])
            self.assertEqual(len(list(old_root.iterdir())), 2)


class TestClientSync(unittest.TestCase):
    def test_is_ignored_and_safe_resolve_path(self) -> None:
        ignores = ["options.txt", "shaderpacks"]
        self.assertTrue(client_gui.is_ignored("options.txt", ignores))
        self.assertTrue(client_gui.is_ignored("mods/OPTIONS.TXT", ignores))
        self.assertTrue(client_gui.is_ignored("shaderpacks/Complementary.zip", ignores))
        self.assertFalse(client_gui.is_ignored("mods/sodium.jar", ignores))

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            safe = client_gui.safe_resolve_path(base, "mods/sodium.jar")
            self.assertEqual(safe, base.resolve() / "mods" / "sodium.jar")
            with self.assertRaises(ValueError):
                client_gui.safe_resolve_path(base, "../evil.txt")

    def test_plan_sync_identifies_downloads_deletions_and_ignores(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mc_dir = Path(tmp)
            (mc_dir / "mods").mkdir()
            (mc_dir / "shaderpacks").mkdir()
            (mc_dir / "saves" / "myworld").mkdir(parents=True)

            good_bytes = b"good-mod"
            bad_bytes = b"corrupted-mod"
            new_bytes = b"new-mod"

            (mc_dir / "mods" / "good.jar").write_bytes(good_bytes)
            (mc_dir / "mods" / "broken.jar").write_bytes(b"old-data")
            (mc_dir / "mods" / "extra_old.jar").write_bytes(b"remove-me")
            (mc_dir / "mods" / "options.txt").write_bytes(b"keep-ignored")
            (mc_dir / "shaderpacks" / "pack.zip").write_bytes(b"keep-shader")
            (mc_dir / "saves" / "myworld" / "level.dat").write_bytes(b"keep-save")

            manifest_files = [
                {
                    "path": "mods/good.jar",
                    "hash": hashlib.sha256(good_bytes).hexdigest(),
                    "url": "http://localhost/mods/good.jar",
                },
                {
                    "path": "mods/broken.jar",
                    "hash": hashlib.sha256(bad_bytes).hexdigest(),
                    "url": "http://localhost/mods/broken.jar",
                },
                {
                    "path": "mods/new.jar",
                    "hash": hashlib.sha256(new_bytes).hexdigest(),
                    "url": "http://localhost/mods/new.jar",
                },
            ]

            to_download, to_delete, up_to_date = client_gui.plan_sync(
                mc_dir,
                manifest_files,
                client_gui.DEFAULT_IGNORE_LIST,
            )

            self.assertEqual(up_to_date, 1)
            self.assertEqual({item["path"] for item in to_download}, {"mods/broken.jar", "mods/new.jar"})
            self.assertEqual(to_delete, [mc_dir / "mods" / "extra_old.jar"])

    def test_run_sync_end_to_end_with_local_http_server(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            server_root = root / "remote"
            (server_root / "mods").mkdir(parents=True)
            (server_root / "config").mkdir(parents=True)

            files_data = {
                "mods/mod1.jar": b"mod1-bytes",
                "mods/mod2.jar": b"mod2-bytes",
                "mods/mod3.jar": b"mod3-bytes",
                "mods/mod4.jar": b"mod4-bytes",
                "mods/mod5.jar": b"mod5-bytes",
                "config/settings.cfg": b"difficulty=hard",
            }
            for rel, data in files_data.items():
                dest = server_root / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(data)

            class QuietHandler(http.server.SimpleHTTPRequestHandler):
                def __init__(self, *args, **kwargs):
                    super().__init__(*args, directory=str(server_root), **kwargs)

                def log_message(self, format, *args):  # noqa: A002
                    pass

            httpd = socketserver.TCPServer(("127.0.0.1", 0), QuietHandler)
            port = httpd.server_address[1]
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()

            try:
                base_url = f"http://127.0.0.1:{port}"
                manifest = {
                    "version": "2026-11-26_19-30-00",
                    "files": [
                        {
                            "path": rel,
                            "hash": hashlib.sha256(data).hexdigest(),
                            "url": f"{base_url}/{rel}",
                        }
                        for rel, data in files_data.items()
                    ],
                }
                (server_root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

                mc_dir = root / ".minecraft"
                (mc_dir / "mods").mkdir(parents=True)
                (mc_dir / "mods" / "mod1.jar").write_bytes(b"mod1-bytes")  # already up-to-date
                (mc_dir / "mods" / "outdated.jar").write_bytes(b"delete-me")
                (mc_dir / "saves" / "world1").mkdir(parents=True)
                (mc_dir / "saves" / "world1" / "level.dat").write_bytes(b"player-world")

                progress_events = []
                summary = client_gui.run_sync(
                    minecraft_dir=mc_dir,
                    manifest_url=f"{base_url}/manifest.json",
                    ignore_list=client_gui.DEFAULT_IGNORE_LIST,
                    on_progress=lambda d, t, f: progress_events.append((d, t, f)),
                    max_workers=5,
                )

                self.assertEqual(summary["errors"], [])
                self.assertEqual(summary["up_to_date"], 1)
                self.assertEqual(summary["downloaded"], 5)
                self.assertEqual(summary["deleted"], 1)
                self.assertFalse((mc_dir / "mods" / "outdated.jar").exists())
                self.assertTrue((mc_dir / "saves" / "world1" / "level.dat").exists())
                for rel, data in files_data.items():
                    self.assertEqual((mc_dir / rel).read_bytes(), data)
                self.assertGreaterEqual(len(progress_events), 6)
            finally:
                httpd.shutdown()
                httpd.server_close()

    def test_list_installed_mods_scans_jar_and_disabled_sorted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mc_dir = Path(tmp)
            self.assertEqual(client_gui.list_installed_mods(mc_dir), [])

            mods_dir = mc_dir / "mods"
            mods_dir.mkdir()
            (mods_dir / "zeta-mod.jar.disabled").write_bytes(b"12345")
            (mods_dir / "Alpha-mod.JAR").write_bytes(b"123")
            (mods_dir / "readme.txt").write_text("ignore me", encoding="utf-8")

            mods = client_gui.list_installed_mods(mc_dir)
            self.assertEqual(
                mods,
                [
                    {"name": "Alpha-mod.JAR", "size": 3, "enabled": True},
                    {"name": "zeta-mod.jar.disabled", "size": 5, "enabled": False},
                ],
            )

    def test_toggle_mod_enabled_renames_between_jar_and_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mc_dir = Path(tmp)
            mods_dir = mc_dir / "mods"
            mods_dir.mkdir()
            (mods_dir / "sodium.jar").write_bytes(b"jar-bytes")

            off = client_gui.toggle_mod_enabled(mc_dir, "sodium.jar")
            self.assertEqual(off["name"], "sodium.jar.disabled")
            self.assertFalse(off["enabled"])
            self.assertTrue((mods_dir / "sodium.jar.disabled").is_file())

            on = client_gui.toggle_mod_enabled(mc_dir, "sodium.jar.disabled")
            self.assertEqual(on["name"], "sodium.jar")
            self.assertTrue(on["enabled"])
            self.assertTrue((mods_dir / "sodium.jar").is_file())

    def test_client_and_admin_api_basic_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mc_dir = root / ".minecraft"
            mc_dir.mkdir()
            with patch.object(client_gui, "get_default_minecraft_dir", return_value=str(mc_dir)):
                client_api = client_gui.ClientApi(settings_path=root / "settings.json")
                c_state = client_api.get_state()
                self.assertIn("settings", c_state)
                self.assertEqual(c_state["mods"], [])

            admin_base = root / "admin"
            admin_base.mkdir()
            admin_api = admin_gui.AdminApi(base_dir=admin_base)
            a_state = admin_api.get_state()
            self.assertIn("config", a_state)
            saved_news = admin_api.save_news("Hello", "Server updated")
            self.assertEqual(saved_news["news"]["title"], "Hello")
            self.assertEqual(admin_api.set_theme("dark")["theme"], "dark")
            self.assertEqual(client_api.set_theme("dark")["theme"], "dark")

    def test_client_check_updates_detects_missing_and_synced_states(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            server_root = root / "remote"
            (server_root / "mods").mkdir(parents=True)
            mod_bytes = b"sample-mod"
            (server_root / "mods" / "a.jar").write_bytes(mod_bytes)

            class QuietHandler(http.server.SimpleHTTPRequestHandler):
                def __init__(self, *args, **kwargs):
                    super().__init__(*args, directory=str(server_root), **kwargs)

                def log_message(self, format, *args):  # noqa: A002
                    pass

            httpd = socketserver.TCPServer(("127.0.0.1", 0), QuietHandler)
            port = httpd.server_address[1]
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()

            try:
                base_url = f"http://127.0.0.1:{port}"
                manifest = {
                    "version": "2026-11-26_20-35-00",
                    "news": {"title": "Update", "body": "New mod"},
                    "files": [
                        {
                            "path": "mods/a.jar",
                            "hash": hashlib.sha256(mod_bytes).hexdigest(),
                            "url": f"{base_url}/mods/a.jar",
                        }
                    ],
                }
                (server_root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

                mc_dir = root / ".minecraft"
                mc_dir.mkdir()
                api = client_gui.ClientApi(settings_path=root / "settings.json")
                api.save_config(str(mc_dir), f"{base_url}/manifest.json")

                before = api.check_updates()
                self.assertTrue(before["ok"])
                self.assertTrue(before["has_updates"])
                self.assertEqual(before["to_download"], 1)
                self.assertEqual(before["news"]["title"], "Update")

                client_gui.run_sync(mc_dir, f"{base_url}/manifest.json", client_gui.DEFAULT_IGNORE_LIST)
                after = api.check_updates()
                self.assertTrue(after["ok"])
                self.assertFalse(after["has_updates"])
                self.assertEqual(after["to_download"], 0)
            finally:
                httpd.shutdown()
                httpd.server_close()


if __name__ == "__main__":
    unittest.main()
