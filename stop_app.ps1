$ErrorActionPreference = 'Stop'
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$PidFile = Join-Path $ProjectRoot 'relay_planner.pid'
$Port = if ($env:RELAY_PLANNER_PORT) { [int]$env:RELAY_PLANNER_PORT } else { 63821 }

# The .venv python.exe is a launcher: the real server is its child process and
# owns the port.  Stopping only the recorded launcher left the old server
# running, so stop the launcher, its children and the planner holding the port.
$Targets = @()
if (Test-Path -LiteralPath $PidFile) {
    $ServerPid = [int](Get-Content -LiteralPath $PidFile)
    $Targets += $ServerPid
    $Targets += Get-CimInstance Win32_Process -Filter "ParentProcessId=$ServerPid" |
        ForEach-Object { [int]$_.ProcessId }
}
$Listener = Get-NetTCPConnection -LocalAddress 127.0.0.1 -LocalPort $Port -State Listen -ErrorAction SilentlyContinue |
    Select-Object -First 1
if ($Listener) {
    $Owner = Get-CimInstance Win32_Process -Filter "ProcessId=$($Listener.OwningProcess)"
    # Only a relay planner process is stopped; another program on the port is left alone.
    if ($Owner -and $Owner.CommandLine -match 'relay_planner|InfantryRelayPlanner') {
        $Targets += [int]$Owner.ProcessId
        if ($Owner.ParentProcessId) {
            $Parent = Get-CimInstance Win32_Process -Filter "ProcessId=$($Owner.ParentProcessId)"
            if ($Parent -and $Parent.CommandLine -match 'relay_planner') { $Targets += [int]$Parent.ProcessId }
        }
    }
}
$Targets = $Targets | Sort-Object -Unique
if (-not $Targets) {
    if (Test-Path -LiteralPath $PidFile) { Remove-Item -LiteralPath $PidFile -Force }
    Write-Host '실행 중인 분석기가 없습니다.'
    exit 0
}
foreach ($TargetPid in $Targets) {
    if (Get-Process -Id $TargetPid -ErrorAction SilentlyContinue) {
        Stop-Process -Id $TargetPid -Force
    }
}
if (Test-Path -LiteralPath $PidFile) { Remove-Item -LiteralPath $PidFile -Force }
Write-Host '기동로 통신중계소 배치 분석기를 종료했습니다.'
