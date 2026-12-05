"""web_ui：默认端口、Host 白名单跟随实际监听端口、请求体限制。"""
import http.client
import inspect
from pathlib import Path
import tempfile
import threading
import unittest

import web_ui


class TestWebUiServer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = Path(tempfile.mkdtemp())
        (tmp / "config.yaml").write_text("timetable:\n  file: timetable.yaml\n", encoding="utf-8")
        cls.server = web_ui.make_server(web_ui.App(tmp / "config.yaml"), 0)   # 0 = 系统分配端口
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def req(self, method, path, body=None, host=None, headers=None, length=None) -> int:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)   # 直连，不走系统代理
        hdrs = {"Host": host or f"127.0.0.1:{self.port}", **(headers or {})}
        if length is None:
            conn.request(method, path, body=body, headers=hdrs)
        else:   # 只声明 Content-Length 不发请求体，验证服务端不读就拒绝
            conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
            for k, v in {**hdrs, "Content-Length": str(length)}.items():
                conn.putheader(k, v)
            conn.endheaders()
        r = conn.getresponse()
        r.read()
        conn.close()
        return r.status

    def test_default_port(self):
        self.assertEqual(web_ui.DEFAULT_PORT, 18500)
        self.assertEqual(inspect.signature(web_ui.make_server).parameters["port"].default, 18500)

    def test_host_follows_actual_port(self):
        self.assertNotEqual(self.port, 18500)
        self.assertEqual(self.req("GET", "/api/state"), 200)
        self.assertEqual(self.req("GET", "/", host=f"localhost:{self.port}"), 200)
        self.assertEqual(self.req("GET", "/api/state", host=f"127.0.0.1:{self.port + 1}"), 403)
        self.assertEqual(self.req("GET", "/api/state", host="127.0.0.1:18500"), 403)   # 不是写死的默认端口
        self.assertEqual(self.req("GET", "/api/state", host=f"evil.example:{self.port}"), 403)

    def test_request_limits(self):
        json_hdr = {"Content-Type": "application/json"}
        self.assertEqual(self.req("POST", "/api/overrides", headers=json_hdr, length=web_ui.MAX_BODY + 1), 413)
        self.assertEqual(self.req("POST", "/api/overrides", b"{}", headers={"Content-Type": "text/plain"}), 415)
        self.assertEqual(self.req("POST", "/api/overrides", b"[1]", headers=json_hdr), 400)
        self.assertEqual(self.req("POST", "/api/timetable/parse-docx",
                                  b'{"filename": "a.docx", "data_base64": "aGVsbG8="}', headers=json_hdr), 400)


if __name__ == "__main__":
    unittest.main()
