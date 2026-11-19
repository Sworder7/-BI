@echo off
title 十尾鲜BI 工作台启动器
set PYTHONIOENCODING=utf-8
cd /d "D:\十尾鲜BI\shixian-bi"

netstat -ano | findstr /c:":5000" | findstr /c:"LISTENING" >nul 2>nul
if %errorlevel%==0 (
    echo [启动器] 服务已在运行，无需重复启动。
) else (
    echo [启动器] 正在启动十尾鲜BI服务（最小化窗口运行）...
    start "十尾鲜BI服务" /min "C:\Users\administered\.workbuddy\binaries\python\versions\3.13.12\python.exe" src\run.py
    timeout /t 4 /nobreak >nul
)

start "十尾鲜BI实时日志" /min cmd /c "D:\十尾鲜BI\shixian-bi\查看实时日志.bat"
echo [启动器] 完成。仪表板地址: http://127.0.0.1:5000
timeout /t 2 /nobreak >nul
exit
