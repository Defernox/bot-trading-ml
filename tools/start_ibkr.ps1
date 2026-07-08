# start_ibkr.ps1 - Demarrage automatique d'IB Gateway via IBC (07/07/2026).
# NB : fichier volontairement SANS accents (PowerShell 5.1 lit les .ps1 sans
# BOM en ANSI -> les caracteres non-ASCII cassent les chaines).
#
# Appele par start.py au boot du stack (fire-and-forget). Logique :
#   1. Port 4002 (API Gateway paper) deja ouvert -> rien a faire.
#   2. IBC absent ou identifiants non remplis dans C:\IBC\config.ini -> on sort
#      SANS rien lancer (le bot tolere IBKR hors-ligne, pas de fenetre orpheline).
#   3. Sinon : lance C:\IBC\StartGateway.bat (login automatique) et attend
#      jusqu'a 3 min que le port s'ouvre.
#
# Test manuel :  powershell -ExecutionPolicy Bypass -File tools\start_ibkr.ps1

$port   = 4002
$ibcBat = "C:\IBC\StartGateway.bat"
$ibcIni = "C:\IBC\config.ini"

function Test-GatewayPort {
    $c = New-Object Net.Sockets.TcpClient
    try { $c.Connect("127.0.0.1", $port); $c.Close(); return $true }
    catch { return $false }
    finally { $c.Dispose() }
}

if (Test-GatewayPort) { Write-Output "IB Gateway deja actif (port $port)"; exit 0 }
if (-not (Test-Path $ibcBat)) { Write-Output "IBC non installe ($ibcBat) - demarrage auto saute"; exit 0 }

# Garde-fou : placeholders encore presents = identifiants pas configures
$cfg = Get-Content $ibcIni -Raw -ErrorAction SilentlyContinue
if (-not $cfg -or $cfg -match "TON_IDENTIFIANT_PAPER") {
    Write-Output "Identifiants IBKR non renseignes dans $ibcIni - demarrage auto saute"
    exit 0
}

Write-Output "$(Get-Date -Format 'HH:mm:ss') Lancement IB Gateway via IBC..."
Start-Process -FilePath $ibcBat -WindowStyle Minimized

for ($i = 1; $i -le 36; $i++) {          # ~3 min max (login + 2FA eventuel)
    Start-Sleep -Seconds 5
    if (Test-GatewayPort) {
        Write-Output "$(Get-Date -Format 'HH:mm:ss') IB Gateway pret (port $port ouvert apres $($i*5) s)"
        exit 0
    }
}
Write-Output "$(Get-Date -Format 'HH:mm:ss') Port $port toujours ferme apres 3 min - le bot continue sans IBKR"
exit 1
