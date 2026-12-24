#!/usr/bin/env python3
"""一键启动器与 --view 标签定位测试。"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import app as webapp  # noqa: E402

# 根目录只保留一组双击启动器；「车机 Tailscale 入口」「车机 Root SSH」通过页面顶部标签或 --view car|rootssh 打开。
LAUNCHERS = {
    "usb": ("启动 Tesla USB Root.command", "启动 Tesla USB Root.bat"),
}


class LauncherTests(unittest.TestCase):
    def test_only_one_launcher_pair_exists(self):
        found = sorted(p.name for p in ROOT.iterdir() if p.is_file() and p.name.startswith("启动 "))
        self.assertEqual(
            sorted(name for pair in LAUNCHERS.values() for name in pair),
            found,
            "根目录不应再出现额外启动器（车机标签用页面顶部切换或 --view car / --view rootssh）",
        )

    def test_launchers_exist_and_are_executable(self):
        for names in LAUNCHERS.values():
            for name in names:
                path = ROOT / name
                self.assertTrue(path.is_file(), f"缺少启动器：{name}")
                self.assertGreater(path.stat().st_size, 100)
            cmd = ROOT / names[0]
            self.assertTrue(os.access(cmd, os.X_OK), f"macOS 启动器缺少可执行权限：{names[0]}")

    def test_command_launchers_syntax_and_view(self):
        for view, names in LAUNCHERS.items():
            cmd = ROOT / names[0]
            text = cmd.read_text(encoding="utf-8")
            self.assertIn("app.py", text)
            self.assertIn('"$@"', text)
            if view != "usb":
                self.assertIn(f"--view {view}", text, f"启动器应直接打开 {view} 标签")
            else:
                self.assertNotIn("--view", text)
            proc = subprocess.run(["bash", "-n", str(cmd)], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_bat_launchers_ascii_crlf(self):
        for view, names in LAUNCHERS.items():
            bat = ROOT / names[1]
            data = bat.read_bytes()
            self.assertTrue(all(b < 128 for b in data), f"{names[1]} 应保持纯 ASCII")
            self.assertIn(b"\r\n", data)
            self.assertEqual(data.count(b"\n"), data.count(b"\r\n"), f"{names[1]} 必须全部为 CRLF 换行")
            text = data.decode("ascii")
            self.assertIn("app.py", text)
            self.assertIn("%*", text)
            self.assertIn(":done", text)
            if view != "usb":
                self.assertIn(f"--view {view}", text)
            else:
                self.assertNotIn("--view", text)

    def test_page_url_and_parser(self):
        self.assertEqual(webapp.page_url(8686), "http://127.0.0.1:8686/")
        self.assertEqual(webapp.page_url(8686, "usb"), "http://127.0.0.1:8686/")
        self.assertEqual(webapp.page_url(8686, "car"), "http://127.0.0.1:8686/?view=car")
        self.assertEqual(webapp.page_url(9000, "car"), "http://127.0.0.1:9000/?view=car")
        self.assertEqual(webapp.page_url(8686, "rootssh"), "http://127.0.0.1:8686/?view=rootssh")

        parser = webapp.build_parser()
        self.assertEqual(parser.parse_args([]).view, "usb")
        self.assertEqual(parser.parse_args(["--view", "car"]).view, "car")
        self.assertEqual(parser.parse_args(["--view", "rootssh"]).view, "rootssh")
        self.assertEqual(parser.parse_args(["--view", "car", "--no-browser"]).view, "car")
        with self.assertRaises(SystemExit) as ctx:
            parser.parse_args(["--view", "nope"])
        self.assertEqual(ctx.exception.code, 2)

    def test_ui_reads_view_param_and_syncs_url(self):
        html = (ROOT / "ui" / "index.html").read_text(encoding="utf-8")
        self.assertIn("INITIAL_VIEW", html)
        self.assertIn('get("view")', html)
        self.assertIn('u.searchParams.set("view", tab)', html)
        self.assertIn("history.replaceState", html)
        self.assertIn('id="tabRootSsh"', html)
        self.assertIn('id="viewRoot"', html)

    def test_readme_image_links_resolve(self):
        readmes = {"README.md": ROOT / "README.md", "car/README.md": ROOT / "car" / "README.md"}
        for label, readme in readmes.items():
            text = readme.read_text(encoding="utf-8")
            refs = re.findall(r"!\[[^\]]*\]\(([^)]+)\)", text)
            self.assertTrue(refs, f"{label} 应包含界面截图")
            for ref in refs:
                self.assertFalse(ref.startswith(("http://", "https://")), f"{label} 截图应使用仓库内相对路径：{ref}")
                target = (readme.parent / ref).resolve()
                self.assertTrue(target.is_file(), f"{label} 引用的图片不存在：{ref}")
                self.assertGreater(target.stat().st_size, 10_000, f"图片过小，可能不是有效截图：{ref}")
        main_text = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("docs/screenshots/usb-root.png", main_text)
        self.assertIn("docs/screenshots/car-tailscale.png", main_text)
        self.assertIn("docs/screenshots/rootssh-channel.png", main_text)
        self.assertIn("docs/screenshots/rootssh-config.png", main_text)
        self.assertIn("docs/screenshots/rootssh-ai.png", main_text)
        self.assertIn("../docs/screenshots/car-tailscale.png", readmes["car/README.md"].read_text(encoding="utf-8"))

    def test_readme_local_links_resolve(self):
        """README 中引用的本地文档 / 图片都必须存在（例如 rootssh/README.md）。"""
        readmes = [
            ROOT / "README.md",
            ROOT / "car" / "README.md",
            ROOT / "rootssh" / "README.md",
        ]
        for readme in readmes:
            self.assertTrue(readme.is_file(), f"缺少文档：{readme}")
            text = readme.read_text(encoding="utf-8")
            refs = re.findall(r"\]\(([^)#]+?)\)", text)
            for ref in refs:
                if ref.startswith(("http://", "https://", "mailto:")):
                    continue
                target = (readme.parent / ref).resolve()
                self.assertTrue(target.exists(), f"{readme.name} 引用的本地路径不存在：{ref}")
        rootssh_text = (ROOT / "rootssh" / "README.md").read_text(encoding="utf-8")
        for needle in ("启动 Tesla USB Root.command", "启动 Tesla USB Root.bat", "--view rootssh", "asyncssh", "fixip.sh"):
            self.assertIn(needle, rootssh_text)


if __name__ == "__main__":
    unittest.main()
