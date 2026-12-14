@echo off
title MST Web
set "PY=C:\Users\Dr. Frogs Lab\AppData\Local\Python\pythoncore-3.14-64\python.exe"
echo Starting MST Web... a browser tab will open at http://localhost:8765
echo Keep this window open while you use it. Close it to stop.
"%PY%" "%~dp0mst_web.py"
pause
