<#
stop_bot.ps1 — Arrete COMPLETEMENT le bot Market Agent.

  1) Desarme la relance auto (data\watchdog_autorestart.flag).
  2) Tue l'ARBRE COMPLET de start.py (le superviseur) via taskkill /T : sinon il
     RESSUSCITE ses modules des qu'on les tue un par un. On vise le proprietaire
     du verrou 47791 (= start.py), ce qui emporte tous ses enfants d'un coup.
  3) Balaie les python market_agent restants (orphelins / autre session).

  Auto-eleve (UAC) : le bot peut tourner en SESSION 0 (relance watchdog), donc en
  haute integrite, inaccessible sans droits admin.
#>

if (-not ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Start-Process powershell -Verb RunAs -ArgumentList "-NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`""
    exit
}

$root = 'C:\Users\maxim\market_agent'
Write-Host '============================================================'
Write-Host '   ARRET DU BOT MARKET AGENT'
Write-Host '============================================================'

# 1) Desarmer la relance auto.
$flag = Join-Path $root 'data\watchdog_autorestart.flag'
if (Test-Path $flag) {
    Remove-Item $flag -Force -ErrorAction SilentlyContinue
    Write-Host '[1/3] Relance auto DESACTIVEE.'
} else {
    Write-Host '[1/3] Relance auto deja desactivee.'
}

# 2) Tuer l'ARBRE des proprietaires des verrous (start.py + tous ses modules).
#    taskkill /T tue le process ET toute sa descendance -> pas de resurrection.
$pids = Get-NetTCPConnection -LocalPort 47791,47792,8000 -State Listen -ErrorAction SilentlyContinue |
        Select-Object -ExpandProperty OwningProcess -Unique
foreach ($procId in $pids) {
    Start-Process -FilePath taskkill -ArgumentList '/F','/T','/PID',$procId -NoNewWindow -Wait -ErrorAction SilentlyContinue
}
Write-Host '[2/3] Superviseur + modules stoppes (arbre complet).'

# 3) Balayage de securite : tout python market_agent encore vivant.
Start-Sleep -Milliseconds 800
$rest = Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
        Where-Object { $_.CommandLine -and $_.CommandLine -like '*market_agent*' }
foreach ($p in $rest) { Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue }
Write-Host ('[3/3] Balayage : {0} process restant(s) traite(s).' -f @($rest).Count)

Start-Sleep -Seconds 2
$still = Get-NetTCPConnection -LocalPort 47791,47792,8000 -State Listen -ErrorAction SilentlyContinue
if ($still) {
    Write-Host ''
    Write-Host 'ATTENTION : des ports du bot ecoutent encore !' -ForegroundColor Red
} else {
    Write-Host ''
    Write-Host 'CONFIRME : le bot est completement arrete.' -ForegroundColor Green
}
Write-Host ''
Write-Host 'Pour le relancer : double-clic sur le raccourci "Market Agent".'
Start-Sleep -Seconds 8
