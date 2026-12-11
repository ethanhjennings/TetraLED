param(
    [ValidateSet("build", "flash", "all", "ota", "ota-fleet", "monitor", "chip")]
    [string]$Action = "all",
    [string]$Port = "COM4",
    [string]$Fqbn = "esp32:esp32:esp32",
    [int]$Baud = 115200,
    [string[]]$Targets = @(),
    [string]$PiUrl = "http://homepi.local:8080"
)

$ErrorActionPreference = "Stop"

$ArduinoCli = "C:\Program Files\Arduino IDE\resources\app\lib\backend\resources\arduino-cli.exe"
$Esptool = "C:\Users\ethan\AppData\Local\Arduino15\packages\esp32\tools\esptool_py\5.1.0\esptool.exe"
$SketchDir = Join-Path $PSScriptRoot "tetranode"
$BuildDir = Join-Path $PSScriptRoot "build"
$FirmwareBin = Join-Path $BuildDir "tetranode.ino.bin"

if (-not (Test-Path $ArduinoCli)) {
    $cmd = Get-Command arduino-cli -ErrorAction SilentlyContinue
    if ($cmd) { $ArduinoCli = $cmd.Source }
    else { throw "arduino-cli.exe not found. Install arduino-cli or Arduino IDE." }
}

if ($Action -eq "chip") {
    & $Esptool --port $Port chip-id
    exit $LASTEXITCODE
}

if ($Action -in @("build", "all", "ota", "ota-fleet")) {
    Write-Host "==> Compiling TetraNode ($Fqbn)..." -ForegroundColor Cyan
    & $ArduinoCli compile --fqbn $Fqbn --output-dir $BuildDir $SketchDir
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

if ($Action -in @("flash", "all")) {
    Write-Host "==> Flashing TetraNode via USB to $Port ($Fqbn)..." -ForegroundColor Green
    & $ArduinoCli upload -p $Port --fqbn $Fqbn --input-dir $BuildDir $SketchDir
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

if ($Action -eq "ota") {
    if (-not $Targets -or $Targets.Count -eq 0) {
        throw "Provide one or more TetraNode IPs via -Targets, e.g.: .\esp32\flash.ps1 -Action ota -Targets 192.168.0.146"
    }
    if (-not (Test-Path $FirmwareBin)) {
        throw "Compiled firmware binary not found at $FirmwareBin"
    }
    foreach ($ip in $Targets) {
        Write-Host "==> Pushing TetraNode HTTP OTA firmware to http://$ip/api/ota ..." -ForegroundColor Green
        & curl.exe -sS -f --max-time 60 -F "firmware=@$FirmwareBin" "http://$ip/api/ota"
        Write-Host ""
        if ($LASTEXITCODE -ne 0) {
            Write-Warning "OTA failed for $ip"
        }
    }
}

if ($Action -eq "ota-fleet") {
    if (-not (Test-Path $FirmwareBin)) {
        throw "Compiled firmware binary not found at $FirmwareBin"
    }
    $url = "$($PiUrl.TrimEnd('/'))/api/controllers/ota-all"
    Write-Host "==> Pushing TetraNode firmware to ALL online nodes via TetraManager ($url)..." -ForegroundColor Green
    & curl.exe -sS -f --max-time 180 -F "file=@$FirmwareBin" $url
    Write-Host ""
}

if ($Action -eq "monitor") {
    Write-Host "==> Opening TetraNode serial monitor on $Port @ $Baud baud (Ctrl+C to exit)..." -ForegroundColor Yellow
    & $ArduinoCli monitor -p $Port -c "baudrate=$Baud"
}
