param(
    [Parameter(Mandatory = $true)]
    [ValidatePattern('^[0-9]+\.[0-9]+\.[0-9]+(?:[-A-Za-z0-9.]*)?$')]
    [string]$Version,
    [switch]$SkipTests
)

$ErrorActionPreference = "Stop"
$packagingRoot = $PSScriptRoot
$scriptsRoot = (Resolve-Path -LiteralPath (Join-Path $packagingRoot "..")).Path
$buildRoot = Join-Path $packagingRoot "build"
$distRoot = Join-Path $packagingRoot "dist"
$releaseRoot = Join-Path $packagingRoot "release"
$bundleRoot = Join-Path $distRoot "GigahistoriaPlatform"
$releaseName = "Gigahistoria-Platform-$Version-win-x64"
$stageRoot = Join-Path $releaseRoot $releaseName
$zipPath = Join-Path $releaseRoot "$releaseName.zip"

function Assert-ChildPath([string]$Candidate, [string]$Parent) {
    $candidateFull = [System.IO.Path]::GetFullPath($Candidate)
    $parentFull = [System.IO.Path]::GetFullPath($Parent).TrimEnd('\') + '\'
    if (-not $candidateFull.StartsWith($parentFull, [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "Refusing filesystem operation outside $parentFull : $candidateFull"
    }
}

foreach ($target in @($buildRoot, $distRoot, $stageRoot, $zipPath)) {
    Assert-ChildPath $target $packagingRoot
}

Push-Location $scriptsRoot
try {
    python (Join-Path $packagingRoot "verify-build-environment.py")
    if ($LASTEXITCODE -ne 0) { throw "Locked build environment check failed" }

    if (-not $SkipTests) {
        python -m pytest -q
        if ($LASTEXITCODE -ne 0) { throw "Python tests failed" }
    }

    npm --prefix ui ci
    if ($LASTEXITCODE -ne 0) { throw "npm ci failed" }
    npm --prefix ui audit --audit-level=moderate
    if ($LASTEXITCODE -ne 0) { throw "Frontend dependency audit failed" }
    npm --prefix ui run build
    if ($LASTEXITCODE -ne 0) { throw "Frontend build failed" }

    python -c "import PyInstaller" 2>$null
    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller is missing. Run: python -m pip install -r requirements-build.txt"
    }

    if (Test-Path -LiteralPath $buildRoot) { Remove-Item -LiteralPath $buildRoot -Recurse -Force }
    if (Test-Path -LiteralPath $distRoot) { Remove-Item -LiteralPath $distRoot -Recurse -Force }
    New-Item -ItemType Directory -Force -Path $buildRoot, $distRoot, $releaseRoot | Out-Null
    Set-Content -LiteralPath (Join-Path $packagingRoot "VERSION") -Value $Version -Encoding utf8NoBOM

    $env:GH_BUILD_VERSION = $Version
    python -m PyInstaller --noconfirm --clean `
        --workpath $buildRoot --distpath $distRoot `
        (Join-Path $packagingRoot "Gigahistoria.spec")
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed" }

    & (Join-Path $bundleRoot "Gigahistoria.exe") --help | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "Gigahistoria.exe smoke test failed" }
    & (Join-Path $bundleRoot "GigahistoriaDoctor.exe") --help | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "GigahistoriaDoctor.exe smoke test failed" }

    if (Test-Path -LiteralPath $stageRoot) { Remove-Item -LiteralPath $stageRoot -Recurse -Force }
    Copy-Item -LiteralPath $bundleRoot -Destination $stageRoot -Recurse
    Copy-Item -LiteralPath (Join-Path $packagingRoot "Start-Gigahistoria.cmd") -Destination $stageRoot
    Copy-Item -LiteralPath (Join-Path $packagingRoot "Start-Gigahistoria.ps1") -Destination $stageRoot
    Copy-Item -LiteralPath (Join-Path $packagingRoot "便携版使用说明.md") -Destination $stageRoot
    Copy-Item -LiteralPath (Join-Path $scriptsRoot "requirements-windows.lock.txt") `
        -Destination (Join-Path $stageRoot "DEPENDENCIES.lock.txt")
    python (Join-Path $packagingRoot "dependency-report.py") `
        (Join-Path $stageRoot "THIRD-PARTY-NOTICES.md")
    if ($LASTEXITCODE -ne 0) { throw "Dependency report generation failed" }
    Set-Content -LiteralPath (Join-Path $stageRoot "VERSION") -Value $Version -Encoding utf8NoBOM
    $releaseMetadata = [ordered]@{
        schema = "gigahistoria.release"
        metadata_version = 1
        app_version = $Version
        platform = "windows-x64"
        business_schema_version = "3.0.0"
        control_schema_min = 3
        control_schema_max = 3
        signature_status = "unsigned"
        credential_portability = "windows-user-bound"
        review_adapter = "feishu-lark-cli"
        hash_manifest = "SHA256SUMS.txt"
    }
    $releaseMetadata | ConvertTo-Json -Depth 4 | Set-Content `
        -LiteralPath (Join-Path $stageRoot "RELEASE.json") -Encoding utf8NoBOM

    & (Join-Path $packagingRoot "test-bundle.ps1") `
        -BundleRoot $stageRoot `
        -ScratchRoot (Join-Path $buildRoot "package-smoke")
    if ($LASTEXITCODE -ne 0) { throw "Frozen bundle smoke test failed" }

    $hashLines = Get-ChildItem -LiteralPath $stageRoot -File -Recurse |
        Sort-Object FullName |
        ForEach-Object {
            $relative = [System.IO.Path]::GetRelativePath($stageRoot, $_.FullName).Replace('\', '/')
            "{0}  {1}" -f (Get-FileHash -LiteralPath $_.FullName -Algorithm SHA256).Hash.ToLowerInvariant(), $relative
        }
    $manifestPath = Join-Path $stageRoot "SHA256SUMS.txt"
    [System.IO.File]::WriteAllLines(
        $manifestPath,
        $hashLines,
        [System.Text.UTF8Encoding]::new($false)
    )

    $manifestFailures = @()
    foreach ($line in [System.IO.File]::ReadAllLines($manifestPath)) {
        if ($line -notmatch '^([0-9a-f]{64})  (.+)$') {
            $manifestFailures += "Invalid manifest line: $line"
            continue
        }
        $expectedHash = $Matches[1]
        $relativePath = $Matches[2].Replace('/', [System.IO.Path]::DirectorySeparatorChar)
        $candidate = Join-Path $stageRoot $relativePath
        if (-not (Test-Path -LiteralPath $candidate -PathType Leaf)) {
            $manifestFailures += "Missing manifest file: $relativePath"
            continue
        }
        $actualHash = (Get-FileHash -LiteralPath $candidate -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($actualHash -ne $expectedHash) {
            $manifestFailures += "Hash mismatch: $relativePath"
        }
    }
    $manifestFileCount = (Get-ChildItem -LiteralPath $stageRoot -File -Recurse |
        Where-Object FullName -ne $manifestPath).Count
    if ($hashLines.Count -ne $manifestFileCount) {
        $manifestFailures += "Manifest count mismatch: expected $manifestFileCount, found $($hashLines.Count)"
    }
    if ($manifestFailures.Count) {
        throw ($manifestFailures -join [Environment]::NewLine)
    }

    if (Test-Path -LiteralPath $zipPath) { Remove-Item -LiteralPath $zipPath -Force }
    Compress-Archive -LiteralPath $stageRoot -DestinationPath $zipPath -CompressionLevel Optimal
    $zipHash = (Get-FileHash -LiteralPath $zipPath -Algorithm SHA256).Hash.ToLowerInvariant()
    Set-Content -LiteralPath "$zipPath.sha256" -Value "$zipHash  $releaseName.zip" -Encoding ascii
    Write-Host "Release: $zipPath"
    Write-Host "SHA256: $zipHash"
}
finally {
    Pop-Location
}
