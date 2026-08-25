param(
    [Parameter(Mandatory = $true)]
    [string]$DatabaseHome,
    [switch]$Execute
)

$ErrorActionPreference = "Stop"
$root = [System.IO.Path]::GetFullPath($DatabaseHome).TrimEnd('\')
$targetNames = @(
    ".gigahistoria",
    "00_inbox",
    "01_source",
    "02_source_file",
    "03_chapter",
    "04_segment",
    "05_corpus_segment",
    "06_element",
    "07_entity",
    "08_evidence",
    "09_confidence_assessment",
    "10_relation",
    "11_term",
    "12_package_manifest",
    "13_review",
    "14_external_character",
    "15_model_run",
    "99_archive",
    "output"
)

$rawRoot = Join-Path $root "raw"
if (-not (Test-Path -LiteralPath $rawRoot -PathType Container)) {
    throw "Raw material directory does not exist: $rawRoot"
}

$rawBefore = @{}
foreach ($file in Get-ChildItem -LiteralPath $rawRoot -File -Recurse -Force) {
    $rawBefore[$file.FullName] = (
        Get-FileHash -LiteralPath $file.FullName -Algorithm SHA256
    ).Hash
}
if (-not $rawBefore.Count) {
    throw "Refusing reset because the raw material directory is empty"
}

$targets = @()
$files = @()
foreach ($name in $targetNames) {
    $target = [System.IO.Path]::GetFullPath((Join-Path $root $name))
    if ((Split-Path -Parent $target) -ne $root) {
        throw "Reset target is not a direct child of the database root: $target"
    }
    if (-not (Test-Path -LiteralPath $target -PathType Container)) {
        throw "Reset target directory does not exist: $target"
    }
    $targets += $target
    $files += @(Get-ChildItem -LiteralPath $target -File -Recurse -Force)
}

$preview = [ordered]@{
    schema = "gigahistoria.local_reset"
    mode = if ($Execute) { "execute" } else { "preview" }
    home = $root
    preserved_raw_files = $rawBefore.Count
    target_directories = $targets.Count
    files = $files.Count
    bytes = ($files | Measure-Object Length -Sum).Sum
}
if (-not $Execute) {
    $preview | ConvertTo-Json
    exit 0
}

foreach ($file in $files) {
    [System.IO.File]::SetAttributes(
        $file.FullName,
        [System.IO.FileAttributes]::Normal
    )
    [System.IO.File]::Delete($file.FullName)
}

$remaining = @(
    foreach ($target in $targets) {
        Get-ChildItem -LiteralPath $target -File -Recurse -Force
    }
)
$rawAfter = @{}
foreach ($file in Get-ChildItem -LiteralPath $rawRoot -File -Recurse -Force) {
    $rawAfter[$file.FullName] = (
        Get-FileHash -LiteralPath $file.FullName -Algorithm SHA256
    ).Hash
}
$rawChanged = @(
    $rawBefore.Keys | Where-Object {
        -not $rawAfter.ContainsKey($_) -or $rawAfter[$_] -ne $rawBefore[$_]
    }
)
if ($remaining.Count) {
    throw "Reset incomplete: $($remaining.Count) generated data files remain"
}
if ($rawBefore.Count -ne $rawAfter.Count -or $rawChanged.Count) {
    throw "Raw material integrity check failed after reset"
}

$preview.remaining_files = 0
$preview.raw_changed = 0
$preview | ConvertTo-Json
