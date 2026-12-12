echo off

REM Generic fallback: the LaunchSTKOEdpMonitor.bat STKO writes on the suite root
REM starts the monitor with that STKO's own Python and calls this file only when
REM that Python is not on this machine. Use the Python of the installed STKO when
REM there is one, otherwise the system Python.
REM NOTE: the working directory is inherited from the caller (the suite root),
REM which is exactly the directory the monitor polls for .edp / runs.json.
set PYEXE=python
if defined STKO_INSTALL_DIR (
	if exist "%STKO_INSTALL_DIR%\python.exe" set PYEXE="%STKO_INSTALL_DIR%\python.exe"
)
echo "Running STKO EDP Monitor with %PYEXE%..."

%PYEXE% "%~dp0\STKOEdpMonitorMain.py"
