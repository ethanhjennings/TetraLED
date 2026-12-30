<#
.SYNOPSIS
    Headlessly renders one or more xLights 2026+ (.xsq) sequences to .fseq without opening the GUI,
    with optional FSEQ hashing and atomic SCP upload to a TetraLED Raspberry Pi.

.DESCRIPTION
    Uses xLights' built-in headless CLI renderer (`xLights.exe --headless -s <ShowDir> <seq.xsq> ...`),
    which produces bit-identical .fseq output to GUI Batch Render in seconds and can run safely even
    while the xLights desktop app is open.

.EXAMPLE
    # Render a single sequence in Documents\xLights:
    powershell -ExecutionPolicy Bypass -File tools\render_xlights.ps1 -Sequence "MyShow.xsq"

.EXAMPLE
    # Render all sequences whose .xsq is newer than their .fseq:
    powershell -ExecutionPolicy Bypass -File tools\render_xlights.ps1 -ChangedOnly

.EXAMPLE
    # Render and push directly to TetraManager on a Raspberry Pi:
    powershell -ExecutionPolicy Bypass -File tools\render_xlights.ps1 -Sequence "MyShow.xsq" -PushToPi -PiHost "pi@192.168.0.53"
#>
[CmdletBinding()]
param(
    [string[]]$Sequence = @(),
    [string]$ShowDir = (Join-Path ([Environment]::GetFolderPath("MyDocuments")) "xLights"),
    [string]$XLightsExe = "",
    [switch]$All,
    [switch]$ChangedOnly,
    [switch]$Hash,
    [switch]$PushToPi,
    [string]$PiHost = $env:TETRALED_PI_HOST,
    [string]$RemoteFseqDir = "/home/pi/TetraLED/tetramanager/data/fseq",
    [string]$RemoteFseqName = ""
)

$ErrorActionPreference = "Stop"

# 1. Locate xLights.exe
if (-not $XLightsExe) {
    $candidates = @(
        "C:\Program Files\xLights\xLights.exe",
        "C:\Program Files (x86)\xLights\xLights.exe"
    )
    foreach ($cand in $candidates) {
        if (Test-Path -LiteralPath $cand) {
            $XLightsExe = $cand
            break
        }
    }
}
if (-not $XLightsExe -or -not (Test-Path -LiteralPath $XLightsExe)) {
    throw "Could not find xLights.exe. Pass -XLightsExe <path>."
}
if (-not (Test-Path -LiteralPath $ShowDir)) {
    throw "Show directory not found: $ShowDir"
}
$ShowDir = (Resolve-Path -LiteralPath $ShowDir).Path

# 2. Resolve target .xsq files
$targets = New-Object System.Collections.Generic.List[string]
if ($All -or $ChangedOnly) {
    $xsqs = Get-ChildItem -LiteralPath $ShowDir -Filter "*.xsq" -File | Sort-Object Name
    foreach ($f in $xsqs) {
        if ($ChangedOnly) {
            $fseqPath = [System.IO.Path]::ChangeExtension($f.FullName, ".fseq")
            if ((Test-Path -LiteralPath $fseqPath) -and ((Get-Item -LiteralPath $fseqPath).LastWriteTimeUtc -ge $f.LastWriteTimeUtc)) {
                continue
            }
        }
        $targets.Add($f.FullName)
    }
} else {
    foreach ($s in $Sequence) {
        if (-not $s) { continue }
        $full = if ([System.IO.Path]::IsPathRooted($s)) { $s } else { Join-Path $ShowDir $s }
        if (-not (Test-Path -LiteralPath $full)) {
            throw "Sequence file not found: $full"
        }
        $targets.Add((Resolve-Path -LiteralPath $full).Path)
    }
}

if ($targets.Count -eq 0) {
    if ($ChangedOnly) {
        Write-Host "All .fseq files in '$ShowDir' are already up to date." -ForegroundColor Green
        exit 0
    }
    throw "No sequences specified. Use -Sequence <file.xsq>, -ChangedOnly, or -All."
}

# PowerShell 5.1 compatibility helper
function Coalesce-Str($val) { if ($null -eq $val) { "" } else { [string]$val } }

Write-Host "Rendering $($targets.Count) sequence(s) headlessly via xLights..." -ForegroundColor Cyan
$tmpOut = [System.IO.Path]::GetTempFileName()
$tmpErr = [System.IO.Path]::GetTempFileName()
try {
    $argList = New-Object System.Collections.Generic.List[string]
    $argList.Add("--headless")
    $argList.Add("-s")
    $argList.Add($ShowDir)
    foreach ($t in $targets) {
        $argList.Add($t)
    }

    $quotedArgs = @($argList | ForEach-Object {
        if ($_ -match '[\s"()]') { '"' + ($_ -replace '"', '\"') + '"' } else { $_ }
    })

    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    $proc = Start-Process -FilePath $XLightsExe `
        -ArgumentList $quotedArgs `
        -Wait -PassThru -NoNewWindow `
        -RedirectStandardOutput $tmpOut `
        -RedirectStandardError $tmpErr
    $sw.Stop()

    $outTxt = Coalesce-Str (Get-Content -Raw $tmpOut -ErrorAction SilentlyContinue)
    $errTxt = Coalesce-Str (Get-Content -Raw $tmpErr -ErrorAction SilentlyContinue)

    if ($outTxt.Trim()) { Write-Host $outTxt.Trim() }
    if ($errTxt.Trim()) { Write-Host $errTxt.Trim() -ForegroundColor Yellow }

    if ($proc.ExitCode -ne 0) {
        throw "xLights --headless exited with code $($proc.ExitCode)"
    }
    Write-Host ("Headless render completed in {0:N2}s." -f $sw.Elapsed.TotalSeconds) -ForegroundColor Green
} finally {
    Remove-Item -Force -ErrorAction SilentlyContinue $tmpOut, $tmpErr
}

# 3. Verify outputs, optionally hash and push to Raspberry Pi
foreach ($xsq in $targets) {
    $fseq = [System.IO.Path]::ChangeExtension($xsq, ".fseq")
    if (-not (Test-Path -LiteralPath $fseq)) {
        throw "Expected .fseq not found after render: $fseq"
    }
    $fi = Get-Item -LiteralPath $fseq
    Write-Host ("  OK: {0} ({1:N0} bytes, {2})" -f $fi.Name, $fi.Length, $fi.LastWriteTime)

    if ($Hash) {
        $hOut = [System.IO.Path]::GetTempFileName()
        $hErr = [System.IO.Path]::GetTempFileName()
        try {
            $hArgs = @("--fseqhash", "-s", "`"$ShowDir`"", "`"$fseq`"")
            $hp = Start-Process -FilePath $XLightsExe -ArgumentList $hArgs -Wait -PassThru -NoNewWindow -RedirectStandardOutput $hOut -RedirectStandardError $hErr
            $ht = Coalesce-Str (Get-Content -Raw $hOut -ErrorAction SilentlyContinue)
            if ($ht.Trim()) { Write-Host $ht.Trim() -ForegroundColor DarkGray }
        } finally {
            Remove-Item -Force -ErrorAction SilentlyContinue $hOut, $hErr
        }
    }

    if ($PushToPi) {
        if (-not $PiHost) {
            throw "Specify -PiHost (e.g. pi@192.168.0.53) or set TETRALED_PI_HOST to use -PushToPi."
        }
        if ($RemoteFseqName -and $targets.Count -gt 1) {
            throw "-RemoteFseqName can only be used when rendering a single sequence."
        }
        $dstName = if ($RemoteFseqName) { $RemoteFseqName } else { $fi.Name }
        $tmpRemote = "/tmp/xlights_upload_$([Guid]::NewGuid().ToString('N').Substring(0,8)).fseq"
        $finalRemote = "$RemoteFseqDir/$dstName"
        Write-Host "  Uploading to ${PiHost}:$finalRemote ..." -ForegroundColor Cyan
        & scp -o BatchMode=yes $fseq "${PiHost}:$tmpRemote"
        if ($LASTEXITCODE -ne 0) { throw "scp upload failed for $fseq" }
        $mvCmd = "chmod 664 '$tmpRemote' && mv -f '$tmpRemote' '$finalRemote'"
        & ssh -o BatchMode=yes $PiHost $mvCmd
        if ($LASTEXITCODE -ne 0) { throw "Remote atomic move failed for $finalRemote" }
        Write-Host "  Uploaded cleanly: $finalRemote" -ForegroundColor Green
    }
}
