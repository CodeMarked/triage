# Build a Windows installer for Triage
#
# Prerequisites:
#   - Python 3.11+ venv at .venv
#   - requirements-freeze.txt (release pins) at repo root
#   - Inno Setup 6 (ISCC.exe) - installed automatically via winget if missing
#   - Optional: Authenticode cert + signtool for signed Setup.exe
#
# Usage (from repo root):
#   .\scripts\build_release.ps1
#   .\scripts\build_release.ps1 -SkipFreeze
#   .\scripts\build_release.ps1 -Sign Thumbprint
#
# Desktop shortcut: set TRIAGE_UPDATE_DESKTOP_SHORTCUT=1 during freeze.
#
# Output:
#   dist\Triage\
#   dist\installer\Triage_Setup_<version>.exe (+ .sha256)
#   dist\installer\Triage_<version>_portable.zip (+ .sha256)

[CmdletBinding()]
param(
    [switch] $SkipFreeze,
    [string] $Sign = ""
)

$ErrorActionPreference = "Stop"
$Root = Resolve-Path (Join-Path $PSScriptRoot "..")
Set-Location $Root

function Get-TriageVersion {
    $init = Join-Path $Root "src\triage\__init__.py"
    $text = Get-Content -LiteralPath $init -Raw
    if ($text -match '__version__\s*=\s*"([^"]+)"') {
        return $Matches[1]
    }
    throw "Could not read __version__ from $init"
}

function Write-Sha256Sidecar {
    param(
        [Parameter(Mandatory = $true)]
        [System.IO.FileInfo] $File
    )
    $Hash = (Get-FileHash -LiteralPath $File.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
    $ShaPath = Join-Path $File.DirectoryName ($File.Name + ".sha256")
    # Installer sidecar is Triage_Setup_<version>.sha256 (basename, not .exe.sha256).
    if ($File.Extension -eq ".exe") {
        $ShaPath = Join-Path $File.DirectoryName ($File.BaseName + ".sha256")
    }
    $ShaLine = "$Hash  $($File.Name)"
    Set-Content -LiteralPath $ShaPath -Value $ShaLine -Encoding ascii -NoNewline
    Write-Host $ShaLine
    Write-Host "Wrote $ShaPath"
    return $ShaPath
}

function Get-InnoCompiler {
    $candidates = @(
        "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe",
        "$env:ProgramFiles\Inno Setup 6\ISCC.exe",
        "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe"
    )
    foreach ($p in $candidates) {
        if (Test-Path -LiteralPath $p) { return $p }
    }
    $cmd = Get-Command iscc -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    return $null
}

function Install-InnoCompiler {
    $iscc = Get-InnoCompiler
    if ($iscc) { return $iscc }
    Write-Host "Inno Setup 6 not found - installing with winget..."
    & winget.exe install --id JRSoftware.InnoSetup -e --accept-package-agreements --accept-source-agreements | Out-Null
    if ($LASTEXITCODE -ne 0) {
        Write-Host "winget exit code $LASTEXITCODE (continuing if ISCC is present)"
    }
    $iscc = Get-InnoCompiler
    if (-not $iscc) {
        throw "ISCC.exe still not found after winget install. Open Inno Setup once, then re-run."
    }
    return $iscc
}

$Version = Get-TriageVersion
Write-Host "Triage version: $Version"

$FreezeConstraints = Join-Path $Root "requirements-freeze.txt"
if (-not (Test-Path -LiteralPath $FreezeConstraints)) {
    throw "Missing requirements-freeze.txt at repo root (release pins required)."
}

$VenvPython = Join-Path $Root ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $VenvPython)) {
    throw 'Missing .venv. Create it and run: pip install -e ".[package]" -c requirements-freeze.txt'
}

if (-not $SkipFreeze) {
    Write-Host "=== Freeze ==="
    Write-Host "Constraints: $FreezeConstraints"
    & $VenvPython -m pip install -e ".[package]" -c $FreezeConstraints
    if ($LASTEXITCODE -ne 0) { throw "pip install failed ($LASTEXITCODE)" }
    & $VenvPython -m PyInstaller --noconfirm (Join-Path $Root "triage.spec")
    if ($LASTEXITCODE -ne 0) { throw "Freeze failed ($LASTEXITCODE)" }
} else {
    Write-Host "Skipping freeze (using existing dist\Triage)"
}

$AppExe = Join-Path $Root "dist\Triage\triage.exe"
if (-not (Test-Path -LiteralPath $AppExe)) {
    throw "Missing $AppExe - run without -SkipFreeze first"
}

$LicenseSrc = Join-Path $Root "LICENSE"
$LicenseDst = Join-Path $Root "dist\Triage\LICENSE"
if (Test-Path -LiteralPath $LicenseSrc) {
    Copy-Item -Force $LicenseSrc $LicenseDst
}

$NoticesSrc = Join-Path $Root "THIRD_PARTY_NOTICES.md"
$NoticesDst = Join-Path $Root "dist\Triage\THIRD_PARTY_NOTICES.md"
if (Test-Path -LiteralPath $NoticesSrc) {
    Copy-Item -Force $NoticesSrc $NoticesDst
}

$FreezeDst = Join-Path $Root "dist\Triage\requirements-freeze.txt"
Copy-Item -Force $FreezeConstraints $FreezeDst

$LicensesSrc = Join-Path $Root "licenses"
$LicensesDst = Join-Path $Root "dist\Triage\licenses"
if (Test-Path -LiteralPath $LicensesSrc) {
    New-Item -ItemType Directory -Force -Path $LicensesDst | Out-Null
    Copy-Item -Force (Join-Path $LicensesSrc "*") $LicensesDst
}

$Iscc = Install-InnoCompiler
Write-Host "=== Inno Setup ($Iscc) ==="
$Iss = Join-Path $Root "installer\triage.iss"
& $Iscc "/DMyAppVersion=$Version" $Iss
if ($LASTEXITCODE -ne 0) { throw "ISCC failed ($LASTEXITCODE)" }

$Setup = Get-ChildItem (Join-Path $Root "dist\installer\Triage_Setup_*.exe") |
    Sort-Object LastWriteTime -Descending |
    Select-Object -First 1
if (-not $Setup) { throw "Installer exe not found under dist\installer\" }

if ($Sign) {
    Write-Host "=== SignTool ==="
    $signtoolCmd = Get-Command signtool -ErrorAction SilentlyContinue
    if (-not $signtoolCmd) {
        throw "signtool not on PATH. Install Windows SDK signing tools."
    }
    & signtool sign /sha1 $Sign /fd SHA256 /tr http://timestamp.digicert.com /td SHA256 $Setup.FullName
    if ($LASTEXITCODE -ne 0) { throw "signtool failed ($LASTEXITCODE)" }
    & signtool sign /sha1 $Sign /fd SHA256 /tr http://timestamp.digicert.com /td SHA256 $AppExe
}

$InstallerDir = Join-Path $Root "dist\installer"
$PortableZipPath = Join-Path $InstallerDir "Triage_${Version}_portable.zip"
Write-Host "=== Portable zip ==="
if (Test-Path -LiteralPath $PortableZipPath) {
    Remove-Item -LiteralPath $PortableZipPath -Force
}
Compress-Archive -Path (Join-Path $Root "dist\Triage\*") -DestinationPath $PortableZipPath -CompressionLevel Optimal
$PortableZip = Get-Item -LiteralPath $PortableZipPath

Write-Host "=== SHA-256 ==="
$SetupSha = Write-Sha256Sidecar -File $Setup
$PortableSha = Write-Sha256Sidecar -File $PortableZip

Write-Host ""
Write-Host "Done."
Write-Host "  App:          $AppExe"
Write-Host "  Installer:    $($Setup.FullName)"
Write-Host "  Installer SHA:$SetupSha"
Write-Host "  Portable zip: $($PortableZip.FullName)"
Write-Host "  Portable SHA: $PortableSha"
Write-Host ""
Write-Host "Primary ship asset: Setup.exe. Portable zip is secondary (still needs VLC + FFmpeg)."
if (-not $Sign) {
    Write-Host "Unsigned build: SmartScreen may warn until you pass -Sign <cert thumbprint>."
}
