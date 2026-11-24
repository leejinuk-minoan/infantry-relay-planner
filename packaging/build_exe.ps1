$ErrorActionPreference = 'Stop'

$ProjectRoot = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$PythonExe = Join-Path $ProjectRoot '.venv\Scripts\python.exe'
$SourceData = Join-Path $ProjectRoot 'data'
$DistRoot = Join-Path $ProjectRoot 'dist'
$BuildRoot = Join-Path $ProjectRoot 'build'
$PackageName = 'InfantryRelayPlanner'
$PackageRoot = Join-Path $DistRoot $PackageName

& $PythonExe -m PyInstaller --noconfirm --clean --distpath $DistRoot --workpath $BuildRoot (Join-Path $ProjectRoot 'InfantryRelayPlanner.spec')

$DataRoot = Join-Path $PackageRoot 'data'
New-Item -ItemType Directory -Path $DataRoot -Force | Out-Null
$DataFiles = @(
    'south_korea_dem_90m_epsg5179_alltiles.tif',
    'south_korea_temporary_dsm_gap_filled_90m_epsg5179.tif',
    'south-korea.pmtiles',
    'south_korea_roads_epsg5179.npz'
)
foreach ($Name in $DataFiles) {
    # Hard links share disk space with the project data; copy only if linking fails.
    $Target = Join-Path $DataRoot $Name
    if (Test-Path -LiteralPath $Target) { Remove-Item -LiteralPath $Target -Force }
    try {
        New-Item -ItemType HardLink -Path $Target -Target (Join-Path $SourceData $Name) -ErrorAction Stop | Out-Null
    } catch {
        Copy-Item -LiteralPath (Join-Path $SourceData $Name) -Destination $Target -Force
    }
}
Get-ChildItem -LiteralPath (Join-Path $ProjectRoot 'packaging') -Filter '*.txt' | Copy-Item -Destination $PackageRoot -Force
Get-ChildItem -LiteralPath (Join-Path $ProjectRoot 'packaging') -Filter '*.cmd' | Copy-Item -Destination $PackageRoot -Force

$HashTargets = @(
    (Join-Path $PackageRoot 'InfantryRelayPlanner.exe'),
    (Join-Path $DataRoot 'south_korea_dem_90m_epsg5179_alltiles.tif'),
    (Join-Path $DataRoot 'south_korea_temporary_dsm_gap_filled_90m_epsg5179.tif'),
    (Join-Path $DataRoot 'south-korea.pmtiles'),
    (Join-Path $DataRoot 'south_korea_roads_epsg5179.npz')
)
$HashLines = foreach ($Target in $HashTargets) {
    $Hash = Get-FileHash -Algorithm SHA256 -LiteralPath $Target
    $Relative = $Target.Substring($PackageRoot.Length + 1)
    "$($Hash.Hash.ToLowerInvariant())  $Relative"
}
[System.IO.File]::WriteAllLines((Join-Path $PackageRoot 'SHA256SUMS.txt'), $HashLines, [System.Text.Encoding]::ASCII)

Write-Host "Distribution ready: $PackageRoot"
