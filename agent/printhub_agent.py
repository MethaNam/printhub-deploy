#!/usr/bin/env python3
"""
PrintHub Local Agent
====================
HTTP agent ขนาดเล็กที่รันบนเครื่องผู้ใช้ (127.0.0.1:45800) เพื่อให้หน้าเว็บ PrintHub Deploy
สั่งงานจริงกับเครื่องได้ เพราะเบราว์เซอร์แตะ Print Spooler / CUPS ไม่ได้

ความสามารถ
  - ตรวจ OS / สถาปัตยกรรมจริงของเครื่อง (แม่นกว่า User-Agent)
  - ค้นหาเครื่องพิมพ์ในวง LAN จริง: mDNS (IPP/AirPrint) + TCP scan 631/9100 + IPP Get-Printer-Attributes
  - อ่านรายการเครื่องพิมพ์ที่ติดตั้งอยู่แล้ว (lpstat บน macOS/Linux, Get-Printer บน Windows)
  - ติดตั้งเครื่องพิมพ์อัตโนมัติ: macOS/Linux ใช้ lpadmin (-m everywhere = driverless), Windows ใช้
    Add-PrinterPort/Add-PrinterDriver/Add-Printer (IPP Class Driver หรือไฟล์ .inf/.ppd ที่อัปโหลด)
  - รับไฟล์ไดรเวอร์ (.inf/.ppd) เข้า driver store ส่วนตัว แล้วใช้ติดตั้งต่อได้
  - เก็บ log การติดตั้ง, สั่งพิมพ์หน้าทดสอบ

ใช้ Python 3.8+ เท่านั้น (stdlib ล้วน ไม่ต้อง pip install)
รัน:  python3 printhub_agent.py            # สั่งงานจริง
      python3 printhub_agent.py --dry-run  # แสดงคำสั่งที่จะรัน ไม่แก้ระบบ
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import ipaddress
import json
import os
import platform
import re
import shlex
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

AGENT_VERSION = "1.0.0"
IS_WIN = os.name == "nt"
IS_MAC = sys.platform == "darwin"
APP_DIR = os.environ.get("PRINTHUB_HOME") or os.path.join(os.path.expanduser("~"), ".printhub")
DRIVER_DIR = os.path.join(APP_DIR, "drivers")
LOG_FILE = os.path.join(APP_DIR, "logs.json")
MAX_UPLOAD = 64 * 1024 * 1024
MAX_LOGS = 200
GITHUB_PAGES_ORIGIN = "https://methanam.github.io"
# canonical = repo หลัก (methadevil-ux/auto-driver) · ตัวถัดไป = mirror ที่ยังออนไลน์
# ถ้า canonical ยังไม่เปิด Pages จะ fallback ไป mirror ให้เอง (หรือ override ด้วย PRINTHUB_WEB_UPSTREAM)
WEB_DEFAULT_UPSTREAMS = [
    "https://methadevil-ux.github.io/auto-driver/",
    "https://methanam.github.io/printhub-deploy/",
]
WEB_UPSTREAMS = list(WEB_DEFAULT_UPSTREAMS)
WEB_UPSTREAM = WEB_UPSTREAMS[0]
WEB_CACHE_DIR = os.path.join(APP_DIR, "webcache")
WEB_ROUTES = {
    "/": ("index.html", "text/html; charset=utf-8", 300),
    "/index.html": ("index.html", "text/html; charset=utf-8", 300),
    "/catalog/printers.json": ("catalog/printers.json", "application/json; charset=utf-8", 120),
    "/agent/printhub_agent.py": ("agent/printhub_agent.py", "text/x-python; charset=utf-8", 600),
    "/agent/PrintHubAgent.ps1": ("agent/PrintHubAgent.ps1", "text/plain; charset=utf-8", 600),
    "/assets/app.css": ("assets/app.css", "text/css; charset=utf-8", 600),
}
DEFAULT_ORIGINS = [
    GITHUB_PAGES_ORIGIN,
    "https://methadevil-ux.github.io",   # repo สำรอง: methadevil-ux/auto-driver
    "http://localhost:8000",
    "http://127.0.0.1:8000",
]

CONFIG = {
    "dry_run": False,
    "token": None,
    "origins": list(DEFAULT_ORIGINS),
    "allow_admin_prompt": True,
    "discovery_mdns": True,
}

LOG_LOCK = threading.Lock()
STATE_LOCK = threading.Lock()


# --------------------------------------------------------------------------- #
# utility
# --------------------------------------------------------------------------- #
def now_str() -> str:
    return datetime.now().strftime("%d/%m/%Y %H:%M:%S")


def ensure_dirs() -> None:
    os.makedirs(DRIVER_DIR, exist_ok=True)


def atomic_write_json(path: str, data) -> None:
    ensure_dirs()
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def load_logs() -> list:
    try:
        with open(LOG_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def append_log(entry: dict) -> dict:
    entry = dict(entry)
    entry.setdefault("time", now_str())
    with LOG_LOCK:
        logs = load_logs()
        logs.insert(0, entry)
        atomic_write_json(LOG_FILE, logs[:MAX_LOGS])
    return entry


def clear_logs() -> None:
    with LOG_LOCK:
        atomic_write_json(LOG_FILE, [])


def sanitize_text(value, limit: int = 120, field: str = "value") -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field} ต้องเป็นข้อความ")
    value = "".join(ch for ch in value if ch == " " or (ord(ch) >= 32 and ord(ch) != 127)).strip()
    if len(value) > limit:
        value = value[:limit]
    if value.startswith("-"):
        raise ValueError(f"{field} ห้ามเริ่มต้นด้วย '-'")
    return value


def validate_ip(value) -> str:
    if not isinstance(value, str):
        raise ValueError("IP address ต้องเป็นข้อความ")
    value = value.strip()
    try:
        ip = ipaddress.IPv4Address(value)
    except Exception:
        raise ValueError(f"IP address ไม่ถูกต้อง: {value!r}")
    if ip.is_loopback or ip.is_multicast or ip.is_unspecified:
        raise ValueError(f"ไม่อนุญาตให้ใช้ IP นี้: {value}")
    return str(ip)


def run_cmd(args: list, timeout: int = 60, shell: bool = False):
    """รันคำสั่งแบบไม่ผ่าน shell โดยค่าเริ่มต้น คืน (rc, stdout, stderr)

    หมายเหตุ: ไม่มีการข้ามคำสั่งที่นี่ — คำสั่งที่แก้ระบบทุกตัวถูกกันไว้ที่ caller แล้ว
    (ถ้าไปข้ามที่นี่จะทำให้คำสั่งอ่านอย่าง lpstat ใช้ไม่ได้ในโหมด dry-run)
    """
    try:
        proc = subprocess.run(
            args,
            timeout=timeout,
            shell=shell,
            capture_output=True,
            text=True,
            errors="replace",
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except FileNotFoundError as exc:
        return 127, "", f"ไม่พบคำสั่ง: {exc}"
    except subprocess.TimeoutExpired:
        return 124, "", f"timeout ({timeout}s)"


def local_ipv4() -> str:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        return sock.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        sock.close()


# --------------------------------------------------------------------------- #
# system info
# --------------------------------------------------------------------------- #
def system_info() -> dict:
    info = {
        "agentVersion": AGENT_VERSION,
        "hostname": socket.gethostname(),
        "user": os.environ.get("USER") or os.environ.get("USERNAME") or "",
        "platform": sys.platform,
        "python": platform.python_version(),
        "localIp": local_ipv4(),
        "dryRun": bool(CONFIG["dry_run"]),
        "arch": platform.machine().lower(),
    }
    if IS_WIN:
        info["os"] = "windows"
        build = platform.version()
        info["osVersion"] = platform.platform()
        try:
            build_no = int(build.split(".")[-1])
        except Exception:
            build_no = 0
        info["build"] = build_no
        info["osKey"] = "win11-64" if build_no >= 22000 else "win10-64"
        if info["arch"] not in ("amd64", "x86_64", "arm64", "aarch64"):
            info["osKey"] = "win7-32"
        info["osLabel"] = "Windows 11 (64-bit)" if build_no >= 22000 else f"Windows 10 (build {build_no or '?'})"
    elif IS_MAC:
        info["os"] = "macos"
        ver = platform.mac_ver()[0] or "?"
        info["osVersion"] = f"macOS {ver}"
        info["osKey"] = "mac-arm" if info["arch"] == "arm64" else "mac-intel"
        info["osLabel"] = f"macOS {ver} ({'Apple Silicon' if info['arch'] == 'arm64' else 'Intel'})"
    else:
        info["os"] = "linux"
        info["osVersion"] = platform.platform()
        info["osKey"] = "linux"
        info["osLabel"] = platform.platform()
    return info


def installed_printers() -> list:
    result = []
    if IS_WIN:
        ps = (
            "Get-Printer | Select-Object Name,DriverName,PortName,PrinterStatus,Type | "
            "ConvertTo-Json -Compress -Depth 3"
        )
        rc, out, err = run_cmd(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], timeout=40
        )
        if rc != 0 or not out.strip():
            return []
        try:
            data = json.loads(out)
        except Exception:
            return []
        if isinstance(data, dict):
            data = [data]
        for item in data:
            result.append(
                {
                    "name": item.get("Name", ""),
                    "driver": item.get("DriverName", ""),
                    "uri": item.get("PortName", ""),
                    "status": str(item.get("PrinterStatus", "")),
                    "default": False,
                }
            )
        return result

    # macOS / Linux : CUPS
    rc, out, _ = run_cmd(["lpstat", "-v"], timeout=15)
    if rc == 0:
        for line in out.splitlines():
            m = re.match(r"device for (\S+): (.+)$", line.strip())
            if m:
                result.append({"name": m.group(1), "uri": m.group(2), "driver": "", "status": ""})
    rc, out, _ = run_cmd(["lpstat", "-p"], timeout=15)
    if rc == 0:
        status_by_name = {}
        for line in out.splitlines():
            m = re.match(r"printer (\S+) (.*)$", line.strip())
            if m:
                status_by_name[m.group(1)] = m.group(2).strip()
        for item in result:
            item["status"] = status_by_name.get(item["name"], "")
    rc, out, _ = run_cmd(["lpstat", "-d"], timeout=15)
    if rc == 0:
        m = re.search(r"system default destination: (\S+)", out)
        if m:
            for item in result:
                item["default"] = item["name"] == m.group(1)
    # ชื่อคำสั่ง CUPS อยู่ที่ /usr/sbin ซึ่งบางครั้งไม่อยู่ใน PATH ของ launchd
    return result


# --------------------------------------------------------------------------- #
# IPP  (RFC 8010/8011) — อ่าน printer-make-and-model จากเครื่องพิมพ์จริง
# --------------------------------------------------------------------------- #
TAG_OPERATION_ATTRS = 0x01
TAG_END_OF_ATTRS = 0x03
TAG_PRINTER_ATTRS = 0x04
TAG_NAME_WITH_LANG = 0x36
TAG_TEXT_WITH_LANG = 0x35


def _ipp_attr(tag: int, name: bytes, value: bytes) -> bytes:
    return struct.pack(">BH", tag, len(name)) + name + struct.pack(">H", len(value)) + value


def build_get_printer_attributes(printer_uri: str, request_id: int = 1) -> bytes:
    body = b"\x02\x00"  # IPP 2.0
    body += struct.pack(">HI", 0x000B, request_id)  # Get-Printer-Attributes
    body += bytes([TAG_OPERATION_ATTRS])
    body += _ipp_attr(0x47, b"attributes-charset", b"utf-8")
    body += _ipp_attr(0x48, b"attributes-natural-language", b"en")
    body += _ipp_attr(0x45, b"printer-uri", printer_uri.encode("utf-8"))
    body += _ipp_attr(0x44, b"requested-attributes", b"printer-make-and-model")
    body += _ipp_attr(0x44, b"requested-attributes", b"printer-name")
    body += _ipp_attr(0x44, b"requested-attributes", b"printer-state")
    body += _ipp_attr(0x44, b"requested-attributes", b"document-format-supported")
    body += _ipp_attr(0x44, b"requested-attributes", b"ipp-versions-supported")
    body += _ipp_attr(0x44, b"requested-attributes", b"printer-is-accepting-jobs")
    body += bytes([TAG_END_OF_ATTRS])
    return body


def parse_ipp_response(data: bytes) -> dict:
    if len(data) < 9:
        raise ValueError("IPP response สั้นเกินไป")
    version_major, version_minor = data[0], data[1]
    status = struct.unpack(">H", data[2:4])[0]
    request_id = struct.unpack(">I", data[4:8])[0]
    attrs = {}
    group = None
    idx = 8
    name = None
    values = []
    while idx < len(data):
        tag = data[idx]
        idx += 1
        if tag == TAG_END_OF_ATTRS:
            break
        if tag in (0x01, 0x02, TAG_PRINTER_ATTRS, 0x05, 0x06, 0x07):
            group = tag
            continue
        if idx + 2 > len(data):
            break
        name_len = struct.unpack(">H", data[idx:idx + 2])[0]
        idx += 2
        if name_len == 0 and name is not None:
            attr_name = name
        else:
            attr_name = data[idx:idx + name_len].decode("utf-8", "replace")
            idx += name_len
            name = attr_name
        if idx + 2 > len(data):
            break
        val_len = struct.unpack(">H", data[idx:idx + 2])[0]
        idx += 2
        raw = data[idx:idx + val_len]
        idx += val_len
        if tag in (TAG_NAME_WITH_LANG, TAG_TEXT_WITH_LANG) and len(raw) >= 2:
            lang_len = struct.unpack(">H", raw[:2])[0]
            val = raw[2 + lang_len:].decode("utf-8", "replace")
        elif tag in (0x21, 0x23, 0x22):
            val = int.from_bytes(raw, "big") if raw else 0
        elif tag < 0x10:  # out-of-band
            val = None
        else:
            val = raw.decode("utf-8", "replace")
        if group not in (TAG_OPERATION_ATTRS,):
            attrs.setdefault(attr_name, []).append(val)
    return {
        "version": f"{version_major}.{version_minor}",
        "status": status,
        "ok": status < 0x0100,
        "requestId": request_id,
        "attrs": attrs,
    }


def ipp_probe(host: str, port: int = 631, timeout: float = 2.0):
    """ยิง IPP Get-Printer-Attributes ไปที่เครื่องพิมพ์ คืนข้อมูลรุ่นหรือ None"""
    last_error = None
    for path in ("/ipp/print", "/ipp", "/"):
        uri = f"ipp://{host}:{port}{path}"
        body = build_get_printer_attributes(uri)
        req = urllib.request.Request(
            f"http://{host}:{port}{path}",
            data=body,
            method="POST",
            headers={"Content-Type": "application/ipp", "Accept": "application/ipp"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read(262144)
            parsed = parse_ipp_response(raw)
        except urllib.error.HTTPError as exc:
            last_error = f"HTTP {exc.code}"
            continue
        except Exception as exc:  # timeout / refused / ไม่ใช่ IPP
            last_error = str(exc)
            continue
        if not parsed["ok"]:
            last_error = f"IPP status 0x{parsed['status']:04x}"
            continue
        attrs = parsed["attrs"]
        make_model = (attrs.get("printer-make-and-model") or [""])[0] or ""
        name = (attrs.get("printer-name") or [""])[0] or ""
        formats = [f for f in (attrs.get("document-format-supported") or []) if isinstance(f, str)]
        state = (attrs.get("printer-state") or [None])[0]
        accepting = (attrs.get("printer-is-accepting-jobs") or [None])[0]
        return {
            "ok": True,
            "path": path,
            "ippVersion": parsed["version"],
            "makeModel": make_model.strip(),
            "name": name.strip(),
            "state": {3: "idle", 4: "processing", 5: "stopped"}.get(state, str(state)),
            "accepting": bool(accepting) if accepting is not None else None,
            "formats": formats,
            "pdf": "application/pdf" in formats,
            "pwgRaster": "image/pwg-raster" in formats,
        }
    return {"ok": False, "error": last_error or "no response"}


# --------------------------------------------------------------------------- #
# mDNS / DNS-SD (pure python, unicast-response query)
# --------------------------------------------------------------------------- #
def _dns_encode_name(name: str) -> bytes:
    out = b""
    for label in name.rstrip(".").split("."):
        raw = label.encode("utf-8")
        out += bytes([len(raw)]) + raw
    return out + b"\x00"


def _dns_read_name(buf: bytes, off: int):
    labels = []
    jumped = False
    end_off = off
    hops = 0
    while off < len(buf):
        length = buf[off]
        if length == 0:
            off += 1
            break
        if length & 0xC0 == 0xC0:
            pointer = ((length & 0x3F) << 8) | buf[off + 1]
            if not jumped:
                end_off = off + 2
                jumped = True
            off = pointer
            hops += 1
            if hops > 25:
                break
            continue
        labels.append(buf[off + 1:off + 1 + length].decode("utf-8", "replace"))
        off += 1 + length
    return ".".join(labels), (end_off if jumped else off)


def parse_dns_packet(buf: bytes) -> dict:
    """อ่าน DNS response ( khusus RR ที่ mDNS ใช้: PTR, SRV, TXT, A )"""
    if len(buf) < 12:
        return {"ptr": [], "srv": {}, "txt": {}, "a": {}}
    _tid, _flags, qd, an, ns, ar = struct.unpack(">HHHHHH", buf[:12])
    off = 12
    for _ in range(qd):
        _, off = _dns_read_name(buf, off)
        off += 4
    out = {"ptr": [], "srv": {}, "txt": {}, "a": {}}
    for _ in range(an + ns + ar):
        if off >= len(buf):
            break
        rr_name, off = _dns_read_name(buf, off)
        if off + 10 > len(buf):
            break
        rtype, rclass, _ttl, rdlen = struct.unpack(">HHIH", buf[off:off + 10])
        off += 10
        rdata = buf[off:off + rdlen]
        rd_off = off
        off += rdlen
        try:
            if rtype == 12:  # PTR
                target, _ = _dns_read_name(buf, rd_off)
                out["ptr"].append((rr_name.lower(), target))
            elif rtype == 33 and rdlen >= 6:  # SRV
                _prio, _weight, port = struct.unpack(">HHH", rdata[:6])
                target, _ = _dns_read_name(buf, rd_off + 6)
                out["srv"][rr_name.lower()] = {"target": target.rstrip("."), "port": port}
            elif rtype == 16:  # TXT
                strings = []
                p = 0
                while p < len(rdata):
                    ln = rdata[p]
                    p += 1
                    strings.append(rdata[p:p + ln].decode("utf-8", "replace"))
                    p += ln
                out["txt"].setdefault(rr_name.lower(), []).extend(strings)
            elif rtype == 1 and rdlen == 4:  # A
                out["a"][rr_name.lower()] = socket.inet_ntoa(rdata)
        except Exception:
            continue
    return out


def mdns_discover(timeout: float = 3.0, services=None) -> list:
    """ส่ง mDNS query แบบ unicast-response (QU bit) แล้วรวมผลเป็นรายการเครื่องพิมพ์"""
    services = services or ["_ipp._tcp.local", "_pdl-datastream._tcp.local", "_printer._tcp.local"]
    query = struct.pack(">HHHHHH", 0, 0, len(services), 0, 0, 0)
    for svc in services:
        query += _dns_encode_name(svc) + struct.pack(">HH", 12, 0x8001)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255)
    except Exception:
        pass
    sock.bind(("0.0.0.0", 0))
    packets = []
    sent_at = []
    deadline = time.time() + timeout
    try:
        while time.time() < deadline:
            now = time.time()
            # ส่ง query ซ้ำทุก ~1 วินาที (mDNS เป็น UDP อาจหลุด)
            if not sent_at or now - sent_at[-1] > 1.0:
                try:
                    sock.sendto(query, ("224.0.0.251", 5353))
                    sent_at.append(now)
                except Exception:
                    pass
            sock.settimeout(max(0.05, min(0.25, deadline - now)))
            try:
                data, addr = sock.recvfrom(9000)
            except socket.timeout:
                continue
            except Exception:
                break
            packets.append((data, addr[0]))
    finally:
        sock.close()
    return _join_mdns(packets)


def _join_mdns(packets) -> list:
    merged = {"ptr": [], "srv": {}, "txt": {}, "a": {}}
    for data, src_ip in packets:
        parsed = parse_dns_packet(data)
        merged["ptr"].extend(parsed["ptr"])
        merged["srv"].update(parsed["srv"])
        merged["txt"].update(parsed["txt"])
        merged["a"].update(parsed["a"])
        if src_ip and src_ip not in merged["a"]:
            # ช่วยจับคู่กรณี responder ไม่ส่ง A record มา
            merged.setdefault("_src", []).append(src_ip)
    results = {}
    for service, instance in merged["ptr"]:
        key = instance.lower()
        srv = merged["srv"].get(key, {})
        target = (srv.get("target") or "").lower()
        ip = merged["a"].get(target, "")
        if not ip and target:
            try:
                ip = socket.getaddrinfo(srv["target"], None, socket.AF_INET)[0][4][0]
            except Exception:
                ip = ""
        if not ip:
            continue
        txt = {}
        for item in merged["txt"].get(key, []):
            if "=" in item:
                k, v = item.split("=", 1)
                txt[k.strip().lower()] = v.strip()
        label = instance.split(".")[0]
        results[ip] = {
            "ip": ip,
            "port": srv.get("port") or 631,
            "service": service.split(".")[0].lstrip("_"),
            "mdnsName": label,
            "model": txt.get("ty") or txt.get("product") or label,
            "txt": txt,
            "source": "mdns",
        }
    return list(results.values())


# --------------------------------------------------------------------------- #
# discovery
# --------------------------------------------------------------------------- #
def _port_open(ip: str, port: int, timeout: float = 0.4) -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        return sock.connect_ex((ip, port)) == 0
    except Exception:
        return False
    finally:
        sock.close()


def _probe_host(ip: str) -> dict | None:
    has_631 = _port_open(ip, 631)
    has_9100 = _port_open(ip, 9100)
    if not has_631 and not has_9100:
        return None
    item = {
        "ip": ip,
        "port": 631 if has_631 else 9100,
        "raw9100": has_9100,
        "ipp": False,
        "makeModel": "",
        "name": "",
        "state": "",
        "formats": [],
        "sources": [],
    }
    if has_631:
        info = ipp_probe(ip, 631, timeout=2.5)
        if info.get("ok"):
            item["ipp"] = True
            item["makeModel"] = info.get("makeModel") or ""
            item["name"] = info.get("name") or ""
            item["state"] = info.get("state") or ""
            item["formats"] = info.get("formats") or []
            item["sources"].append("ipp")
    if item["sources"] or has_9100:
        item["sources"].append("port-scan")
        return item
    return None


def discover(subnet: str = None, timeout: float = 0.4, use_mdns: bool = True) -> dict:
    started = time.time()
    my_ip = local_ipv4()
    if not subnet:
        subnet = my_ip.rsplit(".", 1)[0] + ".0/24"
    try:
        net = ipaddress.ip_network(subnet, strict=False)
    except Exception:
        raise ValueError(f"subnet ไม่ถูกต้อง: {subnet!r} (ตัวอย่าง 192.168.1.0/24)")
    if net.num_addresses > 1024:
        raise ValueError("สแกนได้สูงสุด /22 (1024 ที่อยู่) เพื่อความเร็ว")

    hosts = [str(h) for h in net.hosts() if str(h) != my_ip]
    found = {}
    if hosts:
        with ThreadPoolExecutor(max_workers=64) as pool:
            for res in pool.map(_probe_host, hosts):
                if res:
                    found[res["ip"]] = res

    mdns_items = []
    if use_mdns:
        try:
            mdns_items = mdns_discover(timeout=2.5)
        except Exception:
            mdns_items = []
        for item in mdns_items:
            ip = item["ip"]
            if ip == my_ip:
                continue
            if ip in found:
                target = found[ip]
                target.setdefault("sources", []).append("mdns")
                if not target.get("makeModel"):
                    target["makeModel"] = item.get("model", "")
                if not target.get("name"):
                    target["name"] = item.get("mdnsName", "")
                target["mdns"] = item.get("model", "")
                target["service"] = item.get("service", "")
            else:
                found[ip] = {
                    "ip": ip,
                    "port": item.get("port", 631),
                    "raw9100": False,
                    "ipp": item.get("service") == "ipp",
                    "makeModel": item.get("model", ""),
                    "name": item.get("mdnsName", ""),
                    "state": "",
                    "formats": [],
                    "sources": ["mdns"],
                    "mdns": item.get("model", ""),
                    "service": item.get("service", ""),
                }
    items = sorted(found.values(), key=lambda x: tuple(int(p) for p in x["ip"].split(".")))
    for item in items:
        item["sources"] = sorted(set(item.get("sources", [])))
    return {
        "subnet": str(net),
        "localIp": my_ip,
        "scanned": len(hosts),
        "elapsed": round(time.time() - started, 2),
        "printers": items,
    }


# --------------------------------------------------------------------------- #
# install
# --------------------------------------------------------------------------- #
def _slug(name: str) -> str:
    base = re.sub(r"[^a-zA-Z0-9]+", "-", name).strip("-").lower()
    if not base:
        base = "printhub"
    return (base[:40] + "-" + uuid.uuid4().hex[:4]).strip("-")


def _resolve_driver_file(filename: str) -> str:
    """ตรวจว่าไฟล์ที่อ้างถึงอยู่ใน driver store เท่านั้น"""
    name = os.path.basename(filename or "")
    if not name or name != filename:
        raise ValueError("ชื่อไฟล์ไดรเวอร์ไม่ถูกต้อง")
    path = os.path.join(DRIVER_DIR, name)
    if not os.path.isfile(path):
        raise ValueError(f"ไม่พบไฟล์ไดรเวอร์ในเครื่อง: {name} (อัปโหลดเข้าก่อน)")
    root = os.path.realpath(DRIVER_DIR) + os.sep
    if not os.path.realpath(path).startswith(root):
        raise ValueError("path นอก driver store")
    return path


def _cups_install(spec: dict, dry: bool) -> dict:
    name = spec["name"]
    ip = spec["ip"]
    protocol = spec.get("protocol", "ipp")
    driverless = bool(spec.get("driverless", True))
    ppd_file = spec.get("ppdFile") or ""
    queue = _slug(name)
    if protocol == "ipp":
        uri = f"ipp://{ip}:631/ipp/print"
    else:
        uri = f"socket://{ip}:9100"

    cmd = ["/usr/sbin/lpadmin", "-p", queue, "-E", "-v", uri, "-D", name]
    if protocol == "ipp" and driverless:
        cmd += ["-m", "everywhere"]
    elif ppd_file:
        cmd += ["-P", _resolve_driver_file(ppd_file)]
    elif spec.get("driverName"):
        model = spec["driverName"]
        # กันชื่อไดรเวอร์เฉพาะ Windows (เช่น "Microsoft IPP Class Driver") หลุดเข้ามาใน lpadmin
        if model == "everywhere" or re.search(r"(?i)cups|ppd|postscript|generic|pcl|ps$", model):
            cmd += ["-m", model]
        else:
            cmd += ["-m", "everywhere"]
    else:
        cmd += ["-m", "everywhere"]
    cmd += ["-o", "printer-is-shared=false"]

    steps = []
    if dry or CONFIG["dry_run"]:
        steps.append({"label": "สร้างคิวพิมพ์ผ่าน CUPS (dry-run)", "status": "planned", "detail": shlex.join(cmd)})
        return {"ok": True, "dryRun": True, "queue": queue, "uri": uri, "steps": steps,
                "commands": [shlex.join(cmd)]}

    steps.append({"label": "ตรวจหาเครื่องพิมพ์ใน CUPS", "status": "done", "detail": uri})
    rc, out, err = run_cmd(cmd, timeout=45)
    if rc != 0 and IS_MAC and CONFIG["allow_admin_prompt"] and "ermission" in (err + out):
        # lpadmin ต้องใช้สิทธิ์ผู้ดูแลระบบ → ขอผ่าน dialog ของ macOS (ไม่เก็บรหัสผ่าน)
        shell_cmd = shlex.join(cmd)
        osa = ["osascript", "-e", f'do shell script {json.dumps(shell_cmd)} with administrator privileges']
        rc2, out2, err2 = run_cmd(osa, timeout=120)
        if rc2 == 0:
            rc, out, err = 0, out2, err2
        else:
            rc, err = rc2, (err2 or err)
    if rc != 0:
        steps.append({"label": "สร้างคิวพิมพ์ผ่าน CUPS", "status": "error", "detail": (err or out).strip()[:400]})
        return {"ok": False, "queue": queue, "uri": uri, "steps": steps,
                "error": (err or out).strip()[:400]}
    steps.append({"label": "สร้างคิวพิมพ์ผ่าน CUPS", "status": "done", "detail": f"คิว: {queue}"})
    rc_verify, out_verify, _ = run_cmd(["lpstat", "-v", queue], timeout=15)
    verified = rc_verify == 0 and queue in out_verify
    steps.append({
        "label": "ตรวจสอบคิวที่ติดตั้ง",
        "status": "done" if verified else "warn",
        "detail": out_verify.strip() or "ไม่พบคิว (ตรวจสอบด้วย lpstat -v)",
    })
    return {"ok": verified, "queue": queue, "uri": uri, "steps": steps}


def _windows_install(spec: dict, dry: bool) -> dict:
    name = spec["name"]
    ip = spec["ip"]
    protocol = spec.get("protocol", "ipp")
    driver = (spec.get("driverName") or "Microsoft IPP Class Driver").strip()
    inf_file = spec.get("infFile") or ""
    inf_path = _resolve_driver_file(inf_file) if inf_file else ""
    port_raw = "IP_" + ip.replace(".", "_")
    port_ipp = f"http://{ip}:631/ipp/print"
    overwrite = bool(spec.get("overwrite", False))

    ps = []
    ps.append("$ErrorActionPreference='Stop'")
    ps.append("$ProgressPreference='SilentlyContinue'")
    ps.append("$Name = " + "'" + name.replace("'", "''") + "'")
    ps.append(f"$PrinterIp = '{ip}'")
    ps.append("$Driver = '" + driver.replace("'", "''") + "'")
    ps.append(f"$PortRaw = '{port_raw}'")
    ps.append(f"$PortIpp = '{port_ipp}'")
    ps.append(f"$InfPath = '{inf_path.replace(chr(39), chr(39) * 2)}'")
    ps.append(f"$Overwrite = {'$true' if overwrite else '$false'}")
    ps.append(r"""
$result = [ordered]@{ steps = @(); ok = $false; queue = $Name; error = '' }
function Add-Step($label, $status, $detail) { $script:result.steps += [ordered]@{ label = $label; status = $status; detail = "$detail" } }

try {
  $existing = Get-Printer -Name $Name -ErrorAction SilentlyContinue
  if ($existing) {
    if (-not $Overwrite) { throw "มีเครื่องพิมพ์ชื่อ '$Name' อยู่แล้ว (ตั้งชื่ออื่น หรือเปิด overwrite)" }
    Add-Step 'ลบคิวเดิม' 'done' $Name
    Remove-Printer -Name $Name -Confirm:$false
  }

  # 1) ไดรเวอร์: ถ้ามีไฟล์ .inf ให้ติดตั้งผ่าน pnputil ก่อน
  if ($InfPath -and (Test-Path $InfPath)) {
    $pnp = & pnputil.exe /add-driver $InfPath /install 2>&1 | Out-String
    Add-Step 'ติดตั้งไดรเวอร์จากไฟล์ .inf (pnputil)' 'done' $pnp.Trim()
  }

  $haveDriver = $false
  try { $d = Get-PrinterDriver -Name $Driver -ErrorAction SilentlyContinue; if ($d) { $haveDriver = $true } } catch {}
  if (-not $haveDriver) {
    try { Add-PrinterDriver -Name $Driver -ErrorAction Stop; $haveDriver = $true; Add-Step 'ลงทะเบียนไดรเวอร์' 'done' $Driver } catch {
      Add-Step 'ลงทะเบียนไดรเวอร์' 'warn' ("Add-PrinterDriver ไม่สำเร็จ: " + $_.Exception.Message)
    }
  } else {
    Add-Step 'ตรวจไดรเวอร์ในระบบ' 'done' $Driver
  }
  if (-not $haveDriver) { throw "ไม่พบไดรเวอร์ '$Driver' ใน DriverStore ของเครื่องนี้ ให้อัปโหลดไฟล์ .inf ของไดรเวอร์ แล้วลองใหม่" }

  # 2) พอร์ต: ลอง IPP port ก่อน (สำหรับ IPP Class Driver) แล้ว fallback เป็น RAW 9100
  $portName = $null
  $useIpp = ($Driver -like 'Microsoft IPP Class Driver*')
  if ($useIpp) {
    try {
      if (-not (Get-PrinterPort -Name $PortIpp -ErrorAction SilentlyContinue)) {
        Add-PrinterPort -Name $PortIpp -PrinterHostAddress $PrinterIp -ErrorAction Stop
      }
      $portName = $PortIpp
      Add-Step 'สร้างพอร์ต IPP' 'done' $PortIpp
    } catch {
      Add-Step 'สร้างพอร์ต IPP' 'warn' ("ไม่สำเร็จ: " + $_.Exception.Message + " → ใช้ RAW 9100 แทน")
    }
  }
  if (-not $portName) {
    if (-not (Get-PrinterPort -Name $PortRaw -ErrorAction SilentlyContinue)) {
      Add-PrinterPort -Name $PortRaw -PrinterHostAddress $PrinterIp -PortNumber 9100 -ErrorAction Stop
      Add-Step 'สร้างพอร์ต TCP/IP (RAW 9100)' 'done' $PortRaw
    } else {
      Add-Step 'พอร์ต TCP/IP มีอยู่แล้ว' 'done' $PortRaw
    }
    $portName = $PortRaw
  }

  # 3) สร้างคิวพิมพ์
  Add-Printer -Name $Name -DriverName $Driver -PortName $portName -ErrorAction Stop
  Add-Step 'สร้างคิวพิมพ์' 'done' ("$Name → $portName")

  # 4) ตรวจสอบกลับ
  $verify = Get-Printer -Name $Name -ErrorAction SilentlyContinue
  if ($verify) {
    Add-Step 'ตรวจสอบคิวที่ติดตั้ง' 'done' ("$($verify.Name) | $($verify.DriverName) | $($verify.PortName)")
    $result.ok = $true
  } else {
    Add-Step 'ตรวจสอบคิวที่ติดตั้ง' 'warn' 'ไม่พบคิวหลังสร้าง'
  }
} catch {
  $result.error = $_.Exception.Message
  Add-Step 'ติดตั้งไม่สำเร็จ' 'error' $result.error
}
$result | ConvertTo-Json -Compress -Depth 6
""")
    script = "\n".join(ps)

    if dry or CONFIG["dry_run"]:
        return {
            "ok": True,
            "dryRun": True,
            "queue": name,
            "steps": [{"label": "รันสคริปต์ PowerShell ฝั่ง Windows (dry-run)", "status": "planned",
                       "detail": f"driver={driver} ip={ip} protocol={protocol}"}],
            "commands": [script],
        }

    with tempfile.NamedTemporaryFile("w", suffix=".ps1", delete=False, encoding="utf-8-sig") as fh:
        fh.write(script)
        tmp_path = fh.name
    try:
        rc, out, err = run_cmd(
            ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", tmp_path],
            timeout=180,
        )
    finally:
        try:
            os.remove(tmp_path)
        except Exception:
            pass
    if not out.strip():
        return {"ok": False, "queue": name, "steps": [], "error": (err or f"powershell exit {rc}").strip()[:400]}
    try:
        data = json.loads(out.strip().splitlines()[-1])
    except Exception:
        return {"ok": False, "queue": name, "steps": [], "error": out.strip()[:400], "raw": out[:2000]}
    data.setdefault("queue", name)
    return data


def install_printer(spec: dict, dry: bool) -> dict:
    if not isinstance(spec, dict):
        raise ValueError("payload ไม่ถูกต้อง")
    name = sanitize_text(spec.get("name") or "", 80, "name") or f"PrintHub {spec.get('ip','')}"
    ip = validate_ip(spec.get("ip"))
    protocol = spec.get("protocol") if spec.get("protocol") in ("ipp", "raw") else "ipp"
    clean = {
        "name": name,
        "ip": ip,
        "protocol": protocol,
        "driverless": bool(spec.get("driverless", True)),
        "driverName": sanitize_text(spec.get("driverName") or "", 120, "driverName"),
        "ppdFile": spec.get("ppdFile") or "",
        "infFile": spec.get("infFile") or "",
        "overwrite": bool(spec.get("overwrite", False)),
    }
    if IS_WIN:
        result = _windows_install(clean, dry)
    else:
        result = _cups_install(clean, dry)
    mode = "Dry-Run" if (dry or CONFIG["dry_run"]) else ("One-Click (Agent)" if not IS_WIN else "One-Click (Windows Agent)")
    append_log({
        "printer": f"{name} [{ip}]",
        "os": system_info().get("osLabel", ""),
        "conn": ip,
        "mode": mode,
        "status": "สำเร็จ" if result.get("ok") else "ไม่สำเร็จ",
        "detail": (result.get("error") or "")[:300],
        "queue": result.get("queue", ""),
        "steps": result.get("steps", []),
    })
    return result


def test_print(queue: str) -> dict:
    queue = sanitize_text(queue, 80, "queue")
    if not queue:
        raise ValueError("ต้องระบุชื่อคิว")
    if CONFIG["dry_run"]:
        return {"ok": True, "dryRun": True, "detail": f"จะรัน: {'print -t ' if IS_WIN else 'lp -d '}{queue}"}
    if IS_WIN:
        rc, out, err = run_cmd(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command",
             f"Get-Printer -Name '{queue.replace(chr(39), chr(39) * 2)}' | Out-Null"],
            timeout=20,
        )
        if rc != 0:
            return {"ok": False, "detail": (err or out).strip()[:300] or "ไม่พบคิว"}
    rc, out, err = run_cmd(["lp", "-d", queue, "-t", "PrintHub test page", "/etc/hosts"], timeout=30)
    return {"ok": rc == 0, "detail": (out or err).strip()[:300]}


def save_driver_file(filename: str, content_b64: str) -> dict:
    name = os.path.basename(filename or "")
    if not name or name != filename:
        raise ValueError("ชื่อไฟล์ไม่ถูกต้อง")
    if not re.match(r"^[\w.\- ()\+]{1,120}$", name):
        raise ValueError("ชื่อไฟล์มีอักขระที่ไม่อนุญาต")
    if not re.search(r"\.(inf|ppd|zip|tar\.gz|tgz|exe|msi|pkg|dmg)$", name, re.I):
        raise ValueError("รองรับเฉพาะนามสกุล .inf .ppd .zip .exe .msi .pkg .dmg .tar.gz")
    try:
        raw = base64.b64decode(content_b64, validate=True)
    except Exception:
        raise ValueError("ไฟล์ไม่ถูกต้อง (base64 decode ไม่ผ่าน)")
    if len(raw) > MAX_UPLOAD:
        raise ValueError("ไฟล์ใหญ่เกิน 64 MB")
    ensure_dirs()
    path = os.path.join(DRIVER_DIR, name)
    with open(path, "wb") as fh:
        fh.write(raw)
    digest = hashlib.sha256(raw).hexdigest()
    return {"ok": True, "file": name, "size": len(raw), "sha256": digest, "path": path}


def serve_web_file(path: str):
    """เสิร์ฟหน้าเว็บ/ไฟล์ประกอบจาก upstream (GitHub Pages) แบบ cache ในเครื่อง

    ทำให้เปิด UI ผ่าน http://127.0.0.1:45800/ ได้ = same-origin ไม่ติด CORS / Local Network Access
    คืน (body_bytes, content_type) หรือ None ถ้า path ไม่อยู่ในรายการที่อนุญาต
    """
    route = WEB_ROUTES.get(path)
    if not route:
        return None
    rel_path, content_type, ttl = route
    ensure_dirs()
    cache_path = os.path.join(WEB_CACHE_DIR, rel_path.replace("/", "__"))
    now = time.time()
    try:
        if os.path.isfile(cache_path) and now - os.path.getmtime(cache_path) < ttl:
            with open(cache_path, "rb") as fh:
                return fh.read(), content_type
    except Exception:
        pass
    for upstream in WEB_UPSTREAMS:
        if not upstream:
            continue
        try:
            with urllib.request.urlopen(upstream + rel_path, timeout=10) as resp:
                data = resp.read()
            os.makedirs(WEB_CACHE_DIR, exist_ok=True)
            with open(cache_path, "wb") as fh:
                fh.write(data)
            return data, content_type
        except Exception:
            continue
    if os.path.isfile(cache_path):  # ออฟไลน์: ใช้ cache เก่า
        with open(cache_path, "rb") as fh:
            return fh.read(), content_type
    return None


def list_driver_files() -> list:
    ensure_dirs()
    items = []
    for entry in sorted(os.listdir(DRIVER_DIR)):
        path = os.path.join(DRIVER_DIR, entry)
        if os.path.isfile(path):
            items.append({
                "file": entry,
                "size": os.path.getsize(path),
                "kind": "ppd" if entry.lower().endswith(".ppd") else
                        "inf" if entry.lower().endswith(".inf") else "package",
            })
    return items


# --------------------------------------------------------------------------- #
# HTTP server
# --------------------------------------------------------------------------- #
class Handler(BaseHTTPRequestHandler):
    server_version = "PrintHubAgent/" + AGENT_VERSION
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # เงียบ
        return

    # ---- helpers
    def _cors(self):
        origin = self.headers.get("Origin")
        if origin:
            allowed = origin in CONFIG["origins"] or origin.startswith("http://localhost:") \
                or origin.startswith("http://127.0.0.1:")
            if allowed:
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")
                self.send_header("Access-Control-Allow-Methods", "GET,POST,OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Content-Type, X-PrintHub-Token")
                self.send_header("Access-Control-Max-Age", "600")
                if self.headers.get("Access-Control-Request-Private-Network") == "true":
                    self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Cache-Control", "no-store")

    def _send_bytes(self, status: int, body: bytes, content_type: str):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def _send(self, status: int, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def _origin_blocked(self) -> bool:
        origin = self.headers.get("Origin")
        if not origin:
            return False  # curl / script ในเครื่อง
        allowed = origin in CONFIG["origins"] or origin.startswith("http://localhost:") \
            or origin.startswith("http://127.0.0.1:")
        return not allowed

    def _token_ok(self) -> bool:
        if not CONFIG["token"]:
            return True
        return self.headers.get("X-PrintHub-Token") == CONFIG["token"]

    def _read_json(self, limit: int = MAX_UPLOAD + 4096):
        length = int(self.headers.get("Content-Length") or 0)
        if length > limit:
            raise ValueError("payload ใหญ่เกินกำหนด")
        raw = self.rfile.read(length) if length else b"{}"
        try:
            return json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            raise ValueError("JSON ไม่ถูกต้อง")

    # ---- routes
    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self._cors()
        self.end_headers()

    def do_GET(self):
        if self._origin_blocked():
            return self._send(403, {"ok": False, "error": "origin นี้ไม่ได้รับอนุญาต (ดู --allow-origin)"})
        if not self._token_ok():
            return self._send(401, {"ok": False, "error": "ต้องมี X-PrintHub-Token"})
        path = self.path.split("?")[0]
        try:
            if path == "/health":
                return self._send(200, {
                    "ok": True,
                    "agent": "printhub",
                    "version": AGENT_VERSION,
                    "dryRun": bool(CONFIG["dry_run"]),
                    "os": system_info()["os"],
                    "osLabel": system_info()["osLabel"],
                    "pid": os.getpid(),
                })
            if path == "/api/system":
                return self._send(200, {"ok": True, "system": system_info()})
            if path == "/api/printers":
                return self._send(200, {"ok": True, "printers": installed_printers()})
            if path == "/api/drivers":
                return self._send(200, {"ok": True, "drivers": list_driver_files()})
            if path == "/api/logs":
                return self._send(200, {"ok": True, "logs": load_logs()})
            web = serve_web_file(path)
            if web is not None:
                return self._send_bytes(200, web[0], web[1])
            return self._send(404, {"ok": False, "error": "ไม่พบ endpoint"})
        except Exception as exc:
            return self._send(500, {"ok": False, "error": str(exc)})

    def do_POST(self):
        if self._origin_blocked():
            return self._send(403, {"ok": False, "error": "origin นี้ไม่ได้รับอนุญาต (ดู --allow-origin)"})
        if not self._token_ok():
            return self._send(401, {"ok": False, "error": "ต้องมี X-PrintHub-Token"})
        path = self.path.split("?")[0]
        try:
            body = self._read_json()
        except ValueError as exc:
            return self._send(400, {"ok": False, "error": str(exc)})
        try:
            if path == "/api/discover":
                subnet = body.get("subnet") or None
                with STATE_LOCK:
                    res = discover(subnet=subnet, use_mdns=CONFIG["discovery_mdns"] and body.get("mdns", True))
                return self._send(200, {"ok": True, **res})
            if path == "/api/install":
                dry = bool(body.get("dryRun", False))
                spec = body.get("spec") if isinstance(body.get("spec"), dict) else body
                return self._send(200, {"ok": True, "result": install_printer(spec, dry)})
            if path == "/api/test-print":
                return self._send(200, {"ok": True, "result": test_print(body.get("queue", ""))})
            if path == "/api/drivers/upload":
                res = save_driver_file(body.get("filename", ""), body.get("contentBase64", ""))
                return self._send(200, res)
            if path == "/api/logs/clear":
                clear_logs()
                return self._send(200, {"ok": True})
            return self._send(404, {"ok": False, "error": "ไม่พบ endpoint"})
        except ValueError as exc:
            return self._send(400, {"ok": False, "error": str(exc)})
        except Exception as exc:
            return self._send(500, {"ok": False, "error": str(exc)})


class AgentServer(ThreadingHTTPServer):
    """server ที่ตั้ง listen backlog ให้รับ connection พร้อมกันได้มาก ๆ

    ค่า default ของ socketserver คือ backlog 5 — ถ้าเบราว์เซอร์/สคริปต์ยิงเข้ามา 100 connection
    พร้อมกันจะโดน Connection reset (พิสูจน์ด้วย tests/test_agent.py::test_100_concurrent_requests)
    """

    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 512


def main(argv=None) -> int:
    global WEB_UPSTREAM, WEB_UPSTREAMS
    parser = argparse.ArgumentParser(description="PrintHub Local Agent")
    parser.add_argument("--port", type=int, default=45800)
    parser.add_argument("--dry-run", action="store_true", help="แสดงคำสั่งที่จะรัน ไม่แก้ระบบจริง")
    parser.add_argument("--token", default=os.environ.get("PRINTHUB_TOKEN"),
                        help="ถ้ากำหนด หน้าเว็บต้องส่ง X-PrintHub-Token มาด้วย")
    parser.add_argument("--allow-origin", action="append", default=[],
                        help="origin เพิ่มเติมที่อนุญาต (เช่น https://intranet.example)")
    parser.add_argument("--no-mdns", action="store_true", help="ปิด mDNS discovery")
    parser.add_argument("--web-upstream", default=os.environ.get("PRINTHUB_WEB_UPSTREAM", ""),
                        help="base URL ของหน้าเว็บที่จะให้ agent proxy (ค่าว่าง = ใช้ค่าเริ่มต้น: canonical แล้ว fallback mirror · '-', = ปิด)")
    parser.add_argument("--no-admin-prompt", action="store_true",
                        help="macOS: ห้ามเด้ง dialog ขอสิทธิ์ admin (จะติดตั้งได้เฉพาะคิวที่ผู้ใช้มีสิทธิ์)")
    parser.add_argument("--version", action="store_true")
    args = parser.parse_args(argv)
    if args.version:
        print(AGENT_VERSION)
        return 0
    ensure_dirs()
    CONFIG["dry_run"] = bool(args.dry_run)
    CONFIG["token"] = args.token
    CONFIG["discovery_mdns"] = not args.no_mdns
    CONFIG["allow_admin_prompt"] = not args.no_admin_prompt
    if args.web_upstream == "-":
        WEB_UPSTREAMS = []
    elif args.web_upstream:
        WEB_UPSTREAMS = [args.web_upstream]
    WEB_UPSTREAM = WEB_UPSTREAMS[0] if WEB_UPSTREAMS else ""
    for extra in args.allow_origin:
        if extra not in CONFIG["origins"]:
            CONFIG["origins"].append(extra)

    info = system_info()
    server = AgentServer(("127.0.0.1", args.port), Handler)
    print(f"PrintHub Local Agent v{AGENT_VERSION} — {info['osLabel']} ({info['arch']})")
    print(f"  listening : http://127.0.0.1:{args.port}")
    print(f"  dry-run   : {'ON (ไม่แก้ระบบ)' if CONFIG['dry_run'] else 'OFF (ติดตั้งจริง)'}")
    print(f"  origins   : {', '.join(CONFIG['origins'])}")
    print(f"  web ui    : http://127.0.0.1:{args.port}/ (proxy จาก {', '.join(WEB_UPSTREAMS) if WEB_UPSTREAMS else '-'})")
    print(f"  driver dir: {DRIVER_DIR}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
