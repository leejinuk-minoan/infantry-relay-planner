$ErrorActionPreference = 'Stop'
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$PythonCandidates = @(
    'C:\Users\USER\Desktop\drone-paln\.tmp\task-036cd-local-offline-ui-integration\.venv\Scripts\python.exe',
    'C:\Users\USER\Desktop\drone-paln\.tmp\task-036b-real-terrain-minimum-altitude-core\.venv-ci\Scripts\python.exe'
)
$PythonExe = $PythonCandidates | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
if (-not $PythonExe) {
    throw 'rasterio, pyproj, mgrs가 설치된 Python 실행환경을 찾을 수 없습니다.'
}
$env:PYTHONPATH = Join-Path $ProjectRoot 'src'
$PidFile = Join-Path $ProjectRoot 'relay_planner.pid'
if (Test-Path -LiteralPath $PidFile) {
    $ExistingPid = [int](Get-Content -LiteralPath $PidFile -ErrorAction SilentlyContinue)
    if (Get-Process -Id $ExistingPid -ErrorAction SilentlyContinue) {
        Start-Process 'http://127.0.0.1:63821'
        exit 0
    }
}
$Process = Start-Process -FilePath $PythonExe -ArgumentList @('-m', 'relay_planner') -WorkingDirectory $ProjectRoot -WindowStyle Hidden -PassThru
Set-Content -LiteralPath $PidFile -Value $Process.Id
$Health = $null
for ($Attempt = 0; $Attempt -lt 20; $Attempt++) {
    try {
        $Health = Invoke-RestMethod 'http://127.0.0.1:63821/api/health' -TimeoutSec 2
        if ($Health.status -eq 'ok') { break }
    } catch {
        Start-Sleep -Milliseconds 500
    }
}
if (-not $Health -or $Health.status -ne 'ok') {
    throw '로컬 분석기 서버를 시작하지 못했습니다.'
}
Start-Process 'http://127.0.0.1:63821'
