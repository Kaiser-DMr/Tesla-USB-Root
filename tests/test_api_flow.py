#!/usr/bin/env python3
"""端到端（不含系统授权弹窗）测试：通过 app.py 的 API 函数对模拟磁盘镜像执行写入 → 防重入 → 恢复。"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import usb_core as core  # noqa: E402
import app as webapp  # noqa: E402

SECTOR = 512


def make_disk_image(path: Path, total_sectors=8192, part=(2048, 4096)):
    with open(path, "wb") as fh:
        fh.truncate(total_sectors * SECTOR)
        mbr = bytearray(SECTOR)
        entry = bytearray(16)
        entry[4] = 0x83
        entry[8:12] = part[0].to_bytes(4, "little")
        entry[12:16] = part[1].to_bytes(4, "little")
        mbr[446:462] = entry
        mbr[510:512] = b"\x55\xaa"
        fh.seek(0)
        fh.write(mbr)


class ApiFlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.img = self.root / "usb.img"
        make_disk_image(self.img)
        self.original_sha = hashlib.sha256(self.img.read_bytes()).hexdigest()

        raw = {
            "id": "disk9", "node": str(self.img), "raw_node": str(self.img), "name": "Fake USB Stick",
            "bus": "USB", "external": True, "virtual": False, "size_bytes": 8192 * SECTOR,
            "sector_size": 512, "scheme_raw": "FDisk_partition_scheme",
            "partitions": [{"offset": 2048 * SECTOR, "size": 4096 * SECTOR}],
            "mounted": False, "mount_points": [],
        }
        self.device = core.evaluate_device(raw)
        self.assertTrue(self.device["eligible"], self.device["reasons"])

        self.patches = [
            mock.patch.object(core, "BACKUP_ROOT", self.root / "backups"),
            mock.patch.object(core, "enumerate_devices", side_effect=lambda: [self.device]),
            mock.patch.object(core, "run_privileged_helper", side_effect=self._run_helper),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    @staticmethod
    def _run_helper(args, timeout=300):
        proc = subprocess.run([sys.executable, str(ROOT / "helper.py"), *args],
                              capture_output=True, text=True, timeout=30)
        return proc.returncode, (proc.stderr or proc.stdout or "").strip()

    def test_write_guard_restore_flow(self):
        # 1) 非法命令被拒绝
        code, body = webapp.api_write({"device_id": "disk9", "command": "echo 中文", "mode": "custom"})
        self.assertEqual(code, 400)
        self.assertFalse(body["ok"])

        # 2) 未知设备被拒绝
        code, body = webapp.api_write({"device_id": "disk404", "command": core.DEFAULT_COMMAND, "mode": "marker"})
        self.assertEqual(code, 404)

        # 3) 正常写入
        code, body = webapp.api_write({"device_id": "disk9", "command": core.DEFAULT_COMMAND, "mode": "marker"})
        self.assertEqual(code, 200, body)
        meta = body["meta"]
        self.assertTrue(body["ok"])
        self.assertEqual(meta["status"], "written")
        self.assertTrue(meta["readback_ok"])
        self.assertEqual(meta["readback_sha256"], meta["payload_sha256"])
        self.assertEqual(meta["original_sha256"], hashlib.sha256(bytes(512)).hexdigest())
        self.assertEqual(meta["sector"], 8190)
        self.assertEqual(meta["offset"], 8190 * 512)

        # 磁盘上只有 N-2 扇区变化
        payload, _ = core.build_payload(core.DEFAULT_COMMAND)
        raw = self.img.read_bytes()
        self.assertEqual(raw[8190 * 512:8191 * 512], payload)
        # 备份文件与记录一致
        backup_file = Path(meta["backup_file"])
        self.assertEqual(backup_file.name, "original_sector.bin")
        self.assertEqual(backup_file.read_bytes(), bytes(512))
        self.assertEqual(hashlib.sha256(backup_file.read_bytes()).hexdigest(), meta["original_sha256"])
        self.assertTrue((self.root / "backups" / meta["id"] / "meta.json").exists())
        self.assertEqual(len(core.load_backups()), 1)

        # 4) 同一设备在恢复前拒绝再次写入
        code, body = webapp.api_write({"device_id": "disk9", "command": core.DEFAULT_COMMAND, "mode": "marker"})
        self.assertEqual(code, 409)
        self.assertIn("未恢复", body["error"])
        self.assertEqual(body.get("active_backup"), meta["id"])

        # 5) 恢复
        code, body = webapp.api_restore({"backup_id": meta["id"], "device_id": "disk9"})
        self.assertEqual(code, 200, body)
        self.assertTrue(body["ok"])
        self.assertEqual(body["meta"]["status"], "restored")
        self.assertEqual(body["meta"]["restore_sha256"], meta["original_sha256"])
        self.assertEqual(hashlib.sha256(self.img.read_bytes()).hexdigest(), self.original_sha)
        self.assertEqual(core.load_backups()[0]["status"], "restored")

        # 6) 重复恢复被拒绝
        code, body = webapp.api_restore({"backup_id": meta["id"], "device_id": "disk9"})
        self.assertEqual(code, 400)
        self.assertIn("无需恢复", body["error"])

        # 7) 恢复后可以再次写入，并产生第二条备份记录
        code, body = webapp.api_write({"device_id": "disk9", "command": core.DEFAULT_COMMAND, "mode": "marker"})
        self.assertEqual(code, 200, body)
        self.assertEqual(len(core.load_backups()), 2)

    def test_restore_rejects_path_traversal_and_missing_files(self):
        code, body = webapp.api_restore({"backup_id": "../etc", "device_id": "disk9"})
        self.assertEqual(code, 400)
        code, body = webapp.api_restore({"backup_id": "nope", "device_id": "disk9"})
        self.assertEqual(code, 404)

    def test_device_mismatch_restore_rejected(self):
        code, body = webapp.api_write({"device_id": "disk9", "command": core.DEFAULT_COMMAND, "mode": "marker"})
        meta = body["meta"]
        other = dict(self.device)
        other["total_sectors"] = 9999
        with mock.patch.object(core, "enumerate_devices", side_effect=lambda: [other]):
            code, body = webapp.api_restore({"backup_id": meta["id"], "device_id": "disk9"})
        self.assertEqual(code, 400)
        self.assertIn("不匹配", body["error"])
        # 原扇区仍未被恢复，镜像里仍是负载
        raw = self.img.read_bytes()
        self.assertNotEqual(hashlib.sha256(raw).hexdigest(), self.original_sha)

    def test_failed_after_write_requires_restore_before_retry(self):
        real_sha = hashlib.sha256(bytes(512)).hexdigest()

        def fake_helper(args, timeout=300):
            def arg(name):
                return args[args.index(name) + 1]

            backup = Path(arg("--backup-file"))
            backup.parent.mkdir(parents=True, exist_ok=True)
            backup.write_bytes(bytes(512))
            Path(arg("--result-file")).write_text(json.dumps({
                "ok": False, "stage": "readback", "error": "回读内容与负载不一致，校验失败",
                "original_sha256": real_sha, "readback_sha256": "0" * 64, "readback_ok": False,
            }), encoding="utf-8")
            return 1, "回读内容与负载不一致，校验失败"

        with mock.patch.object(core, "run_privileged_helper", side_effect=fake_helper):
            code, body = webapp.api_write({"device_id": "disk9", "command": core.DEFAULT_COMMAND, "mode": "marker"})
        self.assertEqual(code, 500)
        self.assertEqual(body["meta"]["status"], "needs_restore")
        self.assertEqual(body["meta"]["original_sha256"], real_sha)
        self.assertEqual(len(core.load_backups()), 1)
        self.assertIsNotNone(core.find_active_backup(self.device))

        # 不能再写：否则会把当前 N-2（负载）当原扇区备份
        code2, body2 = webapp.api_write({"device_id": "disk9", "command": core.DEFAULT_COMMAND, "mode": "marker"})
        self.assertEqual(code2, 409)
        self.assertIn("未恢复", body2["error"])

        def fake_restore(args, timeout=300):
            Path(args[args.index("--result-file") + 1]).write_text(
                json.dumps({"ok": True, "restored_sha256": real_sha}), encoding="utf-8")
            return 0, ""

        with mock.patch.object(core, "run_privileged_helper", side_effect=fake_restore):
            code3, body3 = webapp.api_restore({"backup_id": body["meta"]["id"], "device_id": "disk9"})
        self.assertEqual(code3, 200, body3)
        self.assertTrue(body3["ok"])
        self.assertEqual(body3["meta"]["status"], "restored")


if __name__ == "__main__":
    unittest.main()
