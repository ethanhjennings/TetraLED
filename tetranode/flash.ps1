param(
    [ValidateSet("build", "flash", "all", "ota", "ota-fleet", "monitor", "chip", "save-wifi", "save-security", "provision")]
    [string]$Action = "all",
    [string]$Port = "COM4",
    [string]$Fqbn = "esp32:esp32:esp32",
    [int]$Baud = 115200,
    [string[]]$Targets = @(),
    [string]$PiUrl = "https://homepi.local:8443",
    [switch]$Provision,
    [string]$NodeName = "",
    [ValidateSet("open", "auth", "encrypted")]
    [string]$SecMode = "encrypted",
    [string]$ApiToken = "",
    [string]$WifiCredFile = (Join-Path $env:USERPROFILE ".tetraled-wifi.xml"),
    [string]$SecCredFile = (Join-Path $env:USERPROFILE ".tetraled-security.xml")
)

$ErrorActionPreference = "Stop"

$ArduinoCli = "C:\Program Files\Arduino IDE\resources\app\lib\backend\resources\arduino-cli.exe"
$SketchDir = Join-Path $PSScriptRoot "esp32"
$BuildDir = Join-Path $PSScriptRoot "build"
$FirmwareBin = Join-Path $BuildDir "esp32.ino.bin"

function Resolve-EsptoolPath {
    $pkgRoot = Join-Path $env:LOCALAPPDATA "Arduino15\packages\esp32\tools\esptool_py"
    if (Test-Path $pkgRoot) {
        $found = Get-ChildItem -Path $pkgRoot -Recurse -Filter "esptool.exe" -ErrorAction SilentlyContinue |
            Sort-Object FullName -Descending |
            Select-Object -First 1
        if ($found) { return $found.FullName }
    }
    foreach ($candidate in @("esptool.exe", "esptool", "esptool.py")) {
        $cmd = Get-Command $candidate -ErrorAction SilentlyContinue
        if ($cmd) { return $cmd.Source }
    }
    throw "esptool executable not found in Arduino15 esp32 toolchain or PATH."
}

function Invoke-OtaCurl {
    param(
        [string]$Url,
        [string]$FieldName,
        [string]$FilePath,
        [int]$TimeoutSec,
        [string]$Token = ""
    )
    $tmpBody = [System.IO.Path]::GetTempFileName()
    try {
        $curlArgs = @("-sS", "--max-time", "$TimeoutSec", "-o", $tmpBody, "-w", "%{http_code}")
        if ($Url.StartsWith("https://", [System.StringComparison]::OrdinalIgnoreCase)) {
            $curlArgs += "-k"
        }
        if (-not [string]::IsNullOrWhiteSpace($Token)) {
            $curlArgs += @("-H", "Authorization: Bearer $Token")
        }
        $curlArgs += @("-F", "$FieldName=@$FilePath", $Url)
        $statusRaw = (& curl.exe @curlArgs | Out-String).Trim()
        $curlExit = $LASTEXITCODE
        $body = if (Test-Path $tmpBody) { Get-Content -Raw -Path $tmpBody -ErrorAction SilentlyContinue } else { "" }
        $httpCode = 0
        [void][int]::TryParse($statusRaw, [ref]$httpCode)
        return @{
            ExitCode = $curlExit
            HttpCode = $httpCode
            Body     = $body
        }
    } finally {
        if (Test-Path $tmpBody) { Remove-Item -Force -Path $tmpBody -ErrorAction SilentlyContinue }
    }
}

if ($Action -eq "save-wifi") {
    Write-Host "==> Saving DPAPI-encrypted Wi-Fi credentials to $WifiCredFile" -ForegroundColor Cyan
    Write-Host "    (Stored outside this git repo and encrypted to your Windows user account)" -ForegroundColor DarkGray
    $ssid = Read-Host "2.4 GHz Wi-Fi SSID"
    if ([string]::IsNullOrWhiteSpace($ssid)) {
        throw "SSID cannot be empty."
    }
    $secPass = Read-Host "Wi-Fi Password" -AsSecureString
    $cred = New-Object System.Management.Automation.PSCredential($ssid, $secPass)
    $cred | Export-Clixml -Path $WifiCredFile
    Write-Host "==> Saved securely for SSID '$ssid'." -ForegroundColor Green
    exit 0
}

if ($Action -eq "save-security") {
    Write-Host "==> Saving DPAPI-encrypted Fleet Security Password to $SecCredFile" -ForegroundColor Cyan
    Write-Host "    (Stored outside this git repo and encrypted to your Windows user account)" -ForegroundColor DarkGray
    $secPass = Read-Host "Fleet Security Password" -AsSecureString
    $modeChoice = Read-Host "Default Node Security Mode [encrypted/auth/open] (default: $SecMode)"
    if ([string]::IsNullOrWhiteSpace($modeChoice)) { $modeChoice = $SecMode }
    $modeChoice = $modeChoice.Trim().ToLower()
    if ($modeChoice -notin @("open", "auth", "encrypted")) {
        throw "Mode must be open, auth, or encrypted."
    }
    $cred = New-Object System.Management.Automation.PSCredential($modeChoice, $secPass)
    $cred | Export-Clixml -Path $SecCredFile
    Write-Host "==> Saved securely (default mode: $modeChoice)." -ForegroundColor Green
    exit 0
}

function Invoke-ProvisionWifi {
    param(
        [string]$SerialPortName,
        [int]$BaudRate,
        [string]$CredPath,
        [string]$SecurityPath,
        [string]$OptionalName
    )
    if (-not (Test-Path $CredPath)) {
        throw "No saved Wi-Fi credentials found at $CredPath. Run '.\tetranode\flash.ps1 -Action save-wifi' first."
    }
    $cred = Import-Clixml -Path $CredPath
    $ssid = $cred.UserName
    $plainPass = $cred.GetNetworkCredential().Password

    $hasSec = (Test-Path $SecurityPath)
    $secModeVal = ""
    $plainSecPass = $null
    if ($hasSec) {
        $secCred = Import-Clixml -Path $SecurityPath
        $secModeVal = $secCred.UserName
        if ($secModeVal -notin @("open", "auth", "encrypted")) { $secModeVal = "encrypted" }
        $plainSecPass = $secCred.GetNetworkCredential().Password
    }

    Write-Host "==> Provisioning Wi-Fi (SSID '$ssid')$(if ($hasSec) { " + Security ($secModeVal)" }) to TetraNode on $SerialPortName..." -ForegroundColor Cyan
    $sp = New-Object System.IO.Ports.SerialPort $SerialPortName, $BaudRate, None, 8, one
    $sp.ReadTimeout = 1000
    $sp.DtrEnable = $false
    $sp.RtsEnable = $false
    try {
        $sp.Open()
        Start-Sleep -Milliseconds 1200
        # Drain boot banner
        $null = $sp.ReadExisting()

        if (-not [string]::IsNullOrWhiteSpace($OptionalName)) {
            $sp.WriteLine("name `"$OptionalName`"")
            Start-Sleep -Milliseconds 250
        }

        if ($hasSec -and -not [string]::IsNullOrEmpty($plainSecPass)) {
            # Pair using hardware PBKDF2-SHA256 silently (never echo password to console/logs)
            $sp.WriteLine("pair `"$plainSecPass`" $secModeVal")
            $plainSecPass = $null
            Start-Sleep -Milliseconds 700
        }

        # Send Wi-Fi command silently (never echo password to console/logs)
        $sp.WriteLine("wifi `"$ssid`" `"$plainPass`"")
        $plainPass = $null

        # Wait up to 8 seconds for Wi-Fi connection message
        $deadline = (Get-Date).AddSeconds(8)
        $output = ""
        while ((Get-Date) -lt $deadline) {
            Start-Sleep -Milliseconds 400
            $chunk = $sp.ReadExisting()
            if ($chunk) {
                $output += $chunk
                if ($output -match "\[WIFI\] Connected!") { break }
            }
        }

        $sp.WriteLine("status")
        Start-Sleep -Milliseconds 600
        $output += $sp.ReadExisting()
        Write-Host $output
    } finally {
        $plainPass = $null
        $plainSecPass = $null
        if ($sp.IsOpen) { $sp.Close() }
    }
}

if ($Action -eq "provision") {
    Invoke-ProvisionWifi -SerialPortName $Port -BaudRate $Baud -CredPath $WifiCredFile -SecurityPath $SecCredFile -OptionalName $NodeName
    exit 0
}

if (-not (Test-Path $ArduinoCli)) {
    $cmd = Get-Command arduino-cli -ErrorAction SilentlyContinue
    if ($cmd) { $ArduinoCli = $cmd.Source }
    else { throw "arduino-cli.exe not found. Install arduino-cli or Arduino IDE." }
}

if ($Action -eq "chip") {
    $Esptool = Resolve-EsptoolPath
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

    if ($Provision) {
        Start-Sleep -Milliseconds 1500
        Invoke-ProvisionWifi -SerialPortName $Port -BaudRate $Baud -CredPath $WifiCredFile -SecurityPath $SecCredFile -OptionalName $NodeName
    }
}

if ($Action -eq "ota") {
    if (-not $Targets -or $Targets.Count -eq 0) {
        throw "Provide one or more TetraNode IPs via -Targets, e.g.: .\tetranode\flash.ps1 -Action ota -Targets 192.168.0.146"
    }
    if (-not (Test-Path $FirmwareBin)) {
        throw "Compiled firmware binary not found at $FirmwareBin"
    }
    $anyFailed = $false
    foreach ($ip in $Targets) {
        $url = "http://$ip/api/ota"
        Write-Host "==> Pushing TetraNode HTTP OTA firmware to $url ..." -ForegroundColor Green
        $res = Invoke-OtaCurl -Url $url -FieldName "firmware" -FilePath $FirmwareBin -TimeoutSec 60 -Token $ApiToken
        if ($res.Body) { Write-Host $res.Body }
        if ($res.ExitCode -ne 0 -or $res.HttpCode -lt 200 -or $res.HttpCode -ge 300) {
            Write-Warning "OTA failed for $ip (curl=$($res.ExitCode), HTTP $($res.HttpCode))"
            $anyFailed = $true
            continue
        }
        try {
            $parsed = $res.Body | ConvertFrom-Json
            if ($null -ne $parsed.ok -and (-not [bool]$parsed.ok)) {
                Write-Warning "OTA rejected by ${ip}: $($res.Body)"
                $anyFailed = $true
            }
        } catch {
            Write-Warning "Unexpected non-JSON OTA reply from $ip"
            $anyFailed = $true
        }
    }
    if ($anyFailed) { exit 1 }
}

if ($Action -eq "ota-fleet") {
    if (-not (Test-Path $FirmwareBin)) {
        throw "Compiled firmware binary not found at $FirmwareBin"
    }
    $url = "$($PiUrl.TrimEnd('/'))/api/controllers/ota-all"
    Write-Host "==> Pushing TetraNode firmware to ALL online nodes via TetraManager ($url)..." -ForegroundColor Green
    $res = Invoke-OtaCurl -Url $url -FieldName "file" -FilePath $FirmwareBin -TimeoutSec 180 -Token $ApiToken
    if ($res.Body) { Write-Host $res.Body }
    if ($res.ExitCode -ne 0) {
        throw "Fleet OTA request failed (curl exit $($res.ExitCode))."
    }
    if ($res.HttpCode -ge 300 -and $res.HttpCode -lt 400) {
        throw "Fleet OTA received HTTP $($res.HttpCode) redirect from $url — pass the final trusted HTTPS URL (e.g. -PiUrl https://<pi-ip>:8443 or https://<pi-domain>) and -ApiToken."
    }
    if ($res.HttpCode -lt 200 -or $res.HttpCode -ge 300) {
        throw "Fleet OTA failed with HTTP $($res.HttpCode) from $url."
    }
    $parsed = $res.Body | ConvertFrom-Json
    if ($null -ne $parsed.ok -and (-not [bool]$parsed.ok)) {
        throw "Fleet OTA reported ok=false."
    }
    $nodeFailures = @()
    if ($parsed.results) {
        foreach ($item in $parsed.results) {
            if (-not [bool]$item.ok) {
                $nodeFailures += "$($item.name) ($($item.ip)): $($item.error)"
            }
        }
    }
    if (($parsed.failed -and [int]$parsed.failed -gt 0) -or $nodeFailures.Count -gt 0) {
        throw "Fleet OTA had partial/node failures: $($nodeFailures -join '; ')"
    }
}

if ($Action -eq "monitor") {
    Write-Host "==> Opening TetraNode serial monitor on $Port @ $Baud baud (Ctrl+C to exit)..." -ForegroundColor Yellow
    & $ArduinoCli monitor -p $Port -c "baudrate=$Baud"
}
