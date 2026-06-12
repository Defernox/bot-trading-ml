# install_taches_planifiees.ps1 — À LANCER UNE FOIS PAR TOI (clic droit →
# Exécuter avec PowerShell, ou : powershell -ExecutionPolicy Bypass -File ce_fichier)
#
# Installe les 3 tâches planifiées du bot :
#   MarketAgent-Backup        : sauvegarde data/ chaque jour à 23h30 (rotation 14 j)
#   MarketAgent-Watchdog      : sonde le stack toutes les 10 min, alerte Discord si mort
#   MarketAgent-MomentumPaper : run paper momentum chaque jour à 22h15 (après clôture US)
#
# Désinstallation : schtasks /delete /tn "MarketAgent-Backup" /f   (idem pour les autres)

$ma = "C:\Users\maxim\market_agent"

schtasks /create /f /tn "MarketAgent-Backup" /sc daily /st 23:30 `
    /tr "powershell -NoProfile -ExecutionPolicy Bypass -File $ma\tools\backup_data.ps1"

schtasks /create /f /tn "MarketAgent-Watchdog" /sc minute /mo 10 `
    /tr "cmd /c cd /d $ma && venv\Scripts\python.exe tools\watchdog.py"

schtasks /create /f /tn "MarketAgent-MomentumPaper" /sc daily /st 22:15 `
    /tr "cmd /c cd /d $ma && venv\Scripts\python.exe -m momentum.main --mode paper"

Write-Host ""
Write-Host "Tâches installées :" -ForegroundColor Green
schtasks /query /tn "MarketAgent-Backup" /fo list | Select-String "TaskName|Next Run|Prochaine"
schtasks /query /tn "MarketAgent-Watchdog" /fo list | Select-String "TaskName|Next Run|Prochaine"
schtasks /query /tn "MarketAgent-MomentumPaper" /fo list | Select-String "TaskName|Next Run|Prochaine"
Write-Host ""
Write-Host "Test immédiat du backup (optionnel) :" -ForegroundColor Yellow
Write-Host "  schtasks /run /tn MarketAgent-Backup"
pause
