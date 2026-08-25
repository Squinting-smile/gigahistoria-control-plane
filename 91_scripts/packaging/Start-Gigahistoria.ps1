param(
    [string]$DatabaseHome = "",
    [int]$Port = 8765
)

$ErrorActionPreference = "Stop"
$doctor = Join-Path $PSScriptRoot "GigahistoriaDoctor.exe"
$platform = Join-Path $PSScriptRoot "Gigahistoria.exe"

if ($DatabaseHome) {
    $root = (Resolve-Path -LiteralPath $DatabaseHome).Path
    & $doctor --home $root
} else {
    & $doctor
}
if ($LASTEXITCODE -ne 0) {
    throw "数据库兼容检查未通过，操作台没有启动。"
}

if ($DatabaseHome) {
    & $platform --home $root --port $Port --auto-port
} else {
    & $platform --port $Port --auto-port
}
