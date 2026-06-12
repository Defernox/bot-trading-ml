# backup_data.ps1 — Sauvegarde quotidienne des données du bot (lot D2).
# Le CODE est dans git+GitHub ; les DONNÉES (alerts.db, états, modèles, .env)
# n'existaient nulle part ailleurs. Zip quotidien + rotation 14 jours.
# Planifié par Task Scheduler (tâche "MarketAgent-Backup", 23h30).

$ErrorActionPreference = "Stop"
$root   = "C:\Users\maxim\market_agent"
$dest   = "C:\Users\maxim\market_agent_backups"
$stamp  = Get-Date -Format "yyyyMMdd"
$target = Join-Path $dest "market_agent_data_$stamp.zip"

New-Item -ItemType Directory -Force $dest | Out-Null

# data/ (sans les caches reconstructibles), modèles ML, états racine, secrets
$staging = Join-Path $env:TEMP "ma_backup_$stamp"
Remove-Item $staging -Recurse -Force -ErrorAction SilentlyContinue
New-Item -ItemType Directory -Force "$staging\data" | Out-Null

Get-ChildItem "$root\data" -File | Copy-Item -Destination "$staging\data"
foreach ($d in @("momentum")) {
    if (Test-Path "$root\data\$d") { Copy-Item "$root\data\$d" "$staging\data\$d" -Recurse }
}
if (Test-Path "$root\models") { Copy-Item "$root\models" "$staging\models" -Recurse }
foreach ($f in @(".env", "trade_log.json", "auto_trade.json", "user_config.json")) {
    if (Test-Path "$root\$f") { Copy-Item "$root\$f" $staging }
}

Compress-Archive -Path "$staging\*" -DestinationPath $target -Force
Remove-Item $staging -Recurse -Force

# Rotation : ne garder que 14 jours
Get-ChildItem $dest -Filter "market_agent_data_*.zip" |
    Where-Object { $_.LastWriteTime -lt (Get-Date).AddDays(-14) } |
    Remove-Item -Force

Write-Output "Backup OK : $target ($([math]::Round((Get-Item $target).Length/1MB,1)) MB)"
