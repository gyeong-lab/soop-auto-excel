@echo off
cd /d "%~dp0"
echo SOOP 자동 엑셀 서버를 시작합니다... (http://localhost:8000)
python -m uvicorn app:app --host 0.0.0.0 --port 8000 --reload
pause
