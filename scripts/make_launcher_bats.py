# -*- coding: utf-8 -*-
"""一次性脚本：以 GBK 编码生成启动器/日志窗口 bat（cmd 原生兼容中文路径）。"""

LAUNCHER = r'''@echo off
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
'''

LOGWIN = r'''@echo off
title 十尾鲜BI - 实时日志
echo ============================================
echo  十尾鲜BI 实时日志（持续滚动，关闭本窗口不影响服务）
echo  仪表板地址: http://127.0.0.1:5000
echo ============================================
powershell -NoProfile -Command "Get-Content -Path 'D:\十尾鲜BI\shixian-bi\src\logs\app.log' -Wait -Tail 50 -Encoding UTF8"
pause >nul
'''

DESKTOP = r'''@echo off
cd /d "D:\十尾鲜BI\shixian-bi"
call "启动工作台.bat"
'''

FILES = {
    r'D:\十尾鲜BI\shixian-bi\启动工作台.bat': LAUNCHER,
    r'D:\十尾鲜BI\shixian-bi\查看实时日志.bat': LOGWIN,
    r'C:\Users\administered\Desktop\十尾鲜BI工作台启动.bat': DESKTOP,
    r'D:\十尾鲜BI\十尾鲜BI工作台\查看实时日志.bat': LOGWIN,
}

for path, content in FILES.items():
    with open(path, 'w', encoding='gbk', newline='\r\n') as f:
        f.write(content)
    print('OK(GBK):', path)
