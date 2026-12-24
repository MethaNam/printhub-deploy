# PrintHub Deploy

เว็บแอป + Local Agent สำหรับ **ตรวจหาเครื่องพิมพ์อัตโนมัติ และติดตั้งไดรเวอร์/คิวพิมพ์ให้เอง** บนWindows และ macOS
(เดิมเป็นเพียง Mock Up — ตอนนี้ทำงานจริงกับ Print Spooler / CUPS แล้ว)

- หน้าเว็บ (GitHub Pages): https://methanam.github.io/printhub-deploy/
- ไม่มี build step ไม่มี dependency ฝั่งหน้าเว็บ (HTML + Vanilla JS เดียว)
- Agent ใช้ Python 3.8+ (stdlib ล้วน) หรือ PowerShell 5.1 (มากับ Windows อยู่แล้ว)

---

## 1. หลักการทำงาน (ทำไมต้องมี Agent)

เบราว์เซอร์แตะ Print Spooler (Windows) / CUPS (macOS) ไม่ได้ และสแกนวง LAN ก็ไม่ได้
จึงมี **Local Agent** ขนาดเล็กฟังที่ `http://127.0.0.1:45800` (loopback เท่านั้น) แล้วหน้าเว็บเรียกผ่าน HTTP

```
[หน้าเว็บ GitHub Pages] --HTTP--> [Local Agent 127.0.0.1:45800] --lpadmin / Add-Printer--> [คิวพิมพ์]
                                   ├─ mDNS (_ipp._tcp) + TCP scan 631/9100
                                   ├─ IPP Get-Printer-Attributes → printer-make-and-model
                                   └─ จับคู่รุ่นกับ catalog/printers.json → เลือกไดรเวอร์เอง
```

สิ่งที่แก้จาก Mock Up เดิม:

| ปัญหาเดิม | ตอนนี้ |
|---|---|
| auto-detect OS เดาไม่แม่น (Win10/11 ปนกัน, Mac เดาเป็น Apple Silicon เสมอ) | ใช้ **User-Agent Client Hints** (Windows 11 = platformVersion ≥ 13, macOS arm/x86) แล้วให้ **Agent ยืนยันซ้ำ** จากระบบจริง |
| ตรวจหาเครื่องพิมพ์ไม่ได้ (มีแต่ปุ่มจำลอง) | สแกน LAN จริงด้วย mDNS + TCP 631/9100 + **IPP Get-Printer-Attributes** อ่านชื่อรุ่นจริงจากเครื่องพิมพ์ |
| ติดตั้งไดรเวอร์เป็นแอนิเมชัน | เรียก **`lpadmin`** (macOS/Linux) หรือ **`pnputil` + `Add-PrinterPort/Driver/Printer`** (Windows) จริง พร้อมตรวจสอบคิวหลังติดตั้ง |
| log เก็บในตัวแปร JS | เก็บที่ `~/.printhub/logs.json` ฝั่ง Agent (ดูขั้นตอนย้อนหลังได้) |
| ปุ่มดาวน์โหลด ".exe/.dmg" ที่ไม่มีไฟล์จริง | เหลือเฉพาะการดาวน์โหลดที่มีไฟล์จริง: agent, สคริปต์ที่ generate จากค่าจริง, ไฟล์ใน driver store |

## 2. เริ่มใช้งาน

### Windows 10/11 (ไม่ต้องติดตั้งอะไรเพิ่ม)

เปิด **PowerShell แบบ Run as Administrator** แล้วรัน:

```powershell
mkdir "$env:USERPROFILE\printhub-agent" -Force | Out-Null
Invoke-WebRequest "https://methanam.github.io/printhub-deploy/agent/PrintHubAgent.ps1" -OutFile "$env:USERPROFILE\printhub-agent\PrintHubAgent.ps1"
powershell -ExecutionPolicy Bypass -File "$env:USERPROFILE\printhub-agent\PrintHubAgent.ps1"
```

### macOS / Linux

```bash
mkdir -p ~/printhub-agent && cd ~/printhub-agent
curl -fsSLO https://methanam.github.io/printhub-deploy/agent/printhub_agent.py
python3 printhub_agent.py
```

เปิดหน้าเว็บ https://methanam.github.io/printhub-deploy/ — แบนเนอร์ด้านบนจะเปลี่ยนเป็นเขียว
“เชื่อมต่อ Local Agent แล้ว” เอง (หน้าเว็บ poll ทุก 4 วินาที)

> **ทางที่ชัวร์ที่สุด**: เปิดหน้าเว็บผ่าน Agent เองที่ **http://127.0.0.1:45800/** — Agent จะ proxy `index.html` +
> `catalog/printers.json` จาก GitHub Pages มาเสิร์ฟ (cache ไว้ใน `~/.printhub/webcache`) จึงเป็น same-origin
> ไม่ติด CORS และไม่ติด Local Network Access ของ Chrome เลย

### ทดลองก่อนโดยไม่แก้อะไร

```bash
python3 printhub_agent.py --dry-run          # หรือ PowerShell: -DryRun
```

โหมดนี้จะตอบ API เหมือนปกติ แต่แสดงเฉพาะคำสั่งที่จะรัน (ไม่แตะ Print Spooler / CUPS)

### ตัวเลือกที่สำคัญ

| Python agent | PowerShell agent | ความหมาย |
|---|---|---|
| `--port 45800` | `-Port 45800` | พอร์ต loopback |
| `--dry-run` | `-DryRun` | ไม่แก้ระบบ |
| `--token <secret>` | `-Token <secret>` | บังคับให้หน้าเว็บส่ง `X-PrintHub-Token` |
| `--allow-origin <url>` | `-AllowedOrigin <url>` | เพิ่ม origin ที่อนุญาต (เช่น `null` เมื่อเปิดไฟล์จาก `file://`) |
| `--no-mdns` | `-NoMdns` | ปิด mDNS discovery |
| `--no-admin-prompt` | — | macOS: ห้ามเด้ง dialog ขอสิทธิ์ admin |

## 3. API ของ Agent (ใช้ร่วมกันทั้ง Python และ PowerShell)

| Method | Path | ทำอะไร |
|---|---|---|
| GET | `/health` | `{ok, version, dryRun, os, osLabel}` |
| GET | `/api/system` | OS/รุ่น/บิลด์/สถาปัตยกรรม, hostname, localIp |
| GET | `/api/printers` | เครื่องพิมพ์ที่ติดตั้งอยู่ (CUPS `lpstat -v/-p/-d` หรือ `Get-Printer`) |
| POST | `/api/discover` | `{subnet?: "192.168.1.0/24", mdns?: true}` → สแกนและอ่านรุ่นจาก IPP (สูงสุด /22) |
| POST | `/api/install` | `{spec: {name, ip, protocol, driverless, driverName, ppdFile?, infFile?, overwrite?}, dryRun?}` |
| POST | `/api/test-print` | `{queue}` |
| GET/POST | `/api/logs`, `/api/logs/clear` | อ่าน/ล้าง log (`~/.printhub/logs.json`) |
| GET | `/api/drivers` | ไฟล์ไดรเวอร์ใน driver store (`~/.printhub/drivers`) |
| POST | `/api/drivers/upload` | `{filename, contentBase64}` → บันทึกไฟล์ (.inf/.ppd/.zip/.exe/.msi/.pkg/.dmg) |

### กลไกติดตั้งต่อ OS

**macOS / Linux** (`lpadmin`)

- IPP driverless: `lpadmin -p <queue> -E -v ipp://<ip>:631/ipp/print -D "<name>" -m everywhere -o printer-is-shared=false`
- RAW: `socket://<ip>:9100`
- มีไฟล์ `.ppd` → ใช้ `-P ~/.printhub/drivers/<file>.ppd` แทน `-m everywhere`
- ถ้า `lpadmin` ไม่ผ่านสิทธิ์ (macOS) จะขอผ่าน `osascript ... with administrator privileges` (ไม่เก็บรหัสผ่าน)
- ตรวจคิวซ้ำด้วย `lpstat -v <queue>` แล้วรายงานผลจริง

**Windows** (`pnputil` + `Add-Printer*`)

1. มี `.inf` → `pnputil.exe /add-driver <inf> /install`
2. `Get-PrinterDriver` / `Add-PrinterDriver -Name <driver>`
3. สร้างพอร์ต: ถ้าเป็น `Microsoft IPP Class Driver` จะลอง `Add-PrinterPort -Name "http://<ip>:631/ipp/print"` ก่อน ถ้าไม่สำเร็จ fallback เป็น TCP/IP RAW 9100 (`IP_<ip>`)
4. `Add-Printer -Name <name> -DriverName <driver> -PortName <port>`
5. `Get-Printer -Name <name>` ตรวจซ้ำ + คืนขั้นตอน (steps) ให้หน้าเว็บแสดง
6. ถ้ามีชื่อคิวอยู่แล้วจะไม่ลบให้เอง (ต้องส่ง `overwrite: true` หรือเปลี่ยนชื่อ)

## 4. คลังไดรเวอร์ (`catalog/printers.json`)

```json
{
  "id": "hp-m404dn", "brand": "HP", "model": "LaserJet Pro M404dn", "type": "Laser",
  "connections": ["USB", "Network/IP"],
  "match": ["HP LaserJet Pro M404", "HP LaserJet Pro M404dn"],     // ชื่อที่ IPP รายงาน (ไม่สนตัวพิมพ์เล็ก/ใหญ่)
  "driverStrategy": "driverless",                                   // หรือ "package"
  "driver": { "windows": "Microsoft IPP Class Driver", "cups": "everywhere" },
  "driverNote": "...",
  "osSupport": ["win10-64", "win11-64", "mac-arm", "mac-intel"],
  "package": null                                                   // { "url": "...", "sha256": "..." } ถ้ามีแพ็กเกจจริง
}
```

- `driverStrategy: "driverless"` = ติดตั้งได้ทันทีด้วยไดรเวอร์กลางของ OS (ไม่ต้องดาวน์โหลดอะไร)
- `driverStrategy: "package"` = ต้องมีไฟล์ผู้ผลิต: อัปโหลด `.inf` (Windows) / `.ppd` (macOS) เข้า driver store ที่แท็บ “ติดตั้งเอง” แล้วเลือกไฟล์ก่อนติดตั้ง (แอปจะไม่ใส่ URL ที่ยังไม่ตรวจสอบลงใน catalog ให้)
- แก้ JSON ในรีโปแล้ว commit → หน้าเว็บโหลดไฟล์ใหม่ทันที (`cache: no-store`)

## 5. ความปลอดภัย

- **Chrome 142+/158 — Local Network Access**: เมื่อเปิดหน้าเว็บจาก GitHub Pages (https) แล้วเรียก `http://127.0.0.1:45800`
  เบราว์เซอร์จะถามสิทธิ์ “access devices on your local network” ครั้งแรก → ต้องกด **Allow**
  ถ้าเคยกด Block ไปแล้ว หน้าเว็บจะขึ้นแบนเนอร์แดงแจ้งทางแก้: คลิกไอคอนที่ address bar → เปิด Local network access
  หรือไปที่ `chrome://settings/content/localNetworkAccess` แล้วกด “ตรวจสอบการเชื่อมต่ออีกครั้ง”
  (ผลข้างเคียงที่เป็นประโยชน์: เว็บอื่นในอินเทอร์เน็ตไม่สามารถเรียก Agent ของคุณได้ ถ้าไม่ได้ผ่านสิทธิ์นี้ และ agent ยังตรวจ Origin allowlist ซ้ำอีกชั้น)
- Agent bind แค่ `127.0.0.1` — เครื่องอื่นในวงมองไม่เห็น
- **Origin allowlist**: ค่าเริ่มต้น `https://methanam.github.io` + `http://localhost:*` / `http://127.0.0.1:*`
  หน้าเว็บอื่น (หรือไฟล์ `file://` ที่ origin เป็น `null`) จะได้ 403 — ถ้าจะเปิดจาก `file://` ให้เพิ่ม `--allow-origin null`
- `--token` เป็นทางเลือกสำหรับเพิ่มความมั่นใจ (เก็บใน env `PRINTHUB_TOKEN` ไม่ hardcode)
- รองรับ CORS preflight + `Access-Control-Allow-Private-Network: true` (Chrome Private Network Access)
- Input validation: IP ต้องเป็น IPv4 ที่ไม่ใช่ loopback/multicast, ชื่อคิวห้ามขึ้นต้นด้วย `-` และตัด control char, ชื่อไฟล์ไดรเวอร์ต้องอยู่ใน driver store (กัน path traversal), จำกัดขนาดอัปโหลด 64 MB
- คำสั่งทั้งหมดเรียกผ่าน argv list (ไม่ผ่าน shell) — ไม่มี command injection จากชื่อ/IP
- ไม่มีการดาวน์โหลดไดรเวอร์จากอินเทอร์เน็ตอัตโนมัติในเวอร์ชันนี้ (กันการติดตั้งไฟล์ที่ไม่ผ่านการตรวจ)

## 6. ทดสอบ

```bash
# ฝั่ง Python agent (22 tests: IPP encode/parse, mDNS packet parser, HTTP API, CORS, validation, upload)
python3 tests/test_agent.py -v

# ฝั่ง PowerShell agent: ตรวจ IPP encoder/decoder เทียบ fixture ชุดเดียวกับ Python
pwsh -File agent/PrintHubAgent.ps1 -SelfTest        # หรือ powershell.exe บน Windows
```

## 7. สถานะการตรวจสอบ (ซื่อสัตย์กับสิ่งที่ยังไม่ได้ทดสอบ)

ตรวจแล้วกับเครื่องจริง (macOS 27.3.1, Apple Silicon, Python 3.13 / pwsh 7):

- IPP request/response ตรงกับ fixture ตาม RFC 8010 ทั้ง Python และ PowerShell
- mDNS parser (PTR/SRV/TXT/A + ชื่อแบบบีบอัด) ผ่านชุดทดสอบ
- discovery สแกน 253 ที่อยู่ใช้ ~6 วิ, ตรวจพอร์ต 9100 ที่เปิดอยู่ได้จริง (ทดสอบกับ mock listener)
- `lpadmin` จริงถูกเรียกและรายงาน error ของ CUPS กลับมาครบ (ทดสอบกับ IP ที่ต่อไม่ถึง — ไม่มีการสร้างคิวค้าง)
- หน้าเว็บ: ต่อ Agent, สแกน, เปิด modal, ติดตั้ง (dry-run), ดู log — ทดสอบผ่านเบราว์เซอร์จริง

ยังไม่ได้ทดสอบกับของจริง:

- **เครื่องพิมพ์ IPP จริงในวง LAN** — วงที่ทดสอบ (172.20.1.0/24) ไม่มีเครื่องพิมพ์ จึงทดสอบด้วย fake IPP server + fixture แทน
- **การติดตั้งสำเร็จจนได้คิวพิมพ์บน macOS** — `lpadmin -m everywhere` ต้องต่อถึงเครื่องพิมพ์จริงก่อนจึงจะสร้างคิวได้ (ทดสอบได้แค่ error path)
- **ฝั่ง Windows**: โค้ด PowerShell ผ่าน syntax check + self-test ของ IPP แล้ว แต่คำสั่ง `Add-Printer*`/`pnputil` ยังไม่ได้รันบน Windows จริง — ควรลองบนเครื่องทดสอบก่อน rollout

## 8. Deploy ขึ้น GitHub Pages

```bash
gh repo create printhub-deploy --public --source . --push
gh api -X POST repos/MethaNam/printhub-deploy/pages -f "source[branch]=main" -f "source[path]=/"
```

ไฟล์ทั้งหมดเป็น static — Pages เสิร์ฟจาก root ของ branch `main` ได้ทันที
