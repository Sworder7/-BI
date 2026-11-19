@echo off
chcp 65001 >nul
title 十尾鲜BI - 实时日志
echo ============================================
echo  十尾鲜BI 实时日志（最近 50 行起，持续滚动）
echo  关闭本窗口不影响服务运行
echo ============================================
powershell -NoProfile -Command "Get-Content -Path 'D:\十尾鲜BI\shixian-bi\src\logs\app.log' -Wait -Tail 50 -Encoding UTF8"
pause >nul
