# 一键构建单文件 exe（需要 Python 3.9+ 与 PyInstaller：pip install pyinstaller Pillow）
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root

$py = (Get-Command python -ErrorAction SilentlyContinue).Source
if (-not $py) { $py = (Get-Command py -ErrorAction SilentlyContinue).Source }
if (-not $py) { throw '未找到 python，请先安装 Python 3.9+ 并加入 PATH' }

& $py -m PyInstaller --noconfirm --clean --onefile --windowed --exclude-module numpy --exclude-module PIL.AvifImagePlugin --exclude-module PIL.WebPImagePlugin --name MiFiPilot `
    --icon (Join-Path $root 'shortcut.ico') `
    --version-file (Join-Path $root 'version_info.txt') `
    --add-data "$root\icons;icons" `
    --add-data "$root\shortcut.png;." `
    --add-data "$root\shortcut.ico;." `
    --distpath (Join-Path $root 'dist') `
    --workpath (Join-Path $root 'build') `
    --specpath $root `
    (Join-Path $root 'app.py')
if ($LASTEXITCODE -ne 0) { throw "PyInstaller 构建失败（exit $LASTEXITCODE）" }

$exe = Join-Path $root 'dist\MiFiPilot.exe'
if (-not (Test-Path $exe)) { throw '未找到构建产物 dist\MiFiPilot.exe' }
$setup = Join-Path $root 'dist\MiFiPilot-v1.4.0-Setup.exe'
Copy-Item -LiteralPath $exe -Destination $setup -Force
$hash = (Get-FileHash $exe -Algorithm SHA256).Hash
$size = [math]::Round((Get-Item $exe).Length / 1MB, 2)
Write-Host "构建完成：$exe（${size} MB）"
Write-Host "SHA256：$hash"
