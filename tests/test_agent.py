#!/usr/bin/env python3
"""
Test suite สำหรับ PrintHub Local Agent
รัน:  python3 tests/test_agent.py -v

ครอบคลุม: IPP encode/parse (เทียบกับ IPP response จริงตาม RFC 8010), mDNS packet parse,
HTTP API (health/system/printers/discover/install dry-run/driver upload/logs), CORS + origin allowlist
"""
import base64
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "agent"))
import printhub_agent as agent  # noqa: E402


# --------------------------------------------------------------------------- #
# fake IPP printer (สำหรับทดสอบ ipp_probe โดยไม่ต้องมีเครื่องพิมพ์จริง)
# --------------------------------------------------------------------------- #
def ipp_response(make_model="HP LaserJet Pro M404dn", name="HP404", status=0x0000):
    def attr(tag, name, value):
        return struct.pack(">BH", tag, len(name)) + name + struct.pack(">H", len(value)) + value

    body = b"\x02\x00" + struct.pack(">HI", status, 1) + bytes([0x01])
    body += attr(0x47, b"attributes-charset", b"utf-8")
    body += attr(0x48, b"attributes-natural-language", b"en")
    body += bytes([0x04])  # printer-attributes-tag
    body += attr(0x41, b"printer-make-and-model", make_model.encode())
    body += attr(0x42, b"printer-name", name.encode())  # nameWithoutLanguage
    body += attr(0x23, b"printer-state", struct.pack(">I", 3))
    body += attr(0x22, b"printer-is-accepting-jobs", b"\x01")
    body += attr(0x49, b"document-format-supported", b"application/pdf")
    body += attr(0x49, b"document-format-supported", b"image/pwg-raster")
    body += attr(0x44, b"ipp-versions-supported", b"2.0")
    body += bytes([0x03])
    return body


class FakeIppHandler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        return

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        if self.path != "/ipp/print":
            self.send_response(404)
            self.end_headers()
            return
        payload = ipp_response()
        self.send_response(200)
        self.send_header("Content-Type", "application/ipp")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class FakeIppServer:
    def __enter__(self):
        self.httpd = HTTPServer(("127.0.0.1", 0), FakeIppHandler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *a):
        self.httpd.shutdown()
        self.httpd.server_close()


# --------------------------------------------------------------------------- #
class TestIpp(unittest.TestCase):
    def test_build_request(self):
        body = agent.build_get_printer_attributes("ipp://192.168.1.50:631/ipp/print")
        self.assertEqual(body[:2], b"\x02\x00")
        self.assertEqual(struct.unpack(">H", body[2:4])[0], 0x000B)
        self.assertEqual(body[-1], 0x03)
        self.assertIn(b"attributes-charset", body)
        self.assertIn(b"printer-uri", body)
        self.assertIn(b"ipp://192.168.1.50:631/ipp/print", body)

    def test_parse_response(self):
        parsed = agent.parse_ipp_response(ipp_response())
        self.assertTrue(parsed["ok"])
        self.assertEqual(parsed["status"], 0)
        self.assertEqual(parsed["attrs"]["printer-make-and-model"], ["HP LaserJet Pro M404dn"])
        self.assertEqual(parsed["attrs"]["printer-name"], ["HP404"])
        self.assertEqual(parsed["attrs"]["printer-state"], [3])
        self.assertEqual(
            parsed["attrs"]["document-format-supported"], ["application/pdf", "image/pwg-raster"]
        )

    def test_parse_with_language_tag_and_multivalue(self):
        data = b"\x02\x00" + struct.pack(">HI", 0, 7) + bytes([0x04])
        name = b"printer-make-and-model"
        val = struct.pack(">H", 2) + b"en" + b"Canon MF445dw"
        data += struct.pack(">BH", 0x36, len(name)) + name + struct.pack(">H", len(val)) + val
        data += bytes([0x03])
        parsed = agent.parse_ipp_response(data)
        self.assertEqual(parsed["attrs"]["printer-make-and-model"], ["Canon MF445dw"])

    def test_parse_error_response(self):
        parsed = agent.parse_ipp_response(ipp_response(status=0x0405))
        self.assertFalse(parsed["ok"])
        self.assertEqual(parsed["status"], 0x0405)

    def test_probe_against_fake_printer(self):
        with FakeIppServer() as srv:
            info = agent.ipp_probe("127.0.0.1", srv.port, timeout=3)
        self.assertTrue(info["ok"], info)
        self.assertEqual(info["makeModel"], "HP LaserJet Pro M404dn")
        self.assertEqual(info["name"], "HP404")
        self.assertEqual(info["state"], "idle")
        self.assertTrue(info["pdf"])

    def test_probe_closed_port(self):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        info = agent.ipp_probe("127.0.0.1", port, timeout=0.5)
        self.assertFalse(info["ok"])


# --------------------------------------------------------------------------- #
class TestMdnsParser(unittest.TestCase):
    def _packet(self):
        def name(n):
            return agent._dns_encode_name(n)

        hdr = struct.pack(">HHHHHH", 0, 0x8400, 0, 6, 0, 0)
        inst = "HP LaserJet Pro M404dn._ipp._tcp.local"
        target = "HP404.local"
        rr = b""
        # PTR
        rr += name("_ipp._tcp.local") + struct.pack(">HHIH", 12, 1, 120, len(name(inst))) + name(inst)
        # SRV
        rdata = struct.pack(">HHH", 0, 0, 631) + name(target)
        rr += name(inst) + struct.pack(">HHIH", 33, 0x8001, 120, len(rdata)) + rdata
        # TXT
        part1, part2 = b"ty=HP LaserJet M404", b"product=(HP M404)"
        txt = bytes([len(part1)]) + part1 + bytes([len(part2)]) + part2
        rr += name(inst) + struct.pack(">HHIH", 16, 0x8001, 120, len(txt)) + txt
        # A
        rr += name(target) + struct.pack(">HHIH", 1, 0x8001, 120, 4) + socket.inet_aton("192.168.1.50")
        # PTR ของ pdl-datastream ที่ไม่มี SRV/A (ต้องถูกข้าม)
        rr += name("_pdl-datastream._tcp.local") + struct.pack(">HHIH", 12, 1, 120, len(name("Orphan._pdl-datastream._tcp.local"))) + name("Orphan._pdl-datastream._tcp.local")
        return hdr + rr

    def test_parse_dns_packet(self):
        parsed = agent.parse_dns_packet(self._packet())
        self.assertEqual(len(parsed["ptr"]), 2)
        self.assertIn("hp404.local", parsed["a"])
        self.assertEqual(parsed["a"]["hp404.local"], "192.168.1.50")
        self.assertEqual(parsed["srv"]["hp laserjet pro m404dn._ipp._tcp.local"]["port"], 631)
        self.assertIn("ty=HP LaserJet M404", parsed["txt"]["hp laserjet pro m404dn._ipp._tcp.local"])

    def test_join_mdns(self):
        items = agent._join_mdns([(self._packet(), "192.168.1.50")])
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item["ip"], "192.168.1.50")
        self.assertEqual(item["port"], 631)
        self.assertEqual(item["model"], "HP LaserJet M404")
        self.assertEqual(item["service"], "ipp")
        self.assertEqual(item["txt"].get("product"), "(HP M404)")

    def test_compressed_names(self):
        # PTR ชี้ไปยังชื่อที่บีบอัดแล้ว (0xC0 offset) ต้องไม่ loop
        inst = "P._ipp._tcp.local"
        pkt = struct.pack(">HHHHHH", 0, 0x8400, 1, 1, 0, 0)
        pkt += agent._dns_encode_name("_ipp._tcp.local") + struct.pack(">HH", 12, 1)
        pkt += b"\xc0\x0c" + struct.pack(">HHIH", 12, 1, 60, len(agent._dns_encode_name(inst))) + agent._dns_encode_name(inst)
        parsed = agent.parse_dns_packet(pkt)
        self.assertEqual(parsed["ptr"][0][0], "_ipp._tcp.local")


# --------------------------------------------------------------------------- #
class TestHttpApi(unittest.TestCase):
    PORT = 45987
    ORIGIN = "https://methanam.github.io"
    BASE = f"http://127.0.0.1:{PORT}"

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="printhub-test-")
        env = dict(os.environ, PRINTHUB_HOME=cls.tmp)
        cls.proc = subprocess.Popen(
            [sys.executable, os.path.join(ROOT, "agent", "printhub_agent.py"),
             "--port", str(cls.PORT), "--dry-run", "--no-mdns"],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        for _ in range(60):
            try:
                cls._req("GET", "/health")
                break
            except Exception:
                time.sleep(0.1)
        else:
            raise RuntimeError("agent ไม่ขึ้น")

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        try:
            cls.proc.wait(timeout=5)
        except Exception:
            cls.proc.kill()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    @classmethod
    def _req(cls, method, path, payload=None, headers=None, raw=False):
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(cls.BASE + path, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        for k, v in (headers or {}).items():
            req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                body = resp.read().decode()
                return (resp.status, dict(resp.headers), body) if raw else (resp.status, json.loads(body))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode()
            if raw:
                return exc.code, dict(exc.headers), body
            return exc.code, json.loads(body)

    def test_health(self):
        status, body = self._req("GET", "/health")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertTrue(body["dryRun"])
        self.assertEqual(body["agent"], "printhub")

    def test_system_info(self):
        status, body = self._req("GET", "/api/system")
        self.assertEqual(status, 200)
        sysinfo = body["system"]
        self.assertIn(sysinfo["os"], ("macos", "windows", "linux"))
        self.assertTrue(sysinfo["osKey"].startswith(("mac", "win", "linux")))
        self.assertRegex(sysinfo["localIp"], r"^\d+\.\d+\.\d+\.\d+$")

    def test_installed_printers_real(self):
        status, body = self._req("GET", "/api/printers")
        self.assertEqual(status, 200)
        self.assertIsInstance(body["printers"], list)

    def test_cors_preflight_allowed_origin(self):
        status, headers, _ = self._req(
            "OPTIONS", "/api/discover", raw=True,
            headers={
                "Origin": self.ORIGIN,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Private-Network": "true",
            },
        )
        self.assertEqual(status, 204)
        self.assertEqual(headers.get("Access-Control-Allow-Origin"), self.ORIGIN)
        self.assertEqual(headers.get("Access-Control-Allow-Private-Network"), "true")
        self.assertIn("POST", headers.get("Access-Control-Allow-Methods", ""))

    def test_cors_preflight_second_pages_origin(self):
        # repo สำรอง methadevil-ux/auto-driver → https://methadevil-ux.github.io ต้องผ่าน allowlist ด้วย
        origin = "https://methadevil-ux.github.io"
        status, headers, _ = self._req(
            "OPTIONS", "/api/discover", raw=True,
            headers={"Origin": origin, "Access-Control-Request-Method": "POST"},
        )
        self.assertEqual(status, 204)
        self.assertEqual(headers.get("Access-Control-Allow-Origin"), origin)

    def test_cors_blocks_unknown_origin(self):
        status, body = self._req("GET", "/health", headers={"Origin": "https://evil.example"})
        self.assertEqual(status, 403)
        self.assertIn("origin", body["error"])

    def test_discover_subnet_small(self):
        status, body = self._req("POST", "/api/discover", {"subnet": "192.0.2.0/30", "mdns": False})
        self.assertEqual(status, 200)
        self.assertEqual(body["subnet"], "192.0.2.0/30")
        self.assertEqual(body["scanned"], 2)  # /30 = usable hosts .1 และ .2

    def test_discover_rejects_huge_subnet(self):
        status, body = self._req("POST", "/api/discover", {"subnet": "10.0.0.0/8", "mdns": False})
        self.assertEqual(status, 400)

    def test_install_ignores_windows_driver_name_on_cups(self):
        # หน้าเว็บเคยส่ง "Microsoft IPP Class Driver" มาบน macOS ทำให้ lpadmin -m <ชื่อผิด> พัง
        status, body = self._req("POST", "/api/install", {
            "name": "Wrong Driver Name Test",
            "ip": "192.168.1.60",
            "protocol": "raw",
            "driverless": True,
            "driverName": "Microsoft IPP Class Driver",
            "dryRun": True,
        })
        self.assertEqual(status, 200)
        cmds = " ".join(body["result"].get("commands", []))
        if not sys.platform.startswith("win"):
            self.assertIn("-m everywhere", cmds)
            self.assertNotIn("Microsoft IPP Class Driver", cmds)

    def test_install_dry_run_macos(self):
        status, body = self._req("POST", "/api/install", {
            "name": "HP LaserJet Pro M404dn",
            "ip": "192.168.1.50",
            "protocol": "ipp",
            "driverless": True,
            "dryRun": True,
        })
        self.assertEqual(status, 200)
        result = body["result"]
        self.assertTrue(result["dryRun"])
        cmds = " ".join(result.get("commands", []))
        if sys.platform == "darwin" or sys.platform.startswith("linux"):
            self.assertIn("lpadmin", cmds)
            self.assertIn("-m everywhere", cmds)
            self.assertIn("ipp://192.168.1.50:631/ipp/print", cmds)
        else:
            self.assertIn("Add-Printer", cmds)

    def test_install_rejects_bad_ip_and_name(self):
        status, body = self._req("POST", "/api/install", {"name": "x", "ip": "999.1.1.1", "dryRun": True})
        self.assertEqual(status, 400)
        status, body = self._req("POST", "/api/install", {"name": "-evil", "ip": "192.168.1.9", "dryRun": True})
        self.assertEqual(status, 400)

    def test_upload_driver_and_use_ppd(self):
        content = b"*PPD-Adobe: \"4.3\"\n*ModelName: \"Test Printer\"\n"
        status, body = self._req("POST", "/api/drivers/upload", {
            "filename": "test-printer.ppd",
            "contentBase64": base64.b64encode(content).decode(),
        })
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["size"], len(content))
        self.assertEqual(len(body["sha256"]), 64)

        status, body = self._req("GET", "/api/drivers")
        self.assertIn("test-printer.ppd", [d["file"] for d in body["drivers"]])

        status, body = self._req("POST", "/api/install", {
            "name": "Test PPD Printer", "ip": "192.168.1.77", "protocol": "ipp",
            "driverless": False, "ppdFile": "test-printer.ppd", "dryRun": True,
        })
        self.assertEqual(status, 200)
        self.assertIn("-P", " ".join(body["result"].get("commands", [])))

    def test_upload_rejects_bad_ext_and_traversal(self):
        status, body = self._req("POST", "/api/drivers/upload", {
            "filename": "../evil.sh", "contentBase64": base64.b64encode(b"x").decode()})
        self.assertEqual(status, 400)
        status, body = self._req("POST", "/api/drivers/upload", {
            "filename": "evil.exe2", "contentBase64": base64.b64encode(b"x").decode()})
        self.assertEqual(status, 400)

    def test_logs_record_install(self):
        self._req("POST", "/api/install", {
            "name": "Log Test Printer", "ip": "192.168.1.99", "driverless": True, "dryRun": True})
        status, body = self._req("GET", "/api/logs")
        self.assertEqual(status, 200)
        self.assertTrue(any("Log Test Printer" in entry["printer"] for entry in body["logs"]))
        entry = [e for e in body["logs"] if "Log Test Printer" in e["printer"]][0]
        self.assertIn("steps", entry)
        self.assertIn("time", entry)
        status, body = self._req("POST", "/api/logs/clear", {})
        self.assertEqual(status, 200)
        status, body = self._req("GET", "/api/logs")
        self.assertEqual(body["logs"], [])

    def test_unknown_path_404(self):
        status, _ = self._req("GET", "/api/nope")
        self.assertEqual(status, 404)

    def test_web_ui_root_or_404(self):
        # หน้าเว็บต้องเปิดผ่าน agent ได้ (same-origin) — ถ้าออฟไลน์จะได้ 404 แทน
        req = urllib.request.Request(self.BASE + "/", method="GET")
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                self.assertEqual(resp.status, 200)
                self.assertIn("text/html", resp.headers.get("Content-Type", ""))
                body = resp.read().decode("utf-8", "replace")
                self.assertIn("PrintHub Deploy", body)
        except urllib.error.HTTPError as exc:
            self.assertEqual(exc.code, 404)


    def test_web_assets_css(self):
        req = urllib.request.Request(self.BASE + "/assets/app.css", method="GET")
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                self.assertEqual(resp.status, 200)
                self.assertIn("text/css", resp.headers.get("Content-Type", ""))
                body = resp.read()
                self.assertIn(b".bg-brand", body)       # utility ที่หน้าเว็บใช้
                self.assertIn(b".animate-fade-in", body)
        except urllib.error.HTTPError as exc:
            self.assertEqual(exc.code, 404)             # ออฟไลน์ + ไม่มี cache

    def test_100_concurrent_requests(self):
        # พิสูจน์ว่า agent รับ 100 request พร้อมกันได้ (ThreadingHTTPServer)
        from concurrent.futures import ThreadPoolExecutor
        started = time.time()

        def one(_):
            status, _body = self._req("GET", "/health")
            return status

        with ThreadPoolExecutor(max_workers=100) as pool:
            results = list(pool.map(one, range(100)))
        elapsed = time.time() - started
        self.assertEqual(results.count(200), 100)
        self.assertLess(elapsed, 15, f"100 concurrent requests ใช้เวลา {elapsed:.1f}s")


class TestWebProxy(unittest.TestCase):
    def test_serves_allowlisted_paths_only_and_caches(self):
        page = b"<!doctype html><title>PrintHub test</title>"

        class Upstream(BaseHTTPRequestHandler):
            def log_message(self, *a):
                return

            def do_GET(self):
                if self.path == "/index.html":
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(page)))
                    self.end_headers()
                    self.wfile.write(page)
                else:
                    self.send_response(404)
                    self.end_headers()

        srv = HTTPServer(("127.0.0.1", 0), Upstream)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        tmp = tempfile.mkdtemp(prefix="printhub-web-")
        old_ups, old_cache = list(agent.WEB_UPSTREAMS), agent.WEB_CACHE_DIR
        # ตัวแรกตาย (พิสูจน์ fallback) → ตัวที่สองคือ fake upstream
        agent.WEB_UPSTREAMS = ["http://127.0.0.1:1/", f"http://127.0.0.1:{port}/"]
        agent.WEB_CACHE_DIR = os.path.join(tmp, "webcache")
        try:
            body, ctype = agent.serve_web_file("/index.html")
            self.assertIn(b"PrintHub test", body)
            self.assertIn("text/html", ctype)
            # อุปกรณ์ออฟไลน์: ยังเสิร์ฟจาก cache ได้
            srv.shutdown()
            srv.server_close()
            body2, _ = agent.serve_web_file("/index.html")
            self.assertEqual(body2, body)
            # path นอก allowlist ต้องไม่ถูก proxy
            self.assertIsNone(agent.serve_web_file("/etc/passwd"))
            self.assertIsNone(agent.serve_web_file("/agent/../../secret"))
            self.assertIsNone(agent.serve_web_file("/index.html/../index.html"))
        finally:
            agent.WEB_UPSTREAMS, agent.WEB_CACHE_DIR = old_ups, old_cache
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
