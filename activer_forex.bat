@echo off
chcp 65001 >nul
title Activer le forex - Market Agent
cd /d C:\Users\maxim\market_agent
venv\Scripts\python.exe check_forex_permission.py
echo.
pause
