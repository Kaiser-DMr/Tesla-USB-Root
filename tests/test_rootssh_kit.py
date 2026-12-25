#!/usr/bin/env python3
"""车机 Root SSH 基础设施测试：触发命令、fixip 生成、网卡解析、HTTP 分发、反向 SSH 服务。"""
from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import rootssh_kit as rsk  # noqa: E402
import usb_core as core  # noqa: E402


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class RootSSHKitTestBase(unittest.TestCase):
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


class TriggerAndFixipTests(RootSSHKitTestBase):
    def test_trigger_command_format_and_validation(self):
        os.environ["ROOTSSH_HTTP_PORT"] = "8123"
        cmd = rsk.trigger_command(["192.168.0.22"])
        self.assertIn("/bin/sh -c 'for H in 192.168.0.22;", cmd)
        self.assertIn("http://$H:8123/fixip.sh", cmd)
        self.assertIn("?t=" + rsk.fixip_token(), cmd)
        self.assertIn("sh /home/tesla/fixip.sh", cmd)
        self.assertLessEqual(len(cmd.encode("utf-8")), 474)
        ok, err = core.validate_command(cmd)
        self.assertEqual(err, None, err)
        # 多 IP 去重并保留顺序
        multi = rsk.trigger_command(["192.168.0.22", "10.0.0.5", "192.168.0.22"])
        self.assertIn("for H in 192.168.0.22 10.0.0.5;", multi)
        # 非法 IP / 空 / 超长
        with self.assertRaises(rsk.KitError):
            rsk.trigger_command(["999.1.1.1"])
        with self.assertRaises(rsk.KitError):
            rsk.trigger_command([])
        with self.assertRaises(rsk.KitError):
            rsk.trigger_command(["10.0.0.%d" % i for i in range(1, 60)])

    def test_keys_generated_once_with_safe_permissions(self):
        keys = rsk.ensure_keys()
        self.assertFalse(rsk.keys_exist() is False)
        for name, path in keys.items():
            self.assertTrue(path.is_file(), name)
            pub = Path(str(path) + ".pub")
            self.assertTrue(pub.is_file(), name)
            self.assertIn("OPENSSH PRIVATE KEY", path.read_text(encoding="utf-8"))
            self.assertTrue(pub.read_text(encoding="utf-8").startswith("ssh-ed25519 "))
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        # 三套密钥互不相同
        pubs = {Path(str(p) + ".pub").read_text(encoding="utf-8").split()[1] for p in keys.values()}
        self.assertEqual(len(pubs), 3)
        before = {n: p.read_bytes() for n, p in keys.items()}
        rsk.ensure_keys()
        for n, p in keys.items():
            self.assertEqual(p.read_bytes(), before[n], f"重复调用不应覆盖已有密钥 {n}")

    def test_rotate_rev_key_changes_only_rev_key(self):
        keys = rsk.ensure_keys()
        before = {n: Path(str(p) + ".pub").read_text(encoding="utf-8") for n, p in keys.items()}
        rsk.rotate_rev_key()
        after = {n: Path(str(p) + ".pub").read_text(encoding="utf-8") for n, p in keys.items()}
        self.assertNotEqual(before["rev"], after["rev"])
        self.assertEqual(before["tesla"], after["tesla"])
        self.assertEqual(before["host_rev"], after["host_rev"])

    def test_fixip_render_replaces_placeholders(self):
        info = rsk.render_fixip(["192.168.50.2", "10.0.0.5"], "AA:BB:CC:DD:EE:FF")
        text = Path(info["path"]).read_text(encoding="utf-8")
        self.assertTrue(Path(info["path"]).is_file())
        self.assertEqual(Path(info["path"]).stat().st_mode & 0o777, 0o755)
        for token in ("__TESLA_AUTH_PUBKEY__", "__REV_PRIVATE_KEY__", "__PC_MAC__", "__PC_IPS__", "__REV_PORT__"):
            self.assertNotIn(token, text)
        self.assertIn("192.168.50.2 10.0.0.5", text)
        self.assertIn('$5=="aa:bb:cc:dd:ee:ff"', text)
        self.assertIn("ssh-ed25519 AAAA", text)
        self.assertIn("BEGIN OPENSSH PRIVATE KEY", text)
        self.assertIn("ListenAddress 127.0.0.1", text)
        self.assertIn("-p %d" % rsk.rev_port(), text)
        pub = Path(str(rsk.key_paths()["tesla"]) + ".pub").read_text(encoding="utf-8").split()[:2]
        self.assertIn(" ".join(pub), text)
        meta = rsk.fixip_meta()
        self.assertTrue(meta["exists"])
        self.assertEqual(meta["ips"], ["192.168.50.2", "10.0.0.5"])
        self.assertEqual(meta["mac"], "aa:bb:cc:dd:ee:ff")
        # 非法 MAC 不注入
        info2 = rsk.render_fixip(["192.168.50.2"], 'bad" mac; rm -rf /')
        text2 = Path(info2["path"]).read_text(encoding="utf-8")
        self.assertNotIn("rm -rf", text2)
        self.assertIn('$5=="no-mac"', text2)
        self.assertEqual(info2["mac"], "")

    def test_parse_payload_sector(self):
        empty = rsk.parse_payload_sector(bytes(512))
        self.assertTrue(empty["empty"])
        self.assertFalse(empty["has_cmd"])
        self.assertIn("空", empty["message"])

        cmd = rsk.trigger_command(["192.168.0.22"])
        payload, _ = core.build_payload(cmd)
        parsed = rsk.parse_payload_sector(payload)
        self.assertTrue(parsed["has_cmd"] and parsed["is_rootssh"] and parsed["is_ism"])
        self.assertEqual(parsed["cmd"], cmd)
        self.assertEqual(len(parsed["hex_head"].split()), 64)

        other, _ = core.build_payload('/bin/sh -c "id >/run/usb-root-id"')
        p2 = rsk.parse_payload_sector(other)
        self.assertTrue(p2["has_cmd"])
        self.assertFalse(p2["is_rootssh"])
        self.assertIn("其它 REMOVE_CMD", p2["message"])

        ism_only = (b"Intel Raid ISM Cfg Sig. \n" + b"hello").ljust(512, b"\x00")
        p3 = rsk.parse_payload_sector(ism_only)
        self.assertFalse(p3["has_cmd"])
        self.assertIn("没有 E:REMOVE_CMD", p3["message"])


class NetworkParserTests(unittest.TestCase):
    def test_parse_ifconfig(self):
        sample = """lo0: flags=8049<UP,LOOPBACK,RUNNING,MULTICAST> mtu 16384
\tinet 127.0.0.1 netmask 0xff000000
en0: flags=8863<UP,BROADCAST,SMART,RUNNING,SIMPLEX,MULTICAST> mtu 1500
\tether a4:83:e7:12:34:56
\tinet 192.168.0.22 netmask 0xffffff00 broadcast 192.168.0.255
utun4: flags=8051<UP,POINTOPOINT,RUNNING,MULTICAST> mtu 1500
\tinet 198.18.0.1 --> 198.18.0.1 netmask 0xffff0000
"""
        nics = rsk.parse_ifconfig(sample)
        self.assertEqual([n["name"] for n in nics], ["lo0", "en0", "utun4"])
        self.assertEqual(nics[1]["ip"], "192.168.0.22")
        self.assertEqual(nics[1]["mac"], "a4:83:e7:12:34:56")
        self.assertEqual(nics[2]["mac"], "")

    def test_parse_linux_ip_addr(self):
        sample = "2: eth0    inet 192.168.1.20/24 brd 192.168.1.255 scope global eth0\\       valid_lft forever\n3: wlan0    inet 10.0.0.7/8 brd 10.255.255.255 scope global wlan0\n"
        nics = rsk.parse_linux_ip_addr(sample)
        self.assertEqual([(n["name"], n["ip"]) for n in nics], [("eth0", "192.168.1.20"), ("wlan0", "10.0.0.7")])

    def test_parse_windows_nics(self):
        data = {"ok": True, "nics": [
            {"name": "以太网", "ip": "192.168.1.5", "mac": "AA-BB-CC-DD-EE-FF", "gateway": "192.168.1.1"},
            {"name": "WLAN", "ip": "10.0.0.8", "mac": "", "gateway": ""},
            {"name": "", "ip": "1.2.3.4"}, {"name": "x", "ip": ""},
        ]}
        out = rsk.parse_windows_nics(data)
        self.assertEqual(len(out), 2)
        self.assertEqual(out[0]["mac"], "aa:bb:cc:dd:ee:ff")
        self.assertEqual(out[0]["gateway"], "192.168.1.1")
        # 单个 dict 以及 list 都支持
        self.assertEqual(len(rsk.parse_windows_nics({"name": "Ethernet", "ip": "192.168.2.2"})), 1)
        self.assertEqual(len(rsk.parse_windows_nics([{"name": "Ethernet", "ip": "192.168.2.2"}])), 1)
        self.assertEqual(rsk.parse_windows_nics(None), [])

    def test_private_ipv4(self):
        for ip in ("10.0.0.1", "172.16.0.1", "172.31.255.254", "192.168.0.22"):
            self.assertTrue(rsk.is_private_ipv4(ip), ip)
        for ip in ("172.32.0.1", "198.18.0.1", "8.8.8.8", "127.0.0.1", "bad"):
            self.assertFalse(rsk.is_private_ipv4(ip), ip)


class HttpServiceTests(RootSSHKitTestBase):
    def test_http_start_serve_and_stop(self):
        res = rsk.http_start(["192.168.50.2"], "aa:bb:cc:dd:ee:ff")
        self.assertTrue(res["ok"], res)
        self.assertTrue(rsk.http_running())
        port = rsk.http_port()
        # 没有 token 的请求拿不到 fixip.sh（同网段不知道 token）
        with self.assertRaises(urllib.error.HTTPError) as no_token:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/fixip.sh", timeout=5)
        self.assertEqual(no_token.exception.code, 404)
        fixip_url = f"http://127.0.0.1:{port}/fixip.sh?t={rsk.fixip_token()}"
        with urllib.request.urlopen(fixip_url, timeout=5) as resp:
            body = resp.read().decode("utf-8")
            self.assertEqual(resp.status, 200)
        self.assertIn("192.168.50.2", body)
        self.assertIn("aa:bb:cc:dd:ee:ff", body)
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=5) as resp:
            self.assertEqual(resp.read(), b"ok")
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/secret.txt", timeout=5)
        self.assertEqual(ctx.exception.code, 404)
        # 重复 start 仅刷新文件
        res2 = rsk.http_start(["192.168.50.9"], "aa:bb:cc:dd:ee:ff")
        self.assertTrue(res2["ok"] and res2.get("already"))
        with urllib.request.urlopen(fixip_url, timeout=5) as resp:
            self.assertIn("192.168.50.9", resp.read().decode("utf-8"))
        logs = "\n".join(rsk.recent_logs())
        self.assertIn("GET /fixip.sh", logs)
        self.assertTrue(rsk.http_stop()["ok"])
        self.assertFalse(rsk.http_running())
        with self.assertRaises(Exception):
            urllib.request.urlopen(fixip_url, timeout=2)


class StatusAndRevTests(RootSSHKitTestBase):
    def test_status_shape_with_mocked_nics(self):
        nics = [{"name": "en0", "ip": "192.168.0.22", "mac": "aa:bb:cc:dd:ee:ff", "private": True, "primary": True}]
        with mock.patch.object(rsk, "list_nics", return_value=nics), \
             mock.patch.object(rsk, "tunnel_up", return_value=False), \
             mock.patch.object(rsk, "_load_asyncssh", return_value=None):
            st = rsk.status()
        self.assertTrue(st["ok"])
        self.assertEqual(st["nics"], nics)
        self.assertEqual(st["primary_ip"], "192.168.0.22")
        self.assertFalse(st["http"]["up"])
        self.assertFalse(st["rev"]["up"])
        self.assertFalse(st["tunnel"]["up"])
        self.assertFalse(st["deps"]["asyncssh"])
        self.assertIn("ssh", st["ssh_command"])
        self.assertIn("root@127.0.0.1", st["ssh_command"])
        self.assertTrue(st["keys_ready"] is False)

    def test_rev_start_reports_missing_dependency(self):
        with mock.patch.object(rsk, "_load_asyncssh", return_value=None):
            res = rsk.rev_start()
        self.assertFalse(res["ok"])
        self.assertTrue(res.get("missing_dep"))
        self.assertIn("asyncssh", res["error"])
        self.assertFalse(rsk.rev_running())

    def test_rev_service_when_asyncssh_available(self):
        if rsk._load_asyncssh() is None or not shutil.which("ssh"):
            self.skipTest("asyncssh 或 ssh 客户端不可用（跳过反向 SSH 实机测试）")
        listen_port = 2201 if not rsk.port_open(2201) else 2200
        if rsk.port_open(listen_port):
            self.skipTest("本机 2200/2201 已被占用，跳过反向转发测试")
        keys = rsk.ensure_keys()
        # 假车机本地服务
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(4)
        echo_port = srv.getsockname()[1]

        def echo_loop():
            while True:
                try:
                    conn, _ = srv.accept()
                except OSError:
                    break
                try:
                    data = conn.recv(64)
                    conn.sendall(b"ECHO:" + data)
                finally:
                    conn.close()
        threading.Thread(target=echo_loop, daemon=True).start()
        client = None
        try:
            res = rsk.rev_start()
            self.assertTrue(res["ok"], res)
            self.assertTrue(rsk.rev_running())
            base = ["ssh", "-N", "-T", "-i", str(keys["rev"]), "-p", str(rsk.rev_port()),
                    "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
                    "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes", "-o", "ExitOnForwardFailure=yes"]
            # 未授权端口应被拒绝
            bad = subprocess.run(base + ["-R", f"127.0.0.1:{free_port()}:127.0.0.1:{echo_port}", "rev@127.0.0.1"],
                                 capture_output=True, text=True, timeout=12)
            self.assertNotEqual(bad.returncode, 0)
            # 合法端口 2200/2201 放行并可转发
            client = subprocess.Popen(base + ["-R", f"127.0.0.1:{listen_port}:127.0.0.1:{echo_port}", "rev@127.0.0.1"],
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            deadline = time.time() + 6
            while time.time() < deadline and not rsk.port_open(listen_port):
                time.sleep(0.15)
            if client.poll() is not None:
                err = client.stderr.read() if client.stderr else ""
                self.fail("反向 ssh 客户端提前退出：" + err[:300])
            self.assertTrue(rsk.port_open(listen_port), "反向转发端口未打开")
            conn = socket.create_connection(("127.0.0.1", listen_port), timeout=3)
            conn.sendall(b"ping")
            self.assertEqual(conn.recv(64), b"ECHO:ping")
            conn.close()
            time.sleep(0.2)
            logs = "\n".join(rsk._rev["logs"])
            self.assertIn("auth key user=rev ok=True", logs)
            self.assertIn(f"server_requested 127.0.0.1:{listen_port} allowed=True", logs)
            # 错误密钥应认证失败
            wrong = Path(self.tmp.name) / "wrong_key"
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(wrong)], check=True, timeout=10)
            denied = subprocess.run(["ssh", "-N", "-T", "-i", str(wrong), "-p", str(rsk.rev_port()),
                                     "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
                                     "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes", "-o", "ExitOnForwardFailure=yes",
                                     "-R", f"127.0.0.1:{listen_port}:127.0.0.1:{echo_port}", "rev@127.0.0.1"],
                                    capture_output=True, text=True, timeout=12)
            self.assertNotEqual(denied.returncode, 0)
            self.assertIn("Permission denied", denied.stderr)
        finally:
            if client is not None:
                client.terminate()
                try:
                    client.wait(timeout=3)
                except Exception:  # noqa: BLE001
                    client.kill()
                for stream in (client.stdout, client.stderr):
                    try:
                        if stream is not None:
                            stream.close()
                    except Exception:  # noqa: BLE001
                        pass
            rsk.rev_stop()
            srv.close()
        self.assertFalse(rsk.rev_running())


if __name__ == "__main__":
    unittest.main()
