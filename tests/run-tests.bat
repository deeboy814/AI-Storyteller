@echo off
rem One-button self-test. It uses a temporary data folder and pretend AI: your stories and settings are not touched.
cd /d "%~dp0.."
if exist ".venv\Scripts\python.exe" (".venv\Scripts\python.exe" tests\selftest.py %*) else (python tests\selftest.py %*)
pause
