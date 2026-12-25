#!/usr/bin/env python3
"""
Validates catalog/printers.json — schema + การจับคู่ชื่อรุ่นจาก IPP
รัน: python3 tests/test_catalog.py -v

logic การ match ในไฟล์นี้ replicate จาก findCatalogMatch() ใน index.html
(เทียบแบบไม่สนตัวพิมพ์เล็ก/ใหญ่, ยุบช่องว่าง, equality หรือ substring ทั้งสองทาง, เรียงตามลำดับใน catalog)
"""
import json
import os
import re
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CATALOG = os.path.join(ROOT, "catalog", "printers.json")
VALID_TYPES = {"Laser", "Inkjet", "Label", "Receipt POS"}
VALID_OS = {"win7-32", "win7-64", "win10-64", "win11-64", "mac-arm", "mac-intel"}
REQUIRED = ["id", "brand", "model", "type", "connections", "match", "driverStrategy", "driver", "driverNote", "osSupport"]


def norm(s: str) -> str:
    # เหมือน normalizeModelName() ใน index.html: _ และ / → ช่องว่าง, ยุบช่องว่างซ้ำ
    s = re.sub(r"[_/]+", " ", str(s).lower())
    return re.sub(r"\s+", " ", s).strip()


class CatalogTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(CATALOG, encoding="utf-8") as fh:
            cls.data = json.load(fh)
        cls.printers = cls.data["printers"]
        cls.specific = [p for p in cls.printers if p["id"] != "generic-ipp"]

    # ---- same algorithm as findCatalogMatch() in index.html ----
    def find(self, make_model: str):
        hay = norm(make_model or "")
        if not hay:
            return None
        for p in self.specific:
            for m in p["match"]:
                if m == "*":
                    continue
                mm = norm(m)
                if hay == mm or mm in hay or hay in mm:
                    return p
        return next((p for p in self.printers if p["id"] == "generic-ipp"), None)

    def test_file_shape(self):
        self.assertEqual(self.data["schema"], 1)
        self.assertTrue(self.data.get("updated"))
        self.assertEqual(self.printers[0]["id"], "generic-ipp", "generic ต้องอยู่ลำดับแรก/มีอยู่")

    def test_required_fields_and_types(self):
        for p in self.printers:
            for field in REQUIRED:
                self.assertIn(field, p, f"{p.get('id')} ขาด field {field}")
            self.assertRegex(p["id"], r"^[a-z0-9][a-z0-9-]*$", f"id ไม่ถูกต้อง: {p['id']}")
            self.assertIn(p["type"], VALID_TYPES, p["id"])
            self.assertIn(p["driverStrategy"], ("driverless", "package"), p["id"])
            self.assertTrue(p["connections"], p["id"])
            self.assertIsInstance(p["match"], list, p["id"])
            self.assertTrue(p["match"], p["id"])
            self.assertTrue(set(p["osSupport"]) <= VALID_OS, f"{p['id']} osSupport={p['osSupport']}")
            self.assertTrue(p["osSupport"], p["id"])
            self.assertTrue(p["driver"].get("windows"), p["id"])
            self.assertTrue(p["driver"].get("cups"), p["id"])
            self.assertTrue(p["driverNote"].strip(), p["id"])

    def test_unique_ids(self):
        ids = [p["id"] for p in self.printers]
        self.assertEqual(len(ids), len(set(ids)), "มี id ซ้ำ")

    def test_no_shadowing(self):
        # ทุก match ต้องชี้กลับมาที่รุ่นตัวเอง (ไม่ถูกตัวอื่นที่มาก่อนหน้าบัง)
        for p in self.specific:
            for m in p["match"]:
                got = self.find(m)
                self.assertIsNotNone(got)
                self.assertEqual(got["id"], p["id"], f"match {m!r} ของ {p['id']} ไปโดน {got['id']}")

    def test_driverless_uses_os_generic_driver(self):
        for p in self.printers:
            if p["driverStrategy"] == "driverless":
                self.assertEqual(p["driver"]["windows"], "Microsoft IPP Class Driver", p["id"])
                self.assertEqual(p["driver"]["cups"], "everywhere", p["id"])
                self.assertIn("win11-64", p["osSupport"])
                self.assertIn("mac-arm", p["osSupport"])
            else:
                # package ต้องมีคำอธิบายว่าต้องหาไฟล์ไดรเวอร์ + ยังไม่ใส่ URL ที่ไม่ตรวจสอบ
                self.assertIsNone(p.get("package"), f"{p['id']} ต้องไม่ใส่ package url ที่ยังไม่ยืนยัน")

    def test_package_urls_if_present_are_pinned(self):
        for p in self.printers:
            pkg = p.get("package")
            if pkg:
                self.assertTrue(pkg.get("url", "").startswith("https://"), p["id"])
                self.assertRegex(pkg.get("sha256", ""), r"^[0-9a-f]{64}$", p["id"])

    def test_real_world_make_and_model_strings(self):
        cases = {
            # ชื่อที่เครื่องพิมพ์จริงรายงานผ่าน IPP printer-make-and-model / mDNS ty=
            "HP LaserJet Pro M404dn": "hp-m404dn",
            "HP LaserJet M404-M405": "hp-m404dn",
            "HP LaserJet Pro M428fdn": "hp-laserjet-pro-m428fdw",
            "HP Smart Tank 515 series": "hp-smart-tank-510-515-580",
            "Canon MF440 Series": "canon-mf445dw",
            "Canon i-SENSYS LBP6030": "canon-lbp6030-lbp6030w",
            "Canon G3010 series": "canon-pixma-g3010-g3020",
            "EPSON L3250 Series": "epson-l3250",
            "EPSON L3210 Series": "epson-ecotank-l3210",
            "EPSON TM-T82III Receipt": "epson-tmt82iii",
            "Brother HL-L2375DW series": "brother-l2375dw",
            "Brother DCP-L2531DW series": "brother-dcp-l2531dw",
            "FUJIFILM Apeos 3060": "fuji-xerox-apeos-3060-3560",
            "Apeos_3060": "fuji-xerox-apeos-3060-3560",
            "DocuCentre-VI C2271": "fuji-xerox-docucentre-vi-c2271-c3371",
            "Kyocera ECOSYS P2040dn": "kyocera-p2040dn",
            "RICOH IM C2000": "ricoh-imc2000",
            "ZDesigner ZD220-203dpi ZPL": "zebra-zd220",
            "TSC TE210": "tsc-te210-te310",
            "Star TSP100IV": "star-micronics-tsp100iv",
            "Bixolon SRP-350plusIII": "bixolon-srp-350plusiii",
            "Samsung M2020 Series": "samsung-xpress-m2020-m2020w",
        }
        for make_model, expected_id in cases.items():
            got = self.find(make_model)
            self.assertIsNotNone(got, make_model)
            self.assertEqual(got["id"], expected_id, f"{make_model!r} → {got['id']} (คาดหวัง {expected_id})")

    def test_unknown_model_falls_back_to_generic(self):
        for unknown in ["ACME SuperPrinter 9000", "Xerox WorkCentre 3335 (unknown)"]:
            got = self.find(unknown)
            self.assertIsNotNone(got)
            self.assertEqual(got["id"], "generic-ipp", repr(unknown))
        # ชื่อว่าง/None → ไม่มีข้อมูลพอจะเดา (หน้าเว็บจะไม่แสดงแผนไดรเวอร์)
        self.assertIsNone(self.find(""))
        self.assertIsNone(self.find(None))

    def test_coverage_targets(self):
        # คลังต้องมีมากพอสำหรับงานออฟฟิศไทย (กันการเผลอลบรายการเยอะ)
        self.assertGreaterEqual(len(self.specific), 90, f"มีรุ่นเฉพาะ {len(self.specific)} รุ่น")
        brands = {p["brand"] for p in self.specific}
        for must in ("HP", "Canon", "Epson", "Brother", "Fuji Xerox", "Kyocera", "Ricoh", "Zebra", "Samsung", "Star Micronics"):
            self.assertIn(must, brands)
        for typ in VALID_TYPES:
            self.assertIn(typ, {p["type"] for p in self.specific})


if __name__ == "__main__":
    unittest.main(verbosity=2)
