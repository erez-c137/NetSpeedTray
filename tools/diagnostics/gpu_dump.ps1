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
$gpus = (Get-CimInstance Win32_VideoController -ErrorAction SilentlyContinue | ForEach-Object { $_.Name }) -join ' + '

Write-Host "GPU(s): $gpus"
Write-Host "Hardware-accelerated GPU scheduling: $hags"
Write-Host 'Sampling for 30 seconds - keep FurMark (or your game) running...'

$rows = [System.Collections.Generic.List[string]]::new()
$rows.Add('time,seconds,hags,source,adapter,engine,engtype,utilization,pstate,clock_mhz')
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
            $key = "$($Matches[1]),$($Matches[2]),$($Matches[3])"
            $engines[$key] = [double]$engines[$key] + [double]$s.UtilizationPercentage
        }
    }
    if ($engines.Count -eq 0) { $empty++ }
    foreach ($key in $engines.Keys) {
        $rows.Add("$t,$secs,$hags,windows,$key," + [string]::Format($inv, '{0:F1}', $engines[$key]) + ',,')
    }

    if ($smi) {
        $lines = & $smi --query-gpu=pci.bus_id,utilization.gpu,pstate,clocks.gr --format=csv,noheader,nounits 2>$null
        foreach ($line in $lines) {
            $f = $line -split ',\s*'
            if ($f.Count -ge 4) { $rows.Add("$t,$secs,$hags,nvidia-smi,$($f[0]),,,$($f[1]),$($f[2]),$($f[3])") }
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
