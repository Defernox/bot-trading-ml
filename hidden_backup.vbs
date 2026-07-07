' Lanceur invisible de la sauvegarde des donnees (quotidien).
CreateObject("Wscript.Shell").Run "powershell -NoProfile -ExecutionPolicy Bypass -File C:\Users\maxim\market_agent\tools\backup_data.ps1", 0, False
