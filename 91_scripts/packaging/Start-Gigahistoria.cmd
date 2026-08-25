@echo off
setlocal
chcp 65001 >nul

set "DATABASE_HOME="
if not "%~1"=="" set "DATABASE_HOME=%~f1"
set "PORT=%~2"
if "%PORT%"=="" set "PORT=8765"

if not "%DATABASE_HOME%"=="" if not exist "%DATABASE_HOME%\" (
    echo Database directory does not exist: %DATABASE_HOME%
    exit /b 2
)

if "%DATABASE_HOME%"=="" (
    "%~dp0GigahistoriaDoctor.exe"
) else (
    "%~dp0GigahistoriaDoctor.exe" --home "%DATABASE_HOME%"
)
if errorlevel 1 (
    echo Database compatibility check failed. The console was not started.
    exit /b 2
)

if "%DATABASE_HOME%"=="" (
    "%~dp0Gigahistoria.exe" --port "%PORT%" --auto-port
) else (
    "%~dp0Gigahistoria.exe" --home "%DATABASE_HOME%" --port "%PORT%" --auto-port
)
exit /b %errorlevel%
