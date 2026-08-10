$ErrorActionPreference = 'Stop'

$ProjectRoot = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$PythonExe = 'C:\Users\USER\Desktop\drone-paln\.tmp\task-036cd-local-offline-ui-integration\.venv\Scripts\python.exe'
$DistRoot = Join-Path $ProjectRoot 'dist'
$BuildRoot = Join-Path $ProjectRoot 'build'
$PackageName = 'InfantryRelayPlanner'
$PackageRoot = Join-Path $DistRoot $PackageName

& $PythonExe -m PyInstaller --noconfirm --clean --distpath $DistRoot --workpath $BuildRoot (Join-Path $ProjectRoot 'InfantryRelayPlanner.spec')

$DataRoot = Join-Path $PackageRoot 'data'
New-Item -ItemType Directory -Path $DataRoot -Force | Out-Null
Copy-Item -LiteralPath 'C:\Users\USER\Desktop\drone-paln\METADATA_MAP\DEM_PROCESSED\south_korea_dem_90m_epsg5179_alltiles.tif' -Destination $DataRoot -Force
Copy-Item -LiteralPath 'C:\Users\USER\Desktop\drone-paln\METADATA_MAP\DSM_PROXY_GAP_FILLED_FROM_MCEE_WMS_2025\south_korea_temporary_dsm_gap_filled_90m_epsg5179.tif' -Destination $DataRoot -Force
Copy-Item -LiteralPath 'C:\Users\USER\Desktop\drone-paln\METADATA_MAP\BASEMAP\south-korea.pmtiles' -Destination $DataRoot -Force
Get-ChildItem -LiteralPath (Join-Path $ProjectRoot 'packaging') -Filter '*.txt' | Copy-Item -Destination $PackageRoot -Force
Get-ChildItem -LiteralPath (Join-Path $ProjectRoot 'packaging') -Filter '*.cmd' | Copy-Item -Destination $PackageRoot -Force

$HashTargets = @(
    (Join-Path $PackageRoot 'InfantryRelayPlanner.exe'),
    (Join-Path $DataRoot 'south_korea_dem_90m_epsg5179_alltiles.tif'),
    (Join-Path $DataRoot 'south_korea_temporary_dsm_gap_filled_90m_epsg5179.tif'),
    (Join-Path $DataRoot 'south-korea.pmtiles')
)
$HashLines = foreach ($Target in $HashTargets) {
    $Hash = Get-FileHash -Algorithm SHA256 -LiteralPath $Target
    $Relative = $Target.Substring($PackageRoot.Length + 1)
    "$($Hash.Hash.ToLowerInvariant())  $Relative"
}
[System.IO.File]::WriteAllLines((Join-Path $PackageRoot 'SHA256SUMS.txt'), $HashLines, [System.Text.Encoding]::ASCII)

Write-Host "Distribution ready: $PackageRoot"
