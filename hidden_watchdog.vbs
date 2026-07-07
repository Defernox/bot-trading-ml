' Lanceur invisible du watchdog (verifie que le bot tourne, toutes les 10 min).
CreateObject("Wscript.Shell").Run "cmd /c cd /d C:\Users\maxim\market_agent && venv\Scripts\python.exe tools\watchdog.py", 0, False
