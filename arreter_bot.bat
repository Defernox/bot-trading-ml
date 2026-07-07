@echo off
REM Arrete le bot Market Agent (desarme la relance auto + tue le stack).
REM Delegue a stop_bot.ps1 qui s'auto-eleve en admin : le bot peut tourner en
REM Session 0 (relance watchdog) et n'est killable qu'avec les droits admin.
powershell -NoProfile -ExecutionPolicy Bypass -File "C:\Users\maxim\market_agent\tools\stop_bot.ps1"
