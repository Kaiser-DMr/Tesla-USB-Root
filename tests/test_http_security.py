#!/usr/bin/env python3
"""本地 HTTP API 安全边界测试：Host/Origin 校验与 per-process 随机令牌。"""
from __future__ import annotations

import http.client
import json
import sys
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import app as webapp  # noqa: E402


class HttpSecurityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = webapp.Server(("127.0.0.1", 0), webapp.Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def _request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, data
        finally:
            conn.close()

    @property
    def _token(self):
        return webapp.API_TOKEN

    def test_index_embeds_token_placeholder(self):
        status, data = self._request("GET", "/")
        self.assertEqual(status, 200)
        html = data.decode("utf-8")
        self.assertEqual(html.count(self._token), 1)  # 只注入一次（issue #3：全局 replace 会误伤 JS 比较）
        self.assertIn('meta.content !== "__TESLA_API_" + "TOKEN__"', html)
        self.assertNotIn("__TESLA_API_TOKEN__", html)

    def test_get_api_requires_token(self):
        status, _ = self._request("GET", "/api/backups")
        self.assertEqual(status, 403)
        status2, data2 = self._request("GET", "/api/backups", headers={webapp.APP_TOKEN_HEADER: self._token})
        self.assertEqual(status2, 200)
        self.assertTrue(json.loads(data2)["ok"])

    def test_post_requires_json_content_type(self):
        body = json.dumps({"command": "id"})
        headers = {webapp.APP_TOKEN_HEADER: self._token, "Content-Type": "text/plain"}
        status, _ = self._request("POST", "/api/preview", body=body, headers=headers)
        self.assertEqual(status, 415)
        headers["Content-Type"] = "application/json"
        status2, _ = self._request("POST", "/api/preview", body=body, headers=headers)
        self.assertEqual(status2, 200)

    def test_post_blocked_without_token_or_with_foreign_origin(self):
        body = json.dumps({"command": "id"})
        base = {"Content-Type": "application/json"}
        status, _ = self._request("POST", "/api/preview", body=body, headers=dict(base))
        self.assertEqual(status, 403)
        with_token = dict(base); with_token[webapp.APP_TOKEN_HEADER] = self._token
        with_origin = dict(with_token); with_origin["Origin"] = "http://evil.example"
        status2, _ = self._request("POST", "/api/preview", body=body, headers=with_origin)
        self.assertEqual(status2, 403)
        with_site = dict(with_token); with_site["Sec-Fetch-Site"] = "cross-site"
        status3, _ = self._request("POST", "/api/preview", body=body, headers=with_site)
        self.assertEqual(status3, 403)

    def test_host_header_must_be_loopback(self):
        status, _ = self._request("GET", "/api/backups", headers={"Host": "evil.example", webapp.APP_TOKEN_HEADER: self._token})
        self.assertEqual(status, 403)
        status2, _ = self._request("GET", "/api/backups", headers={"Origin": "http://evil.example", webapp.APP_TOKEN_HEADER: self._token})
        self.assertEqual(status2, 403)


if __name__ == "__main__":
    unittest.main()
