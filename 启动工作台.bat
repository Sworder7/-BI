@echo off
title 十尾鲜BI 工作台启动器

netstat -ano | findstr /c:":5000" | findstr /c:"LISTENING" >nul 2>nul
if %errorlevel%==0 (
    echo [启动器] 服务已在运行。
) else (
    echo [启动器] 正在后台启动服务（无窗口）...
    start "" /b "C:\Users\administered\.workbuddy\binaries\python\versions\3.13.12\pythonw.exe" "D:\十尾鲜BI\shixian-bi\src\run.py"
    timeout /t 6 /nobreak >nul
)

start "" "http://127.0.0.1:5000"
start "十尾鲜BI实时日志" /min cmd /c "D:\十尾鲜BI\shixian-bi\查看实时日志.bat"
exit
