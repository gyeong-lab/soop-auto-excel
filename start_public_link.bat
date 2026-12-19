@echo off
chcp 65001 > nul
cd /d "%~dp0"
echo ============================================================
echo  SOOP 자동 엑셀 - 외부 공유용 공용 링크 생성기
echo ============================================================
echo  1. 먼저 start_server.bat 창이 켜져 있는지 확인하세요.
echo  2. 잠시 후 아래에 https://xxxxx.trycloudflare.com 주소가 나옵니다.
echo  3. 그 주소 뒤에 /overlay 를 붙여서 다른 스트리머에게 주세요!
echo     예) https://xxxxx.trycloudflare.com/overlay
echo ============================================================
echo.
cloudflared tunnel --url http://localhost:8000
pause
