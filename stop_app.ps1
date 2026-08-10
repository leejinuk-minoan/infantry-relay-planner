$ErrorActionPreference = 'Stop'
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$PidFile = Join-Path $ProjectRoot 'relay_planner.pid'
if (-not (Test-Path -LiteralPath $PidFile)) {
    Write-Host '실행 중인 분석기 기록이 없습니다.'
    exit 0
}
$ServerPid = [int](Get-Content -LiteralPath $PidFile)
if (Get-Process -Id $ServerPid -ErrorAction SilentlyContinue) {
    Stop-Process -Id $ServerPid
}
Remove-Item -LiteralPath $PidFile -Force
Write-Host '기동로 통신중계소 배치 분석기를 종료했습니다.'

