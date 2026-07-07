@echo off
title Rendre invisible - Market Agent

REM --- Demande automatique des droits administrateur (fenetre UAC) ---
net session >nul 2>&1
if %errorlevel% neq 0 (
    echo Demande des droits administrateur... clique OUI dans la fenetre Windows.
    powershell -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
    exit /b
)

echo ============================================================
echo   Desactivation des fenetres noires du Market Agent
echo ============================================================
echo.

echo [1/5] Startup...
powershell -NoProfile -Command "Set-ScheduledTask -TaskName 'MarketAgent-Startup' -Action (New-ScheduledTaskAction -Execute 'wscript.exe' -Argument 'C:\Users\maxim\market_agent\launch_bot_hidden.vbs') | Out-Null"

echo [2/5] Watchdog...
powershell -NoProfile -Command "Set-ScheduledTask -TaskName 'MarketAgent-Watchdog' -Action (New-ScheduledTaskAction -Execute 'wscript.exe' -Argument 'C:\Users\maxim\market_agent\hidden_watchdog.vbs') | Out-Null"

echo [3/5] Allocator...
powershell -NoProfile -Command "Set-ScheduledTask -TaskName 'MarketAgent-Allocator' -Action (New-ScheduledTaskAction -Execute 'wscript.exe' -Argument 'C:\Users\maxim\market_agent\hidden_allocator.vbs') | Out-Null"

echo [4/5] MomentumPaper...
powershell -NoProfile -Command "Set-ScheduledTask -TaskName 'MarketAgent-MomentumPaper' -Action (New-ScheduledTaskAction -Execute 'wscript.exe' -Argument 'C:\Users\maxim\market_agent\hidden_momentum.vbs') | Out-Null"

echo [5/5] Backup...
powershell -NoProfile -Command "Set-ScheduledTask -TaskName 'MarketAgent-Backup' -Action (New-ScheduledTaskAction -Execute 'wscript.exe' -Argument 'C:\Users\maxim\market_agent\hidden_backup.vbs') | Out-Null"

echo.
echo ============================================================
echo   Termine ! Plus aucune fenetre noire ne s'ouvrira.
echo   Tu peux fermer cette fenetre.
echo ============================================================
pause
