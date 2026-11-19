@echo off
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
cd /d "%~dp0"
echo 正在启动十尾鲜门店数据BI监控系统（新版，含「生成日报」功能）...
echo 服务运行中请勿关闭本窗口，关闭窗口即停止服务。
echo 仪表板地址：http://127.0.0.1:5000
echo.
"C:\Users\administered\.workbuddy\binaries\python\versions\3.13.12\python.exe" src\run.py
echo.
echo 服务已停止，按任意键关闭窗口。
pause >nul
