# check-my-pc.ps1 - prints the PC details needed to pick a Qwen4 setup path.
# Read-only: it changes nothing, downloads nothing and sends nothing anywhere.
# Run:  powershell -NoProfile -ExecutionPolicy Bypass -File .\check-my-pc.ps1
# Then copy the output into your AI chat.

$ErrorActionPreference = 'SilentlyContinue'
"=== Qwen4 setup: PC check ==="

# Graphics cards (VRAM from the driver registry; Win32_VideoController caps at 4 GB)
$keys = Get-ChildItem 'HKLM:\SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}' |
  Where-Object { $_.PSChildName -match '^\d{4}$' }
$present = @(Get-CimInstance Win32_VideoController | ForEach-Object { $_.Name })
$seen = @{}
foreach ($k in $keys) {
  $p = Get-ItemProperty $k.PSPath
  if (-not $p.DriverDesc -or $present -notcontains $p.DriverDesc -or $seen[$p.DriverDesc]) { continue }
  if ($p.DriverDesc -match 'Basic Display|Virtual|Remote') { continue }
  $seen[$p.DriverDesc] = $true
  $bytes = $p.'HardwareInformation.qwMemorySize'
  if (-not $bytes) { $bytes = $p.'HardwareInformation.MemorySize' }
  if ($bytes -is [byte[]]) { $bytes = [BitConverter]::ToUInt32($bytes, 0) }
  $gb = if ($bytes) { [math]::Round([double]$bytes / 1GB, 1) } else { '?' }
  "GPU:  $($p.DriverDesc)  |  VRAM: $gb GB"
}

# NVIDIA details (compute capability tells whether Basalt can run: it needs 12.x)
if (Get-Command nvidia-smi -ErrorAction SilentlyContinue) {
  $q = nvidia-smi --query-gpu=name,memory.total,driver_version,compute_cap --format=csv,noheader
  foreach ($line in $q) { "NVIDIA: $line  (name, VRAM, driver, compute capability)" }
  $cuda = (nvidia-smi | Select-String 'CUDA Version:\s*([\d.]+)').Matches.Groups[1].Value
  if ($cuda) { "NVIDIA driver supports CUDA: $cuda" }
} else {
  "NVIDIA: none found (nvidia-smi not available)"
}

# RAM
$os = Get-CimInstance Win32_OperatingSystem
"RAM:  $([math]::Round($os.TotalVisibleMemorySize / 1MB, 1)) GB total, $([math]::Round($os.FreePhysicalMemory / 1MB, 1)) GB free now"

# CPU
$cpu = Get-CimInstance Win32_Processor | Select-Object -First 1
"CPU:  $($cpu.Name.Trim())  |  $($cpu.NumberOfCores) physical cores, $($cpu.NumberOfLogicalProcessors) threads"

# Disks
$media = @{}
Get-PhysicalDisk | ForEach-Object { $media[[string]$_.DeviceId] = $_.MediaType }
Get-Volume | Where-Object { $_.DriveLetter -and $_.DriveType -eq 'Fixed' } | ForEach-Object {
  $type = '?'
  $part = Get-Partition -DriveLetter $_.DriveLetter
  if ($part) { $type = $media[[string]$part.DiskNumber] }
  "Disk: $($_.DriveLetter):  $([math]::Round($_.SizeRemaining / 1GB)) GB free of $([math]::Round($_.Size / 1GB)) GB  ($type)"
}

# Windows
"OS:   $($os.Caption) $($os.Version)"
"=== Copy everything above into your AI chat ==="
