#!/usr/bin/env python3
"""Root SSH 的 app API 路由与参数校验测试。"""
from __future__ import annotations

import os
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import app as webapp  # noqa: E402
import rootssh_kit as rsk  # noqa: E402
import rootssh_ops as rso  # noqa: E402


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


NIC = {"name": "en0", "ip": "192.168.0.22", "mac": "aa:bb:cc:dd:ee:ff", "private": True, "gateway": "192.168.0.1", "primary": True}
DEVICE = {
    "id": "disk4", "node": "/dev/disk4", "raw_node": "/dev/rdisk4", "name": "Test USB", "size_human": "32.0 GB",
    "total_sectors": 8192, "target_sector": 8190, "target_offset": 8190 * 512, "eligible": True,
    "checks": [], "reasons": [],
}


class RootSSHApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env_backup = {k: os.environ.get(k) for k in ("ROOTSSH_RUNTIME", "ROOTSSH_HTTP_PORT", "ROOTSSH_REV_PORT")}
        os.environ["ROOTSSH_RUNTIME"] = self.tmp.name
        os.environ["ROOTSSH_HTTP_PORT"] = str(free_port())
        os.environ["ROOTSSH_REV_PORT"] = str(free_port())
        rsk._NIC_CACHE["nics"] = []

    def tearDown(self):
        try:
            rsk.shutdown_all()
        except Exception:  # noqa: BLE001
            pass
        for key, value in self.env_backup.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.tmp.cleanup()

    def test_rootssh_state(self):
        st = webapp.rootssh_state()
        self.assertTrue(st["ok"])
        self.assertIn("nics", st)
        self.assertIn("deps", st)
        self.assertIn("ai", st)
        self.assertIn("tunnel", st)
        self.assertIn("ssh_command", st)
        self.assertNotIn("api_key", st["ai"])

    def test_nics_endpoint(self):
        with mock.patch.object(rsk, "list_nics", return_value=[NIC]):
            code, body = webapp.api_rootssh_nics({})
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["nics"], [NIC])
        self.assertEqual(body["primary_ip"], "192.168.0.22")
        with mock.patch.object(rsk, "list_nics", side_effect=rsk.KitError("boom")):
            code2, body2 = webapp.api_rootssh_nics({})
        self.assertEqual(code2, 500)
        self.assertIn("boom", body2["error"])

    def test_start_and_stop_endpoints(self):
        code, body = webapp.api_rootssh_start({"nic_ip": "10.9.9.9"})
        self.assertEqual(code, 400)
        self.assertIn("不在本机网卡列表", body["error"])
        with mock.patch.object(rsk, "find_nic", return_value=NIC), \
             mock.patch.object(rsk, "service_start", return_value={"ok": True, "message": "started"}), \
             mock.patch.object(webapp, "rootssh_state", return_value={"ok": True}):
            code2, body2 = webapp.api_rootssh_start({"nic_ip": NIC["ip"]})
        self.assertEqual(code2, 200, body2)
        self.assertTrue(body2["ok"])
        self.assertIn("fixip.sh", body2["trigger"])
        self.assertEqual(body2["nic"]["ip"], NIC["ip"])
        with mock.patch.object(rsk, "find_nic", return_value=NIC), \
             mock.patch.object(rsk, "service_start", return_value={"ok": False, "error": "缺少 asyncssh", "missing_dep": True}):
            code3, body3 = webapp.api_rootssh_start({"nic_ip": NIC["ip"]})
        self.assertEqual(code3, 500)
        self.assertTrue(body3["missing_dep"])
        with mock.patch.object(rsk, "service_stop", return_value={"ok": True, "message": "stopped"}), \
             mock.patch.object(webapp, "rootssh_state", return_value={"ok": True}):
            code4, body4 = webapp.api_rootssh_stop({})
        self.assertEqual(code4, 200)
        self.assertTrue(body4["ok"])

    def test_make_usb_validations_and_flow(self):
        code, body = webapp.api_rootssh_make_usb({"nic_ip": NIC["ip"]})
        self.assertEqual(code, 400)
        self.assertIn("U 盘", body["error"])
        with mock.patch.object(rsk, "find_nic", return_value=NIC), \
             mock.patch.object(rsk, "service_start", return_value={"ok": True, "message": "started"}), \
             mock.patch.object(webapp, "api_write", return_value=(400, {"ok": False, "error": "设备未通过预检"})):
            code2, body2 = webapp.api_rootssh_make_usb({"device_id": "disk4", "nic_ip": NIC["ip"]})
        self.assertEqual(code2, 400)
        self.assertFalse(body2["ok"])
        self.assertTrue(body2["services_started"])
        self.assertIn("fixip.sh", body2["trigger"])
        meta = {"id": "op1", "status": "written"}
        with mock.patch.object(rsk, "find_nic", return_value=NIC), \
             mock.patch.object(rsk, "service_start", return_value={"ok": True, "message": "started"}), \
             mock.patch.object(webapp, "api_write", return_value=(200, {"ok": True, "meta": meta})) as w, \
             mock.patch.object(webapp, "rootssh_state", return_value={"ok": True}):
            code3, body3 = webapp.api_rootssh_make_usb({"device_id": "disk4", "nic_ip": NIC["ip"]})
        self.assertEqual(code3, 200, body3)
        self.assertTrue(body3["ok"])
        self.assertEqual(body3["meta"]["id"], "op1")
        self.assertEqual(body3["trigger_bytes"], len(body3["trigger"]))
        write_arg = w.call_args[0][0]
        self.assertEqual(write_arg["mode"], "custom")
        self.assertIn("fixip.sh", write_arg["command"])
        # 服务启动失败时不应写 U 盘
        with mock.patch.object(rsk, "find_nic", return_value=NIC), \
             mock.patch.object(rsk, "service_start", return_value={"ok": False, "error": "缺少 asyncssh"}), \
             mock.patch.object(webapp, "api_write") as w2:
            code4, body4 = webapp.api_rootssh_make_usb({"device_id": "disk4", "nic_ip": NIC["ip"]})
        self.assertEqual(code4, 500)
        self.assertFalse(body4["ok"])
        w2.assert_not_called()

    def test_inspect_and_restore_endpoints(self):
        with mock.patch.object(webapp.core, "enumerate_devices", return_value=[DEVICE]), \
             mock.patch.object(rsk, "inspect_device", return_value={"ok": True, "message": "空", "lba": 8190}) as ins:
            code, body = webapp.api_rootssh_inspect({"device_id": "disk4"})
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        ins.assert_called_once_with(DEVICE)
        code_bad, body_bad = webapp.api_rootssh_inspect({})
        self.assertEqual(code_bad, 400)
        ineligible = dict(DEVICE, eligible=False, reasons=["GPT 盘"])
        with mock.patch.object(webapp.core, "enumerate_devices", return_value=[ineligible]):
            code_ine, body_ine = webapp.api_rootssh_inspect({"device_id": "disk4"})
        self.assertEqual(code_ine, 400)
        self.assertIn("未通过预检", body_ine["error"])
        with mock.patch.object(webapp.core, "enumerate_devices", return_value=[DEVICE]), \
             mock.patch.object(webapp.core, "find_active_backup", return_value=None):
            code_r, body_r = webapp.api_rootssh_restore({"device_id": "disk4"})
        self.assertEqual(code_r, 400)
        self.assertIn("没有待恢复", body_r["error"])
        active = {"id": "20260101-000000_disk4_abcd", "status": "written"}
        with mock.patch.object(webapp.core, "enumerate_devices", return_value=[DEVICE]), \
             mock.patch.object(webapp.core, "find_active_backup", return_value=active), \
             mock.patch.object(webapp, "api_restore", return_value=(200, {"ok": True, "message": "restored"})) as restore:
            code_r2, body_r2 = webapp.api_rootssh_restore({"device_id": "disk4"})
        self.assertEqual(code_r2, 200)
        self.assertTrue(body_r2["ok"])
        restore.assert_called_once_with({"backup_id": active["id"], "device_id": "disk4"})

    def test_terminal_and_deps_endpoints(self):
        with mock.patch.object(rsk, "open_root_terminal", return_value={"ok": True, "message": "opened"}):
            code, body = webapp.api_rootssh_open_terminal({})
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        with mock.patch.object(rsk, "open_root_terminal", return_value={"ok": False, "error": "no term"}):
            code2, body2 = webapp.api_rootssh_open_terminal({})
        self.assertEqual(code2, 500)
        with mock.patch.object(rsk, "install_asyncssh", return_value={"ok": True, "message": "ok", "deps": {}}), \
             mock.patch.object(webapp, "rootssh_state", return_value={"ok": True}):
            code3, body3 = webapp.api_rootssh_install_deps({})
        self.assertEqual(code3, 200)
        self.assertTrue(body3["ok"])
        with mock.patch.object(rsk, "install_asyncssh", return_value={"ok": False, "error": "pip failed"}):
            code4, body4 = webapp.api_rootssh_install_deps({})
        self.assertEqual(code4, 500)
        self.assertIn("pip failed", body4["error"])

    def test_config_endpoints(self):
        with mock.patch.object(rsk, "tunnel_up", return_value=False):
            code, body = webapp.api_rootssh_config_dump({})
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(len(body["items"]), 320)
        self.assertTrue(body["offline"])
        with mock.patch.object(rso, "write_item", return_value={"ok": True, "now": "true"}) as w:
            code2, body2 = webapp.api_rootssh_config_write({"key": "FEATURE_cameraEnabled", "value": "true"})
        self.assertEqual(code2, 200)
        w.assert_called_once_with("FEATURE_cameraEnabled", "true")
        with mock.patch.object(rso, "write_item", return_value={"ok": False, "msg": "离线不可写"}):
            code3, body3 = webapp.api_rootssh_config_write({"key": "FEATURE_cameraEnabled", "value": "true"})
        self.assertEqual(code3, 400)
        with mock.patch.object(rso, "restore_item", return_value={"ok": True}), \
             mock.patch.object(rso, "restore_all", return_value={"ok": True, "restored": 1}), \
             mock.patch.object(rso, "export_csv", return_value={"ok": True, "content": "x"}), \
             mock.patch.object(rso, "probe_car", return_value={"ok": True, "tunnel": True, "result": {}}):
            self.assertEqual(webapp.api_rootssh_config_restore({"key": "k"})[0], 200)
            self.assertEqual(webapp.api_rootssh_config_restore_all({})[0], 200)
            self.assertEqual(webapp.api_rootssh_config_export({})[0], 200)
            self.assertEqual(webapp.api_rootssh_config_probe({})[0], 200)
        with mock.patch.object(rso, "restore_item", return_value={"ok": False, "msg": "无初读值"}):
            self.assertEqual(webapp.api_rootssh_config_restore({"key": "k"})[0], 400)

    def test_exec_endpoints_offline(self):
        code, body = webapp.api_rootssh_exec({"command": "id"})
        self.assertEqual(code, 400)
        self.assertIn("隧道未连通", body["error"])
        self.assertEqual(webapp.api_rootssh_exec_stop({"id": "nope"})[0], 404)
        self.assertTrue(webapp.api_rootssh_exec({"command": ""})[1]["ok"] is False)

    def test_files_endpoints_offline(self):
        cases = [
            (webapp.api_rootssh_files_list, {"path": "/home/tesla"}),
            (webapp.api_rootssh_files_read, {"path": "/home/tesla/a.txt"}),
            (webapp.api_rootssh_files_save, {"path": "/home/tesla/a.txt", "content": "x"}),
            (webapp.api_rootssh_files_restore, {"path": "/home/tesla/a.txt"}),
            (webapp.api_rootssh_files_upload, {"dir": "/home/tesla", "filename": "a.txt", "content_base64": "eA=="}),
            (webapp.api_rootssh_files_download, {"path": "/home/tesla/a.txt"}),
        ]
        for fn, body in cases:
            code, res = fn(body)
            self.assertEqual(code, 400, (fn.__name__, res))
            self.assertIn("隧道未连通", res["error"], fn.__name__)

    def test_ai_endpoints(self):
        with mock.patch.object(rso, "test_ai", return_value={"ok": True, "message": "ok"}):
            self.assertEqual(webapp.api_rootssh_ai_test({"model": "m"})[0], 200)
        with mock.patch.object(rso, "test_ai", return_value={"ok": False, "error": "bad"}):
            self.assertEqual(webapp.api_rootssh_ai_test({"model": "m"})[0], 400)
        with mock.patch.object(rso, "save_ai_config", return_value={"ok": True, "config": {}}):
            self.assertEqual(webapp.api_rootssh_ai_config({"model": "m"})[0], 200)
        with mock.patch.object(rso, "ai_write", return_value={"ok": True, "results": []}):
            self.assertEqual(webapp.api_rootssh_ai_write({"items": [{"key": "k", "value": "true"}]})[0], 200)
        code, body = webapp.api_rootssh_ai_match({"query": "摄像头实时查看"})
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["source"], "local")
        self.assertEqual(webapp.api_rootssh_ai_match({"query": ""})[0], 400)


if __name__ == "__main__":
    unittest.main()
