#!/usr/bin/env python3
"""Tesla USB Root 单元测试：负载格式、设备预检、helper 在模拟磁盘镜像上的写入/恢复。"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import usb_core as core  # noqa: E402
import app as webapp  # noqa: E402

HELPER = ROOT / "helper.py"
SECTOR = 512


def make_image(path: Path, total_sectors=8192, partitions=((2048, 4096, 0x83),), sig=True):
    """创建模拟磁盘镜像：扇区 0 写入指定 MBR 分区表项，其余为 0。"""
    with open(path, "wb") as fh:
        fh.truncate(total_sectors * SECTOR)
        mbr = bytearray(SECTOR)
        for idx, (start, count, ptype) in enumerate(partitions[:4]):
            entry = bytearray(16)
            entry[4] = ptype
            entry[8:12] = int(start).to_bytes(4, "little")
            entry[12:16] = int(count).to_bytes(4, "little")
            mbr[446 + idx * 16: 446 + (idx + 1) * 16] = entry
        if sig:
            mbr[510:512] = b"\x55\xaa"
        fh.seek(0)
        fh.write(mbr)
    return path


def run_helper(args):
    return subprocess.run([sys.executable, str(HELPER), *args], capture_output=True, text=True)


class PayloadTests(unittest.TestCase):
    def test_default_marker_payload_layout(self):
        payload, layout = core.build_payload(core.DEFAULT_COMMAND)
        self.assertEqual(len(payload), 512)
        self.assertTrue(payload.startswith(b"Intel Raid ISM Cfg Sig. \nE:REMOVE_CMD=/bin/sh -c \"printf usb-cmd-ok >/run/usb-cmd-marker\""))
        self.assertEqual(payload[24], 0x0A)
        self.assertEqual(payload[25:38], b"E:REMOVE_CMD=")
        self.assertEqual(payload[:24], b"Intel Raid ISM Cfg Sig. ")
        body_len = 38 + len(core.DEFAULT_COMMAND)
        self.assertEqual(payload[body_len:], bytes(512 - body_len))
        self.assertEqual(layout["command_bytes"], len(core.DEFAULT_COMMAND))
        self.assertEqual(layout["padding_bytes"], 512 - body_len)
        self.assertEqual(layout["total_bytes"], 512)
        self.assertEqual(layout["sha256"], hashlib.sha256(payload).hexdigest())

    def test_max_command_length_boundary(self):
        payload, layout = core.build_payload("a" * 474)
        self.assertEqual(len(payload), 512)
        self.assertEqual(layout["padding_bytes"], 0)
        self.assertEqual(payload[38:], b"a" * 474)
        with self.assertRaises(ValueError):
            core.build_payload("a" * 475)

    def test_invalid_commands_rejected(self):
        for bad in ["", "echo hi\nid", "echo hi\rid", "echo 中文", "echo \x00", "echo \x1b[31m"]:
            raw, err = core.validate_command(bad)
            self.assertIsNotNone(err, f"should reject {bad!r}")
            self.assertEqual(raw, b"")

    def test_preview_api_matches_builder(self):
        code, body = webapp.api_preview({"command": core.DEFAULT_COMMAND})
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        _, layout = core.build_payload(core.DEFAULT_COMMAND)
        self.assertEqual(body["sha256"], layout["sha256"])
        code, body = webapp.api_preview({"command": "a" * 475})
        self.assertEqual(code, 200)
        self.assertFalse(body["ok"])
        self.assertIn("过长", body["error"])


class EvaluateDeviceTests(unittest.TestCase):
    def base(self, **kw):
        raw = {
            "id": "disk4", "node": "/dev/disk4", "raw_node": "/dev/rdisk4", "name": "TEST USB", "bus": "USB",
            "external": True, "virtual": False, "size_bytes": 8192 * 512, "sector_size": 512,
            "scheme_raw": "FDisk_partition_scheme", "partitions": [{"offset": 2048 * 512, "size": 4096 * 512}],
            "mounted": False, "mount_points": [],
        }
        raw.update(kw)
        return core.evaluate_device(raw)

    def test_valid_disk_passes(self):
        dev = self.base()
        self.assertTrue(dev["eligible"], dev["reasons"])
        self.assertEqual(dev["total_sectors"], 8192)
        self.assertEqual(dev["target_sector"], 8190)
        self.assertEqual(dev["target_offset"], 8190 * 512)
        self.assertEqual(dev["free_tail_sectors"], 8192 - 6144)
        self.assertTrue(all(c["ok"] for c in dev["checks"]))

    def test_gpt_rejected(self):
        dev = self.base(scheme_raw="GUID_partition_scheme")
        self.assertFalse(dev["eligible"])
        self.assertEqual([c["key"] for c in dev["checks"] if not c["ok"]], ["mbr"])
        self.assertTrue(any("GPT" in r for r in dev["reasons"]))

    def test_4k_sector_rejected(self):
        dev = self.base(sector_size=4096, size_bytes=4096 * 4096)
        self.assertFalse(dev["eligible"])
        failed = {c["key"] for c in dev["checks"] if not c["ok"]}
        self.assertIn("sector", failed)
        self.assertIn("tail", failed)

    def test_no_tail_space_rejected(self):
        # 分区一直占到整盘末尾：N-2 落入分区范围
        dev = self.base(partitions=[{"offset": 2048 * 512, "size": (8192 - 2048) * 512}])
        self.assertFalse(dev["eligible"])
        failed = {c["key"] for c in dev["checks"] if not c["ok"]}
        self.assertEqual(failed, {"tail"})

    def test_target_equals_last_used_is_allowed(self):
        # 分区恰好结束在 N-2：N-2 是第一个未分配扇区，允许写入
        dev = self.base(partitions=[{"offset": 2048 * 512, "size": (8190 - 2048) * 512}])
        self.assertTrue(dev["eligible"], dev["reasons"])

    def test_target_inside_partition_rejected(self):
        # 分区结束在 N-1：N-2 被分区占用
        dev = self.base(partitions=[{"offset": 2048 * 512, "size": (8191 - 2048) * 512}])
        self.assertFalse(dev["eligible"])
        self.assertEqual({c["key"] for c in dev["checks"] if not c["ok"]}, {"tail"})

    def test_unknown_layout_rejected(self):
        dev = self.base(layout_unknown=True)
        self.assertFalse(dev["eligible"])
        self.assertEqual({c["key"] for c in dev["checks"] if not c["ok"]}, {"tail"})
        self.assertIn("无法确认分区布局", dev["reasons"][0])

    def test_non_external_rejected(self):
        dev = self.base(external=False)
        self.assertFalse(dev["eligible"])
        self.assertEqual({c["key"] for c in dev["checks"] if not c["ok"]}, {"external"})


class HelperDiskTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.img = make_image(self.dir / "fake-disk.img")
        self.original_bytes = self.img.read_bytes()
        self.original_sha = hashlib.sha256(self.original_bytes).hexdigest()
        self.payload, self.layout = core.build_payload(core.DEFAULT_COMMAND)
        self.payload_file = self.dir / "payload.bin"
        self.payload_file.write_bytes(self.payload)
        self.backup_file = self.dir / "original_sector.bin"
        self.result_file = self.dir / "result.json"

    def tearDown(self):
        self.tmp.cleanup()

    def write_args(self, **kw):
        cfg = {
            "device": str(self.img), "sector": "8190", "expected": "8192",
            "payload": str(self.payload_file), "backup": str(self.backup_file),
            "result": str(self.result_file),
        }
        cfg.update(kw)
        return ["write", "--device", cfg["device"], "--sector", cfg["sector"],
                "--expected-total-sectors", cfg["expected"], "--payload-file", cfg["payload"],
                "--backup-file", cfg["backup"], "--result-file", cfg["result"]]

    def read_result(self):
        return json.loads(self.result_file.read_text())

    def test_write_then_restore_roundtrip(self):
        proc = run_helper(self.write_args())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        res = self.read_result()
        self.assertTrue(res["ok"])
        self.assertTrue(res["readback_ok"])
        self.assertEqual(res["original_sha256"], hashlib.sha256(bytes(512)).hexdigest())
        self.assertEqual(res["payload_sha256"], self.layout["sha256"])
        self.assertEqual(res["readback_sha256"], self.layout["sha256"])
        self.assertEqual(res["total_sectors"], 8192)
        # 备份文件是 512 字节全零
        self.assertEqual(self.backup_file.read_bytes(), bytes(512))
        # 只有 N-2 扇区被改动
        raw = self.img.read_bytes()
        off = 8190 * 512
        self.assertEqual(raw[off:off + 512], self.payload)
        self.assertEqual(raw[:off], self.original_bytes[:off])
        self.assertEqual(raw[off + 512:], self.original_bytes[off + 512:])

        # 恢复
        restore_result = self.dir / "restore.json"
        proc = run_helper([
            "restore", "--device", str(self.img), "--sector", "8190",
            "--expected-total-sectors", "8192", "--restore-file", str(self.backup_file),
            "--expected-sha256", res["original_sha256"], "--result-file", str(restore_result),
        ])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        res2 = json.loads(restore_result.read_text())
        self.assertTrue(res2["ok"])
        self.assertTrue(res2["readback_ok"])
        self.assertEqual(res2["restored_sha256"], res["original_sha256"])
        self.assertEqual(hashlib.sha256(self.img.read_bytes()).hexdigest(), self.original_sha)

    def test_rejects_wrong_expected_total_sectors(self):
        proc = run_helper(self.write_args(expected="8193"))
        self.assertNotEqual(proc.returncode, 0)
        res = self.read_result()
        self.assertFalse(res["ok"])
        self.assertIn("容量与预检不一致", res["error"])
        self.assertEqual(hashlib.sha256(self.img.read_bytes()).hexdigest(), self.original_sha)
        self.assertFalse(self.backup_file.exists())

    def test_rejects_sector_inside_partition(self):
        # 分区覆盖到盘尾：N-2 落在分区里
        img2 = make_image(self.dir / "overlap.img", partitions=[(2048, 8192 - 2048, 0x83)])
        sha_before = hashlib.sha256(img2.read_bytes()).hexdigest()
        proc = run_helper(self.write_args(device=str(img2)))
        self.assertNotEqual(proc.returncode, 0)
        res = self.read_result()
        self.assertFalse(res["ok"])
        self.assertIn("位于 MBR 分区", res["error"])
        self.assertEqual(hashlib.sha256(img2.read_bytes()).hexdigest(), sha_before)

    def test_rejects_gpt_protective_mbr(self):
        img3 = make_image(self.dir / "gpt.img", partitions=[(1, 8191, 0xEE)])
        proc = run_helper(self.write_args(device=str(img3)))
        self.assertNotEqual(proc.returncode, 0)
        res = self.read_result()
        self.assertFalse(res["ok"])
        self.assertIn("GPT", res["error"])

    def test_rejects_missing_mbr_signature(self):
        img4 = make_image(self.dir / "nosig.img", sig=False)
        proc = run_helper(self.write_args(device=str(img4)))
        self.assertNotEqual(proc.returncode, 0)
        res = self.read_result()
        self.assertFalse(res["ok"])
        self.assertIn("0x55AA", res["error"])

    def test_rejects_bad_payload_size(self):
        bad = self.dir / "bad.bin"
        bad.write_bytes(b"x" * 100)
        proc = run_helper(self.write_args(payload=str(bad)))
        self.assertNotEqual(proc.returncode, 0)
        res = self.read_result()
        self.assertFalse(res["ok"])
        self.assertIn("512", res["error"])


class WriteGuardTests(unittest.TestCase):
    def test_active_backup_detection(self):
        with tempfile.TemporaryDirectory() as td:
            old_root = core.BACKUP_ROOT
            try:
                core.BACKUP_ROOT = Path(td)
                dev = {"name": "TEST USB", "total_sectors": 8192, "target_sector": 8190}
                self.assertIsNone(core.find_active_backup(dev))
                op = core.BACKUP_ROOT / "20260101-000000_disk4_abcd"
                op.mkdir(parents=True)
                meta = {
                    "id": op.name, "status": "written", "created_at": "2026-01-01T00:00:00",
                    "device": {"name": "TEST USB", "total_sectors": 8192}, "sector": 8190,
                    "original_sha256": "00" * 32,
                }
                (op / "meta.json").write_text(json.dumps(meta))
                active = core.find_active_backup(dev)
                self.assertIsNotNone(active)
                self.assertEqual(active["id"], op.name)
                self.assertEqual(len(core.load_backups()), 1)
                # 恢复后不再阻塞
                meta["status"] = "restored"
                (op / "meta.json").write_text(json.dumps(meta))
                self.assertIsNone(core.find_active_backup(dev))
                self.assertEqual(core.load_backups()[0]["status"], "restored")
            finally:
                core.BACKUP_ROOT = old_root


class HelperInspectTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.img = make_image(self.dir / "fake-disk.img")
        self.original = self.img.read_bytes()
        self.result_file = self.dir / "inspect.json"

    def tearDown(self):
        self.tmp.cleanup()

    def inspect_args(self, sector="8190", expected="8192"):
        return ["inspect", "--device", str(self.img), "--sector", sector,
                "--expected-total-sectors", expected, "--result-file", str(self.result_file)]

    def read_result(self):
        return json.loads(self.result_file.read_text())

    def test_inspect_empty_tail_sector_is_read_only(self):
        proc = run_helper(self.inspect_args())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        res = self.read_result()
        self.assertTrue(res["ok"])
        self.assertEqual(res["op"], "inspect")
        self.assertEqual(res["total_sectors"], 8192)
        self.assertEqual(res["block_size"], 512)
        self.assertEqual(len(res["sector_hex"]), 1024)
        self.assertEqual(bytes.fromhex(res["sector_hex"]), bytes(512))
        self.assertEqual(res["sha256"], hashlib.sha256(bytes(512)).hexdigest())
        # 只读：镜像未发生变化
        self.assertEqual(self.img.read_bytes(), self.original)

    def test_inspect_decodes_written_rootssh_payload(self):
        import rootssh_kit as rsk
        cmd = rsk.trigger_command(["192.168.0.22"])
        payload, layout = core.build_payload(cmd)
        with open(self.img, "r+b") as fh:
            fh.seek(8190 * 512)
            fh.write(payload)
        proc = run_helper(self.inspect_args())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        res = self.read_result()
        self.assertTrue(res["ok"])
        self.assertEqual(res["sha256"], layout["sha256"])
        data = bytes.fromhex(res["sector_hex"])
        self.assertEqual(data, payload)
        parsed = rsk.parse_payload_sector(data)
        self.assertTrue(parsed["is_rootssh"])
        self.assertEqual(parsed["cmd"], cmd)

    def test_inspect_rejects_wrong_sector_and_total(self):
        proc = run_helper(self.inspect_args(sector="8189"))
        self.assertNotEqual(proc.returncode, 0)
        res = self.read_result()
        self.assertFalse(res["ok"])
        self.assertIn("N-2", res["error"])
        proc = run_helper(self.inspect_args(expected="8193"))
        self.assertNotEqual(proc.returncode, 0)
        res = self.read_result()
        self.assertFalse(res["ok"])
        self.assertIn("预检", res["error"])


if __name__ == "__main__":
    unittest.main()
