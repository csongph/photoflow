@echo off
setlocal
cd /d "%~dp0"
echo Starting PhotoFlow...

set "LOCAL_HOST=127.0.0.1"
set "LOCAL_PORT=8000"
set "ADMIN_PIN="
if exist ".env" (
  for /f "usebackq tokens=1,* delims==" %%A in (".env") do (
    if /I "%%A"=="LOCAL_HOST" set "LOCAL_HOST=%%B"
    if /I "%%A"=="LOCAL_PORT" set "LOCAL_PORT=%%B"
    if /I "%%A"=="ADMIN_PIN" set "ADMIN_PIN=%%B"
  )
)
if "%LOCAL_HOST%"=="0.0.0.0" if "%ADMIN_PIN%"=="" (
  echo [FAIL] ตั้ง LOCAL_HOST=0.0.0.0 ต้องกำหนด ADMIN_PIN ในไฟล์ .env ก่อน
  pause
  exit /b 1
)

if not exist ".venv\Scripts\activate.bat" (
  echo Virtual environment not found. Run setup.bat first.
  pause
  exit /b 1
)

call ".venv\Scripts\activate.bat"

python -c "import socket,sys; s=socket.socket(); code=s.connect_ex(('127.0.0.1',int(sys.argv[1]))); s.close(); raise SystemExit(1 if code==0 else 0)" %LOCAL_PORT%
if errorlevel 1 (
  echo Port %LOCAL_PORT% is already in use. Close the other app or change LOCAL_PORT in .env.
  pause
  exit /b 1
)

start "" http://127.0.0.1:%LOCAL_PORT%
uvicorn local.app.main:app --host %LOCAL_HOST% --port %LOCAL_PORT%
pause

