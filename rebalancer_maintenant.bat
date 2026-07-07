@echo off
REM ============================================================
REM  Rebalancer l'allocateur MAINTENANT (paper trading).
REM  - Ramene les ETF SPY/IEF/GLD/DBC a leur cible (50%% du compte)
REM  - Ne touche JAMAIS aux actions du bot ML ni aux ETF du DCA
REM  - Necessite : marche US ouvert (15h30-22h00 heure de Paris)
REM  Sans ce fichier, le reequilibrage se fait automatiquement
REM  (tache planifiee quotidienne de 20h00, au plus tard le 20/07).
REM ============================================================
cd /d "%~dp0"
venv\Scripts\python.exe allocator.py --live --force
echo.
pause
