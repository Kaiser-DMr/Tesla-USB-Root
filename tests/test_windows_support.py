#!/usr/bin/env python3
"""Windows 支持相关测试：PowerShell 输出解析、平台辅助函数、非 Windows 下 dismount 的拒绝行为。"""
from __future__ import annotations

import json
import platform
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import usb_core as core  # noqa: E402

HELPER = ROOT / "helper.py"


def sample_ps_payload():
    """模拟 PowerShell Get-Disk / Get-Partition 经 ConvertTo-Json 后的输出（含单元素折成对象的情况）。"""
    return {
        "ok": True,
        "disks": [
            {
                "number": 3, "name": "SanDisk Ultra USB Device", "bus": "USB", "size": 32010928128,
                "sector": 512, "scheme": "MBR", "offline": False, "readonly": False,
                "partitions": [
                    {"offset": 1048576, "size": 4194304000, "letter": "E", "type": "Basic"},
                ],
            },
            {
                "number": 0, "name": "Samsung SSD 990 PRO 1TB", "bus": "NVMe", "size": 1000204886016,
                "sector": 512, "scheme": "GPT", "offline": False, "readonly": False,
                "partitions": [
                    {"offset": 1048576, "size": 1000200691456, "letter": "C", "type": "Basic"},
                ],
            },
            {
                "number": 1, "name": "WD Elements 25A3", "bus": "USB", "size": 2000398934016,
                "sector": 512, "scheme": "GPT", "offline": False, "readonly": False,
                "partitions": {"offset": 1048576, "size": 2000397881344, "letter": "F", "type": "Basic"},
            },
            {
                "number": 2, "name": "Msft Virtual Disk", "bus": "File Backed Virtual", "size": 68719476736,
                "sector": 512, "scheme": "MBR", "offline": False, "readonly": False,
                "partitions": [{"offset": 1048576, "size": 68718428160, "letter": None, "type": "Basic"}],
            },
        ],
    }


class WindowsParseTests(unittest.TestCase):
    def test_only_usb_disks_are_listed(self):
        devices = core.parse_windows_disks(sample_ps_payload()["disks"])
        self.assertEqual([d["id"] for d in devices], ["disk3", "disk1"])

    def test_usb_mbr_disk_is_eligible(self):
        devices = core.parse_windows_disks(sample_ps_payload()["disks"])
        disk = devices[0]
        self.assertEqual(disk["node"], "\\\\.\\PhysicalDrive3")
        self.assertEqual(disk["raw_node"], "\\\\.\\PhysicalDrive3")
        self.assertEqual(disk["name"], "SanDisk Ultra USB Device")
        self.assertEqual(disk["scheme"], "MBR")
        self.assertEqual(disk["total_sectors"], 32010928128 // 512)
        self.assertEqual(disk["target_sector"], 32010928128 // 512 - 2)
        self.assertEqual(disk["target_offset"], (32010928128 // 512 - 2) * 512)
        self.assertEqual(disk["mount_points"], ["E:\\"])
        self.assertTrue(disk["mounted"])
        self.assertTrue(disk["eligible"], disk["reasons"])

    def test_usb_gpt_disk_is_rejected(self):
        devices = core.parse_windows_disks(sample_ps_payload()["disks"])
        gpt = devices[1]
        self.assertEqual(gpt["scheme"], "GPT")
        self.assertFalse(gpt["eligible"])
        failed = {c["key"] for c in gpt["checks"] if not c["ok"]}
        self.assertEqual(failed, {"mbr"})
        self.assertEqual(gpt["mount_points"], ["F:\\"])

    def test_single_disk_object_and_letter_normalization(self):
        one = sample_ps_payload()["disks"][0]
        devices = core.parse_windows_disks(one)  # dict，而非 list
        self.assertEqual(len(devices), 1)
        single_part = dict(one)
        single_part["partitions"] = {"offset": 1048576, "size": 4194304000, "letter": "e:", "type": "Basic"}
        devices = core.parse_windows_disks(single_part)
        self.assertEqual(devices[0]["mount_points"], ["E:\\"])

    def test_missing_partition_offset_marks_layout_unknown(self):
        disk = {
            "number": 4, "name": "No Offset Stick", "bus": "USB", "size": 8192 * 512, "sector": 512,
            "scheme": "MBR", "partitions": [{"offset": 0, "size": 4096 * 512, "letter": "G"}],
        }
        devices = core.parse_windows_disks(disk)
        self.assertFalse(devices[0]["eligible"])
        self.assertEqual({c["key"] for c in devices[0]["checks"] if not c["ok"]}, {"tail"})
        self.assertIn("无法确认分区布局", devices[0]["reasons"][0])

    def test_no_partitions_on_mbr_disk_is_eligible(self):
        disk = {
            "number": 5, "name": "Bare Stick", "bus": "USB", "size": 4096 * 512, "sector": 512,
            "scheme": "MBR", "partitions": [],
        }
        devices = core.parse_windows_disks(disk)
        self.assertTrue(devices[0]["eligible"], devices[0]["reasons"])
        self.assertFalse(devices[0]["mounted"])

    def test_non_usb_bus_strings_and_empty_input(self):
        self.assertEqual(core.parse_windows_disks(None), [])
        self.assertEqual(core.parse_windows_disks([]), [])
        self.assertEqual(core.parse_windows_disks("garbage"), [])
        disk = {"number": 6, "name": "SD Card", "bus": "SD", "size": 8192 * 512, "sector": 512,
                "scheme": "MBR", "partitions": []}
        self.assertEqual(core.parse_windows_disks(disk), [])

    def test_powershell_script_has_no_obvious_template_errors(self):
        # 脚本本身是静态字符串，至少校验关键 cmdlet 与字段齐全（真正执行需在 Windows 上）
        for token in ("Get-Disk", "Get-Partition", "LogicalSectorSize", "PartitionStyle",
                      "ConvertTo-Json", "DriveLetter", "FriendlyName"):
            self.assertIn(token, core._WIN_DISK_PS)


class PlatformHelperTests(unittest.TestCase):
    def test_is_privileged_and_elevation_info_return_expected_shape(self):
        self.assertIsInstance(core.is_privileged(), bool)
        info = core.elevation_info()
        for key in ("can_write", "method", "label"):
            self.assertIn(key, info)
        if platform.system() == "Darwin":
            self.assertEqual(info["method"], "osascript")
        elif platform.system() == "Linux":
            self.assertIn(info["method"], ("pkexec", "none", "root"))

    def test_helper_dismount_rejected_on_non_windows(self):
        if platform.system() == "Windows":
            self.skipTest("仅在非 Windows 上验证拒绝分支")
        with tempfile.TemporaryDirectory() as td:
            result_file = Path(td) / "dismount.json"
            proc = subprocess.run(
                [sys.executable, str(HELPER), "dismount", "--disk", "3", "--result-file", str(result_file)],
                capture_output=True, text=True,
            )
            self.assertNotEqual(proc.returncode, 0)
            res = json.loads(result_file.read_text(encoding="utf-8"))
            self.assertFalse(res["ok"])
            self.assertEqual(res["op"], "dismount")
            self.assertIn("Windows", res["error"])

    def test_no_unconditional_geteuid_outside_helper_functions(self):
        # build_state 等跨平台路径不能直接依赖 os.geteuid（Windows 没有该函数）
        app_src = (ROOT / "app.py").read_text(encoding="utf-8")
        self.assertNotIn("os.geteuid", app_src)
        core_src = (ROOT / "usb_core.py").read_text(encoding="utf-8")
        # usb_core 中只剩 is_privileged() 内部这一处调用
        self.assertEqual(core_src.count("os.geteuid"), 1)


if __name__ == "__main__":
    unittest.main()
