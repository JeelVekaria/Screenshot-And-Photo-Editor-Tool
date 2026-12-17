$ErrorActionPreference = "Stop"

$projectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $projectRoot

python -m PyInstaller `
    --noconfirm `
    --clean `
    --onefile `
    --windowed `
    --name ScreenOCR `
    --specpath build `
    --add-data "$projectRoot\assets;assets" `
    --collect-all winrt `
    screenshot_tool.py

if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller failed with exit code $LASTEXITCODE."
}

Copy-Item ".env.example" "dist\.env.example" -Force
Write-Host "Built dist\ScreenOCR.exe"
Write-Host "Optional save-path template copied to dist\.env.example"
