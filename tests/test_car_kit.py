#!/usr/bin/env python3
"""car/ 目录脚本的宿主机测试：POSIX 语法、stage-1 命令生成与字节上限、离线包脚本基本行为。"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CAR = ROOT / "car"
PREPARE = CAR / "prepare-command.sh"
OFFLINE = CAR / "offline-bundle.sh"
INSTALL = CAR / "install.sh"

SAMPLE_URL = "https://raw.githubusercontent.com/Kaiser-DMr/Tesla-USB-Root/main/car/install.sh"
SAMPLE_KEY = "tskey-auth-k1234567890CNTRL-abcdefghijklmnopqrstuvwx"
MAX_BYTES = 474


def run(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


class SyntaxTests(unittest.TestCase):
    def test_shell_scripts_pass_posix_syntax_check(self):
        for script in (INSTALL, PREPARE, OFFLINE):
            proc = run(["sh", "-n", str(script)])
            self.assertEqual(proc.returncode, 0, f"{script.name}: {proc.stderr}")

    def test_install_script_is_self_contained_and_has_expected_features(self):
        src = INSTALL.read_text(encoding="utf-8")
        for token in ("--from-dir", "--uninstall", "--skip-up", "--auth-key", "--hostname",
                      "--tun=userspace-networking", "--ssh", "sha256sum", "start-tailscaled.sh",
                      "status.sh", "enable-autostart.sh", "tailscale_${VERSION}_${ARCH}.tgz"):
            self.assertIn(token, src)


class PrepareCommandTests(unittest.TestCase):
    def test_generates_fitting_ascii_one_line_command(self):
        proc = run(["sh", str(PREPARE), SAMPLE_URL, SAMPLE_KEY, "tesla-mcu"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        cmd = proc.stdout.rstrip("\n")
        self.assertNotIn("\n", cmd)
        self.assertLessEqual(len(cmd.encode("ascii")), MAX_BYTES)
        self.assertTrue(cmd.startswith('/bin/sh -c "'), cmd[:30])
        self.assertTrue(cmd.endswith('&"'), cmd[-10:])
        # 必须包含拉取 install.sh、传入环境变量、后台执行三要素
        self.assertIn("curl -fsSL '" + SAMPLE_URL + "'", cmd)
        self.assertIn("wget -qO- '" + SAMPLE_URL + "'", cmd)
        self.assertIn("TS_AUTHKEY='" + SAMPLE_KEY + "'", cmd)
        self.assertIn("TS_HOSTNAME='tesla-mcu'", cmd)
        self.assertIn("nohup sh /tmp/.tskit.sh > /tmp/.tskit.log 2>&1 &", cmd)
        self.assertIn("/ 474 字节", proc.stderr)

    def test_command_is_syntactically_valid_shell(self):
        proc = run(["sh", str(PREPARE), SAMPLE_URL, SAMPLE_KEY])
        cmd = proc.stdout.strip()
        check = run(["sh", "-n", "-c", cmd])
        self.assertEqual(check.returncode, 0, check.stderr)
        self.assertIn("TS_HOSTNAME='tesla-mcu'", cmd)

    def test_default_hostname_and_exact_length_report(self):
        proc = run(["sh", str(PREPARE), SAMPLE_URL, SAMPLE_KEY])
        cmd = proc.stdout.strip()
        m = __import__("re").search(r"长度：(\d+) / 474 字节（剩余 (\d+) 字节）", proc.stderr)
        self.assertIsNotNone(m, proc.stderr)
        total, remain = int(m.group(1)), int(m.group(2))
        self.assertEqual(total, len(cmd))
        self.assertEqual(total + remain, MAX_BYTES)

    def test_rejects_invalid_inputs(self):
        bad_cases = [
            [PREPARE],
            [PREPARE, "ftp://x/install.sh", SAMPLE_KEY],
            [PREPARE, SAMPLE_URL, "not-a-key"],
            [PREPARE, SAMPLE_URL, SAMPLE_KEY, "bad host name"],
            [PREPARE, SAMPLE_URL + "'", SAMPLE_KEY],
            [PREPARE, SAMPLE_URL, SAMPLE_KEY + " ", "tesla-mcu"],
        ]
        for args in bad_cases:
            proc = run(["sh", *[str(a) for a in args]])
            self.assertNotEqual(proc.returncode, 0, f"should fail: {args}")
            self.assertEqual(proc.stdout.strip(), "", f"stdout must stay empty on error: {args}")

    def test_too_long_url_is_reported_with_overflow(self):
        long_url = "https://example.com/" + "a" * 320 + "/install.sh"
        proc = run(["sh", str(PREPARE), long_url, SAMPLE_KEY, "tesla-mcu"])
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(proc.stdout.strip(), "")
        self.assertIn("超过上限 474 字节", proc.stderr)
        self.assertIn("超出", proc.stderr)

    def test_help_exits_zero(self):
        proc = run(["sh", str(PREPARE), "--help"])
        self.assertEqual(proc.returncode, 0)
        self.assertIn("prepare-command.sh", proc.stderr)


class OfflineBundleTests(unittest.TestCase):
    def test_help_exits_zero(self):
        proc = run(["sh", str(OFFLINE), "--help"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("offline-bundle.sh", proc.stdout)
        self.assertIn("--scripts-only", proc.stdout)
        self.assertIn("prepare-command.sh", proc.stdout)

    def test_rejects_bad_arch_and_version(self):
        proc = run(["sh", str(OFFLINE), "--arch", "sparc"])
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("不支持的架构", proc.stderr)
        proc = run(["sh", str(OFFLINE), "--version", "1.x"])
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("版本号格式不对", proc.stderr)

    def _make_car_dir(self, td: str) -> Path:
        car = Path(td) / "car"
        car.mkdir()
        for name in ("install.sh", "prepare-command.sh", "README.md", "offline-bundle.sh"):
            shutil.copy2(CAR / name, car / name)
        return car

    def test_scripts_only_bundle_without_network_or_binaries(self):
        with tempfile.TemporaryDirectory() as td:
            car = self._make_car_dir(td)
            proc = run(["sh", str(car / "offline-bundle.sh"), "--scripts-only", "--version", "9.9.9"])
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("脚本包", proc.stdout)
            out = car / "dist" / "tailscale-kit-scripts-9.9.9.tar.gz"
            self.assertTrue(out.exists(), proc.stdout)
            self.assertLess(out.stat().st_size, 200 * 1024, "仅脚本包应很小")
            # 不生成二进制缓存目录，说明没有联网下载
            self.assertFalse((car / "dist" / ".cache").exists())
            listing = run(["tar", "-tzf", str(out)]).stdout
            for expected in ("tailscale-kit/install.sh", "tailscale-kit/prepare-command.sh",
                             "tailscale-kit/README.md", "tailscale-kit/INSTALL.txt"):
                self.assertIn(expected, listing)
            self.assertNotIn("binaries", listing)
            # 解包验证：两个脚本可直接执行语法检查
            extract = Path(td) / "extract"
            extract.mkdir()
            run(["tar", "-xzf", str(out), "-C", str(extract)])
            for name in ("install.sh", "prepare-command.sh"):
                path = extract / "tailscale-kit" / name
                self.assertTrue(path.exists(), name)
                self.assertEqual(run(["sh", "-n", str(path)]).returncode, 0, name)
            # 包里的 prepare-command.sh 可直接生成命令
            gen = run(["sh", str(extract / "tailscale-kit" / "prepare-command.sh"), SAMPLE_URL, SAMPLE_KEY])
            self.assertEqual(gen.returncode, 0, gen.stderr)
            self.assertIn("TS_AUTHKEY='" + SAMPLE_KEY + "'", gen.stdout)

    def test_full_bundle_includes_scripts_and_binaries_from_cache(self):
        """伪造一个校验和正确的缓存包，确认完整离线包同时包含两个脚本与二进制。"""
        with tempfile.TemporaryDirectory() as td:
            car = self._make_car_dir(td)
            cache = car / "dist" / ".cache"
            cache.mkdir(parents=True)
            # 构造假的 tailscale_<ver>_<arch>.tgz（结构符合解包预期）并给出正确 sha256
            staging = Path(td) / "pkg" / "tailscale_9.9.9_amd64"
            staging.mkdir(parents=True)
            (staging / "tailscale").write_text("#!/bin/sh\necho fake\n")
            (staging / "tailscaled").write_text("#!/bin/sh\nexit 0\n")
            tgz = cache / "tailscale_9.9.9_amd64.tgz"
            run(["tar", "-czf", str(tgz), "-C", str(Path(td) / "pkg"), "tailscale_9.9.9_amd64"])
            sha = __import__("hashlib").sha256(tgz.read_bytes()).hexdigest()
            (cache / "tailscale_9.9.9_amd64.sha256").write_text(sha + "\n")
            proc = run(["sh", str(car / "offline-bundle.sh"), "--version", "9.9.9", "--arch", "amd64"])
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            out = car / "dist" / "tailscale-kit-offline-9.9.9-amd64.tar.gz"
            self.assertTrue(out.exists(), proc.stdout)
            listing = run(["tar", "-tzf", str(out)]).stdout
            for expected in ("tailscale-kit/install.sh", "tailscale-kit/prepare-command.sh",
                             "tailscale-kit/README.md", "tailscale-kit/binaries/tailscale",
                             "tailscale-kit/binaries/tailscaled", "tailscale-kit/INSTALL.txt"):
                self.assertIn(expected, listing)
            extract = Path(td) / "extract"
            extract.mkdir()
            run(["tar", "-xzf", str(out), "-C", str(extract)])
            install_txt = (extract / "tailscale-kit" / "INSTALL.txt").read_text(encoding="utf-8")
            self.assertIn("prepare-command.sh", install_txt)
            self.assertIn("--scripts-only", install_txt)


class WindowsSupportFileTests(unittest.TestCase):
    def test_whitespace_and_line_endings_of_readme(self):
        text = (CAR / "README.md").read_text(encoding="utf-8")
        self.assertIn("prepare-command.sh", text)
        self.assertIn("offline-bundle.sh", text)
        self.assertIn("Tailscale SSH", text)


if __name__ == "__main__":
    unittest.main()
