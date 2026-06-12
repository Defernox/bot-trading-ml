# market_agent — instructions Claude

**Doc de référence : `CONTEXT.md`** (architecture, pièges, état). Ne PAS le relire
en entier systématiquement — y chercher (Grep) la section utile.

## Économie de tokens (préférence utilisateur)
- Lire les fichiers de façon ciblée (offset/limit, Grep d'abord), jamais de re-lecture après édition.
- Réutiliser le cache : données OHLCV dans `data/momentum_cache/`, dataset ML dans `data/momentum/`.
- Réponses concises, tableaux pour les comparaisons de runs.

## Commandes essentielles
```powershell
.\venv\Scripts\python.exe -m pytest tests\ -q                 # suite complète (~340 tests)
.\venv\Scripts\python.exe -m momentum.main --mode backtest    # backtest stratégie momentum
.\venv\Scripts\python.exe -m momentum.main --mode paper       # run paper quotidien
.\venv\Scripts\python.exe check_api_keys_live.py              # vérifier les clés API
```
TOUJOURS `venv\Scripts\python.exe` (jamais `python` global). Lancer pytest depuis la racine du projet.

## Règles dures
- JAMAIS de remplacement regex PowerShell sur les .py (Get-Content lit en ANSI →
  réécriture casse l'UTF-8/accents). Toujours l'outil Edit. (Incident du 12/06.)
- Le bot tourne souvent EN LIVE (paper) : ne jamais tuer ses process sans demander ;
  vérifier les verrous avec `Get-NetTCPConnection -LocalPort 47791,47792`.
- 4 tests `test_single_instance` échouent quand le bot tourne (verrous pris) — normal.
- Entry points : `sys.stdout.reconfigure(utf-8)`. Python 3.14 : pas de pandas-ta (utiliser `ta`).
- Secrets dans `.env` uniquement ; `api_keys.py.status()` n'expose jamais les valeurs.
- Modifs de main.py/ml_bot/dashboard : effectives seulement au redémarrage du stack (le signaler).
- Trading : seul ml_bot trade ; momentum/ est paper-only, live verrouillé (Sharpe < 1).
