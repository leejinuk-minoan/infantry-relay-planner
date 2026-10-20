@echo off
rem Run a script with the QGIS bundled Python (GDAL with the PMTiles driver).
setlocal
set "QGIS_ROOT=C:\Program Files\QGIS 3.40.14"
set "PATH=%QGIS_ROOT%\bin;%QGIS_ROOT%\apps\Python312;%PATH%"
set "PYTHONHOME=%QGIS_ROOT%\apps\Python312"
set "GDAL_DATA=%QGIS_ROOT%\apps\gdal\share\gdal"
set "PROJ_DATA=%QGIS_ROOT%\share\proj"
set "PYTHONIOENCODING=utf-8"
set "PYTHONDONTWRITEBYTECODE=1"
"%QGIS_ROOT%\bin\python.exe" %*
