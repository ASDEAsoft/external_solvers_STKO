echo off

REM Generic fallback: the LaunchSTKOMonitor.bat STKO writes next to a run starts
REM the monitor with that STKO's own Python and calls this file only when that
REM Python is not on this machine. Use the Python of the installed STKO when
REM there is one, otherwise the system Python.
set PYEXE=python
if defined STKO_INSTALL_DIR (
	if exist "%STKO_INSTALL_DIR%\python.exe" set PYEXE="%STKO_INSTALL_DIR%\python.exe"
)
echo "Running STKO Monitor with %PYEXE%..."

%PYEXE% "%~dp0\STKOMonitorMain.py"
