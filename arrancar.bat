@echo off
echo Cerrando servidor anterior si existe...
for /f "tokens=5" %%a in ('netstat -aon ^| findstr ":8000 " ^| findstr "LISTENING"') do (
    taskkill /PID %%a /F >nul 2>&1
)
timeout /t 1 >nul

echo Levantando servidor... el navegador se abre solo cuando este listo.
cd /d "%~dp0"
rem Abre el navegador hasta que /health responda (la Torre tarda unos segundos en cargar)
start "" /b powershell -NoProfile -WindowStyle Hidden -Command "for($i=0;$i -lt 120;$i++){try{if((Invoke-WebRequest http://127.0.0.1:8000/health -UseBasicParsing -TimeoutSec 2).StatusCode -eq 200){Start-Process 'http://127.0.0.1:8000/v4';break}}catch{};Start-Sleep 1}"
python -m uvicorn backend.main:app --host 127.0.0.1 --port 8000
pause
