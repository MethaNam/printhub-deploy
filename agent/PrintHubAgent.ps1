<#
.SYNOPSIS
  PrintHub Local Agent (Windows / Windows PowerShell 5.1 — ไม่ต้องติดตั้งอะไรเพิ่ม)

.DESCRIPTION
  HTTP agent ขนาดเล็กฟังที่ http://127.0.0.1:45800 ให้หน้าเว็บ PrintHub Deploy สั่งงานจริงบนเครื่องนี้
  ใช้ TcpListener ธรรมดา (ไม่ต้องรันเป็น Administrator เพื่อเปิดพอร์ต) แต่การติดตั้งไดรเวอร์/คิวพิมพ์
  ต้องใช้สิทธิ์ Administrator ตามปกติของ Windows

  API เหมือนกับ agent/printhub_agent.py ทุกอย่าง:
    GET  /health | /api/system | /api/printers | /api/logs | /api/drivers
    POST /api/discover | /api/install | /api/test-print | /api/drivers/upload | /api/logs/clear

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File .\PrintHubAgent.ps1
  powershell -ExecutionPolicy Bypass -File .\PrintHubAgent.ps1 -Port 45800 -DryRun
  powershell -ExecutionPolicy Bypass -File .\PrintHubAgent.ps1 -AllowedOrigin "https://intranet.example"
#>
[CmdletBinding()]
param(
  [int]$Port = 45800,
  [switch]$DryRun,
  [string[]]$AllowedOrigin = @("https://methanam.github.io", "https://methadevil-ux.github.io"),
  [string]$Token = $env:PRINTHUB_TOKEN,
  [switch]$NoMdns,
  [string]$WebUpstream = $env:PRINTHUB_WEB_UPSTREAM,
  [switch]$SelfTest
)

$script:AgentVersion = "1.0.0"
$script:AppDir      = Join-Path $env:USERPROFILE ".printhub"
$script:DriverDir   = Join-Path $script:AppDir "drivers"
$script:LogFile     = Join-Path $script:AppDir "logs.json"
$script:IsDryRun   = ($DryRun.IsPresent -eq $true)
$script:MaxUpload   = 64MB
$script:MaxLogs     = 200
# canonical = repo หลัก (methadevil-ux/auto-driver) → fallback = mirror เดิม
$script:WebUpstreams = @("https://methadevil-ux.github.io/auto-driver/", "https://methanam.github.io/printhub-deploy/")
if ($WebUpstream) { $script:WebUpstreams = @($WebUpstream) }
$script:WebCache    = @{}   # path -> @{ bytes = [byte[]]; type = string; time = [datetime] }
$script:LogLock     = New-Object System.Object

if (-not (Test-Path $script:DriverDir)) { New-Item -ItemType Directory -Path $script:DriverDir -Force | Out-Null }

# ----------------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------------
function Get-NowString { (Get-Date).ToString("dd/MM/yyyy HH:mm:ss") }

function Read-Logs {
  if (-not (Test-Path $script:LogFile)) { return @() }
  try {
    $raw = Get-Content -Path $script:LogFile -Raw -Encoding UTF8
    if (-not $raw) { return @() }
    $data = $raw | ConvertFrom-Json
    if ($null -eq $data) { return @() }
    if ($data -is [System.Array]) { return $data }
    return @($data)
  } catch { return @() }
}

function Write-Logs($logs) {
  $json = ConvertTo-Json -InputObject @($logs) -Depth 8 -Compress
  if (-not $json) { $json = "[]" }
  [System.IO.File]::WriteAllText($script:LogFile, $json, [System.Text.Encoding]::UTF8)
}

function Add-LogEntry($entry) {
  [System.Threading.Monitor]::Enter($script:LogLock)
  try {
    $logs = @(Read-Logs)
    $entry["time"] = Get-NowString
    $new = @($entry) + $logs
    if ($new.Count -gt $script:MaxLogs) { $new = $new[0..($script:MaxLogs - 1)] }
    Write-Logs $new
  } finally {
    [System.Threading.Monitor]::Exit($script:LogLock)
  }
}

function Clean-Text([string]$value, [int]$limit = 120, [string]$field = "value") {
  if ($null -eq $value) { return "" }
  $clean = ($value -replace "[\x00-\x1F\x7F]", "").Trim()
  if ($clean.Length -gt $limit) { $clean = $clean.Substring(0, $limit) }
  if ($clean.StartsWith("-")) { throw "$field ห้ามเริ่มต้นด้วย '-'" }
  return $clean
}

function Validate-Ip([string]$value) {
  $ip = $null
  if ($value -notmatch '^\d{1,3}(\.\d{1,3}){3}$') { throw "IP address ไม่ถูกต้อง: $value" }
  if (-not [System.Net.IPAddress]::TryParse($value, [ref]$ip)) { throw "IP address ไม่ถูกต้อง: $value" }
  if ($ip.AddressFamily -ne [System.Net.Sockets.AddressFamily]::InterNetwork) { throw "รองรับเฉพาะ IPv4" }
  $b = $ip.GetAddressBytes()
  if ($b[0] -eq 127 -or $b[0] -ge 224) { throw "ไม่อนุญาตให้ใช้ IP นี้: $value" }
  return $value
}

function Get-LocalIpv4 {
  try {
    $sock = New-Object System.Net.Sockets.UdpClient
    $sock.Connect("8.8.8.8", 80)
    $ip = $sock.Client.LocalEndPoint.Address.ToString()
    $sock.Close()
    return $ip
  } catch { return "127.0.0.1" }
}

function ConvertTo-JsonSafe($obj) {
  return (ConvertTo-Json -InputObject $obj -Depth 8 -Compress)
}

function ConvertTo-Hashtable($obj) {
  # ConvertFrom-Json คืน PSCustomObject ซึ่งใช้ indexer แบบ $obj["key"] ไม่ได้ใน PowerShell 5.1
  if ($null -eq $obj) { return @{} }
  if ($obj -is [System.Collections.IDictionary]) { return $obj }
  $ht = @{}
  foreach ($prop in $obj.PSObject.Properties) { $ht[$prop.Name] = $prop.Value }
  return $ht
}

# ----------------------------------------------------------------------------
# system / printers
# ----------------------------------------------------------------------------
function Get-SystemInfo {
  $info = [ordered]@{
    agentVersion = $script:AgentVersion
    hostname     = $env:COMPUTERNAME
    user         = $env:USERNAME
    platform     = "win32"
    python       = ""
    localIp      = Get-LocalIpv4
    dryRun       = $script:IsDryRun
    arch         = $env:PROCESSOR_ARCHITECTURE
  }
  $buildNo = 0
  try {
    $os = Get-CimInstance -ClassName Win32_OperatingSystem -ErrorAction Stop
    $buildNo = [int]$os.BuildNumber
    $info["osVersion"] = $os.Caption + " (build " + $buildNo + ")"
  } catch {
    $info["osVersion"] = [System.Environment]::OSVersion.VersionString
    $buildNo = [System.Environment]::OSVersion.Version.Build
  }
  $info["os"] = "windows"
  $info["build"] = $buildNo
  $is64 = ($env:PROCESSOR_ARCHITECTURE -in @("AMD64", "ARM64")) -or ($env:PROCESSOR_ARCHITEW6432)
  $key = if ($buildNo -ge 22000) { "win11-64" } elseif ($buildNo -ge 100) { "win10-64" } else { "win7-64" }
  if (-not $is64) { $key = "win7-32" }
  $info["osKey"] = $key
  $info["osLabel"] = if ($buildNo -ge 22000) { "Windows 11 (64-bit)" } else { "Windows 10 (build $buildNo)" }
  return $info
}

function Get-InstalledPrinters {
  $out = @()
  try {
    $printers = Get-Printer -ErrorAction Stop
    try { $defaultName = (Get-CimInstance Win32_Printer -ErrorAction Stop | Where-Object { $_.Default }).Name } catch { $defaultName = $null }
    foreach ($p in $printers) {
      $out += [ordered]@{
        name    = $p.Name
        driver  = $p.DriverName
        uri     = $p.PortName
        status  = [string]$p.PrinterStatus
        default = ($p.Name -eq $defaultName)
      }
    }
  } catch { }
  return $out
}

# ----------------------------------------------------------------------------
# IPP
# ----------------------------------------------------------------------------
function New-IppAttribute([byte]$tag, [string]$name, [byte[]]$value) {
  $nameBytes = [System.Text.Encoding]::UTF8.GetBytes($name)
  $ms = New-Object System.IO.MemoryStream
  $ms.WriteByte($tag)
  # IPP เป็น big-endian (BitConverter บน Windows ให้ little-endian จึงเขียนเอง)
  $ms.WriteByte([byte](($nameBytes.Length -shr 8) -band 0xFF))
  $ms.WriteByte([byte]($nameBytes.Length -band 0xFF))
  $ms.Write($nameBytes, 0, $nameBytes.Length)
  $ms.WriteByte([byte](($value.Length -shr 8) -band 0xFF))
  $ms.WriteByte([byte]($value.Length -band 0xFF))
  $ms.Write($value, 0, $value.Length)
  return $ms.ToArray()
}

function New-GetPrinterAttributesRequest([string]$printerUri) {
  $ascii = [System.Text.Encoding]::ASCII
  $parts = @(
    (New-IppAttribute 0x47 "attributes-charset" $ascii.GetBytes("utf-8")),
    (New-IppAttribute 0x48 "attributes-natural-language" $ascii.GetBytes("en")),
    (New-IppAttribute 0x45 "printer-uri" $ascii.GetBytes($printerUri)),
    (New-IppAttribute 0x44 "requested-attributes" $ascii.GetBytes("printer-make-and-model")),
    (New-IppAttribute 0x44 "requested-attributes" $ascii.GetBytes("printer-name")),
    (New-IppAttribute 0x44 "requested-attributes" $ascii.GetBytes("printer-state")),
    (New-IppAttribute 0x44 "requested-attributes" $ascii.GetBytes("document-format-supported"))
  )
  $out = New-Object System.IO.MemoryStream
  $out.WriteByte(0x02); $out.WriteByte(0x00)                              # IPP 2.0
  $out.Write([byte[]]@(0x00, 0x0B), 0, 2)                                 # Get-Printer-Attributes
  $out.Write([byte[]]@(0x00, 0x00, 0x00, 0x01), 0, 4)                     # request-id = 1
  $out.WriteByte(0x01)                                                    # operation-attributes-tag
  foreach ($p in $parts) { $out.Write($p, 0, $p.Length) }
  $out.WriteByte(0x03)                                                    # end-of-attributes-tag
  return $out.ToArray()
}

function Read-UInt16BE([byte[]]$buf, [int]$off) {
  return ([int]$buf[$off] * 256) + [int]$buf[$off + 1]
}

function Read-UInt32BE([byte[]]$buf, [int]$off) {
  return ([int64]$buf[$off] * 16777216) + ([int64]$buf[$off + 1] * 65536) + ([int64]$buf[$off + 2] * 256) + [int64]$buf[$off + 3]
}

function ConvertFrom-IppResponse([byte[]]$data) {
  $attrs = @{}
  if ($data.Length -lt 9) { throw "IPP response สั้นเกินไป" }
  $status = Read-UInt16BE $data 2
  $i = 8
  $buffers = @{}
  $lastGroup = 0
  while ($i -lt $data.Length) {
    $tag = $data[$i]; $i++
    if ($tag -eq 0x03) { break }
    if (@(0x01, 0x02, 0x04, 0x05, 0x06, 0x07) -contains $tag) { $lastGroup = $tag; continue }
    if ($i + 2 -gt $data.Length) { break }
    $nameLen = Read-UInt16BE $data $i; $i += 2
    if ($nameLen -eq 0) {
      $name = $script:lastAttrName
    } else {
      $name = [System.Text.Encoding]::UTF8.GetString($data, $i, $nameLen); $i += $nameLen
      $script:lastAttrName = $name
    }
    if ($i + 2 -gt $data.Length) { break }
    $valLen = Read-UInt16BE $data $i; $i += 2
    if ($i + $valLen -gt $data.Length) { $valLen = $data.Length - $i }
    $raw = New-Object byte[] $valLen
    [Array]::Copy($data, $i, $raw, 0, $valLen)
    $i += $valLen
    switch ($tag) {
      0x36 { $langLen = Read-UInt16BE $raw 0; $val = [System.Text.Encoding]::UTF8.GetString($raw, 2 + $langLen, $raw.Length - 2 - $langLen) }
      0x35 { $langLen = Read-UInt16BE $raw 0; $val = [System.Text.Encoding]::UTF8.GetString($raw, 2 + $langLen, $raw.Length - 2 - $langLen) }
      0x21 { $val = if ($raw.Length -eq 4) { Read-UInt32BE $raw 0 } else { 0 } }
      0x23 { $val = if ($raw.Length -eq 4) { Read-UInt32BE $raw 0 } else { 0 } }
      0x22 { $val = if ($raw.Length -ge 1 -and $raw[0] -ne 0) { $true } else { $false } }
      default {
        if ($tag -lt 0x10) { $val = $null } else { $val = [System.Text.Encoding]::UTF8.GetString($raw) }
      }
    }
    if ($lastGroup -eq 0x04 -or $lastGroup -eq 0x02) {
      if (-not $attrs.ContainsKey($name)) { $attrs[$name] = @() }
      $attrs[$name] += $val
    }
  }
  return [ordered]@{ ok = ($status -lt 0x0100); status = $status; attrs = $attrs }
}

function Invoke-IppProbe([string]$PrinterIp, [int]$Port = 631, [int]$TimeoutMs = 2500) {
  foreach ($path in @("/ipp/print", "/ipp", "/")) {
    try {
      $uri = "http://${PrinterIp}:${Port}${path}"
      $req = [System.Net.HttpWebRequest]::Create($uri)
      $req.Method = "POST"
      $req.ContentType = "application/ipp"
      $req.Accept = "application/ipp"
      $req.Timeout = $TimeoutMs
      $req.ReadWriteTimeout = $TimeoutMs
      $req.Proxy = $null
      $req.KeepAlive = $false
      $body = New-GetPrinterAttributesRequest ("ipp://${PrinterIp}:${Port}${path}")
      $req.ContentLength = $body.Length
      $s = $req.GetRequestStream(); $s.Write($body, 0, $body.Length); $s.Close()
      $resp = $req.GetResponse()
      $rs = $resp.GetResponseStream()
      $ms = New-Object System.IO.MemoryStream
      $rs.CopyTo($ms)
      $rs.Close(); $resp.Close()
      $parsed = ConvertFrom-IppResponse $ms.ToArray()
      if (-not $parsed.ok) { continue }
      $mm = ""; if ($parsed.attrs.ContainsKey("printer-make-and-model") -and $parsed.attrs["printer-make-and-model"].Count -gt 0) { $mm = [string]$parsed.attrs["printer-make-and-model"][0] }
      $nm = ""; if ($parsed.attrs.ContainsKey("printer-name") -and $parsed.attrs["printer-name"].Count -gt 0) { $nm = [string]$parsed.attrs["printer-name"][0] }
      $st = ""; if ($parsed.attrs.ContainsKey("printer-state") -and $parsed.attrs["printer-state"].Count -gt 0) { $st = [string]$parsed.attrs["printer-state"][0] }
      $stateText = switch ($st) { "3" { "idle" } "4" { "processing" } "5" { "stopped" } default { $st } }
      $formats = @(); if ($parsed.attrs.ContainsKey("document-format-supported")) { $formats = @($parsed.attrs["document-format-supported"]) }
      return [ordered]@{ ok = $true; path = $path; makeModel = $mm.Trim(); name = $nm.Trim(); state = $stateText; formats = @($formats) }
    } catch { continue }
  }
  return [ordered]@{ ok = $false }
}

function Test-PortOpen([string]$PrinterIp, [int]$PortNumber, [int]$TimeoutMs = 400) {
  $client = New-Object System.Net.Sockets.TcpClient
  try {
    $iar = $client.BeginConnect($PrinterIp, $PortNumber, $null, $null)
    if ($iar.AsyncWaitHandle.WaitOne($TimeoutMs, $false) -and $client.Connected) { return $true }
    return $false
  } catch { return $false } finally { $client.Close() }
}

# ----------------------------------------------------------------------------
# discovery
# ----------------------------------------------------------------------------
function Invoke-Discover([string]$Subnet) {
  $started = Get-Date
  $myIp = Get-LocalIpv4
  if (-not $Subnet) { $Subnet = ($myIp -replace '\.\d+$', '.0') + "/24" }
  if ($Subnet -notmatch '^\d{1,3}(\.\d{1,3}){3}/\d{1,2}$') { throw "subnet ไม่ถูกต้อง: $Subnet (ตัวอย่าง 192.168.1.0/24)" }
  $parts = $Subnet.Split("/")
  $prefix = [int]$parts[1]
  if ($prefix -lt 22) { throw "สแกนได้สูงสุด /22 (1024 ที่อยู่)" }
  $base = $parts[0].Split(".")
  $baseIp = ([int]$base[0] * 16777216) + ([int]$base[1] * 65536) + ([int]$base[2] * 256) + ([int]$base[3])
  $size = [math]::Pow(2, (32 - $prefix))
  $netStart = [int64]($baseIp - ($baseIp % $size))
  $hosts = @()
  for ($n = 1; $n -lt ($size - 1); $n++) {
    $v = $netStart + $n
    $ip = "{0}.{1}.{2}.{3}" -f (($v -shr 24) -band 255), (($v -shr 16) -band 255), (($v -shr 8) -band 255), ($v -band 255)
    if ($ip -ne $myIp) { $hosts += $ip }
  }

  # ยิง TCP connect แบบ async ทั้งหมดพร้อมกัน แล้วค่อยเก็บผล
  $pending = @()
  $open631 = @{}
  $open9100 = @{}
  foreach ($ip in $hosts) {
    foreach ($p in @(631, 9100)) {
      $client = New-Object System.Net.Sockets.TcpClient
      try {
        $iar = $client.BeginConnect($ip, $p, $null, $null)
        $pending += [pscustomobject]@{ ip = $ip; port = $p; client = $client; iar = $iar }
      } catch { $client.Close() }
    }
  }
  Start-Sleep -Milliseconds 1500
  foreach ($item in $pending) {
    $isOpen = $false
    try { $isOpen = $item.client.Connected } catch { }
    try { $item.client.Close() } catch { }
    if ($isOpen) {
      if ($item.port -eq 631) { $open631[$item.ip] = $true } else { $open9100[$item.ip] = $true }
    }
  }

  $found = @()
  foreach ($ip in $hosts) {
    $has631 = $open631.ContainsKey($ip)
    $has9100 = $open9100.ContainsKey($ip)
    if (-not $has631 -and -not $has9100) { continue }
    $item = [ordered]@{
      ip = $ip; port = $(if ($has631) { 631 } else { 9100 }); raw9100 = $has9100; ipp = $false
      makeModel = ""; name = ""; state = ""; formats = @(); sources = @()
    }
    if ($has631) {
      $probe = Invoke-IppProbe $ip 631
      if ($probe.ok) {
        $item.ipp = $true
        $item.makeModel = $probe.makeModel
        $item.name = $probe.name
        $item.state = $probe.state
        $item.formats = @($probe.formats)
        $item.sources += "ipp"
      }
    }
    if ($item.sources.Count -eq 0 -and -not $has9100) { continue }
    $item.sources += "port-scan"
    $found += $item
  }

  $elapsed = [math]::Round(((Get-Date) - $started).TotalSeconds, 2)
  return [ordered]@{ subnet = $Subnet; localIp = $myIp; scanned = $hosts.Count; elapsed = $elapsed; printers = @($found) }
}

# ----------------------------------------------------------------------------
# install
# ----------------------------------------------------------------------------
function Get-Slug([string]$Name) {
  $base = ($Name -replace '[^a-zA-Z0-9]+', '-').Trim('-').ToLower()
  if (-not $base) { $base = "printhub" }
  if ($base.Length -gt 40) { $base = $base.Substring(0, 40) }
  $suffix = ([guid]::NewGuid().ToString("N")).Substring(0, 4)
  return "$base-$suffix"
}

function Resolve-DriverFile([string]$FileName) {
  if (-not $FileName) { return "" }
  $name = [System.IO.Path]::GetFileName($FileName)
  if ($name -ne $FileName) { throw "ชื่อไฟล์ไดรเวอร์ไม่ถูกต้อง" }
  $path = Join-Path $script:DriverDir $name
  if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { throw "ไม่พบไฟล์ไดรเวอร์ในเครื่อง: $name (อัปโหลดเข้าก่อน)" }
  $full = [System.IO.Path]::GetFullPath($path)
  $root = [System.IO.Path]::GetFullPath($script:DriverDir) + [System.IO.Path]::DirectorySeparatorChar
  if (-not $full.StartsWith($root, [System.StringComparison]::OrdinalIgnoreCase)) { throw "path นอก driver store" }
  return $full
}

function Invoke-Install($Spec, [bool]$Dry) {
  $name = Clean-Text ([string]$Spec["name"]) 80 "name"
  if (-not $name) { $name = "PrintHub " + [string]$Spec["ip"] }
  $ip = Validate-Ip ([string]$Spec["ip"])
  $protocol = "ipp"
  if ($Spec["protocol"] -eq "raw") { $protocol = "raw" }
  $driver = "Microsoft IPP Class Driver"
  if ($Spec["driverName"]) { $driver = Clean-Text ([string]$Spec["driverName"]) 120 "driverName" }
  $infFile = [string]$Spec["infFile"]
  $infPath = Resolve-DriverFile $infFile
  $overwrite = [bool]$Spec["overwrite"]

  $steps = @()
  $ok = $false
  $err = ""
  $queue = $name
  $portRaw = "IP_" + ($ip -replace '\.', '_')
  $portIpp = "http://${ip}:631/ipp/print"

  if ($Dry -or $script:IsDryRun) {
    $steps += [ordered]@{ label = "รันสคริปต์ติดตั้งฝั่ง Windows (dry-run)"; status = "planned"; detail = "driver=$driver ip=$ip protocol=$protocol inf=$infPath" }
    return [ordered]@{ ok = $true; dryRun = $true; queue = $name; steps = @($steps); commands = @("Add-PrinterPort / Add-PrinterDriver / Add-Printer สำหรับ $name ($ip)") }
  }

  try {
    $existing = Get-Printer -Name $name -ErrorAction SilentlyContinue
    if ($existing) {
      if (-not $overwrite) { throw "มีเครื่องพิมพ์ชื่อ '$name' อยู่แล้ว (ตั้งชื่ออื่น หรือเปิด overwrite)" }
      Remove-Printer -Name $name -Confirm:$false
      $steps += [ordered]@{ label = "ลบคิวเดิม"; status = "done"; detail = $name }
    }

    if ($infPath -and (Test-Path -LiteralPath $infPath)) {
      $pnp = (& pnputil.exe /add-driver $infPath /install 2>&1 | Out-String).Trim()
      $steps += [ordered]@{ label = "ติดตั้งไดรเวอร์จากไฟล์ .inf (pnputil)"; status = "done"; detail = $pnp }
    }

    $haveDriver = $false
    try {
      $d = Get-PrinterDriver -Name $driver -ErrorAction SilentlyContinue
      if ($d) { $haveDriver = $true }
    } catch { }
    if (-not $haveDriver) {
      try {
        Add-PrinterDriver -Name $driver -ErrorAction Stop
        $haveDriver = $true
        $steps += [ordered]@{ label = "ลงทะเบียนไดรเวอร์"; status = "done"; detail = $driver }
      } catch {
        $steps += [ordered]@{ label = "ลงทะเบียนไดรเวอร์"; status = "warn"; detail = "Add-PrinterDriver ไม่สำเร็จ: " + $_.Exception.Message }
      }
    } else {
      $steps += [ordered]@{ label = "ตรวจไดรเวอร์ในระบบ"; status = "done"; detail = $driver }
    }
    if (-not $haveDriver) { throw "ไม่พบไดรเวอร์ '$driver' ใน DriverStore ของเครื่องนี้ ให้อัปโหลดไฟล์ .inf ของไดรเวอร์ แล้วลองใหม่" }

    $portName = $null
    if ($driver -like "Microsoft IPP Class Driver*") {
      try {
        if (-not (Get-PrinterPort -Name $portIpp -ErrorAction SilentlyContinue)) {
          Add-PrinterPort -Name $portIpp -PrinterHostAddress $ip -ErrorAction Stop
        }
        $portName = $portIpp
        $steps += [ordered]@{ label = "สร้างพอร์ต IPP"; status = "done"; detail = $portIpp }
      } catch {
        $steps += [ordered]@{ label = "สร้างพอร์ต IPP"; status = "warn"; detail = "ไม่สำเร็จ: " + $_.Exception.Message + " → ใช้ RAW 9100 แทน" }
      }
    }
    if (-not $portName) {
      if (-not (Get-PrinterPort -Name $portRaw -ErrorAction SilentlyContinue)) {
        Add-PrinterPort -Name $portRaw -PrinterHostAddress $ip -PortNumber 9100 -ErrorAction Stop
        $steps += [ordered]@{ label = "สร้างพอร์ต TCP/IP (RAW 9100)"; status = "done"; detail = $portRaw }
      } else {
        $steps += [ordered]@{ label = "พอร์ต TCP/IP มีอยู่แล้ว"; status = "done"; detail = $portRaw }
      }
      $portName = $portRaw
    }

    Add-Printer -Name $name -DriverName $driver -PortName $portName -ErrorAction Stop
    $steps += [ordered]@{ label = "สร้างคิวพิมพ์"; status = "done"; detail = "$name → $portName" }

    $verify = Get-Printer -Name $name -ErrorAction SilentlyContinue
    if ($verify) {
      $ok = $true
      $steps += [ordered]@{ label = "ตรวจสอบคิวที่ติดตั้ง"; status = "done"; detail = "$($verify.Name) | $($verify.DriverName) | $($verify.PortName)" }
    } else {
      $steps += [ordered]@{ label = "ตรวจสอบคิวที่ติดตั้ง"; status = "warn"; detail = "ไม่พบคิวหลังสร้าง" }
    }
  } catch {
    $err = $_.Exception.Message
    $steps += [ordered]@{ label = "ติดตั้งไม่สำเร็จ"; status = "error"; detail = $err }
  }

  $mode = "Dry-Run"
  if (-not ($Dry -or $script:IsDryRun)) { $mode = "One-Click (Windows Agent)" }
  Add-LogEntry ([ordered]@{
      printer = "$name [$ip]"
      os      = (Get-SystemInfo)["osLabel"]
      conn    = $ip
      mode    = $mode
      status  = $(if ($ok) { "สำเร็จ" } else { "ไม่สำเร็จ" })
      detail  = $err
      queue   = $queue
      steps   = @($steps)
    })
  return [ordered]@{ ok = $ok; queue = $queue; steps = @($steps); error = $err }
}

function Invoke-TestPrint([string]$Queue) {
  $q = Clean-Text $Queue 80 "queue"
  if (-not $q) { throw "ต้องระบุชื่อคิว" }
  if ($script:IsDryRun) { return [ordered]@{ ok = $true; dryRun = $true; detail = "จะทดสอบพิมพ์ที่คิว $q" } }
  try {
    $p = Get-Printer -Name $q -ErrorAction Stop
    $null = $p
    return [ordered]@{ ok = $true; detail = "พบคิว $q — สั่งพิมพ์หน้าทดสอบจาก Windows: เปิด Printers & scanners > $q > Print test page" }
  } catch {
    return [ordered]@{ ok = $false; detail = "ไม่พบคิว $q" }
  }
}

function Save-DriverFile([string]$FileName, [string]$ContentBase64) {
  $name = [System.IO.Path]::GetFileName($FileName)
  if (-not $name -or $name -ne $FileName) { throw "ชื่อไฟล์ไม่ถูกต้อง" }
  if ($name -notmatch '^[\w.\- ()\+]{1,120}$') { throw "ชื่อไฟล์มีอักขระที่ไม่อนุญาต" }
  if ($name -notmatch '\.(inf|ppd|zip|tar\.gz|tgz|exe|msi|pkg|dmg)$') { throw "รองรับเฉพาะ .inf .ppd .zip .exe .msi .pkg .dmg .tar.gz" }
  $bytes = [Convert]::FromBase64String($ContentBase64)
  if ($bytes.Length -gt $script:MaxUpload) { throw "ไฟล์ใหญ่เกิน 64 MB" }
  $path = Join-Path $script:DriverDir $name
  [System.IO.File]::WriteAllBytes($path, $bytes)
  $sha = (Get-FileHash -Path $path -Algorithm SHA256).Hash.ToLower()
  return [ordered]@{ ok = $true; file = $name; size = $bytes.Length; sha256 = $sha; path = $path }
}

function Get-DriverFiles {
  $items = @()
  if (Test-Path $script:DriverDir) {
    Get-ChildItem -Path $script:DriverDir -File | Sort-Object Name | ForEach-Object {
      $kind = "package"
      if ($_.Extension -ieq ".ppd") { $kind = "ppd" } elseif ($_.Extension -ieq ".inf") { $kind = "inf" }
      $items += [ordered]@{ file = $_.Name; size = $_.Length; kind = $kind }
    }
  }
  return $items
}

# ----------------------------------------------------------------------------
# web ui proxy: เสิร์ฟหน้าเว็บจาก GitHub Pages ที่ http://127.0.0.1:45800/ (same-origin)
# ----------------------------------------------------------------------------
function Get-WebFile([string]$path) {
  $routes = @{
    "/"                        = @("index.html", "text/html; charset=utf-8", 300)
    "/index.html"              = @("index.html", "text/html; charset=utf-8", 300)
    "/catalog/printers.json"   = @("catalog/printers.json", "application/json; charset=utf-8", 120)
    "/agent/PrintHubAgent.ps1" = @("agent/PrintHubAgent.ps1", "text/plain; charset=utf-8", 600)
    "/assets/app.css"          = @("assets/app.css", "text/css; charset=utf-8", 600)
  }
  if (-not $routes.ContainsKey($path)) { return $null }
  $rel, $ctype, $ttl = $routes[$path]
  $cached = $script:WebCache[$path]
  if ($cached -and ((Get-Date) - $cached.time).TotalSeconds -lt $ttl) {
    return [pscustomobject]@{ bytes = $cached.bytes; type = $cached.type }
  }
  foreach ($upstream in $script:WebUpstreams) {
    try {
      $resp = Invoke-WebRequest -Uri ($upstream + $rel) -UseBasicParsing -TimeoutSec 10
      $bytes = $resp.RawContentStream.ToArray()
      $script:WebCache[$path] = @{ bytes = $bytes; type = $ctype; time = (Get-Date) }
      return [pscustomobject]@{ bytes = $bytes; type = $ctype }
    } catch { continue }
  }
  if ($cached) { return [pscustomobject]@{ bytes = $cached.bytes; type = $cached.type } }
  return $null
}

# ----------------------------------------------------------------------------
# HTTP (TcpListener — ไม่ต้องมีสิทธิ์จอง URL เหมือน HttpListener)
# ----------------------------------------------------------------------------
function Get-HeaderValue($headers, [string]$key) {
  foreach ($k in $headers.Keys) { if ($k.ToLower() -eq $key.ToLower()) { return $headers[$k] } }
  return $null
}

function Test-OriginAllowed([string]$origin) {
  if (-not $origin) { return $true }
  foreach ($o in $AllowedOrigin) { if ($origin -eq $o) { return $true } }
  if ($origin -like "http://localhost:*" -or $origin -like "http://127.0.0.1:*") { return $true }
  return $false
}

function Send-HttpResponse($stream, [int]$status, [string]$jsonBody, $requestHeaders, [byte[]]$rawBody = $null, [string]$contentType = "application/json; charset=utf-8") {
  $reason = switch ($status) { 200 { "OK" } 204 { "No Content" } 400 { "Bad Request" } 401 { "Unauthorized" } 403 { "Forbidden" } 404 { "Not Found" } default { "Error" } }
  if ($null -ne $rawBody) { $bodyBytes = $rawBody } else { $bodyBytes = [System.Text.Encoding]::UTF8.GetBytes($jsonBody) }
  $sb = New-Object System.Text.StringBuilder
  [void]$sb.Append("HTTP/1.1 $status $reason`r`n")
  [void]$sb.Append("Content-Type: $contentType`r`n")
  [void]$sb.Append("Content-Length: $($bodyBytes.Length)`r`n")
  [void]$sb.Append("Cache-Control: no-store`r`n")
  [void]$sb.Append("Connection: close`r`n")
  $origin = Get-HeaderValue $requestHeaders "origin"
  if ($origin -and (Test-OriginAllowed $origin)) {
    [void]$sb.Append("Access-Control-Allow-Origin: $origin`r`n")
    [void]$sb.Append("Vary: Origin`r`n")
    [void]$sb.Append("Access-Control-Allow-Methods: GET,POST,OPTIONS`r`n")
    [void]$sb.Append("Access-Control-Allow-Headers: Content-Type, X-PrintHub-Token`r`n")
    [void]$sb.Append("Access-Control-Max-Age: 600`r`n")
    $pna = Get-HeaderValue $requestHeaders "access-control-request-private-network"
    if ($pna -eq "true") { [void]$sb.Append("Access-Control-Allow-Private-Network: true`r`n") }
  }
  [void]$sb.Append("`r`n")
  $headBytes = [System.Text.Encoding]::ASCII.GetBytes($sb.ToString())
  $stream.Write($headBytes, 0, $headBytes.Length)
  if ($status -ne 204) { $stream.Write($bodyBytes, 0, $bodyBytes.Length) }
  $stream.Flush()
}

function Read-HttpRequest($stream) {
  $buffer = New-Object System.IO.MemoryStream
  $chunk = New-Object byte[] 8192
  $headerEnd = -1
  while ($headerEnd -lt 0) {
    $read = $stream.Read($chunk, 0, $chunk.Length)
    if ($read -le 0) { break }
    $buffer.Write($chunk, 0, $read)
    $text = [System.Text.Encoding]::ASCII.GetString($buffer.ToArray())
    $headerEnd = $text.IndexOf("`r`n`r`n")
    if ($buffer.Length -gt 1MB) { break }
  }
  if ($headerEnd -lt 0) { return $null }
  $allBytes = $buffer.ToArray()
  $headerText = [System.Text.Encoding]::ASCII.GetString($allBytes, 0, $headerEnd)
  $lines = $headerText -split "`r`n"
  $requestLine = $lines[0] -split " "
  $headers = @{}
  for ($i = 1; $i -lt $lines.Length; $i++) {
    $idx = $lines[$i].IndexOf(":")
    if ($idx -gt 0) { $headers[$lines[$i].Substring(0, $idx).Trim()] = $lines[$i].Substring($idx + 1).Trim() }
  }
  $contentLength = 0
  $cl = Get-HeaderValue $headers "content-length"
  if ($cl) { $contentLength = [int]$cl }
  $bodyStart = $headerEnd + 4
  $bodyBytes = New-Object System.Collections.Generic.List[byte]
  $already = $allBytes.Length - $bodyStart
  if ($already -gt 0) { $bodyBytes.AddRange([byte[]]$allBytes[$bodyStart..($allBytes.Length - 1)]) }
  while ($bodyBytes.Count -lt $contentLength) {
    $read = $stream.Read($chunk, 0, [Math]::Min($chunk.Length, $contentLength - $bodyBytes.Count))
    if ($read -le 0) { break }
    $bodyBytes.AddRange([byte[]]$chunk[0..($read - 1)])
  }
  $bodyText = ""
  if ($bodyBytes.Count -gt 0) { $bodyText = [System.Text.Encoding]::UTF8.GetString($bodyBytes.ToArray(), 0, [Math]::Min($bodyBytes.Count, $contentLength)) }
  return [pscustomobject]@{
    method  = $requestLine[0]
    path    = ($requestLine[1] -split '\?')[0]
    headers = $headers
    body    = $bodyText
  }
}

function Handle-Request($request) {
  $method = $request.method
  $path = $request.path
  $headers = $request.headers
  $origin = Get-HeaderValue $headers "origin"

  if ($method -eq "OPTIONS") {
    return [pscustomobject]@{ status = 204; body = "" }
  }
  if (-not (Test-OriginAllowed $origin)) {
    return [pscustomobject]@{ status = 403; body = (ConvertTo-JsonSafe @{ ok = $false; error = "origin นี้ไม่ได้รับอนุญาต (ดู -AllowedOrigin)" }) }
  }
  if ($Token) {
    $provided = Get-HeaderValue $headers "x-printhub-token"
    if ($provided -ne $Token) {
      return [pscustomobject]@{ status = 401; body = (ConvertTo-JsonSafe @{ ok = $false; error = "ต้องมี X-PrintHub-Token" }) }
    }
  }

  $payload = @{}
  if ($request.body) {
    try { $payload = ConvertTo-Hashtable ($request.body | ConvertFrom-Json) } catch { return [pscustomobject]@{ status = 400; body = (ConvertTo-JsonSafe @{ ok = $false; error = "JSON ไม่ถูกต้อง" }) } }
  }

  try {
    switch ($path) {
      "/health" {
        $si = Get-SystemInfo
        return [pscustomobject]@{ status = 200; body = (ConvertTo-JsonSafe ([ordered]@{ ok = $true; agent = "printhub"; version = $script:AgentVersion; dryRun = $script:IsDryRun; os = $si["os"]; osLabel = $si["osLabel"]; pid = $PID })) }
      }
      "/api/system" {
        return [pscustomobject]@{ status = 200; body = (ConvertTo-JsonSafe ([ordered]@{ ok = $true; system = (Get-SystemInfo) })) }
      }
      "/api/printers" {
        return [pscustomobject]@{ status = 200; body = (ConvertTo-JsonSafe ([ordered]@{ ok = $true; printers = @(Get-InstalledPrinters) })) }
      }
      "/api/drivers" {
        return [pscustomobject]@{ status = 200; body = (ConvertTo-JsonSafe ([ordered]@{ ok = $true; drivers = @(Get-DriverFiles) })) }
      }
      "/api/logs" {
        return [pscustomobject]@{ status = 200; body = (ConvertTo-JsonSafe ([ordered]@{ ok = $true; logs = @(Read-Logs) })) }
      }
    }

    if ($method -ne "POST") {
      $web = Get-WebFile $path
      if ($null -ne $web) {
        return [pscustomobject]@{ status = 200; body = ""; raw = $web.bytes; contentType = $web.type }
      }
      return [pscustomobject]@{ status = 404; body = (ConvertTo-JsonSafe @{ ok = $false; error = "ไม่พบ endpoint" }) }
    }

    switch ($path) {
      "/api/discover" {
        $subnet = $null
        if ($payload["subnet"]) { $subnet = [string]$payload["subnet"] }
        $res = Invoke-Discover $subnet
        $out = [ordered]@{ ok = $true; subnet = $res.subnet; localIp = $res.localIp; scanned = $res.scanned; elapsed = $res.elapsed; printers = @($res.printers) }
        return [pscustomobject]@{ status = 200; body = (ConvertTo-JsonSafe $out) }
      }
      "/api/install" {
        $spec = $payload
        if ($payload["spec"]) { $spec = ConvertTo-Hashtable $payload["spec"] }
        $dry = $false
        if ($payload["dryRun"]) { $dry = [bool]$payload["dryRun"] }
        $res = Invoke-Install $spec $dry
        return [pscustomobject]@{ status = 200; body = (ConvertTo-JsonSafe ([ordered]@{ ok = $true; result = $res })) }
      }
      "/api/test-print" {
        $res = Invoke-TestPrint ([string]$payload["queue"])
        return [pscustomobject]@{ status = 200; body = (ConvertTo-JsonSafe ([ordered]@{ ok = $true; result = $res })) }
      }
      "/api/drivers/upload" {
        try { $res = Save-DriverFile ([string]$payload["filename"]) ([string]$payload["contentBase64"]) }
        catch { return [pscustomobject]@{ status = 400; body = (ConvertTo-JsonSafe @{ ok = $false; error = $_.Exception.Message }) } }
        return [pscustomobject]@{ status = 200; body = (ConvertTo-JsonSafe $res) }
      }
      "/api/logs/clear" {
        Write-Logs @()
        return [pscustomobject]@{ status = 200; body = (ConvertTo-JsonSafe @{ ok = $true }) }
      }
      default {
        return [pscustomobject]@{ status = 404; body = (ConvertTo-JsonSafe @{ ok = $false; error = "ไม่พบ endpoint" }) }
      }
    }
  } catch {
    return [pscustomobject]@{ status = 400; body = (ConvertTo-JsonSafe @{ ok = $false; error = $_.Exception.Message }) }
  }
}

# ----------------------------------------------------------------------------
# main loop
# ----------------------------------------------------------------------------
if ($SelfTest) {
  # ตรวจ IPP encoder/decoder เทียบกับ fixture ชุดเดียวกับ tests/test_agent.py (ฝั่ง Python)
  $pass = $true
  $expectedReq = "0200000b0000000101470012617474726962757465732d6368617273657400057574662d3848001b617474726962757465732d6e61747572616c2d6c616e67756167650002656e45000b7072696e7465722d75726900206970703a2f2f3139322e3136382e312e35303a3633312f6970702f7072696e744400147265717565737465642d6174747269627574657300167072696e7465722d6d616b652d616e642d6d6f64656c4400147265717565737465642d61747472696275746573000c7072696e7465722d6e616d654400147265717565737465642d61747472696275746573000d7072696e7465722d73746174654400147265717565737465642d617474726962757465730019646f63756d656e742d666f726d61742d737570706f7274656403"
  $actualReq = -join ((New-GetPrinterAttributesRequest "ipp://192.168.1.50:631/ipp/print") | ForEach-Object { $_.ToString("x2") })
  if ($actualReq -ne $expectedReq) {
    Write-Host "FAIL  IPP request bytes ไม่ตรงกับ fixture"
    Write-Host "  expected: $($expectedReq.Length / 2) bytes"
    Write-Host "  actual  : $($actualReq.Length / 2) bytes"
    $pass = $false
  } else {
    Write-Host "PASS  IPP Get-Printer-Attributes request ตรงกับ fixture ($($actualReq.Length / 2) bytes)"
  }
  $parsed = ConvertFrom-IppResponse ([Convert]::FromBase64String("AgAAAAAAAAEBRwASYXR0cmlidXRlcy1jaGFyc2V0AAV1dGYtOEgAG2F0dHJpYnV0ZXMtbmF0dXJhbC1sYW5ndWFnZQACZW4EQQAWcHJpbnRlci1tYWtlLWFuZC1tb2RlbAAWSFAgTGFzZXJKZXQgUHJvIE00MDRkbkIADHByaW50ZXItbmFtZQAFSFA0MDQjAA1wcmludGVyLXN0YXRlAAQAAAADIgAZcHJpbnRlci1pcy1hY2NlcHRpbmctam9icwABAUkAGWRvY3VtZW50LWZvcm1hdC1zdXBwb3J0ZWQAD2FwcGxpY2F0aW9uL3BkZkkAGWRvY3VtZW50LWZvcm1hdC1zdXBwb3J0ZWQAEGltYWdlL3B3Zy1yYXN0ZXJEABZpcHAtdmVyc2lvbnMtc3VwcG9ydGVkAAMyLjAD"))
  $mm = [string]$parsed.attrs["printer-make-and-model"][0]
  if (-not $parsed.ok -or $mm -ne "HP LaserJet Pro M404dn") { Write-Host "FAIL  parse printer-make-and-model ได้: '$mm'"; $pass = $false }
  else { Write-Host "PASS  parse printer-make-and-model = '$mm'" }
  $nm = [string]$parsed.attrs["printer-name"][0]
  if ($nm -ne "HP404") { Write-Host "FAIL  parse printer-name = '$nm'"; $pass = $false } else { Write-Host "PASS  parse printer-name = '$nm'" }
  $formats = @($parsed.attrs["document-format-supported"])
  if ($formats.Count -ne 2 -or $formats[0] -ne "application/pdf") { Write-Host "FAIL  document-format-supported = $($formats -join ',')"; $pass = $false }
  else { Write-Host "PASS  document-format-supported = $($formats -join ', ')" }
  $st = $parsed.attrs["printer-state"][0]
  if ([int]$st -ne 3) { Write-Host "FAIL  printer-state = $st"; $pass = $false } else { Write-Host "PASS  printer-state = 3 (idle)" }
  $bad = ConvertFrom-IppResponse ([Convert]::FromBase64String("AgAEBQAAAAED"))
  if ($bad.ok) { Write-Host "FAIL  ควรตรวจ status error ได้"; $pass = $false } else { Write-Host "PASS  ตรวจ IPP error status (0x0405) ได้" }
  if ($pass) { Write-Host "SELFTEST OK"; exit 0 } else { Write-Host "SELFTEST FAILED"; exit 1 }
}

$si = Get-SystemInfo
Write-Host "PrintHub Local Agent v$script:AgentVersion — $($si['osLabel']) ($($si['arch']))"
Write-Host "  listening : http://127.0.0.1:$Port"
Write-Host "  dry-run   : $(if ($script:IsDryRun) { 'ON (ไม่แก้ระบบ)' } else { 'OFF (ติดตั้งจริง — ต้องรัน PowerShell แบบ Administrator)' })"
Write-Host "  origins   : $($AllowedOrigin -join ', ')"
Write-Host "  driver dir: $script:DriverDir"

$listener = New-Object System.Net.Sockets.TcpListener([System.Net.IPAddress]::Loopback, $Port)
# backlog 256: กัน connection ถูก reset ถ้ามีหลาย request เข้ามาพร้อมกัน (ค่าดีฟอลต์ของ OS เล็ก)
$listener.Start(256)
try {
  while ($true) {
    $client = $listener.AcceptTcpClient()
    try {
      $client.ReceiveTimeout = 10000
      $client.SendTimeout = 10000
      $stream = $client.GetStream()
      $request = Read-HttpRequest $stream
      if ($null -ne $request) {
        $response = Handle-Request $request
        $raw = $null; $ctype = "application/json; charset=utf-8"
        if ($response.PSObject.Properties.Name -contains "raw" -and $null -ne $response.raw) { $raw = $response.raw; $ctype = $response.contentType }
        Send-HttpResponse $stream $response.status $response.body $request.headers $raw $ctype
      }
    } catch {
      # ไม่ให้ request เดียวทำให้ agent ดับ
      Write-Host ("request error: " + $_.Exception.Message)
    } finally {
      $client.Close()
    }
  }
} finally {
  $listener.Stop()
}