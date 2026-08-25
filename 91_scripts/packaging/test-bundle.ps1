param(
    [Parameter(Mandatory = $true)]
    [string]$BundleRoot,
    [Parameter(Mandatory = $true)]
    [string]$ScratchRoot
)

$ErrorActionPreference = "Stop"
$bundle = (Resolve-Path -LiteralPath $BundleRoot).Path
$doctor = Join-Path $bundle "GigahistoriaDoctor.exe"
$platform = Join-Path $bundle "Gigahistoria.exe"
$scriptsRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "..")).Path

if (Test-Path -LiteralPath $ScratchRoot) {
    Remove-Item -LiteralPath $ScratchRoot -Recurse -Force
}
$database = Join-Path $ScratchRoot "测试 数据库"
New-Item -ItemType Directory -Path $database -Force | Out-Null

$directoryCode = (
    "import json,sys; sys.path.insert(0,r'{0}'); " +
    "from settings import ALL_TABLES; " +
    "print(json.dumps(sorted({{'raw','01_source','03_chapter','04_segment','.gigahistoria'," +
    "*[x.directory for x in ALL_TABLES.values()]}}),ensure_ascii=False))"
) -f $scriptsRoot
$directoriesJson = & python -c $directoryCode
if ($LASTEXITCODE -ne 0) { throw "Could not enumerate database directories" }
foreach ($directory in ($directoriesJson | ConvertFrom-Json)) {
    New-Item -ItemType Directory -Path (Join-Path $database $directory) -Force | Out-Null
}

function Get-TreeState([string]$Root) {
    return @(
        Get-ChildItem -LiteralPath $Root -Recurse -Force |
            Sort-Object FullName |
            ForEach-Object {
                "{0}|{1}|{2}" -f (
                    [System.IO.Path]::GetRelativePath($Root, $_.FullName)
                ), $_.Length, $_.LastWriteTimeUtc.Ticks
            }
    )
}

$beforeDoctor = Get-TreeState $database
$doctorJson = & $doctor --home $database --json
if ($LASTEXITCODE -ne 0) { throw "Frozen Doctor rejected the smoke database" }
$doctorReport = $doctorJson | ConvertFrom-Json
if (-not $doctorReport.compatible -or -not $doctorReport.read_only) {
    throw "Frozen Doctor returned an invalid compatibility report"
}
$afterDoctor = Get-TreeState $database
if (Compare-Object $beforeDoctor $afterDoctor) {
    throw "Frozen Doctor modified the smoke database"
}

$listener = [System.Net.Sockets.TcpListener]::new(
    [System.Net.IPAddress]::Loopback,
    0
)
$listener.Start()
$occupiedPort = ([System.Net.IPEndPoint]$listener.LocalEndpoint).Port
if ($occupiedPort -ge 65535) {
    $listener.Stop()
    throw "Could not reserve a port with a successor"
}
$selectedPort = $occupiedPort + 1
$probe = [System.Net.Sockets.TcpListener]::new(
    [System.Net.IPAddress]::Loopback,
    $selectedPort
)
try {
    $probe.Start()
}
finally {
    $probe.Stop()
}

$token = "gigahistoria-package-smoke-token"
$stdout = Join-Path $ScratchRoot "platform.stdout.log"
$stderr = Join-Path $ScratchRoot "platform.stderr.log"
$process = $null
try {
    $startInfo = [System.Diagnostics.ProcessStartInfo]::new()
    $startInfo.FileName = $platform
    $startInfo.UseShellExecute = $false
    $startInfo.CreateNoWindow = $true
    $startInfo.RedirectStandardOutput = $true
    $startInfo.RedirectStandardError = $true
    foreach ($argument in @(
        "--home", $database,
        "--port", [string]$occupiedPort,
        "--auto-port",
        "--token", $token,
        "--no-browser"
    )) {
        $startInfo.ArgumentList.Add($argument)
    }
    $process = [System.Diagnostics.Process]::Start($startInfo)

    $headers = @{ "X-Session-Token" = $token }
    $health = $null
    for ($attempt = 0; $attempt -lt 40; $attempt++) {
        Start-Sleep -Milliseconds 250
        if ($process.HasExited) { break }
        try {
            $health = Invoke-RestMethod -Uri "http://127.0.0.1:$selectedPort/api/health" -Headers $headers -TimeoutSec 2
            break
        }
        catch {
            $health = $null
        }
    }
    if (-not $health -or $health.status -ne "ok" -or -not $health.ui_built) {
        throw "Frozen platform health check failed"
    }

    foreach ($endpoint in @(
        "/api/dashboard",
        "/api/workflow/readiness",
        "/api/scopes/sources",
        "/api/reviewers",
        "/api/jobs",
        "/api/review-plans",
        "/api/history",
        "/api/audit-snapshots",
        "/api/element/models"
    )) {
        Invoke-RestMethod -Uri "http://127.0.0.1:$selectedPort$endpoint" -Headers $headers -TimeoutSec 5 | Out-Null
    }
    if (-not (Test-Path -LiteralPath (Join-Path $database ".gigahistoria\control.db"))) {
        throw "Frozen platform did not create its local control database"
    }
}
finally {
    $listener.Stop()
    if ($process) {
        if (-not $process.HasExited) {
            $process.Kill($true)
            $process.WaitForExit(5000) | Out-Null
        }
        [System.IO.File]::WriteAllText($stdout, $process.StandardOutput.ReadToEnd())
        [System.IO.File]::WriteAllText($stderr, $process.StandardError.ReadToEnd())
        $process.Dispose()
    }
}

Write-Host "Frozen bundle smoke test passed on port $selectedPort"
