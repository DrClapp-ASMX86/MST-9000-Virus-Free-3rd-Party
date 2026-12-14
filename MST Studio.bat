@echo off
rem Double-click to start MST Studio. Installs CustomTkinter the first time.
set "PY=C:\Users\Dr. Frogs Lab\AppData\Local\Python\pythoncore-3.14-64\python.exe"
"%PY%" -c "import customtkinter" 2>nul || "%PY%" -m pip install customtkinter
"%PY%" "%~dp0mst_studio.py"
if errorlevel 1 pause
