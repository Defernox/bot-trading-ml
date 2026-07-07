# install_taches_planifiees.ps1 — À LANCER UNE FOIS PAR TOI (clic droit →
# Exécuter avec PowerShell, ou : powershell -ExecutionPolicy Bypass -File ce_fichier)
#
# Installe les 5 tâches planifiées du bot (auto-élévation UAC ci-dessous) :
#   MarketAgent-Startup       : relance le bot à CHAQUE ouverture de session (+1 min)
#                               → survit aux redémarrages PC / mises à jour Windows
#   MarketAgent-Backup        : sauvegarde data/ chaque jour à 23h30 (rotation 14 j)
#   MarketAgent-Watchdog      : sonde le stack toutes les 10 min, alerte Discord si mort
#                               + relance auto si data\watchdog_autorestart.flag existe
#   MarketAgent-MomentumPaper : run paper momentum chaque jour à 22h15 (après clôture US)
#   MarketAgent-Allocator     : allocateur passif réactif, chaque jour à 20h00 (US ouvert) ;
#                               ne rééquilibre QUE si dû (mensuel ou changement de régime VIX)
#
# Désinstallation : schtasks /delete /tn "MarketAgent-Backup" /f   (idem pour les autres)

# Auto-élévation : créer une tâche au logon nécessite les droits admin. Si on n'est
# pas admin, on relance ce script élevé (une seule fenêtre UAC à accepter).
if (-not ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Start-Process powershell -Verb RunAs -ArgumentList "-NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`""
    exit
}

$ma = "C:\Users\maxim\market_agent"

schtasks /create /f /tn "MarketAgent-Backup" /sc daily /st 23:30 `
    /tr "powershell -NoProfile -ExecutionPolicy Bypass -File $ma\tools\backup_data.ps1"

schtasks /create /f /tn "MarketAgent-Watchdog" /sc minute /mo 10 `
    /tr "cmd /c cd /d $ma && venv\Scripts\python.exe tools\watchdog.py"

# Au logon : relance le stack après un redémarrage / une MAJ Windows (le verrou
# mono-instance empêche un double lancement si le bot tourne déjà).
schtasks /create /f /tn "MarketAgent-Startup" /sc ONLOGON /delay 0001:00 `
    /tr "$ma\launch_bot.bat"

schtasks /create /f /tn "MarketAgent-MomentumPaper" /sc daily /st 22:15 `
    /tr "cmd /c cd /d $ma && venv\Scripts\python.exe -m momentum.main --mode paper"

# Allocateur passif réactif : tourne chaque jour pendant la séance US (marché ouvert
# requis pour exécuter) ; son déclencheur interne ne rééquilibre que si c'est dû.
schtasks /create /f /tn "MarketAgent-Allocator" /sc daily /st 20:00 `
    /tr "cmd /c cd /d $ma && venv\Scripts\python.exe allocator.py --live"

Write-Host ""
Write-Host "Tâches installées :" -ForegroundColor Green
schtasks /query /tn "MarketAgent-Startup" /fo list | Select-String "TaskName|Next Run|Prochaine|Logon|session"
schtasks /query /tn "MarketAgent-Backup" /fo list | Select-String "TaskName|Next Run|Prochaine"
schtasks /query /tn "MarketAgent-Watchdog" /fo list | Select-String "TaskName|Next Run|Prochaine"
schtasks /query /tn "MarketAgent-MomentumPaper" /fo list | Select-String "TaskName|Next Run|Prochaine"
schtasks /query /tn "MarketAgent-Allocator" /fo list | Select-String "TaskName|Next Run|Prochaine"
Write-Host ""
Write-Host "Test immédiat du backup (optionnel) :" -ForegroundColor Yellow
Write-Host "  schtasks /run /tn MarketAgent-Backup"
pause
