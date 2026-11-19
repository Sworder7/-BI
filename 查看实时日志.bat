@echo off
title 十尾鲜BI - 实时日志
echo ============================================
echo  十尾鲜BI 实时日志（持续滚动，关闭本窗口不影响服务）
echo  仪表板地址: http://127.0.0.1:5000
echo ============================================
powershell -NoProfile -Command "Get-Content -Path 'D:\十尾鲜BI\shixian-bi\src\logs\app.log' -Wait -Tail 50 -Encoding UTF8"
pause >nul
