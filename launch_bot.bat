@echo off
chcp 65001 >nul
title Market Agent - Bot de trading
cd /d C:\Users\maxim\market_agent

echo ============================================================
echo   MARKET AGENT - Demarrage
echo ============================================================
echo.

REM Verifier que le python du venv existe
if not exist "venv\Scripts\python.exe" (
    echo [ERREUR] Python du venv introuvable : venv\Scripts\python.exe
    echo   Le venv est peut-etre absent ou deplace.
    pause
    exit /b 1
)

REM Ouvrir le dashboard dans le navigateur apres 10 secondes
REM (laisse le temps au serveur de demarrer)
start "" /b cmd /c "timeout /t 10 >nul & start http://localhost:8000"

echo Lancement de tous les modules (agent, ML, Discord, dashboard)...
echo Le dashboard s'ouvrira tout seul dans le navigateur (~10s).
echo.
echo   ^>^>^> Ferme cette fenetre (ou Ctrl+C) pour TOUT arreter ^<^<^<
echo.

REM IMPORTANT : on appelle le python du venv DIRECTEMENT.
REM Pas de "activate" : evite que "python" pointe vers le Python global
REM ou le stub Microsoft Store (sous-process qui planteraient sans dependances).
REM (sans --ml-dry-run : le bot ML passe de VRAIS ordres en paper trading)
venv\Scripts\python.exe start.py

echo.
echo ============================================================
echo   Bot arrete. Appuie sur une touche pour fermer.
echo ============================================================
pause
