# MiFi 运营商托盘监控 —— 卸载
# 用法： powershell -ExecutionPolicy Bypass -File uninstall.ps1
$ErrorActionPreference = 'Continue'
$dir = $PSScriptRoot
$runKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'

Get-CimInstance Win32_Process -Filter "Name = 'pythonw.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -and $_.CommandLine.Contains($dir) } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }

if (Get-ItemProperty -Path $runKey -Name 'MiFiNetWatch' -ErrorAction SilentlyContinue) {
    Remove-ItemProperty -Path $runKey -Name 'MiFiNetWatch'
    Write-Output "Removed autostart entry 'MiFiNetWatch' and stopped the tray app."
} else {
    Write-Output "Autostart entry 'MiFiNetWatch' not found."
}

# 删除“开始”菜单快捷方式
$shortcutPath = Join-Path ([Environment]::GetFolderPath('Programs')) 'MiFiPilot 随航.lnk'
if (Test-Path -LiteralPath $shortcutPath) {
    Remove-Item -LiteralPath $shortcutPath -Force
    Write-Output "Removed Start Menu shortcut: $shortcutPath"
}
