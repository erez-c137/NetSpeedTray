<#
NetSpeedTray GPU diagnostic - read-only. https://github.com/erez-c137/NetSpeedTray/discussions/638

Takes 30 one-second samples of every GPU engine Windows reports (the same counters Task Manager uses),
plus NVIDIA's own utilization from nvidia-smi on NVIDIA GPUs, and saves them to gpu_dump.csv next to
this file. Works on any Windows display language. It changes nothing on your PC.

How to run: start FurMark (or a game), then right-click this file -> "Run with PowerShell".
(Or in PowerShell: powershell -ExecutionPolicy Bypass -File .\gpu_dump.ps1)
#>

$inv = [System.Globalization.CultureInfo]::InvariantCulture
$dir = if ($PSScriptRoot) { $PSScriptRoot } else { $PWD.Path }
$out = Join-Path $dir 'gpu_dump.csv'

$hagsValue = (Get-ItemProperty 'HKLM:\SYSTEM\CurrentControlSet\Control\GraphicsDrivers' -Name HwSchMode -ErrorAction SilentlyContinue).HwSchMode
$hags = switch ($hagsValue) { 2 { 'on' } 1 { 'off' } default { 'default' } }
$smi = (Get-Command nvidia-smi.exe -ErrorAction SilentlyContinue).Source
if (-not $smi) {
    $nvsmi = Join-Path $env:ProgramFiles 'NVIDIA Corporation\NVSMI\nvidia-smi.exe'
    if (Test-Path $nvsmi) { $smi = $nvsmi }
}
$gpus = (Get-CimInstance Win32_VideoController -ErrorAction SilentlyContinue | ForEach-Object { $_.Name }) -join ' + '

# Adapter LUID -> GPU name (read-only), so each row says which GPU it is on a laptop with two.
$names = @{}
Get-ChildItem 'HKLM:\SOFTWARE\Microsoft\DirectX' -ErrorAction SilentlyContinue | ForEach-Object {
    $p = Get-ItemProperty $_.PSPath -ErrorAction SilentlyContinue
    if ($p.AdapterLuid -and $p.Description) {
        $luid = [uint64]$p.AdapterLuid
        $key = '0x{0:X8}_0x{1:X8}' -f ($luid -shr 32), ($luid -band 0xFFFFFFFF)
        $names[$key] = ($p.Description -replace ',', ' ')
    }
}

Write-Host "GPU(s): $gpus"
Write-Host "Hardware-accelerated GPU scheduling: $hags"
Write-Host 'Sampling for 30 seconds - keep FurMark (or your game) running...'

$rows = [System.Collections.Generic.List[string]]::new()
$rows.Add('time,seconds,hags,source,adapter,gpu_name,engine,engtype,utilization,pstate,clock_mhz')
# Formatted perf counters need a previous sample: read once and discard.
$null = Get-CimInstance Win32_PerfFormattedData_GPUPerformanceCounters_GPUEngine -ErrorAction SilentlyContinue
$start = Get-Date
$empty = 0

for ($i = 1; $i -le 30; $i++) {
    # Pace to whole seconds from the start, so samples don't drift.
    $wait = ($start.AddSeconds($i) - (Get-Date)).TotalMilliseconds
    if ($wait -gt 0) { Start-Sleep -Milliseconds ([int]$wait) }
    $now = Get-Date
    $t = $now.ToString('HH:mm:ss', $inv)
    $secs = [string]::Format($inv, '{0:F1}', ($now - $start).TotalSeconds)

    # Each instance is one process on one engine; an engine's load is the sum over its processes.
    $engines = @{}
    $samples = Get-CimInstance Win32_PerfFormattedData_GPUPerformanceCounters_GPUEngine -ErrorAction SilentlyContinue
    foreach ($s in $samples) {
        if ($s.Name -match 'luid_(0x[0-9a-fA-F]+_0x[0-9a-fA-F]+)_phys_\d+_eng_(\d+)_engtype_([^,]*)$') {
            $luid = $Matches[1].ToUpper() -replace '^0X', '0x' -replace '_0X', '_0x'
            $key = "$luid,$($names[$luid]),$($Matches[2]),$($Matches[3])"
            $engines[$key] = [double]$engines[$key] + [double]$s.UtilizationPercentage
        }
    }
    if ($engines.Count -eq 0) { $empty++ }
    foreach ($key in ($engines.Keys | Sort-Object)) {
        $rows.Add("$t,$secs,$hags,windows,$key," + [string]::Format($inv, '{0:F1}', $engines[$key]) + ',,')
    }

    if ($smi) {
        $lines = & $smi --query-gpu=pci.bus_id,utilization.gpu,pstate,clocks.gr,name --format=csv,noheader,nounits 2>$null
        foreach ($line in $lines) {
            $f = $line -split ',\s*'
            if ($f.Count -ge 5) {
                $name = ($f[4..($f.Count - 1)] -join ' ')
                $rows.Add("$t,$secs,$hags,nvidia-smi,$($f[0]),$name,,,$($f[1]),$($f[2]),$($f[3])")
            }
        }
    }
    Write-Host -NoNewline '.'
}

[System.IO.File]::WriteAllLines($out, $rows, [System.Text.UTF8Encoding]::new($false))
Write-Host ''
if ($empty -gt 0) {
    Write-Host "Warning: Windows reported no GPU engine data in $empty of 30 samples." -ForegroundColor Yellow
}
Write-Host "Saved: $out"
Write-Host 'Please attach that file to the discussion. Thank you!'
# Keep the window open when started with "Run with PowerShell" (no-op when it can't prompt).
try { Read-Host 'Press Enter to close' | Out-Null } catch { }
