#!/usr/bin/env python3
"""
Load test สำหรับ PrintHub Deploy (ทดสอบว่ารับผู้ใช้พร้อมกันได้กี่คน)

ใช้:
  python3 tests/loadtest.py https://methanam.github.io/printhub-deploy/ --users 100
  python3 tests/loadtest.py http://127.0.0.1:45800/ --users 100 --paths /health,/api/system,/api/printers

--users N หมายถึง N "ผู้ใช้" พร้อมกัน โดย 1 ผู้ใช้ = ยิงทุก path ในชุด (เหมือนเปิดหน้าเว็บ 1 ครั้ง)
สรุปผล: จำนวน request, error, latency p50/p95/max, throughput, ปริมาณข้อมูล
"""
import argparse
import statistics
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor


def fetch(url: str, timeout: float):
    started = time.time()
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "PrintHubLoadTest/1.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read()
            return {"url": url, "status": resp.status, "bytes": len(body), "sec": time.time() - started, "error": None}
    except urllib.error.HTTPError as exc:
        return {"url": url, "status": exc.code, "bytes": 0, "sec": time.time() - started, "error": f"HTTP {exc.code}"}
    except Exception as exc:  # timeout / reset / DNS
        return {"url": url, "status": 0, "bytes": 0, "sec": time.time() - started, "error": str(exc)}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("base", help="base URL ที่ลงท้ายด้วย /")
    parser.add_argument("--users", type=int, default=100, help="จำนวนผู้ใช้พร้อมกัน (default 100)")
    parser.add_argument("--paths", default="/,assets/app.css,catalog/printers.json",
                        help="path ที่ 1 ผู้ใช้จะโหลด (คั่นด้วย ,)")
    parser.add_argument("--timeout", type=float, default=30)
    parser.add_argument("--repeat", type=int, default=1, help="ยิงซ้ำกี่รอบ (ผู้ใช้เดิมโหลดซ้ำ)")
    args = parser.parse_args()

    base = args.base if args.base.endswith("/") else args.base + "/"
    paths = [p.strip() for p in args.paths.split(",") if p.strip()]

    def join(path: str) -> str:
        return base if path in ("", "/") else base + path.lstrip("/")

    tasks = [join(path) for _ in range(args.users * args.repeat) for path in paths]

    started = time.time()
    with ThreadPoolExecutor(max_workers=args.users) as pool:
        results = list(pool.map(lambda u: fetch(u, args.timeout), tasks))
    wall = time.time() - started

    ok = [r for r in results if r["status"] == 200]
    bad = [r for r in results if r["status"] != 200]
    lat = sorted(r["sec"] for r in ok)
    total_bytes = sum(r["bytes"] for r in results)
    def pct(p):
        if not lat:
            return 0.0
        idx = min(len(lat) - 1, int(round((p / 100) * (len(lat) - 1))))
        return lat[idx]

    print(f"target      : {base}")
    print(f"users       : {args.users} concurrent (paths: {', '.join(paths)}) x {args.repeat}")
    print(f"requests    : {len(tasks)} total, {len(ok)} ok, {len(bad)} failed")
    print(f"latency     : p50 {pct(50)*1000:.0f} ms · p95 {pct(95)*1000:.0f} ms · max {pct(100)*1000:.0f} ms")
    print(f"wall time   : {wall:.2f} s → {len(tasks)/wall:.0f} req/s")
    print(f"transferred : {total_bytes/1024/1024:.2f} MB")
    if bad:
        print("errors      :")
        for r in bad[:10]:
            print(f"  - {r['url']} → {r['status']} {r['error']}")
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
