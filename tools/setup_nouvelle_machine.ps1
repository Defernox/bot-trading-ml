# setup_nouvelle_machine.ps1 — Installation du bot sur une nouvelle machine
# (ex. ASUS N551 dédié 24/7). À lancer EN ADMINISTRATEUR depuis le repo cloné.
#
# PRÉREQUIS MANUELS (une fois) :
#   1. Windows 10/11 à jour
#   2. Python 3.14  : https://www.python.org/downloads/  (cocher "Add to PATH")
#   3. Git          : https://git-scm.com/download/win
#   4. GitHub CLI   : winget install GitHub.cli   puis   gh auth login
#   5. Cloner       : gh repo clone Defernox/market_agent C:\market_agent
#   6. IB Gateway   : https://www.interactivebrokers.com (paper, port 4002)
#   7. (Optionnel)  : Ollama + llama3.2 si >= 16 Go RAM (sinon le bot s'en passe)
#
# Puis :  powershell -ExecutionPolicy Bypass -File C:\market_agent\tools\setup_nouvelle_machine.ps1
#
# ⚠️ APRÈS MIGRATION : ne PLUS JAMAIS lancer le bot sur l'ancien PC
#    (2 stacks = conflits Alpaca "connection limit" + clientId IBKR).

$ErrorActionPreference = "Stop"
$root = Split-Path $PSScriptRoot -Parent
Set-Location $root
Write-Host "=== Installation market_agent sur $env:COMPUTERNAME ($root) ===" -ForegroundColor Cyan

# ── 1. Vérifications ─────────────────────────────────────────
$os = [System.Environment]::OSVersion.Version
if ($os.Major -lt 10) { throw "Windows 10+ requis (détecté : $os)" }
$ram = [math]::Round((Get-CimInstance Win32_ComputerSystem).TotalPhysicalMemory / 1GB)
Write-Host "RAM : $ram Go $(if ($ram -lt 8) {'⚠️ < 8 Go : désactiver Ollama/Market Explainer'} else {'OK'})"
$py = (Get-Command python -ErrorAction Stop).Source
Write-Host "Python : $py ($(python --version))"

# ── 2. Environnement virtuel + dépendances épinglées ────────
if (-not (Test-Path "$root\venv")) {
    Write-Host "Création du venv..." -ForegroundColor Yellow
    python -m venv venv
}
& "$root\venv\Scripts\python.exe" -m pip install --upgrade pip --quiet
Write-Host "Installation des dépendances (requirements.lock)..." -ForegroundColor Yellow
& "$root\venv\Scripts\python.exe" -m pip install -r requirements.lock --quiet

# ── 3. Restauration des données (backup de l'ancien PC) ─────
if (-not (Test-Path "$root\.env")) {
    $zip = Read-Host "Chemin du zip de backup (market_agent_data_YYYYMMDD.zip), ou Entrée pour passer"
    if ($zip -and (Test-Path $zip)) {
        Expand-Archive -Path $zip -DestinationPath $root -Force
        Write-Host "Backup restauré (data/, .env, états)" -ForegroundColor Green
    } else {
        Write-Host "⚠️ Pas de backup restauré — copier .env et data/ manuellement !" -ForegroundColor Red
    }
}

# ── 4. Anti-veille (portable 24/7 : couvercle fermé = on continue) ──
powercfg /change standby-timeout-ac 0
powercfg /change hibernate-timeout-ac 0
powercfg /change monitor-timeout-ac 10
powercfg /setacvalueindex SCHEME_CURRENT SUB_BUTTONS LIDACTION 0   # couvercle : ne rien faire
powercfg /setactive SCHEME_CURRENT
Write-Host "Alimentation : veille désactivée, couvercle fermable" -ForegroundColor Green

# ── 5. Tâches planifiées + démarrage au boot + relance auto ─
& powershell -NoProfile -ExecutionPolicy Bypass -File "$root\tools\install_taches_planifiees.ps1"
schtasks /create /f /tn "MarketAgent-Boot" /sc onstart /delay 0001:00 `
    /tr "cmd /c cd /d $root && launch_bot.bat"
New-Item -ItemType File -Force "$root\data\watchdog_autorestart.flag" | Out-Null
Write-Host "Boot auto + watchdog autorestart activés" -ForegroundColor Green

# ── 6. Dashboard accessible depuis le LAN ────────────────────
[Environment]::SetEnvironmentVariable("DASHBOARD_HOST", "0.0.0.0", "Machine")
netsh advfirewall firewall add rule name="MarketAgent Dashboard 8000" `
    dir=in action=allow protocol=TCP localport=8000 | Out-Null
$ip = (Get-NetIPAddress -AddressFamily IPv4 |
       Where-Object {$_.IPAddress -like "192.168.*" -or $_.IPAddress -like "10.*"} |
       Select-Object -First 1).IPAddress
Write-Host "Dashboard LAN : http://${ip}:8000 (réseau domestique uniquement)" -ForegroundColor Green

# ── 7. Tests ─────────────────────────────────────────────────
Write-Host "Suite de tests..." -ForegroundColor Yellow
& "$root\venv\Scripts\python.exe" -m pytest tests -q

Write-Host ""
Write-Host "=== Installation terminée ===" -ForegroundColor Cyan
Write-Host @"
RESTE À FAIRE À LA MAIN :
  1. Lancer IB Gateway (paper, port 4002) et cocher l'auto-restart dans ses options
  2. Premier lancement : launch_bot.bat  (ou redémarrer le PC : la tâche Boot s'en charge)
  3. Vérifier le dashboard : http://${ip}:8000
  4. SUR L'ANCIEN PC : ne plus jamais lancer le bot (supprimer le raccourci bureau
     et désactiver ses tâches MarketAgent-* : schtasks /change /tn <nom> /disable)
"@
pause
