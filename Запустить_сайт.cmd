@echo off
chcp 65001 >nul
cd /d "%~dp0"
start "" powershell.exe -NoProfile -WindowStyle Hidden -Command "Start-Sleep -Seconds 2; Start-Process 'http://127.0.0.1:8767/'"
echo Сайт запускается: http://127.0.0.1:8767/
echo Не закрывайте это окно, пока работает форма.
echo Для остановки нажмите Ctrl+C.
python server.py --port 8767
echo.
echo Сервер остановлен. Проверьте сообщение выше.
pause
