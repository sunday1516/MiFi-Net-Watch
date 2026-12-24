# MiFi 运营商托盘监控 —— 安装 / 启动（当前用户，无需管理员权限）
# 用法： powershell -NoProfile -ExecutionPolicy Bypass -File install.ps1
# 可选： powershell -NoProfile -ExecutionPolicy Bypass -File install.ps1 -PythonwPath 'C:\Python312\pythonw.exe'
param(
    [string]$PythonwPath = ''
)

$ErrorActionPreference = 'Stop'
$dir = $PSScriptRoot
$tray = Join-Path $dir 'tray.py'
$ui = Join-Path $dir 'watch_ui.py'

if (-not (Test-Path -LiteralPath $tray)) { throw "tray.py not found: $tray" }

function Get-PythonVersionCode([string]$exe) {
    try {
        $out = & $exe -c "import sys; print(sys.version_info[0]*100+sys.version_info[1])" 2>$null | Select-Object -First 1
        if ($LASTEXITCODE -eq 0 -and $out -match '^\d+$') { return [int]$out }
    } catch {}
    return 0
}

function Find-Pythonw {
    $pyExes = @()
    # 1) py 启动器
    foreach ($name in @('py.exe', 'py')) {
        $py = Get-Command $name -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($py) {
            try {
                $src = if ($py.Source) { $py.Source } else { $py.Path }
                $exe = & $src -3 -c "import sys; print(sys.executable)" 2>$null | Select-Object -First 1
                if ($LASTEXITCODE -eq 0 -and $exe) { $pyExes += $exe.Trim() }
            } catch {}
            break
        }
    }
    # 2) PATH 中的 python / python3
    foreach ($name in @('python.exe', 'python3.exe', 'python')) {
        $cmd = Get-Command $name -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($cmd) {
            $src = if ($cmd.Source) { $cmd.Source } else { $cmd.Path }
            if ($src) { $pyExes += $src }
        }
    }
    # 3) 注册表（官方安装包会写入）
    foreach ($root in @('HKCU:\Software\Python\PythonCore', 'HKLM:\Software\Python\PythonCore', 'HKLM:\Software\WOW6432Node\Python\PythonCore')) {
        Get-ChildItem -Path $root -ErrorAction SilentlyContinue | ForEach-Object {
            $ip = Join-Path $_.PSPath 'InstallPath'
            if (Test-Path -LiteralPath $ip) {
                try {
                    $v = (Get-Item -LiteralPath $ip).GetValue('')
                    if ($v) { $pyExes += (Join-Path $v 'python.exe') }
                } catch {}
            }
        }
    }
    # 4) 常见安装目录
    $globs = @(
        (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python3*\python.exe'),
        (Join-Path $env:ProgramFiles 'Python3*\python.exe'),
        'C:\Python3*\python.exe'
    )
    foreach ($g in $globs) {
        Get-ChildItem -Path $g -ErrorAction SilentlyContinue | ForEach-Object { $pyExes += $_.FullName }
    }
    # 5) 参数里直接给了 pythonw
    if ($PythonwPath) {
        if (-not (Test-Path -LiteralPath $PythonwPath)) { throw "PythonwPath not found: $PythonwPath" }
        $sib = Join-Path (Split-Path $PythonwPath -Parent) 'python.exe'
        if (Test-Path -LiteralPath $sib) { $pyExes = @($sib) + $pyExes }
        else { return $PythonwPath }
    }

    $seen = @{}
    foreach ($exe in $pyExes) {
        if (-not $exe -or $seen.ContainsKey($exe)) { continue }
        $seen[$exe] = $true
        if (-not (Test-Path -LiteralPath $exe)) { continue }
        $ver = Get-PythonVersionCode $exe
        if ($ver -lt 309) { continue }
        $cand = Join-Path (Split-Path $exe -Parent) 'pythonw.exe'
        if (Test-Path -LiteralPath $cand) { return $cand }
        return $exe
    }
    if ($PythonwPath) { return $PythonwPath }
    return ''
}

$pythonw = Find-Pythonw
if (-not $pythonw) {
    throw "未找到 Python 3.9+。请先安装 Python（https://www.python.org/downloads/ ，安装时勾选 Add python.exe to PATH），或使用 -PythonwPath 指定 pythonw.exe 的完整路径。"
}
$python = Join-Path (Split-Path $pythonw -Parent) 'python.exe'
if (Test-Path -LiteralPath $python) {
    $verCode = Get-PythonVersionCode $python
    if ($verCode -gt 0 -and $verCode -lt 309) {
        throw "需要 Python 3.9 及以上，当前：$python ($verCode)。"
    }
}

# 停止旧的 Python 版巡检 / 面板进程（仅限本目录启动的进程）
foreach ($pname in @('pythonw.exe', 'python.exe')) {
    Get-CimInstance Win32_Process -Filter "Name = '$pname'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -and $_.CommandLine.Contains($dir) } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
}
Start-Sleep -Milliseconds 500

# 写入当前用户开机自启（登录后静默启动托盘程序，无窗口）
$runKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
$value = '"' + $pythonw + '" "' + $tray + '"'
New-Item -Path $runKey -Force | Out-Null
Set-ItemProperty -Path $runKey -Name 'MiFiNetWatch' -Value $value

# 在“开始”菜单（当前用户）创建快捷方式，便于程序未运行时手动启动
$shortcutDir = [Environment]::GetFolderPath('Programs')
$shortcutPath = Join-Path $shortcutDir 'MiFiPilot 随航.lnk'
$iconPath = Join-Path $dir 'shortcut.ico'
try {
    $ws = New-Object -ComObject WScript.Shell
    $lnk = $ws.CreateShortcut($shortcutPath)
    $lnk.TargetPath = $pythonw
    $lnk.Arguments = '"' + $tray + '"'
    $lnk.WorkingDirectory = $dir
    $lnk.WindowStyle = 7
    $lnk.Description = 'MiFiPilot 随航 · 随身 WiFi 网络监控（托盘图标）'
    if (Test-Path -LiteralPath $iconPath) { $lnk.IconLocation = $iconPath + ',0' }
    $lnk.Save()
    Write-Output "Start Menu shortcut: $shortcutPath"
} catch {
    Write-Warning "Failed to create Start Menu shortcut: $_"
}

# 立即启动一次
Start-Process -FilePath $pythonw -ArgumentList ('"' + $tray + '"') -WorkingDirectory $dir -WindowStyle Hidden

Write-Output "Installed autostart entry 'MiFiNetWatch' and started the tray app."
Write-Output "  pythonw : $pythonw"
Write-Output "  tray    : $tray"
Write-Output "  panel   : $ui"
