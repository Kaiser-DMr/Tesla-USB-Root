#!/usr/bin/env python3
"""车机 Tailscale 入口（GUI 后端）测试：car_kit 与 shell 版一致性、离线包构建、/api/tailscale/* 流程。"""
from __future__ import annotations

import hashlib
import io
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import car_kit as kit  # noqa: E402
import app as webapp  # noqa: E402

CAR = ROOT / "car"
SAMPLE_URL = "https://raw.githubusercontent.com/Kaiser-DMr/Tesla-USB-Root/main/car/install.sh"
SAMPLE_KEY = "tskey-auth-k1234567890CNTRL-abcdefghijklmnopqrstuvwx"


def run(cmd):
    return subprocess.run(cmd, capture_output=True, text=True)


def make_kit_dir(td: str) -> Path:
    kit_dir = Path(td) / "car"
    kit_dir.mkdir()
    for name in ("install.sh", "prepare-command.sh", "README.md"):
        shutil.copy2(CAR / name, kit_dir / name)
    return kit_dir


class Stage1ParityTests(unittest.TestCase):
    def test_python_matches_shell_script_byte_for_byte(self):
        shell = run(["sh", str(CAR / "prepare-command.sh"), SAMPLE_URL, SAMPLE_KEY, "tesla-mcu"])
        self.assertEqual(shell.returncode, 0, shell.stderr)
        shell_cmd = shell.stdout.strip()

        result = kit.stage1_command(SAMPLE_URL, SAMPLE_KEY, "tesla-mcu")
        self.assertEqual(result["command"], shell_cmd)
        self.assertEqual(result["bytes"], len(result["command"]))
        self.assertEqual(result["bytes"], 361)
        self.assertEqual(result["max_bytes"], kit.MAX_COMMAND_BYTES)
        self.assertEqual(result["remaining"], 474 - 361)
        self.assertEqual(result["warnings"], [])
        self.assertTrue(result["command"].isascii())
        self.assertTrue(result["command"].endswith('&"'))
        self.assertIn("nohup sh /tmp/.tskit.sh > /tmp/.tskit.log 2>&1 &", result["command"])

    def test_default_hostname(self):
        r = kit.stage1_command(SAMPLE_URL, SAMPLE_KEY)
        self.assertIn("TS_HOSTNAME='tesla-mcu'", r["command"])
        r2 = kit.stage1_command(" " + SAMPLE_URL + " ", " " + SAMPLE_KEY + " ", "  ")
        self.assertEqual(r["command"], r2["command"])

    def test_warnings_for_http_and_non_auth_key(self):
        r = kit.stage1_command("http://example.com/install.sh", "tskey-client-abc123", "tesla-mcu")
        self.assertEqual(len(r["warnings"]), 2)
        self.assertTrue(any("http://" in w for w in r["warnings"]))
        self.assertTrue(any("tskey-auth-" in w for w in r["warnings"]))

    def test_errors_and_limits(self):
        cases = [
            ("", SAMPLE_KEY, "tesla-mcu", "请填写"),
            ("ftp://x/install.sh", SAMPLE_KEY, "tesla-mcu", "https://"),
            ("https://x/a b.sh", SAMPLE_KEY, "tesla-mcu", "不能包含"),
            ("https://x/a'b.sh", SAMPLE_KEY, "tesla-mcu", "不能包含"),
            ("https://例子.com/install.sh", SAMPLE_KEY, "tesla-mcu", "ASCII"),
            (SAMPLE_URL, "not-a-key", "tesla-mcu", "tskey-"),
            (SAMPLE_URL, SAMPLE_KEY, "bad host", "hostname"),
            (SAMPLE_URL, SAMPLE_KEY, "x" * 70, "hostname"),
        ]
        for url, key, host, expect in cases:
            with self.assertRaises(kit.KitError) as ctx:
                kit.stage1_command(url, key, host)
            self.assertIn(expect, str(ctx.exception), (url, key, host))

        long_url = "https://example.com/" + "a" * 320 + "/install.sh"
        with self.assertRaises(kit.KitError) as ctx:
            kit.stage1_command(long_url, SAMPLE_KEY, "tesla-mcu")
        self.assertIn("超过上限 474 字节", str(ctx.exception))
        self.assertIn("超出", str(ctx.exception))

        # 凑出刚好 474 字节：hostname 取满 62 字符后，再用 URL 长度补齐（URL 在命令里出现两次，每次 +2 字节）
        host62 = "a" * 62
        ok = None
        for n in range(0, 80):
            try:
                cand = kit.stage1_command(SAMPLE_URL + "a" * n, SAMPLE_KEY, host62)
            except kit.KitError:
                continue
            if cand["bytes"] == 474:
                ok = cand
                exact_n = n
                break
        self.assertIsNotNone(ok, "应能拼出恰好 474 字节的命令")
        self.assertEqual(ok["remaining"], 0)
        with self.assertRaises(kit.KitError):
            kit.stage1_command(SAMPLE_URL + "a" * (exact_n + 1), SAMPLE_KEY, host62)


class ValidateTests(unittest.TestCase):
    def test_request_validation(self):
        spec = kit.validate_bundle_request("full", "arm64", "1.2.3")
        self.assertEqual(spec, {"kind": "full", "arch": "arm64", "version": "1.2.3"})
        spec = kit.validate_bundle_request(None, None, None)
        self.assertEqual(spec, {"kind": "scripts", "arch": "amd64", "version": kit.DEFAULT_VERSION})
        for args, expect in [
            (("zip", None, None), "未知的包类型"),
            (("full", "sparc", None), "不支持的架构"),
            (("scripts", "amd64", "1.x"), "版本号格式不对"),
        ]:
            with self.assertRaises(kit.KitError) as ctx:
                kit.validate_bundle_request(*args)
            self.assertIn(expect, str(ctx.exception))


class BundleBuildTests(unittest.TestCase):
    def test_scripts_bundle_contents_and_progress(self):
        with tempfile.TemporaryDirectory() as td:
            kit_dir = make_kit_dir(td)
            stages = []
            result = kit.build_scripts_bundle(kit_dir, version="9.9.9",
                                              progress=lambda s, p=None, l=None: stages.append((s, p, l)))
            out = kit_dir / "dist" / "tailscale-kit-scripts-9.9.9.tar.gz"
            self.assertTrue(out.is_file())
            self.assertEqual(result["name"], "tailscale-kit-scripts-9.9.9.tar.gz")
            self.assertEqual(result["path"], str(out))
            self.assertEqual(result["sha256"], hashlib.sha256(out.read_bytes()).hexdigest())
            self.assertEqual(result["size"], out.stat().st_size)
            self.assertEqual(result["kind"], "scripts")
            self.assertIsNone(result["arch"])
            self.assertEqual(result["contents"], [
                "tailscale-kit/INSTALL.txt", "tailscale-kit/README.md",
                "tailscale-kit/install.sh", "tailscale-kit/prepare-command.sh",
            ])
            self.assertTrue(stages and stages[-1][0] == "完成" and stages[-1][1] == 100)

            with tarfile.open(out, "r:gz") as tf:
                names = tf.getnames()
                self.assertIn("tailscale-kit/install.sh", names)
                self.assertIn("tailscale-kit/prepare-command.sh", names)
                self.assertFalse(any("binaries" in n for n in names))
                install_txt = tf.extractfile("tailscale-kit/INSTALL.txt").read().decode("utf-8")
            self.assertIn("版本标记：9.9.9", install_txt)
            self.assertIn("prepare-command.sh", install_txt)
            # 没有生成下载缓存 → 说明仅脚本包完全没有联网
            self.assertFalse((kit_dir / "dist" / ".cache").exists())
            # 清理暂存目录
            self.assertEqual([p.name for p in (kit_dir / "dist").iterdir()], ["tailscale-kit-scripts-9.9.9.tar.gz"])
            arts = kit.list_artifacts(kit_dir)
            self.assertEqual([a["name"] for a in arts], ["tailscale-kit-scripts-9.9.9.tar.gz"])

    def test_full_bundle_from_cached_tgz(self):
        with tempfile.TemporaryDirectory() as td:
            kit_dir = make_kit_dir(td)
            cache = kit_dir / "dist" / ".cache"
            cache.mkdir(parents=True)
            pkg = Path(td) / "pkg" / "tailscale_9.9.9_amd64"
            pkg.mkdir(parents=True)
            (pkg / "tailscale").write_bytes(b"#!/bin/sh\necho fake-tailscale\n")
            (pkg / "tailscaled").write_bytes(b"#!/bin/sh\nexit 0\n")
            tgz = cache / "tailscale_9.9.9_amd64.tgz"
            with tarfile.open(tgz, "w:gz") as tf:
                tf.add(str(pkg), arcname="tailscale_9.9.9_amd64")
            digest = hashlib.sha256(tgz.read_bytes()).hexdigest()
            (cache / "tailscale_9.9.9_amd64.sha256").write_text(digest + "\n")

            logs, stages = [], []
            result = kit.build_full_bundle(kit_dir, arch="amd64", version="9.9.9",
                                           progress=lambda s, p=None, l=None: (stages.append(s), logs.append(l) if l else None))
            out = kit_dir / "dist" / "tailscale-kit-offline-9.9.9-amd64.tar.gz"
            self.assertTrue(out.is_file(), result)
            self.assertEqual(result["name"], out.name)
            self.assertEqual(result["arch"], "amd64")
            self.assertEqual(result["version"], "9.9.9")
            self.assertEqual(result["sha256"], hashlib.sha256(out.read_bytes()).hexdigest())
            self.assertEqual(sorted(result["contents"]), [
                "tailscale-kit/INSTALL.txt", "tailscale-kit/README.md",
                "tailscale-kit/binaries/tailscale", "tailscale-kit/binaries/tailscaled",
                "tailscale-kit/install.sh", "tailscale-kit/prepare-command.sh",
            ])
            self.assertTrue(any("复用缓存" in l for l in logs if l))
            self.assertEqual(stages[-1], "完成")
            with tarfile.open(out, "r:gz") as tf:
                self.assertEqual(tf.extractfile("tailscale-kit/binaries/tailscale").read(), b"#!/bin/sh\necho fake-tailscale\n")
                self.assertEqual(tf.extractfile("tailscale-kit/binaries/tailscaled").read(), b"#!/bin/sh\nexit 0\n")
                install_txt = tf.extractfile("tailscale-kit/INSTALL.txt").read().decode("utf-8")
            self.assertIn("9.9.9", install_txt)
            self.assertIn("amd64", install_txt)
            self.assertIn("prepare-command.sh", install_txt)
            self.assertIn("--scripts-only", install_txt)

    def test_missing_scripts_raise_clean_error_and_cleanup(self):
        with tempfile.TemporaryDirectory() as td:
            kit_dir = Path(td) / "car"
            kit_dir.mkdir()
            with self.assertRaises(kit.KitError) as ctx:
                kit.build_scripts_bundle(kit_dir)
            self.assertIn("install.sh", str(ctx.exception))
            leftover = list((kit_dir / "dist").glob(".staging-*"))
            self.assertEqual(leftover, [])


class TailscaleApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.kit_dir = make_kit_dir(self.tmp.name)
        self.patches = [mock.patch.object(webapp, "KIT_DIR", self.kit_dir)]
        for p in self.patches:
            p.start()
        webapp.BUNDLE_JOBS.clear()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        webapp.BUNDLE_JOBS.clear()
        self.tmp.cleanup()

    def test_prepare_endpoint(self):
        code, body = webapp.api_tailscale_prepare({"url": SAMPLE_URL, "key": SAMPLE_KEY, "hostname": "tesla-mcu"})
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["bytes"], 361)
        self.assertEqual(body["command"], kit.stage1_command(SAMPLE_URL, SAMPLE_KEY, "tesla-mcu")["command"])

        code, body = webapp.api_tailscale_prepare({"url": SAMPLE_URL, "key": "nope", "hostname": "tesla-mcu"})
        self.assertEqual(code, 400)
        self.assertFalse(body["ok"])
        self.assertIn("tskey-", body["error"])

        code, body = webapp.api_tailscale_prepare({"url": "https://example.com/" + "a" * 320 + "/x.sh", "key": SAMPLE_KEY, "hostname": "tesla-mcu"})
        self.assertEqual(code, 400)
        self.assertIn("超过上限 474 字节", body["error"])

    def test_bundle_scripts_job_flow(self):
        code, body = webapp.api_tailscale_bundle({"kind": "scripts", "arch": "amd64", "version": "1.106.6"})
        self.assertEqual(code, 200, body)
        job_id = body["job"]["id"]
        deadline = time.time() + 15
        job = body["job"]
        while job["state"] == "running" and time.time() < deadline:
            time.sleep(0.1)
            status = webapp.api_tailscale_job_status(job_id)
            self.assertTrue(status["ok"])
            job = status["job"]
        self.assertEqual(job["state"], "done", job)
        self.assertEqual(job["percent"], 100)
        result = job["result"]
        self.assertEqual(result["name"], "tailscale-kit-scripts-1.106.6.tar.gz")
        out = self.kit_dir / "dist" / result["name"]
        self.assertTrue(out.is_file())
        self.assertEqual(result["sha256"], hashlib.sha256(out.read_bytes()).hexdigest())
        self.assertEqual(len(result["contents"]), 4)

        # 未知 job id
        self.assertFalse(webapp.api_tailscale_job_status("nope")["ok"])

    def test_bundle_validation_errors(self):
        code, body = webapp.api_tailscale_bundle({"kind": "weird"})
        self.assertEqual(code, 400)
        self.assertIn("未知的包类型", body["error"])
        code, body = webapp.api_tailscale_bundle({"kind": "full", "arch": "sparc", "version": "1.0.0"})
        self.assertEqual(code, 400)
        self.assertIn("不支持的架构", body["error"])

    def test_reveal_rejects_paths_outside_dist(self):
        code, body = webapp.api_tailscale_reveal({"path": "/etc/passwd"})
        self.assertEqual(code, 400)
        self.assertIn("car/dist", body["error"])
        code, body = webapp.api_tailscale_reveal({"path": str(ROOT / "README.md")})
        self.assertEqual(code, 400)

    def test_reveal_invokes_platform_opener_for_dist(self):
        with mock.patch.object(webapp.subprocess, "Popen") as popen:
            code, body = webapp.api_tailscale_reveal({"path": str(self.kit_dir / "dist" / "not-yet-there.tar.gz")})
        self.assertEqual(code, 200, body)
        self.assertTrue(body["ok"])
        popen.assert_called_once()
        args = popen.call_args[0][0]
        self.assertEqual(len(args), 2)
        self.assertEqual(str(Path(args[1]).resolve()), str((self.kit_dir / "dist").resolve()))


if __name__ == "__main__":
    unittest.main()
