@echo off
cd /d "%~dp0"
python kontrola_partneru.py
if errorlevel 9009 echo Python neni nainstalovan - stahnete z https://www.python.org/downloads/ && pause
