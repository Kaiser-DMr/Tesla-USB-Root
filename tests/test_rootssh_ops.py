#!/usr/bin/env python3
"""车机 Root SSH 业务层测试：配置读写、自定义命令任务、文件管理、AI 帮改。"""
from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import rootssh_kit as rsk  # noqa: E402
import rootssh_ops as ops  # noqa: E402

SAMPLE_KEY = "tskey-auth-k1234567890CNTRL-abcdefghijklmnopqrstuvwx"


class OpsTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env_backup = os.environ.get("ROOTSSH_RUNTIME")
        os.environ["ROOTSSH_RUNTIME"] = self.tmp.name

    def tearDown(self):
        ops.shutdown_commands()
        if self.env_backup is None:
            os.environ.pop("ROOTSSH_RUNTIME", None)
        else:
            os.environ["ROOTSSH_RUNTIME"] = self.env_backup
        self.tmp.cleanup()


class ConfigTests(OpsTestBase):
    def test_catalog_loaded(self):
        items = ops.load_catalog()
        self.assertEqual(len(items), 320)
        self.assertEqual(len({it["key"] for it in items}), 320)
        first = items[0]
        self.assertEqual(first["key"], "FEATURE_CamViewerServiceEnabled")
        self.assertEqual(first["desc"], "摄像头实时查看服务")
        self.assertEqual(first["default"], "false")
        self.assertGreaterEqual(len({it["module"] for it in items}), 7)

    def test_validation_and_compare_helpers(self):
        self.assertEqual(ops._validate_config_key("FEATURE_cameraEnabled"), "FEATURE_cameraEnabled")
        with self.assertRaises(ops.OpsError):
            ops._validate_config_key("NOT_IN_CATALOG")
        with self.assertRaises(ops.OpsError):
            ops._validate_config_key("")
        self.assertEqual(ops._validate_config_value(" en_US "), "en_US")
        for bad in ("", "a\nb", "中文", "x" * 200):
            with self.assertRaises(ops.OpsError):
                ops._validate_config_value(bad)
        self.assertTrue(ops._bool_same("1", "true"))
        self.assertTrue(ops._bool_same("0", "false"))
        self.assertFalse(ops._bool_same("true", "false"))
        self.assertTrue(ops._looks_changed("false", "true"))
        self.assertFalse(ops._looks_changed("1", "true"))
        self.assertFalse(ops._looks_changed("false", None))

    def test_parse_ldvs(self):
        text = "FEATURE_A=true\n  noisy line without equals\nFEATURE_B = 12 \nFEATURE_C=bad key\n=empty\nFEATURE_D=[a,b]\n"
        vals = ops.parse_ldvs(text)
        self.assertEqual(vals, {"FEATURE_A": "true", "FEATURE_B": "12", "FEATURE_C": "bad key", "FEATURE_D": "[a,b]"})

    def test_dump_offline_uses_defaults(self):
        with mock.patch.object(rsk, "tunnel_up", return_value=False):
            d = ops.dump_config()
        self.assertTrue(d["offline"])
        self.assertFalse(d["tunnel"])
        self.assertEqual(d["total"], 320)
        self.assertEqual(d["changed"], 0)
        self.assertIsNone(d["error"])
        self.assertFalse(d["initial_saved"])
        cam = next(it for it in d["items"] if it["key"] == "FEATURE_cameraEnabled")
        self.assertEqual(cam["current"], cam["default"])
        self.assertIsNone(cam["initial"])

    def _live_res(self, text):
        return {"rc": 0, "stdout": "__TRS_BEGIN__\n" + text + "\n__TRS_END__\n", "stderr": "", "output": "", "ok": True}

    def test_dump_online_reads_live_and_saves_initial_once(self):
        first = self._live_res("FEATURE_CamViewerServiceEnabled=true\nFEATURE_LimitAutoJoinRssi=false\n")
        second = self._live_res("FEATURE_CamViewerServiceEnabled=false\nFEATURE_LimitAutoJoinRssi=true\n")
        with mock.patch.object(rsk, "tunnel_up", return_value=True), \
             mock.patch.object(rsk, "run_ssh", return_value=first):
            d1 = ops.dump_config()
        self.assertFalse(d1["offline"])
        self.assertTrue(d1["initial_saved"])
        self.assertEqual(d1["changed"], 0)
        cam = next(it for it in d1["items"] if it["key"] == "FEATURE_CamViewerServiceEnabled")
        self.assertEqual(cam["current"], "true")
        self.assertEqual(cam["initial"], "true")
        self.assertFalse(cam["changed"])
        saved = json.loads(ops.initial_path().read_text(encoding="utf-8"))
        self.assertEqual(saved["vals"]["FEATURE_CamViewerServiceEnabled"], "true")
        # 第二次读到不同值：初读值应保留首次读取结果，并标出 2 项已改动
        with mock.patch.object(rsk, "tunnel_up", return_value=True), \
             mock.patch.object(rsk, "run_ssh", return_value=second):
            d2 = ops.dump_config()
        self.assertEqual(d2["changed"], 2)
        cam2 = next(it for it in d2["items"] if it["key"] == "FEATURE_CamViewerServiceEnabled")
        self.assertEqual(cam2["current"], "false")
        self.assertEqual(cam2["initial"], "true")
        self.assertTrue(cam2["changed"])
        saved2 = json.loads(ops.initial_path().read_text(encoding="utf-8"))
        self.assertEqual(saved2["vals"]["FEATURE_CamViewerServiceEnabled"], "true")

    def test_dump_online_ldvs_failure_reports_error(self):
        bad = {"rc": 1, "stdout": "", "stderr": "ldvs: not found", "output": "ldvs: not found", "ok": False}
        with mock.patch.object(rsk, "tunnel_up", return_value=True), \
             mock.patch.object(rsk, "run_ssh", return_value=bad):
            d = ops.dump_config()
        self.assertTrue(d["offline"])
        self.assertIn("ldvs", d["error"])

    def test_write_item_success_and_log(self):
        live1 = {"FEATURE_CamViewerServiceEnabled": "false"}
        live2 = {"FEATURE_CamViewerServiceEnabled": "true"}
        ok_out = {"rc": 0, "stdout": "__TRS_SDV_BEGIN__\n__TRS_RC=0\n__TRS_SDV_END__\n", "stderr": "", "output": "", "ok": True}
        with mock.patch.object(ops, "read_live", side_effect=[(live1, None), (live2, None)]), \
             mock.patch.object(rsk, "run_ssh", return_value=ok_out) as run:
            res = ops.write_item("FEATURE_CamViewerServiceEnabled", "true")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["old"], "false")
        self.assertEqual(res["now"], "true")
        self.assertEqual(res["sdv_rc"], 0)
        cmd = run.call_args[0][0]
        self.assertIn("/usr/local/bin/sdv 'FEATURE_CamViewerServiceEnabled' 'true'", cmd)
        self.assertTrue(ops.changes_csv().exists())
        csv_text = ops.changes_csv().read_text(encoding="utf-8")
        self.assertIn("FEATURE_CamViewerServiceEnabled", csv_text)
        self.assertIn("ok", csv_text)

    def test_write_item_readback_mismatch_and_sdv_failure(self):
        live_same = {"FEATURE_cameraEnabled": "true"}
        ok_out = {"rc": 0, "stdout": "__TRS_SDV_BEGIN__\n__TRS_RC=0\n__TRS_SDV_END__\n", "stderr": "", "output": "", "ok": True}
        with mock.patch.object(ops, "read_live", side_effect=[({"FEATURE_cameraEnabled": "true"}, None), (live_same, None)]), \
             mock.patch.object(rsk, "run_ssh", return_value=ok_out):
            res = ops.write_item("FEATURE_cameraEnabled", "false")
        self.assertFalse(res["ok"])
        self.assertEqual(res["sdv_rc"], 0)
        self.assertIn("回读不一致", res["msg"])
        self.assertIn("fail", ops.changes_csv().read_text(encoding="utf-8"))
        # sdv 返回非零
        bad_rc = {"rc": 0, "stdout": "__TRS_SDV_BEGIN__\n__TRS_RC=2\n__TRS_SDV_END__\n", "stderr": "", "output": "", "ok": True}
        with mock.patch.object(ops, "read_live", side_effect=[({"FEATURE_cameraEnabled": "false"}, None), ({"FEATURE_cameraEnabled": "true"}, None)]), \
             mock.patch.object(rsk, "run_ssh", return_value=bad_rc):
            res_bad = ops.write_item("FEATURE_cameraEnabled", "true")
        self.assertFalse(res_bad["ok"])
        self.assertEqual(res_bad["sdv_rc"], 2)
        self.assertIn("sdv 返回码 2", res_bad["msg"])
        # 布尔等价（1 == true）算成功
        with mock.patch.object(ops, "read_live", side_effect=[({"FEATURE_cameraEnabled": "false"}, None), ({"FEATURE_cameraEnabled": "1"}, None)]), \
             mock.patch.object(rsk, "run_ssh", return_value=ok_out):
            res2 = ops.write_item("FEATURE_cameraEnabled", "true")
        self.assertTrue(res2["ok"])

    def test_write_item_validation_and_offline(self):
        res = ops.write_item("NOPE_KEY", "true")
        self.assertFalse(res["ok"])
        self.assertIn("不在内置候选表", res["msg"])
        res2 = ops.write_item("FEATURE_cameraEnabled", "bad\nvalue")
        self.assertFalse(res2["ok"])
        with mock.patch.object(ops, "read_live", return_value=(None, "隧道未连通")):
            res3 = ops.write_item("FEATURE_cameraEnabled", "true")
        self.assertFalse(res3["ok"])
        self.assertIn("离线不可写", res3["msg"])

    def test_restore_item_and_restore_all(self):
        with mock.patch.object(ops, "load_initial", return_value={}):
            self.assertFalse(ops.restore_item("FEATURE_cameraEnabled")["ok"])
        with mock.patch.object(ops, "load_initial", return_value={"FEATURE_cameraEnabled": "true"}), \
             mock.patch.object(ops, "write_item", return_value={"ok": True, "now": "true"}) as w:
            res = ops.restore_item("FEATURE_cameraEnabled")
        self.assertTrue(res["ok"])
        self.assertEqual(res["restored_value"], "true")
        w.assert_called_once_with("FEATURE_cameraEnabled", "true")
        # restore_all 只处理已改动且有初读值的项
        dump = {
            "offline": False, "error": None,
            "items": [
                {"key": "FEATURE_cameraEnabled", "changed": True, "initial": "true"},
                {"key": "FEATURE_LimitAutoJoinRssi", "changed": True, "initial": None},
                {"key": "FEATURE_SentryMode", "changed": False, "initial": "true"},
            ],
        }
        calls = []

        def fake_restore(k):
            calls.append(k)
            return {"ok": k == "FEATURE_cameraEnabled", "msg": "ok" if k == "FEATURE_cameraEnabled" else "fail"}

        with mock.patch.object(ops, "dump_config", return_value=dump), \
             mock.patch.object(ops, "restore_item", side_effect=fake_restore):
            res2 = ops.restore_all()
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["restored"], 1)
        self.assertEqual(res2["failed"], 0)
        self.assertEqual(calls, ["FEATURE_cameraEnabled"])
        with mock.patch.object(ops, "dump_config", return_value={"offline": True, "error": "x", "items": []}):
            res3 = ops.restore_all()
        self.assertFalse(res3["ok"])
        self.assertIn("离线", res3["error"])

    def test_export_csv(self):
        dump = {
            "tunnel": False, "offline": True, "changed": 1,
            "items": [
                {"key": "FEATURE_A", "kind": "功能开关", "module": "娱乐/媒体", "desc": "说明A", "default": "false",
                 "current": "false", "initial": None, "changed": False, "editable": True},
                {"key": "FEATURE_B", "kind": "功能开关", "module": "语音/助手", "desc": "说明B", "default": "true",
                 "current": "false", "initial": "true", "changed": True, "editable": True},
            ],
        }
        with mock.patch.object(ops, "dump_config", return_value=dump):
            res = ops.export_csv()
        self.assertTrue(res["ok"])
        self.assertEqual(res["count"], 2)
        self.assertTrue(res["content"].startswith("\ufeff"))
        self.assertIn("原始键名", res["content"])
        self.assertIn("FEATURE_A", res["content"])
        self.assertIn("说明B", res["content"])
        self.assertTrue(res["filename"].startswith("tesla_config_"))
        self.assertTrue(Path(res["path"]).is_file())
        self.assertEqual(Path(res["path"]).read_bytes(), res["content"].encode("utf-8"))

    def test_probe_car(self):
        out = {"rc": 0, "stdout": "some output", "stderr": "", "output": "some output", "ok": True}
        with mock.patch.object(rsk, "run_ssh", return_value=out) as run, \
             mock.patch.object(rsk, "tunnel_up", return_value=True):
            res = ops.probe_car()
        self.assertTrue(res["ok"])
        self.assertTrue(res["tunnel"])
        self.assertIn("file", res["result"])
        self.assertEqual(run.call_count, 4)


class CommandTests(OpsTestBase):
    def setUp(self):
        super().setUp()
        self.p_open = mock.patch.object(rsk, "tunnel_port_open", return_value=True)
        self.p_open.start()
        self.addCleanup(self.p_open.stop)
        self.p_exe = mock.patch.object(rsk, "_exe", return_value="/usr/bin/ssh")
        self.p_exe.start()
        self.addCleanup(self.p_exe.stop)
        self.p_args = mock.patch.object(rsk, "ssh_base_args", return_value=["-i", "key", "-p", "2200"])
        self.p_args.start()
        self.addCleanup(self.p_args.stop)

    def _local_spawn(self, cmd):
        return subprocess.Popen(["/bin/sh", "-c", cmd], stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

    def _wait_state(self, job_id, states=("done", "stopped", "timeout", "error"), timeout=6):
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            res = ops.command_job_status(job_id)
            last = res.get("job") if res.get("ok") else None
            if last and last["state"] in states:
                return last
            time.sleep(0.05)
        self.fail(f"命令任务未在限定时间内结束：{last}")

    def test_start_command_validation(self):
        self.assertFalse(ops.start_command("")["ok"])
        self.assertFalse(ops.start_command("x" * 4001)["ok"])
        self.assertFalse(ops.start_command("echo \x00")["ok"])
        with mock.patch.object(rsk, "tunnel_port_open", return_value=False):
            res = ops.start_command("id")
        self.assertFalse(res["ok"])
        self.assertIn("隧道未连通", res["error"])
        self.assertFalse(ops.command_job_status("nope")["ok"])
        self.assertFalse(ops.stop_command("nope")["ok"])

    @unittest.skipIf(os.name == "nt", "依赖 /bin/sh 本地进程")
    def test_streaming_command_lifecycle(self):
        with mock.patch.object(ops, "_spawn_ssh_command", side_effect=self._local_spawn):
            res = ops.start_command("printf 'hello\\n'; sleep 0.25; printf 'world\\n'", timeout=10)
            self.assertTrue(res["ok"], res)
            job_id = res["job"]["id"]
            self.assertEqual(res["job"]["state"], "running")
            # 运行中可读到首段输出（流式）
            saw_partial = False
            deadline = time.time() + 2
            while time.time() < deadline:
                cur = ops.command_job_status(job_id)["job"]
                if "hello" in cur["output"] and cur["state"] == "running":
                    saw_partial = True
                    break
                if cur["state"] != "running":
                    break
                time.sleep(0.03)
            final = self._wait_state(job_id)
            self.assertEqual(final["state"], "done")
            self.assertEqual(final["rc"], 0)
            self.assertIn("hello", final["output"])
            self.assertIn("world", final["output"])
            self.assertGreaterEqual(final["elapsed"], 0.2)
            self.assertNotIn("proc", final)
            self.assertTrue(saw_partial or "hello" in final["output"])

    @unittest.skipIf(os.name == "nt", "依赖 /bin/sh 本地进程")
    def test_stop_running_command(self):
        with mock.patch.object(ops, "_spawn_ssh_command", side_effect=self._local_spawn):
            res = ops.start_command("echo start; sleep 5", timeout=30)
            self.assertTrue(res["ok"], res)
            job_id = res["job"]["id"]
            time.sleep(0.25)
            stop = ops.stop_command(job_id)
            self.assertTrue(stop["ok"])
            self.assertIn("已请求停止", stop["message"])
            final = self._wait_state(job_id, states=("stopped", "done", "error"))
            self.assertEqual(final["state"], "stopped")
            self.assertIn("start", final["output"])
            self.assertIn("[已停止]", final["output"])


class FileOpsTests(OpsTestBase):
    def test_parse_ls_output(self):
        out = (
            "total 28\n"
            "drwxr-xr-x  4 root wheel  128 Dec 24 15:00 .\n"
            "drwxr-xr-x  3 root wheel   96 Dec 20 10:00 ..\n"
            "drwxr-xr-x  2 root wheel   64 Dec 24 14:00 logs\n"
            "-rw-r--r--  1 root wheel  118 Dec 24 15:10 notes with space.txt\n"
            "lrwxrwxrwx  1 root wheel   10 Dec 24 15:00 fixip.sh -> /home/tesla/fixip.sh\n"
            "-rw-r--r--  1 root wheel 2048 Dec 24 15:20 revwatch.log\n"
            "garbage line\n"
        )
        entries = ops.parse_ls_output(out)
        names = [e["name"] for e in entries]
        self.assertEqual(names[0], "logs")
        self.assertTrue(entries[0]["is_dir"])
        self.assertIn("notes with space.txt", names)
        self.assertIn("fixip.sh", names)
        link = next(e for e in entries if e["name"] == "fixip.sh")
        self.assertTrue(link["is_link"])
        self.assertFalse(link["is_dir"])
        log = next(e for e in entries if e["name"] == "revwatch.log")
        self.assertEqual(log["size"], 2048)
        self.assertEqual(log["size_human"], "2.0 KB")
        self.assertNotIn(".", names)
        self.assertNotIn("..", names)

    def test_check_remote_path(self):
        self.assertEqual(ops._check_remote_path("/home//tesla/../tesla/./x"), "/home/tesla/x")
        self.assertEqual(ops._check_remote_path("/"), "/")
        self.assertEqual(ops._check_remote_path("/home/tesla/a b.txt"), "/home/tesla/a b.txt")
        for bad in ("", "relative/path", "/a\nb", "/a\x00b", None):
            with self.assertRaises(ops.OpsError):
                ops._check_remote_path(bad)

    def test_list_dir_success_and_errors(self):
        ls_out = "total 8\ndrwxr-xr-x 2 root wheel 64 Dec 24 14:00 logs\n-rw-r--r-- 1 root wheel 12 Dec 24 15:00 a.txt\n"
        res_out = {"rc": 0, "stdout": ls_out, "stderr": "", "output": ls_out, "ok": True}
        with mock.patch.object(ops, "_tunnel_ready", return_value=True), \
             mock.patch.object(rsk, "run_ssh", return_value=res_out) as run:
            res = ops.list_dir("/home/tesla")
        self.assertTrue(res["ok"])
        self.assertEqual(res["path"], "/home/tesla")
        self.assertEqual([e["name"] for e in res["entries"]], ["logs", "a.txt"])
        self.assertIn("LC_ALL=C ls -la '/home/tesla'", run.call_args[0][0])
        # 错误输出
        bad = {"rc": 2, "stdout": "ls: /nope: No such file or directory\n", "stderr": "", "output": "", "ok": False}
        with mock.patch.object(ops, "_tunnel_ready", return_value=True), \
             mock.patch.object(rsk, "run_ssh", return_value=bad):
            res2 = ops.list_dir("/nope")
        self.assertFalse(res2["ok"])
        self.assertIn("No such file", res2["error"])
        # 隧道未连通
        with mock.patch.object(ops, "_tunnel_ready", return_value=False):
            res3 = ops.list_dir("/home/tesla")
        self.assertFalse(res3["ok"])
        self.assertIn("隧道未连通", res3["error"])

    def test_read_file_cases(self):
        with mock.patch.object(ops, "_tunnel_ready", return_value=True), \
             mock.patch.object(ops, "_remote_size", return_value=(5, None)), \
             mock.patch.object(rsk, "ssh_raw", return_value={"rc": 0, "stdout": b"hello", "stderr": b""}):
            res = ops.read_file("/home/tesla/a.txt")
        self.assertTrue(res["ok"])
        self.assertEqual(res["content"], "hello")
        self.assertEqual(res["size"], 5)
        # 二进制 / 非 UTF-8 / 过大
        with mock.patch.object(ops, "_tunnel_ready", return_value=True), \
             mock.patch.object(ops, "_remote_size", return_value=(5, None)), \
             mock.patch.object(rsk, "ssh_raw", return_value={"rc": 0, "stdout": b"\x00\x01\x02", "stderr": b""}):
            self.assertIn("二进制", ops.read_file("/bin/x")["error"])
        with mock.patch.object(ops, "_tunnel_ready", return_value=True), \
             mock.patch.object(ops, "_remote_size", return_value=(4, None)), \
             mock.patch.object(rsk, "ssh_raw", return_value={"rc": 0, "stdout": b"\xff\xfe\xfd\xfc", "stderr": b""}):
            self.assertIn("UTF-8", ops.read_file("/bin/x")["error"])
        with mock.patch.object(ops, "_tunnel_ready", return_value=True), \
             mock.patch.object(ops, "_remote_size", return_value=(2_000_000, None)):
            res_big = ops.read_file("/var/log/big")
        self.assertFalse(res_big["ok"])
        self.assertIn("过大", res_big["error"])
        with mock.patch.object(ops, "_tunnel_ready", return_value=False):
            self.assertIn("隧道未连通", ops.read_file("/a")["error"])

    def test_save_file_backup_and_failure(self):
        calls = {"raw": [], "ssh": []}

        def fake_raw(cmd, timeout=25, input_bytes=None):
            calls["raw"].append((cmd, input_bytes))
            return {"rc": 0, "stdout": b"", "stderr": b""}

        def fake_run(cmd, timeout=25):
            calls["ssh"].append(cmd)
            return {"rc": 0, "stdout": "__OK__\n", "stderr": "", "output": "__OK__\n", "ok": True}

        with mock.patch.object(ops, "_tunnel_ready", return_value=True), \
             mock.patch.object(rsk, "ssh_raw", side_effect=fake_raw), \
             mock.patch.object(rsk, "run_ssh", side_effect=fake_run):
            res = ops.save_file("/home/tesla/notes.txt", "new content 中文")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["backup"], "/home/tesla/notes.txt.bak")
        self.assertEqual(calls["raw"][0][0], "cat > '/home/tesla/notes.txt.trs_new'")
        self.assertEqual(calls["raw"][0][1], "new content 中文".encode("utf-8"))
        cmd = calls["ssh"][0]
        self.assertIn("cp -a '/home/tesla/notes.txt' '/home/tesla/notes.txt.bak'", cmd)
        self.assertIn("cat '/home/tesla/notes.txt.trs_new' > '/home/tesla/notes.txt'", cmd)
        self.assertIn("__OK__", cmd)
        # 上传失败 → 返回错误
        with mock.patch.object(ops, "_tunnel_ready", return_value=True), \
             mock.patch.object(rsk, "ssh_raw", return_value={"rc": 1, "stdout": b"", "stderr": b"disk full"}):
            res2 = ops.save_file("/home/tesla/notes.txt", "x")
        self.assertFalse(res2["ok"])
        self.assertIn("disk full", res2["error"])
        # 内容过大
        with mock.patch.object(ops, "_tunnel_ready", return_value=True):
            res3 = ops.save_file("/home/tesla/a", "x" * (ops.MAX_EDIT_BYTES + 1))
        self.assertFalse(res3["ok"])
        self.assertIn("过大", res3["error"])

    def test_restore_bak(self):
        with mock.patch.object(ops, "_tunnel_ready", return_value=True), \
             mock.patch.object(rsk, "run_ssh", return_value={"rc": 0, "stdout": "__OK__\n", "stderr": "", "output": "", "ok": True}):
            res = ops.restore_bak("/home/tesla/notes.txt")
        self.assertTrue(res["ok"])
        with mock.patch.object(ops, "_tunnel_ready", return_value=True), \
             mock.patch.object(rsk, "run_ssh", return_value={"rc": 0, "stdout": "__NOBAK__\n", "stderr": "", "output": "", "ok": True}):
            res2 = ops.restore_bak("/home/tesla/notes.txt")
        self.assertFalse(res2["ok"])
        self.assertIn(".bak", res2["error"])

    def test_upload_and_download(self):
        data = b"hello upload"
        b64 = base64.b64encode(data).decode()
        calls = []

        def fake_raw(cmd, timeout=25, input_bytes=None):
            calls.append(("raw", cmd, input_bytes))
            return {"rc": 0, "stdout": b"", "stderr": b""}

        def fake_run(cmd, timeout=25):
            calls.append(("ssh", cmd))
            return {"rc": 0, "stdout": "__OK__\n", "stderr": "", "output": "__OK__", "ok": True}

        with mock.patch.object(ops, "_tunnel_ready", return_value=True), \
             mock.patch.object(rsk, "ssh_raw", side_effect=fake_raw), \
             mock.patch.object(rsk, "run_ssh", side_effect=fake_run):
            res = ops.upload_file("/home/tesla", "my file.bin", b64)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["path"], "/home/tesla/my file.bin")
        self.assertEqual(calls[0][1], "cat > '/home/tesla/my file.bin.trs_new'")
        self.assertEqual(calls[0][2], data)
        self.assertIn("mv -f", calls[1][1])
        self.assertIn(".bak", calls[1][1])
        # 非法文件名 / 非法 base64 / 过大
        self.assertFalse(ops.upload_file("/home/tesla", "../evil", b64)["ok"])
        self.assertFalse(ops.upload_file("/home/tesla", "a/b", b64)["ok"])
        self.assertIn("Base64", ops.upload_file("/home/tesla", "x.bin", "!!!")["error"])
        with mock.patch.object(ops, "MAX_TRANSFER_BYTES", 4):
            res_big = ops.upload_file("/home/tesla", "x.bin", b64)
        self.assertFalse(res_big["ok"])
        self.assertIn("过大", res_big["error"])
        # 下载
        with mock.patch.object(ops, "_tunnel_ready", return_value=True), \
             mock.patch.object(ops, "_remote_size", return_value=(len(data), None)), \
             mock.patch.object(rsk, "ssh_raw", return_value={"rc": 0, "stdout": data, "stderr": b""}):
            dl = ops.download_file("/home/tesla/x.bin")
        self.assertTrue(dl["ok"], dl)
        self.assertEqual(dl["filename"], "x.bin")
        self.assertEqual(base64.b64decode(dl["content_base64"]), data)
        with mock.patch.object(ops, "_tunnel_ready", return_value=True), \
             mock.patch.object(ops, "_remote_size", return_value=(ops.MAX_TRANSFER_BYTES + 1, None)):
            self.assertIn("过大", ops.download_file("/home/tesla/big")["error"])


class AITests(OpsTestBase):
    def test_local_match_on_real_catalog(self):
        items = ops.load_catalog()
        cam = ops.local_match("摄像头实时查看", items)
        keys = [it["key"] for it in cam]
        self.assertIn("FEATURE_CamViewerServiceEnabled", keys)
        self.assertGreaterEqual(len(cam), 2)
        lang = [it["key"] for it in ops.local_match("把语言改成英文", items)]
        self.assertIn("FEATURE_assistantLanguages", lang)
        voice = [it["key"] for it in ops.local_match("语音助手", items)]
        self.assertIn("FEATURE_assistantEnabledByDefault", voice)
        summon = [it["key"] for it in ops.local_match("召唤", items)]
        self.assertIn("FEATURE_actuallySmartSummonEnabled", summon)
        self.assertEqual(ops.local_match("zzzzzz-no-such-thing", items), [])
        self.assertEqual(ops.local_match("", items), [])

    def test_suggest_value(self):
        self.assertEqual(ops.suggest_value("FEATURE_assistantLanguages", "语音助手语言列表"), "en_US")
        self.assertEqual(ops.suggest_value("FEATURE_cabinCameraDisabled", "禁用座舱摄像头"), "false")
        self.assertEqual(ops.suggest_value("FEATURE_cameraEnabled", "摄像头"), "true")
        self.assertEqual(ops.suggest_value("disableSomething", "x"), "false")
        self.assertEqual(ops.suggest_value("FEATURE_x", "禁用某项"), "false")

    def test_parse_ai_picks(self):
        items_by_key = {it["key"]: it for it in ops.load_catalog()}
        content = '```json\n{"picks":[{"key":"FEATURE_cameraEnabled","value":"true","reason":"打开摄像头"},{"key":"BAD","value":"x"},{"key":"FEATURE_cameraEnabled","value":"false"}]}\n```'
        picks, reason = ops._parse_ai_picks(content, items_by_key)
        self.assertEqual(len(picks), 1)
        self.assertEqual(picks[0][0], "FEATURE_cameraEnabled")
        self.assertEqual(picks[0][1], "true")
        self.assertIn("摄像头", picks[0][2])

        picks2, _ = ops._parse_ai_picks('{"keys":["FEATURE_cameraEnabled"]}', items_by_key)
        self.assertEqual([p[0] for p in picks2], ["FEATURE_cameraEnabled"])
        picks3, _ = ops._parse_ai_picks('["FEATURE_cameraEnabled"]', items_by_key)
        self.assertEqual([p[0] for p in picks3], ["FEATURE_cameraEnabled"])
        self.assertEqual(ops._parse_ai_picks("not json at all", items_by_key)[0], None)
        picks4, _ = ops._parse_ai_picks('{"picks":[]}', items_by_key)
        self.assertEqual(picks4, [])

    def test_ai_config_persist_and_mask(self):
        self.assertFalse(ops.ai_public_config()["has_key"])
        res = ops.save_ai_config({"base_url": "https://api.example.com/v1", "api_key": "sk-secret-1234567890", "model": "gpt-4o-mini"})
        self.assertTrue(res["ok"], res)
        pub = ops.ai_public_config()
        self.assertEqual(pub["base_url"], "https://api.example.com/v1")
        self.assertEqual(pub["model"], "gpt-4o-mini")
        self.assertTrue(pub["has_key"])
        self.assertNotIn("secret", json.dumps(pub))
        self.assertTrue(pub["key_hint"].startswith("sk-"))
        self.assertTrue(pub["key_hint"].endswith("7890"))
        raw = ops.load_ai_config_raw()
        self.assertEqual(raw["api_key"], "sk-secret-1234567890")
        self.assertEqual(Path(ops._ai_config_path()).stat().st_mode & 0o777, 0o600)
        # 不传 key 时保留旧 key
        res2 = ops.save_ai_config({"base_url": "https://api.example.com/v1", "model": "gpt-4o"})
        self.assertTrue(res2["ok"])
        self.assertEqual(ops.load_ai_config_raw()["api_key"], "sk-secret-1234567890")
        self.assertEqual(ops.load_ai_config_raw()["model"], "gpt-4o")
        # 非法地址
        self.assertFalse(ops.save_ai_config({"base_url": "ftp://bad"})["ok"])

    def test_test_ai(self):
        self.assertIn("先填", ops.test_ai({"base_url": "", "api_key": "", "model": ""})["error"])
        creds = {"base_url": "https://api.example.com/v1", "api_key": "sk-test", "model": "m"}
        with mock.patch.object(ops, "_openai_chat", return_value="pong") as chat:
            res = ops.test_ai(creds)
        self.assertTrue(res["ok"])
        self.assertEqual(res["reply"], "pong")
        self.assertEqual(chat.call_args[0][:3], ("https://api.example.com/v1", "sk-test", "m"))
        with mock.patch.object(ops, "_openai_chat", side_effect=ops.OpsError("HTTP 401：bad key")):
            res2 = ops.test_ai(creds)
        self.assertFalse(res2["ok"])
        self.assertIn("HTTP 401", res2["error"])
        # 已保存的 key 可在 body 留空时沿用
        ops.save_ai_config(creds)
        with mock.patch.object(ops, "_openai_chat", return_value="pong") as chat2:
            res3 = ops.test_ai({"base_url": "https://api.example.com/v1", "model": "m"})
        self.assertTrue(res3["ok"])
        self.assertEqual(chat2.call_args[0][1], "sk-test")

    def test_ai_match_local_without_creds(self):
        res = ops.ai_match({"query": "摄像头实时查看"})
        self.assertTrue(res["ok"])
        self.assertEqual(res["source"], "local")
        self.assertGreaterEqual(res["count"], 2)
        self.assertIn("未配置 AI", res["notice"])
        self.assertIn("FEATURE_CamViewerServiceEnabled", [c["key"] for c in res["candidates"]])
        self.assertTrue(all(c["suggested"] for c in res["candidates"]))
        self.assertFalse(ops.ai_match({"query": ""})["ok"])
        res_none = ops.ai_match({"query": "zzzz-no-such"})
        self.assertTrue(res_none["ok"])
        self.assertEqual(res_none["candidates"], [])

    def test_ai_match_ai_success_and_value_sanitize(self):
        creds = {"base_url": "https://api.example.com/v1", "api_key": "sk-test", "model": "m"}
        reply = '```json\n{"picks":[{"key":"FEATURE_CamViewerServiceEnabled","value":"true","reason":"打开摄像头"},{"key":"NOPE","value":"true"},{"key":"FEATURE_assistantLanguages","value":"bad value!","reason":"语言"},{"key":"FEATURE_cameraEnabled","value":"1","reason":"摄像头"}]}\n```'
        with mock.patch.object(ops, "_openai_chat", return_value=reply):
            res = ops.ai_match({"query": "打开摄像头", **creds})
        self.assertTrue(res["ok"])
        self.assertEqual(res["source"], "ai")
        self.assertEqual(res["notice"], "")
        cands = {c["key"]: c for c in res["candidates"]}
        self.assertEqual(set(cands), {"FEATURE_CamViewerServiceEnabled", "FEATURE_assistantLanguages", "FEATURE_cameraEnabled"})
        self.assertEqual(cands["FEATURE_CamViewerServiceEnabled"]["suggested"], "true")
        self.assertEqual(cands["FEATURE_CamViewerServiceEnabled"]["reason"], "打开摄像头")
        # 非法的值回退到规则推断
        self.assertEqual(cands["FEATURE_assistantLanguages"]["suggested"], "en_US")
        self.assertEqual(cands["FEATURE_cameraEnabled"]["suggested"], "1")

    def test_ai_match_failure_falls_back_to_local(self):
        creds = {"base_url": "https://api.example.com/v1", "api_key": "sk-test", "model": "m"}
        with mock.patch.object(ops, "_openai_chat", side_effect=ops.OpsError("HTTP 500：boom")):
            res = ops.ai_match({"query": "摄像头实时查看", **creds})
        self.assertTrue(res["ok"])
        self.assertEqual(res["source"], "local")
        self.assertIn("AI 调用失败", res["notice"])
        self.assertIn("boom", res["notice"])
        self.assertGreaterEqual(res["count"], 2)
        with mock.patch.object(ops, "_openai_chat", return_value="not json"):
            res2 = ops.ai_match({"query": "摄像头实时查看", **creds})
        self.assertEqual(res2["source"], "local")
        self.assertIn("无法解析", res2["notice"])
        # use_ai=False 直接本地
        with mock.patch.object(ops, "_openai_chat") as chat:
            res3 = ops.ai_match({"query": "摄像头实时查看", "use_ai": False, **creds})
        self.assertEqual(res3["source"], "local")
        chat.assert_not_called()

    def test_ai_write(self):
        with mock.patch.object(rsk, "tunnel_port_open", return_value=False):
            self.assertIn("隧道未连通", ops.ai_write([{"key": "FEATURE_cameraEnabled", "value": "true"}])["error"])
        self.assertFalse(ops.ai_write([])["ok"])
        self.assertFalse(ops.ai_write([{"key": "NOPE", "value": "true"}])["ok"])
        self.assertFalse(ops.ai_write([{"key": "FEATURE_cameraEnabled", "value": "bad\nvalue"}])["ok"])
        live = {"FEATURE_cameraEnabled": "true", "FEATURE_OtaEnabled": "false"}
        written = []

        def fake_write(key, value, live=None):
            good = not (key == "FEATURE_CamViewerServiceEnabled" and value == "false")
            written.append((key, value))
            return {"ok": good, "old": "true", "now": "false" if not good else value, "msg": "" if good else "写入后回读不一致"}

        with mock.patch.object(rsk, "tunnel_port_open", return_value=True), \
             mock.patch.object(ops, "read_live", return_value=(live, None)), \
             mock.patch.object(ops, "write_item", side_effect=fake_write):
            res = ops.ai_write({"items": [
                {"key": "FEATURE_cameraEnabled", "value": "true"},
                {"key": "FEATURE_assistantEnabledByDefault", "value": ""},
                {"key": "FEATURE_CamViewerServiceEnabled", "value": "false"},
            ]})
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["total"], 3)
        self.assertEqual(res["success"], 2)
        self.assertEqual(res["failed"], 1)
        # 空值会使用规则推断值
        self.assertIn(("FEATURE_assistantEnabledByDefault", "true"), written)
        self.assertEqual([r["ok"] for r in res["results"]], [True, True, False])
        self.assertIn("回读不一致", res["results"][2]["error"])
        with mock.patch.object(rsk, "tunnel_port_open", return_value=True), \
             mock.patch.object(ops, "read_live", return_value=(None, "ldvs failed")):
            res2 = ops.ai_write([{"key": "FEATURE_cameraEnabled", "value": "true"}])
        self.assertFalse(res2["ok"])
        self.assertIn("离线不可写", res2["error"])


if __name__ == "__main__":
    unittest.main()
