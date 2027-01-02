@echo off
rem Source checkout launcher. For an extracted release, run Gen5W.exe instead.
setlocal
pushd "%~dp0..\.."
where pyw.exe >nul 2>&1
if not errorlevel 1 (
    start "" pyw.exe -3 -m supervisor.windows.gui
    popd
    exit /b 0
)
where pythonw.exe >nul 2>&1
if not errorlevel 1 (
    start "" pythonw.exe -m supervisor.windows.gui
    popd
    exit /b 0
)
echo This source checkout launcher requires Python 3.11 or newer with Tcl/Tk.
echo If you downloaded a Windows release, extract the entire ZIP and run Gen5W.exe instead.
pause
popd
exit /b 1
