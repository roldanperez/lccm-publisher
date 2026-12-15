# Build dist\LCCMPublisher.exe — single-file web app for Windows.
# The exe bundles: Python web server + front-end + yt-dlp + FFmpeg (tools\).
# On any Windows 10/11 PC: copy the exe anywhere, double-click, browser opens.
# Still optional: winget install --id Cloudflare.cloudflared  (for the podcast tunnel public URL)
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

if (-not (Test-Path tools\ffmpeg.exe)) {
    Write-Host "Bundled FFmpeg not found in tools\ — downloading FFmpeg essentials (one time)..."
    New-Item -ItemType Directory -Force tools, "$env:TEMP\ffmpeg-dl" | Out-Null
    curl.exe -L --fail -o "$env:TEMP\ffmpeg-dl\ffmpeg.zip" "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip"
    Expand-Archive -Force "$env:TEMP\ffmpeg-dl\ffmpeg.zip" "$env:TEMP\ffmpeg-dl\extracted"
    $bin = Get-ChildItem "$env:TEMP\ffmpeg-dl\extracted" -Recurse -Filter ffmpeg.exe | Select-Object -First 1
    Copy-Item $bin.FullName tools\ffmpeg.exe -Force
    Copy-Item (Join-Path $bin.Directory.FullName ffprobe.exe) tools\ffprobe.exe -Force
    $lic = Get-ChildItem "$env:TEMP\ffmpeg-dl\extracted" -Recurse -Filter LICENSE.txt | Select-Object -First 1
    if ($lic) { Copy-Item $lic.FullName tools\FFMPEG-LICENSE.txt -Force }
}

python -m pip install pyinstaller yt-dlp faster-whisper
python -m PyInstaller --noconfirm --clean --onefile --windowed --name LCCMPublisher `
    --distpath dist --workpath build_tmp `
    --add-data "dcc_app/web/static;web_static" `
    --add-data "tools;tools" `
    main.py
Write-Host "Built: $PSScriptRoot\dist\LCCMPublisher.exe"
Write-Host "Copy that single exe to any Windows PC and double-click it. No Python/FFmpeg install needed."
Write-Host "Optional (podcast tunnel on that PC): winget install --id Cloudflare.cloudflared"
