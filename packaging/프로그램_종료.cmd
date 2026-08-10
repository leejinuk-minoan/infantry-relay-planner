@echo off
chcp 65001 >nul
taskkill /IM "InfantryRelayPlanner.exe" /T >nul 2>&1
if errorlevel 1 (
  echo 실행 중인 분석기가 없습니다.
) else (
  echo 분석기를 종료했습니다.
)
pause
