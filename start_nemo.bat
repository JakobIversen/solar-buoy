@echo off
rem Desktop button: starts the laptop server that receives buoy data into data\nemo_data.csv.
rem Close this window to stop logging (port 5005 is then closed again).
title Nemo buoy logger
cd /d "%~dp0"
python server\laptop_server.py
echo.
echo Server stopped.
pause
