# market_agent — Contexte projet

Bot de surveillance des marchés + trading ML multi-broker + suivi institutionnel (whales 13F).
**Lancement : double-clic sur le raccourci bureau "Market Agent"** (→ `launch_bot.bat`).
État au 10/06/2026 : opérationnel, **US (Alpaca) + actions EU (IBKR) en live paper**, forex désactivé (permission IBKR en attente). 269 tests OK.
Clés data TOUTES actives : FRED, NewsAPI, FMP, Alpha Vantage, Polygon (vérif : `check_api_keys_live.py`).

## Stack
- Python 3.14 / Windows / `C:\Users\maxim\market_agent\` — venv : `venv\Scripts\python.exe`
- FastAPI + uvicorn dashboard → `http://localhost:8000` (Bootstrap 5 + Chart.js, thème terminal, **temps réel 8 s**)
- Alpaca paper (actions US, bracket orders, qty entière) + WebSocket IEX (30 symboles max)
- IBKR paper via ib_async 2.1.0 (suite d'ib_insync, archivé) + IB Gateway port 4002 (actions EU ; forex prêt mais désactivé)
- XGBoost + RandomForest, Kelly (fraction 0.25), walk-forward CV
- Discord webhook (alertes) + bot Discord interactif (Ollama llama3.2 local)
- `ta` lib (PAS pandas-ta — incompat 3.14), yfinance, Finnhub (insiders/prix)
- Alertes en SQLite `data/alerts.db`. Tous les entry points : `sys.stdout.reconfigure(utf-8)`

## Process (lancés par start.py, supervisés + relance auto)
```
launch_bot.bat → venv\Scripts\python.exe start.py        (live paper ; PAS --ml-dry-run)
  ├─ main.py         Surveillance prix/volume/VIX/insiders + scan whale 1×/j (thread bg)
  ├─ ml_bot.py       Bot ML (signaux XGBoost → risk manager → exécution dual-broker)
  └─ dashboard/app.py  Interface web :8000
start.py : PYTHONUTF8=1 aux enfants + garde anti-boucle-de-crash (5 relances/2min → pause 5min)
⚠️ Le venv python.exe est un LAUNCHER → 2 process/script dans Get-Process (1 launcher + 1 réel).
   3 composants + start.py = 8 python.exe pour UNE instance. NORMAL.
NB 07/07/2026 : discord_bot.py (explainer Ollama) RETIRÉ du lanceur — il paraphrasait des
messages déjà pédagogiques (« 👉 En clair »). Fichier conservé ; IA à la demande = onglet IA Chat.
```

### Verrous mono-instance (single_instance.py — sockets localhost)
- **2 verrous par SOCKET** (l'OS garantit l'exclusivité, libération AUTO à la mort du
  process même kill -9) : `market_agent` port 47791 (stack entier, start.py) et
  `ml_bot` port 47792 (anti-double-trade).
- Double lancement du stack (double-clic raccourci pendant qu'il tourne) → message
  clair + exit 0. AVANT : 2 stacks tournaient → Alpaca « connection limit exceeded »
  en boucle, dashboard en crash-loop (port 8000 pris), IBKR « clientId déjà utilisé ».
- L'ancien verrou FICHIER ml_bot.lock était fail-open (lock périmé/exception → volé)
  → SUPPRIMÉ. Ne jamais revenir à un fichier PID.

## Améliorations structurelles (12/06/2026)
- **Git initialisé** (.gitignore : venv/data/logs/.env/états JSON). Committer par lots logiques.
- **config.py = loader** : watchlists/thresholds/notify/etc. vivent dans `config/config.yaml`
  (source unique, fail-fast). API `from config import THRESHOLDS...` inchangée.
- **Régime unifié** : `ml/market_regime.get_regime()` sans arg → tendance+VIX de
  momentum/regime.py (mapping BULL/NEUTRE/RISK_OFF → normal/stress/crise), repli VIX seul ;
  `get_regime(vix=x)` reste VIX-seul (tests). Flag `regime.use_trend_filter`.
- **Toggle auto-trade SUPPRIMÉ** du dashboard (badge "BOT ML SEUL") ; les endpoints
  /api/trading/toggle et /auto-trade refusent l'activation (410). Le système à règles est mort.
- **safe_json.dump_atomic** (tmp + os.replace) sur tous les fichiers d'état JSON.
- **main.py** : sleep 1s/ticker uniquement si appel Finnhub réel (pas si WebSocket) → passage ~5s.
- CLAUDE.md compact à la racine (instructions Claude, économie de tokens).
- **Lot A pro (12/06 soir)** : GZip dashboard + `/api/dashboard-state` (1 requête agrégée
  pour le refresh 8 s : ticker_bar+summary+alerts_stats+movers, `?metrics=true` 1 tick/4 ;
  les loaders JS acceptent du pré-chargé) ; bind 127.0.0.1 (DASHBOard_HOST pour LAN) ;
  `log_setup.py` (logs/<process>.log rotatifs — branché main/start/dashboard, erreurs en
  log.exception) ; `requirements.lock` (78 paquets épinglés).
  ⚠️ JAMAIS de regex PowerShell sur les .py (casse l'UTF-8) — outil Edit uniquement.
- **Lot B (12/06)** : dashboard découpé — app.py (120 l., composition) + services.py (caches
  SWR + producteurs) + routers/{market,alerts,trading,ml,system}.py ; index.html 1836→570 l.,
  CSS/JS extraits vers dashboard/static/ (cache navigateur, versioning ?v=mtime).
- **Lot C (12/06)** : ruff (pyproject.toml, E9/F/B/PLE) + hook .git/hooks/pre-commit
  (ruff+pytest avant chaque commit, bypass --no-verify) ; race _watchdog alpaca_stream
  corrigée (liaison explicite) ; constants.py (types alerte, statuts ML).
- **Lots D/E/F (13/06)** : remote GitHub privé https://github.com/Defernox/market_agent
  + CI Actions (ruff+pytest à chaque push) ; tools/backup_data.ps1 (zip data/ rotation
  14 j) ; tools/watchdog.py (sonde port 47791, alerte SYSTEME dédupliquée, relance auto
  via data/watchdog_autorestart.flag) ; alerte Discord crash-loop dans start.py ;
  reconcile.py (5 contrôles broker quotidiens via daily_summary : ordres orphelins,
  cash négatif, somme poches, doublons Alpaca/IBKR, dérive equity — skip si IBKR off) ;
  P&L par poche + ordres par stratégie dans le résumé (DCA et ML loguent log_trade) ;
  3 tâches planifiées via tools/install_taches_planifiees.ps1 (À LANCER PAR L'UTILISATEUR :
  backup 23h30, watchdog 10 min, momentum paper 22h15). Type alerte SYSTEME (push).
  requirements.txt corrigé (ta, pas pandas-ta) + ruff/matplotlib.
- **Pooling HTTP (17/06)** : `http_client.py` — `requests.Session` partagée (keep-alive +
  pool de connexions) pour tous les appels REST récurrents → moins de poignées de main
  TCP/TLS, appels plus rapides après le premier. ⚠️ **Sécurité ordres** : retries
  automatiques sur les **GET uniquement** (`allowed_methods={"GET"}`, status 429/5xx) — les
  **POST d'ordres ne sont JAMAIS rejoués** (zéro doublon). Modules routés : market_data,
  trading_engine, whale_tracker, ml/execution_engine, ml/alert_system, discord_alert.
  Les appels Ollama et les scripts one-shot (check_api_keys_live, test_push) restent en
  `requests` direct (pooling sans intérêt). ⚠️ Tests : patcher `http_client.get/post`
  (et non plus `requests.get/post`).
- **Relance auto + optis (18/06)** : `tools/watchdog.py` peut RELANCER le stack si
  le flag `data/watchdog_autorestart.flag` existe (créé = ON ; son **contenu = délai
  de grâce en minutes**, défaut 10). 1re détection ne relance jamais (anti-blip) ;
  relance sur la sonde suivante si arrêt confirmé ≥ grâce. Maintenance volontaire :
  SUPPRIMER le flag d'abord (sinon le bot revient seul). ⚠️ **Bug corrigé** :
  `stack_running()` testait par `create_connection` → le backlog (1) du verrou
  single_instance (qui n'`accept()` jamais) se remplissait au fil des sondes
  (1/10 min) → faux « stack absent » → aurait relancé/alerté un bot vivant.
  Désormais test par **BIND** (sémantique exacte du verrou). Tâche planifiée
  MarketAgent-Watchdog déjà installée (toutes les 10 min).
  Optis sûres : `market_data._cache` borné (`_CACHE_MAX=256`, purge LRU — les
  recherches news libres créaient des clés à l'infini) ; `services._build_price`
  réutilise un seul `yf.Ticker` (history + fast_info). **NON faites volontairement** :
  parallélisation de la boucle ML (races sur `_cycle_orders`/cash → risque de
  sur-trading) et passage du dashboard en SSE (gain marginal, polling bien mitigé).
- **Démarrage auto au boot (18/06)** : tâche `MarketAgent-Startup` (ONLOGON +1 min →
  `launch_bot.bat`) ajoutée à `tools/install_taches_planifiees.ps1` (4 tâches ; le
  script s'AUTO-ÉLÈVE en UAC — créer une tâche au logon exige admin). Couvre les
  redémarrages PC + MAJ Windows (via ARSO = re-connexion auto après update, réglage
  Windows par défaut). Le verrou mono-instance évite un double lancement.
  ⚠️ À INSTALLER PAR L'UTILISATEUR : relancer le script installeur (1 UAC à accepter).
  Non couvert sans connexion auto Windows : reboot/coupure de courant où personne ne
  se reconnecte (compromis sécurité → décision utilisateur, ÉCARTÉ).
- **Arrêt manuel + piège SESSION 0 (corrigé 18/06)** : `launch_bot.bat` ré-arme le flag à
  chaque démarrage (start = bot ON + relance auto ON). ⚠️ Le watchdog tourne en **SESSION 0**
  (tâche `/sc minute`) ; il relançait le bot EN session 0 → bot **invisible et NON killable**
  par l'utilisateur (`Stop-Process` « Accès refusé » sans admin). Corrigé :
  `watchdog._launch_stack` relance via `schtasks /run /tn MarketAgent-Startup` (tâche ONLOGON
  interactive) → bot dans la session utilisateur, visible/contrôlable. Arrêt propre :
  `arreter_bot.bat` → `tools/stop_bot.ps1` (**auto-élévation UAC** : supprime le flag +
  `Stop-Process` tous les python `*market_agent*`, toutes sessions). Fermer la fenêtre seule =
  arrêt temporaire (relance ~10-20 min). Raccourci Bureau « Market Agent - STOP » → arreter_bot.bat.
  ⚠️ Les relances watchdog ne sont visibles QUE si la tâche Startup est installée.
- **Tearsheets — Phase A backtesting (19/06)** : `tearsheet.py` (racine, réutilisable) →
  rapport HTML quantstats (Sharpe glissant, heatmap rendements mensuels, courbe underwater,
  distribution, alpha/bêta vs benchmark) à partir de N'IMPORTE QUELLE courbe d'equity.
  Headless (matplotlib `Agg`), zéro réseau (benchmark passé en argument). Branché au momentum :
  `python -m momentum.main --mode backtest --tearsheet` → `data/reports/tearsheet_momentum.html`.
  quantstats 0.0.81 OK py3.14 (ajout pur : matplotlib+seaborn, n'upgrade PAS pandas/numpy).
  Tests : `test_tearsheet.py` (helper `_to_returns`).
- **Backtester ML — Phase B (19/06)** : `ml/backtest.py` valide la STRATÉGIE ML end-to-end
  (le chaînon manquant : seul le classifieur était validé en AUC). Anti-look-ahead STRICT :
  cible = rendement futur ; WALK-FORWARD (modèle ré-entraîné sur le passé seul, gap=5j →
  probas 100 % OOS) ; scaler+sélection fittés sur le train ; exécution à l'OPEN J+1 ; coûts
  fee+slippage. Réutilise feature_engineering / ml_model / risk_manager (Kelly, stops). Sort
  un `BacktestResult` → mêmes `compute_metrics` + tearsheet + verdict d'acceptation
  (Sharpe≥1, DD≤25 %, PF≥1.3, bat SPY). CLI : `python -m ml.backtest [--tickers --start --end
  --folds --history-start --tearsheet]`. ⚠️ Historique borné à 2010+ (sinon le walk-forward
  part de 1982 via AMD et n'atteint jamais le récent). Limites ASSUMÉES documentées en tête
  de fichier (fillna médiane, FRED dernière révision, biais du survivant, max_hold). Tests :
  `test_ml_backtest.py` (régime VIX + acceptation). Sortie : `data/reports/tearsheet_ml_strategy.html`.
- **Backtest ML — Phase C (19/06)** : fidélité au live + itération rapide.
  (1) **Kill-switch de drawdown** (`dd_kill`, défaut 15 % = MAX_DD_STOP du live) : bloque les
  nouvelles entrées tant que le drawdown ≥ seuil (les positions ouvertes restent gérées par
  leurs stops) → plafonne le DD du backtest (la v1 montrait ~40 % « brut »). (2) **Sensibilité
  aux coûts** : `--cost-mult` (ex. 2.0). (3) **Cache des probas OOS**
  (`data/ml_backtest_cache/*.parquet`, `--refresh` pour recalculer) → itérer sur la simulation
  sans ré-entraîner les centaines de modèles (~5 min). (4) **Dashboard** : tearsheets servis sur
  `http://localhost:8000/reports/...` (mount statique dans app.py). La sortie CLI affiche les
  raisons de sortie + les réglages (DD-kill / coûts / max_hold).
- **Tuning momentum « risque maîtrisé » (objectif B, 20/06)** : `tools/tune_momentum_risk.py`
  (charge les données 1×, rejoue N variantes, trie par Calmar) + `tools/validate_momentum_config.py`
  (validation temporelle année/année + 2 moitiés). **Adopté dans `momentum/config.yaml`** :
  `regime.vix_riskoff 26→23` + `regime.exposure_cap.BULL 1.00→0.80`. Effet validé : DD plein
  historique **16,8 %→9,8 %**, Calmar **0,48→0,76**, rendement quasi inchangé ; gain robuste
  **11/15 ans + les 2 moitiés** ; plateau stable 0,76-0,82 (≥0,84 = perdu). Coût : moins d'upside
  en marché haussier calme. ⚠️ Reste **PAPER-ONLY** (Sharpe ~0,6 < 1). Tests régime mis à jour
  (nouveaux seuils : NEUTRE = bande [22, 23), cap BULL 0,80).
- **Option 1 « cœur passif » + bot ML en PAUSE (objectif B, 20/06)** :
  `tools/backtest_passive_regime.py` (vectorisé, anti-look-ahead = VIX décalé d'1 j) compare
  SPY ± overlay régime VIX et 60/40 SPY/TLT au SPY buy&hold (2010-2026). Conclusions : le
  **timing VIX du SPY est quasi-NEUTRE** (coupe DD ET rendement ~1:1, Sharpe ~0,87 inchangé) ;
  la **DIVERSIFICATION 60/40 est le seul vrai gain risque-ajusté** (Sharpe 0,86→**1,00**, mais
  DD 27 % car 2022 a frappé actions+obligations). Aucune approche n'atteint « rendement SPY +
  petit DD ». **Synthèse session** : 60/40 (Sharpe 1,0) > SPY (0,86) > momentum risk-tuné
  (DD 9,8 %, Sharpe 0,62) > bot ML (sans edge). → **Bot ML mis en PAUSE de trading** :
  `launch_bot.bat` lance `start.py --ml-dry-run` (signaux calculés, plus d'ordres réels).
  Effectif au prochain redémarrage du stack.
  **Exploration diversification (20/06)** : `tools/backtest_passive_regime.py` (multi-actifs
  SPY/QQQ/IEF/TLT/GLD/DBC, rééquilibrage mensuel, 2007-2026 incluant 2008). Un panier
  « all-weather » (30 SPY / 40 IEF / 15 GLD / 15 DBC) + overlay régime VIX atteint
  **Sharpe 0,96 · DD 11,6 %** (vs SPY seul 0,63 · DD 55 %) → objectif B (DD < 20 %, Sharpe ~1)
  ATTEINT, au prix d'un rendement défensif (~5-7 %). **Conclusion stratégie** : pour
  « rendement régulier à risque maîtrisé », un PORTEFEUILLE PASSIF DIVERSIFIÉ bat tous les
  bots ; le momentum risk-tuné peut servir de satellite faible-DD. (Backtests simples : proxies
  ETF, rééq. mensuel, coûts simplifiés — directionnellement robustes, pas qualité gestion pro.)
- **Allocateur réactif — Phase 1 (20/06)** : `allocator.py` (+ `tests/test_allocator.py`, 10 tests)
  tient l'allocation « équilibré » validée (40 SPY / 30 IEF / 15 GLD / 15 DBC) et **pilote
  l'exposition par le régime VIX** (NORMAL 100 % / STRESS 60 % / CRISE 25 %, seuils 21/28).
  Stat backtest : Sharpe 0,92 · DD 12,5 % · CAGR 5,9 %. Logique PURE testée (régime, cibles,
  ordres avec bande de tolérance 3 % ; les actifs HORS cible sont TOUJOURS liquidés).
  `python allocator.py` = DRY-RUN (défaut, ne place rien) ; **`--live`** = exécution PAPER
  (Phase 2, 20/06) : ventes AVANT achats (close_position pour les hors-cible / notionnel sinon),
  **déclencheur** mensuel + changement de régime (`data/allocator_state.json`), garde-fou heures
  de marché, notif Discord. `--force` rééquilibre hors fenêtre. 14 tests.
  **Phase 3 (20/06)** : tâche planifiée `MarketAgent-Allocator` (quotidienne 20h00, `--live`)
  ajoutée à l'installeur — À RÉINSTALLER PAR L'UTILISATEUR. **Dashboard** : endpoint
  `/api/allocation` (SWR, `routers/trading.py`) + encart « Allocateur » (régime/expo/cible vs
  réel) sur la page Dashboard (vérifié au preview) ; ETF `IEF/TLT/GLD/DBC` ajoutés à
  `watchlists.allocation_etf` + `etf_no_insider` → barre de prix + cliquables. **1ᵉʳ
  rééquilibrage live exécuté** (20/20 ordres). Seul l'allocateur trade l'Alpaca paper (ML en
  pause `--ml-dry-run`). Preview dashboard : `.claude/launch.json` (config « dashboard-preview »).
- **Audit complet + correctifs (20/06)** : code sain (ruff 0 sur 16,7k lignes, 0 anti-pattern
  sécurité, SQL paramétré, secrets en `.env` seulement). Correctifs appliqués : **⚠️ fail-safe
  paper/live** (`trading_engine` + `ml/execution_engine` : endpoint LIVE seulement si
  `ALPACA_MODE == "live"` EXACT ; toute autre valeur → PAPER + warning — avant, « ≠ paper →
  live » basculait en réel sur une simple typo « Paper ») ; **hystérésis du régime** allocateur
  (`VIX_HYSTERESIS=2` : ne redescend de régime que sous seuil−bande, anti flip-flop ; passe le
  régime précédent via l'état) ; ruff F401 nettoyé. Mineur restant : `requirements.lock` sans
  quantstats ; `stream_symbols` ne priorise pas les positions tenues.

## Structure fichiers
```
config.py            WATCHLISTS (34 tickers, 6 secteurs), THRESHOLDS, STOCKS
main.py              Surveillance continue + scan whale quotidien (thread bg)
start.py             Lanceur multi-process (--no-ml, --ml-dry-run, --ml-retrain)
launch_bot.bat       venv python DIRECT (pas "python" global) + ouvre le navigateur
api_keys.py          Registre central 12 intégrations (status/is_configured/get/summary)
whale_tracker.py     Suivi 13F SEC EDGAR de 10 fonds (scan, diff, alertes)
stream_symbols.py    Sélection 30 symboles à streamer (priorisés whales)
ibkr_account.py      Lecture compte IBKR (NetLiquidation) — clientId 9, thread de fond, cache 30s
single_instance.py   Verrous mono-instance par socket (stack 47791, ml_bot 47792)
market_data.py       Sources externes : news NewsAPI (fallback yfinance), macro FRED, fondamentaux
                     FMP (/stable/ UNIQUEMENT — les /api/v3/ → 403 pour les comptes récents).
                     Cache TTL + dégradation propre sans clé. Jamais d'exception qui remonte.
check_api_keys_live.py     Vérifie chaque clé API optionnelle par une requête réelle (sans afficher les valeurs)
check_forex_permission.py  Teste la permission forex IBKR → crée data/forex_enabled.flag si OK
alert_db.py          SQLite alerts.db (insert_alerts/query_alerts/get_stats)
discord_alert.py     Embeds Discord + send_custom_alert() (→ Discord + alert_db)
trading_engine.py    Alpaca REST (système à RÈGLES — désactivé via auto_trade.json)
alpaca_stream.py     WebSocket prix temps réel (handlers async, thread daemon, cache)
finnhub_client.py    Client Finnhub + circuit breaker (stub gracieux si pas de clé)
price/volume/technical/vix/insider_monitor.py, insider_cluster.py   Monitors
ml/
  data_pipeline.py       OHLCV + macro FRED, cache parquet, normalize MultiIndex
  feature_engineering.py 30 features (tech+macro), fillna(0) si macro absente
  ml_model.py            XGBoost/RF, WalkForwardValidator, MODELS_DIR
  risk_manager.py        Kelly, stops, sizing actions + forex (lots/marge/ATR)
  portfolio_tracker.py   Sharpe 30j, max DD, allocation pockets
  execution_engine.py    Routage Alpaca(US)/IBKR(EU,forex) — AlpacaBroker + IBKRBroker
  alert_system.py        MLAlertSystem (signal/order/stop/drawdown) + _log_ml_signal
dashboard/app.py + templates/index.html
data/  alerts.db · ml_signals.json · portfolio_snapshots.json · whale_holdings.json · forex_enabled.flag(si forex OK)
tests/  (252 tests)
```

## Sentinelle : actualités, chocs de prix, résultats (12/11/2026, branche `sentinelle`, NON déployée)
- `ml/sentinelle.py` (règles pures : lexique → gravité 0-3, choc en σ du titre, `decider`,
  journal + bilan) · `exploitation/actualites.py` (fil Alpaca `v1beta1/news`, mêmes clés que
  les ordres, valeurs US seulement ; calendrier de résultats Yahoo) · `exploitation/veille.py`
  (`Veilleur.tour()` dans la boucle rapide toutes les 60 s, `veto()` avant chaque entrée ML,
  textes Telegram). Section `sentinelle:` de config.yaml. État : `data/sentinelle.json`.
- **Mode `observation` par défaut** : ne vend jamais, journalise ce qu'une vente aurait évité à
  5 séances (`/sentinelle`). `actif` = vend sur actualité GRAVE (3/3) confirmée par ≥ 1,5 σ de
  baisse. `auto` = vend une règle quand son bilan a ≥ 20 cas et une moyenne positive.
- **Pourquoi pas de vente sur simple choc de prix** : étude 2015→10/2026 sur les 21 titres du
  bot (1 034 chocs à −3 σ en séance) — vendre au seuil fait perdre 0,0 à 0,7 % en moyenne selon
  l'horizon, le cours est plus haut 5 séances après dans 56 % des cas. Ne pas « durcir » ce
  réglage sans un bilan qui le justifie.
- Toujours actifs quel que soit le mode : pas d'entrée 48 h sur un titre touché, pas d'entrée du
  tout 20 h après un choc de SPY (−2,5 σ), pas d'entrée à ≤ 2 séances des résultats.
- Ne touche QUE le satellite ML (registre) ; le noyau garde son régime macro.
- Jamais vérifié avec de vraies clés (celles du PC sont périmées) → sur le serveur :
  `docker compose exec -T bot python -m exploitation.actualites NVDA MSFT`.
- Telegram : `/positions`, `/risque`, `/actus`, `/sentinelle` en plus de `/etat /rapport /stop`.

## Noyau diversifié + satellite ML (revue stratégique du 06/11/2026) — LIRE EN PREMIER
Revue PDF (Downloads, « Revue stratégique du bot de trading, novembre 2026 ») : le ML a un
signal faible (AUC 0,576 au rejeu) sans avantage démontré → noyau diversifié 92 % + satellite
ML 8 % jusqu'à nouvelle validation. Le DCA est désactivé (`dca.enabled: false`, code gardé).
- **Noyau** `ml/noyau.py` (logique pure + état `/data/noyau.json`) appelé par `ml_bot._cycle_noyau`
  après interrupteur et limites du jour, AVANT le coupe-circuit DD et le filtre VIX du ML.
  Cibles en % de CHAQUE compte (`noyau.cibles`), tranches lundis 9/16/23/30 nov. (SGOV + DBC
  entiers à la tranche 1), puis rééquilibrage mensuel bande ±3 pts. Chaque ligne envoyée est
  notée aussitôt (jamais renvoyée après redémarrage). Jamais de vente hors univers (VT, ML, TTE.PA).
  Réserve : poche ML non investie + 0,5 %. Achats limités par `LIMITE_POSITION_NOYAU_PCT` (41 depuis le 06/11 : SGOV à 40 % d'un coup en escalade).
  Prévisualisation sans ordre : `python -m ml.noyau --plan [--positions fichier.json --date …]`
  (clientId IBKR 97 = `IB_CLIENT_ID_PLAN`, le bot reste connecté).
- **IBKR = résident européen, compte en EUR** : ETF US refusés (PRIIPs, erreur 201 constatée
  le 06/11 par what-if). Lignes UCITS EUR (`noyau.lignes.ibkr`) : SXR8.DE, PANX.PA, BTMA.AS,
  4GLD.DE, SXRS.DE, XEON.DE, IWDA.AS — `qualifyContracts` à chaque démarrage, contrat non
  résolu = ligne sautée + alerte ; devise de base ≠ EUR = noyau IBKR coupé + alerte.
- **Régime macro** `ml/regime_macro.py` : brent (Yahoo BZ=F) et taux_10a (FRED DGS10, lag 1)
  dans `macro_features` (PAS dans les features : `MACRO_COLS` figé). Escalade (Brent>120, VIX≥28,
  10a>5,25) → cibles défensives, plus d'entrée ML, rééquilibrage immédiat (pendant la montée :
  ventes + SGOV seulement) ; sortie après 5 séances sous 110/24/5 ; désescalade = Brent<85 sur
  10 séances ET fichier `/data/desescalade_ok`. Message Telegram à chaque changement.
- **Satellite ML** (`strategy.sizing`, `strategy.poches`, fonctions pures dans `ml/strategy.py`,
  mêmes appels live/backtest) : xgb et logit (`MLModel(model_type="logit")` = pipeline du rejeu),
  4 % chacun PAR COMPTE, 2 positions max, quart de Kelly réel (gains/pertes du rejeu) plafonné
  à 2 % ; un titre signalé par les deux → une position, au modèle de plus forte proba (repli
  sur l'autre si sa poche est pleine). Position > 1,25 × plafond → ramenée au plafond, stop et
  objectif reposés aux mêmes prix (`ExecutionEngine.reduire_position`). Registre : champs
  `modele` et `qty_commandee` (recalage des remplissages partiels). `min_cash_reserve: 0`.
- **Migration unique** (`ml_bot._migrer`, tracée dans noyau.json) : GLD et PANX.PA → noyau
  (stops annulés, retirés du registre), autres positions ML → xgb, AVGO 6 → 9.
- **Rejeu du mémoire intact** : sans les sections `sizing`/`poches`, `RiskManager.size_position`
  garde Kelly 6/4 + plancher ; les features relatives (`strategy.features.relatives`, false)
  n'apparaissent que si l'option est vraie ET qu'un contexte est fourni (le rejeu n'en fournit
  pas). Preuve : `tests/test_non_regression.py` (empreinte figée AVANT les changements) + rejeu
  complet relancé le 06/11 sur une copie : résultats identiques (comparer en numérique : `cmp`
  signale des fichiers différents à cause des fins de ligne).
- **Journal** `/data/journal_signaux.csv` (signaux ≥ seuil, exécutés ou non, motif) et
  `/data/journal_previsions.csv` (toutes les probas, pour l'AUC) ; maturité à 5 séances (excès sur
  l'univers us_stocks / cac40). **Rapport** mensuel Telegram (premier cycle du mois) et `/rapport` :
  P&L par poche (`/data/poches_flux.csv`, P&L = valeur + ventes − achats), écart aux cibles,
  excès moyen IC 95 % bootstrap, AUC. `/rapport` ne lit que des fichiers (fil Telegram).
- Features relatives → ré-entraînement automatique (modèle aux colonnes différentes) ; forcer :
  `docker compose exec bot python -m ml.reentrainer` puis `docker compose restart bot`.
- Backtest : `python -m ml.backtest --relatives oui|non` (poches + logit + qualité OOS des signaux).

## Refonte du 28/10/2026 — données fiables + live = backtest (LIRE AVANT DE TOUCHER AU BOT ML)
Principe : **changer la stratégie = `ml/strategy.py` + section `strategy:` de config.yaml**.
Données, exécution, brokers, journaux = plomberie, à ne plus toucher pour une idée de stratégie.
- **`ml/strategy.py`** (NOUVEAU) : seuil d'entrée (min_probability + bonus de régime), taille
  (fraction Kelly du CAPITAL du compte × régime), budget (cash − 10 % du capital), sortie
  (stop / objectif / `max_hold_days` = 20 j calendaires), coupe-circuit DD 15 %. Appelé par
  `ml_bot.py` ET `ml/backtest.py` (avant : constantes dupliquées et règles différentes).
- **`ml/market_calendar.py`** (NOUVEAU, sans dépendance) : séances NYSE/Euronext/forex + fériés.
  `last_complete_session`, `drop_incomplete`, `missing_sessions`, `decision_time` (= ouverture
  suivante), `is_open`.
- **Barres TERMINÉES uniquement** : `fetch_ohlcv(..., completed_only=True)` par défaut ; cache
  re-téléchargé s'il a été écrit avant la dernière clôture (+20 min). Le modèle ne voit plus la
  barre du jour en cours (volume partiel). `momentum.data_loader` : cache « barre capturée en
  séance » invalidé ; `current_regime(completed_only=True)` pour le bot ML.
- **Macro point-in-time** : `DataPipeline.fetch_macro_features()` (section `macro_features:` de
  config.yaml). VIX = `^VIX` et dollar = `DX-Y.NYB` (Yahoo, mêmes barres que les actions) ; taux
  FRED `T10Y2Y` (lag 1 séance) et `DFF` (lag 2, quotidien — remplace FEDFUNDS mensuel). Index =
  instant de DISPONIBILITÉ ; `merge_macro(..., ticker=)` prend la dernière valeur connue à
  l'instant de décision. `attrs["health"]` mesure le retard → alerte SYSTEME 1×/jour.
  ⚠️ `fetch_macro()` (ancien, FRED brut + `ffill(limit=30)`) n'est gardé QUE pour le rejeu figé
  `rejeu_memoire/` (reproductibilité du mémoire) — ne plus l'utiliser.
  Constat : VIXCLS FRED figé à 14,21 du 22 au 28/09 (réel 15,18→16,07) puis comblé après coup
  → entraînement sur vraies valeurs, décisions live sur valeurs figées. FEDFUNDS/CPI devenaient
  NaN ~30 lignes après leur date (→ médiane d'entraînement en live). DTWEXBGS : 3-7 j de retard.
- **Fraîcheur des cours** : `data_health()` ; un titre avec une séance manquante ou un cache
  périmé n'est PAS tradé (log + alerte SYSTEME 1×/jour).
- **Registre des positions ML** `data/ml_positions.json` (`ml/positions_book.py`) : le compte
  Alpaca est partagé (ML, DCA, allocateur) → le bot ne gère (stops, sorties, protections) QUE
  ses positions. Bootstrap au 1er démarrage depuis `logs/ml_trades.json` (achats réels) → au
  28/10 : MSFT, GOOGL, ASML (27/07). Réconcilié à chaque cycle (fermeture côté broker détectée).
  Clôture limitée à la quantité ML (`close_position(qty=)`).
- **Exécution** : bracket Alpaca en **GTC** (avant `day` → stop/objectif EXPIRAIENT le soir du
  jour d'achat : MSFT/GOOGL/ASML sans protection depuis juillet, MSFT +35 % au-delà de son
  objectif +16 %) ; jambes IBKR `tif=GTC` ; `ensure_protection()` repose stop+objectif (OCO)
  si absents ; `client_order_id` « ml-entry-… » ; IBKR : annulation des jambes avant clôture,
  reconnexion espacée (5→30 min), contrat introuvable mémorisé pour la journée.
- **Risque** : drawdown réel (courbe pontée du tracker → `current_drawdown()`) → coupe-circuit
  actif (avant : toujours 0) ; `approve()` reçoit le registre + matrice de prix 120 séances →
  contrôle de corrélation 0,70 ACTIF (comme déclaré en config) ; plus de notionnel négatif
  (cash à découvert) ni de « qty forcée à 1 » ; notionnel = qty × prix réellement engagé.
- **Modèles** : âge = vraie date d'entraînement (méta `saved_at`), plus l'heure de chargement ;
  modèle aux colonnes différentes → ré-entraîné. Seuil interne du modèle ignoré (un seul seuil).
- **Bruit** : alertes signal 1×/titre/séance (avant : chaque cycle), dérive d'allocation 1×/jour,
  anomalies z-score seulement récentes, historique des régimes momentum en DEBUG (31 % du log).
- **Système à règles** : `main.py` `RULES_TRADING_ENABLED = False` + `auto_trade.json` remis à
  false (il était resté à true depuis le 10/06 et achetait encore : TSLA, RTX = orphelins).
- **Changements de comportement assumés** (alignement sur le backtest/la config) : stress = seuil
  70 % (65 % + 5) au lieu de 65 % ; taille sur le capital (≈ 6 k$/ordre Alpaca au lieu de ~2 k$) ;
  sortie à 20 j ; ≤ 12 positions ; corrélation ≤ 0,70 ; décisions sur la clôture de la veille.
- Tests : `test_data_quality.py` (41) + `test_strategy_live.py` (31).

## Trading — état actuel
- **Seul trader = bot ML** (ml_bot.py). Le système à règles (trading_engine.auto_execute) est
  COUPÉ dans main.py (`RULES_TRADING_ENABLED = False`, 28/10/2026) en plus de `auto_trade.json`.
- **Routage** (execution_engine) : US (pas de suffixe) → Alpaca ; EU (.PA/.AS…) + forex (=X) → IBKR.
- **Flags ml_bot** : `TRADE_IBKR=True` (EU validé live), `TRADE_FOREX=False` (forex rejeté par IBKR,
  voir + bas). Forex activable sans redémarrage via `data/forex_enabled.flag` (→ `_forex_allowed()`).
- **Garde-fous** : section `strategy:` de config.yaml (max_orders_per_cycle 3, réserve 10 % du
  capital, ≤ 12 positions, notionnel min 200 $) ; budget décrémenté par broker et par cycle ;
  dedup sur positions (tout propriétaire) + ordres en attente + registre ML ; heures de marché
  vérifiées avant ordre/clôture.
- **Compta multi-compte unifiée** : capital total = Alpaca equity + IBKR NetLiquidation ; sizing
  par broker sur le CAPITAL du compte (ordre US → Alpaca, ordre EU → IBKR ~1 M$).

## Multi-broker IBKR (ib_async) — points clés
- ib_async (migration 11/2026) s'importe sans bricolage de boucle ; un THREAD (dashboard) doit
  quand même créer sa boucle avant de se connecter (`_ensure_event_loop` d'ibkr_account.py).
  ib_async 2.1.0 impose tzdata < 2026 (lock : tzdata==2025.3).
- Dashboard : appeler IBKR via `asyncio.to_thread(ibkr_account.get_account)` — PAS d'import direct
  dans la boucle uvicorn. Thread de fond garde le cache chaud (route non bloquante), timeout 4s + backoff.
- clientId : **9** (dashboard/ibkr_account) vs **1** (bot/execution_engine) — distincts obligatoire.
- Reconstruction ticker (`_contract_to_ticker`) : CASH→EURUSD=X, STK+SBF→MC.PA, + cache conId→ticker.
  Indispensable au dedup (sinon IBKR renvoie "MC" ≠ "MC.PA" → rachat en boucle).
- Ordres EU : prix arrondis au **tick variable Euronext** (`_round_to_tick` via reqMarketRule) +
  routage **SMART** (`Stock(sym,"SMART",cur,primaryExchange=...)`) — sinon IBKR annule le bracket.
- NÉCESSITE IB Gateway lancé+connecté (port 4002). Il se délogue après un délai → relancer.
  Surveillance auto : ibkr_account alerte Discord+dashboard à la déconnexion/reconnexion.

## Stratégie adaptative (analyse marché 10/06/2026)
- **Contexte** : VIX 22 (+23%/1m, régime STRESS), CPI US en réaccélération (4.17% YoY vs
  3.78%), publication CPI imminente ; SPY -1.9%/1m mais +7.6%/3m (correction dans tendance
  haussière) ; force relative EU (CAC +1.8%/1m) cohérente avec les signaux ML EU ;
  portefeuille 92% cash, poche passive_etf 0.7% vs cible 50%.
- **Filtre de régime VIX** (`ml/market_regime.py`, config `regime:`) — 3 niveaux :
  NORMAL (<21) standard · STRESS (21-28) seuil prob +5 pts ET tailles ×0.6 ·
  CRISE (≥28) AUCUNE nouvelle entrée (stops gérés). VIX yfinance cache 10 min,
  indisponible → normal. Alerte Discord à chaque changement de régime.
  Intégré dans ml_bot : `_regime` calculé 1×/cycle, seuil `MIN_PROB+prob_bonus`,
  capital de sizing ×`size_mult`.
- **DCA passif** (config `dca:`, `ml_bot._maybe_dca`) : la poche passive ne se remplit
  jamais via les signaux ML → tranche de 2% du cash Alpaca **répartie sur plusieurs ETF**
  (`etfs:` SPY 45% / QQQ 30% / VT 25%) si dérive >20 pts sous la cible, demi-tranche en
  stress, rien en crise, marché US ouvert requis. **Espacée de `min_days_between` jours**
  (défaut 3 — plus quotidien) ; tampon `data/last_dca.txt` (compare les dates).
  Ordres via `trading_engine.place_simple_order` (market notional SANS bracket, 1 par ETF).
  Rétro-compat : `etf: SPY` simple encore accepté (`_dca_etf_weights`).
  ⚠️ Pourquoi multi-ETF + espacé : le DCA quotidien tout-SPY dominait le flux d'ordres
  et donnait l'impression que "le bot ne trade que du SPY" (alors qu'il tient 13 US + 5 EU).

## Sizing EU / cash IBKR (corrigé 15/06)
- **Bug qty=1 / notionnel $0** : si IB Gateway avait un hoquet pendant la lecture du
  compte (`_get_account_state`), `i_cash=0` → budget EU du cycle nul → `size_position`
  retombait sur `qty=max(1,0)=1`. D'où MC.PA/OR.PA/AIR.PA accumulés 1 action à la fois
  (~$5k) alors que PANX/KER avaient ~$50k (sizés quand le cash était lu correctement).
- **Fix 1** : `_last_ibkr_cash` mémorise le dernier cash IBKR connu ; si la lecture
  échoue OU renvoie 0 alors que NetLiquidation>0, on réutilise cette valeur.
- **Fix 2** : `MIN_ORDER_NOTIONAL=200` — un ordre sous ce seuil (budget broker ~0) est
  REPORTÉ au lieu d'être placé à qty=1 (plus de pollution du compte d'ordres).
- Rappel : les ordres EU s'exécutent bien pendant les heures Euronext ; hors séance →
  "Marché fermé" (normal). Les positions déjà tenues ne sont pas rachetées (dédup).

## Dashboard : I/O bloquante & fichiers emballés (audit approfondi 16/06)
- **Règle d'or** : AUCUN handler async ne fait d'I/O bloquante directement dans la
  boucle uvicorn (mono-thread). Tout passe par `_cached_swr(key, ttl, producer)` ou
  `asyncio.to_thread(...)`. Sinon un seul appel lent gèle TOUT le dashboard.
- **Crash page Ordres (corrigé)** : `routers/trading.py` appelait `get_orders`/
  `get_account`/`get_positions` (Alpaca REST `requests`, timeout 10 s) DANS le handler
  → la page Ordres, qui poll en boucle, gelait la boucle → HTTP 000 partout. Converti
  en SWR (cache 5 s, producteurs `_fetch_trading_*`).
- **trade_log.json à 11 Go (LA cause du crash)** : `get_trade_log` faisait `json.load`
  sur un fichier de 11 Go (emballement passé) → `MemoryError`/`buffer too large` → route
  figée. Fix : `_TRADE_LOG_MAX_BYTES=5 Mo` ; au-delà, lecture refusée + réinitialisation
  auto (lecture ET écriture). Le log est plafonné à 100 entrées. Fichier supprimé.
- **Autres routes durcies** : `system.py` logs (lisait ml_bot.log 4 Mo en entier → tail
  par seek de la fin), psutil caché, yf watchlist en thread ; `alerts.py` scan SEC en
  thread ; `ml.py` signaux + chat yf en thread/SWR.
- **Executor élargi** : `app.py` (lifespan) fixe un `ThreadPoolExecutor(32)` par défaut
  — le pool par défaut (~8) saturait au démarrage à froid quand toutes les routes se
  peuplaient (→ /api/trade-log timeoutait). 
- **Lecture JSON robuste** : tous les `open(...json)` du trading en `encoding="utf-8"`
  + try/except (cp1252 par défaut sous Windows cassait sur les accents).
- **IBKR non bloquant** : `ibkr_account.get_account()` ne reconnecte JAMAIS dans le
  chemin requête (cache/placeholder instantané ; seul le thread de fond, cooldown 120 s,
  se connecte). Sinon storm de reconnexions (clientId 9) → dashboard lent/crash.

## Notifications Discord — schéma à 3 niveaux (refonte 17/06)
- **But** : finir le spam (1 message par signal/cycle). Config `notify` dans config.yaml.
- **1. Temps réel** (`realtime_types: [ORDRE, STOP, SYSTEME]`) : seuls les ordres
  réellement exécutés, stops/TP touchés, et alertes système critiques poussent un
  message Discord immédiat. Reformulés avec une ligne **« 👉 En clair »** (pédagogique).
- **2. Digest horaire** (`hourly_digest.py`, branché dans la boucle main.py) : tout le
  reste (signaux ML, mouvements prix/volume/technique, dérive, régime, whales, DCA) est
  persisté en SQLite et regroupé dans **UN message/heure** pendant la séance US. En-tête
  P&L + régime. `maybe_send()` auto-planifié (stamp `data/last_digest.txt`).
- **3. Récap clôture** (`daily_summary.py`, type RESUME) : bilan complet quotidien.
- **Routage** : `alert_system._route(cat, embed, realtime=)` persiste TOUJOURS (dashboard +
  digest) et pousse seulement si `realtime` ET catégorie ∈ realtime_types. `send_custom_alert`
  gardé par `push_types: [ORDRE, STOP, SYSTEME, RESUME, DIGEST]`.
- **Anti-spam** : `system_error` throttlé 1×/h par (module+message) ; allocation_drift et
  signaux → digest (avant : chaque cycle). IBKR connect/disconnect → digest (fini le flapping).
- **Alerte fichiers d'état** (`main._check_state_files`) : alerte SYSTEME temps réel si un
  JSON d'état > `notify.state_file_max_mb` (50) — détection précoce d'un emballement (cf. 11 Go).

## Forex — DÉSACTIVÉ (permission IBKR)
- IBKR rejette (err 201 « levier sur les unités monétaires ») = permission compte, PAS une précaution
  Gateway (« Bypass Order Precautions for API Orders » déjà coché). Permission activée dans le Client
  Portal mais synchro live→paper en attente (jusqu'à 24h ; vérifier aussi compte paper = MARGIN, pas Cash).
- **Activation zéro-friction** : lancer `activer_forex.bat` (ou `check_forex_permission.py`) — place un
  bracket EURUSD non-remplissant, l'annule ; si IBKR accepte → crée `data/forex_enabled.flag` + alerte
  Discord, et le bot trade le forex au cycle suivant (sans redémarrage). Sizing forex déjà prêt et testé
  (lots IBKR min 25k, notional=marge ~4%, stops ATR, distinction XXX/USD vs USD/XXX).

## Dashboard — temps réel + pages/routes
- **Refresh 8 s** : barre prix + KPI P&L/cash/positions + page active (`_activePage`) ; alertes/process/
  courbe toutes les ~32 s. Badge **LIVE** pulsant. Caches serveur : portfolio_summary 5s, ticker-bar 5s.

| Page | Routes API |
|------|-----------|
| Dashboard | /api/ticker-bar, /api/portfolio/summary (Alpaca+IBKR agrégés), /api/portfolio/metrics, /api/top-movers |
| Alertes | /api/alerts, /api/alerts/stats |
| ML Signals | /api/ml/signals (dédup + groupes us/eu/forex, onglets) |
| Whales 13F | /api/whales, /api/whales/scan |
| Ordres | /api/trading/{account,orders,status,auto-trade,order}, /api/trade-log (+ positions IBKR affichées) |
| Monitoring | /api/monitoring/processes, /api/logs |
| Charts | /api/price/{t}, /api/quote/{t} |
| News | /api/news (sans param=marché NewsAPI, ?ticker=, ?q=recherche) |
| Macro/Fiche | /api/macro (bandeau FRED), /api/fundamentals/{t} (FMP + news titre) |
| Config | /api/config, /api/keys/status |
| Watchlist / IA | /api/watchlist(+add/+delete), /api/chat (Ollama streaming) |

### Fluidité (audit 10/06 soir) — la boucle uvicorn ne bloque JAMAIS
- **Cause de la lenteur historique** : routes async qui appelaient yfinance/Alpaca REST
  (requests SYNCHRONES, jusqu'à 35 tickers en séquentiel ≈ 20 s) directement dans le
  handler → la boucle d'événements gelait → TOUT le dashboard attendait.
- **Fix : `_cached_swr(key, ttl, producer)`** (stale-while-revalidate, app.py) :
  cache frais → réponse immédiate ; périmé → ANCIENNE valeur renvoyée tout de suite +
  refresh dans un thread (single-flight) ; 1er appel → production via asyncio.to_thread.
  Routes converties : ticker-bar, top-movers, portfolio/summary, price/{t}, quote/{t},
  monitoring/processes. Fallbacks yfinance PARALLÉLISÉS (ThreadPoolExecutor 8 workers).
  Mesures : 1er appel 3-4 s (production), ensuite **1-15 ms** constant.
- monitoring/processes : 1 seule itération psutil (avant : 5 itérations complètes ~1 s chacune).
- top-movers : up/down servis depuis le MÊME cache (`top_movers_all`), tri local.
- Client : refresh suspendu si onglet caché (visibilitychange → refresh immédiat au
  retour) ; barre de prix mise à jour SUR PLACE (rebuild innerHTML redémarrait
  l'animation de défilement toutes les 8 s).

### Robustesse flux/notifs (audit 10/06 soir)
- **alpaca_stream** : alpaca-py catch « connection limit exceeded » et réessaie en
  BOUCLE CHAUDE avec log.exception à chaque tour (centaines de tracebacks). Fix :
  filtre anti-spam sur le logger exact `alpaca.data.live.websocket` (1 ligne/60s,
  tracebacks supprimés, les filtres de logger ne s'héritent PAS → viser le bon nom),
  logger `websockets` → CRITICAL, chien de garde qui coupe le stream après 20 échecs
  d'auth → notre backoff exponentiel (5s → 5min) reprend la main.
- **discord_bot** : skip si `message.flags.has_thread` (déjà analysé) + code 160004
  (« thread already created ») ignoré silencieusement.

### Interactivité (session 10/06 soir)
- **Fiche titre (modal)** : TOUT ticker est cliquable partout (barre prix, movers, positions,
  signaux ML, alertes, trade log, watchlist) → modal graphe 1 mois + fondamentaux FMP + news
  du titre. Helper JS `symHtml(ticker)` / `openTicker(ticker)`.
- **Bandeau macro FRED** (dashboard) : 10Y, 2Y, spread, taux Fed, chômage, CPI YoY (+delta).
  Route /api/macro, cache 30 min serveur. CPI YoY matché par DATE (trous FRED, ex. oct. 2025).
- **News** : NewsAPI multi-sources (fallback yfinance), recherche libre, filtre sentiment
  haussier/baissier local, badge sentiment par article, auto-chargement à l'ouverture.
- **Features macro ML actives** : data_pipeline télécharge FRED (7 séries, 1702 lignes) —
  avant les features macro étaient fillna(0). NAPM retiré (série discontinuée sur FRED).
- app.py : port configurable (--port / PORT / DASHBOARD_PORT, défaut 8000).

## Notifications Discord — modèle « calme » (refonte 12/06/2026)
- **Principe** : push immédiat UNIQUEMENT pour l'actionnable (`notify.push_types` dans
  config.yaml : ML, MOMENTUM, IBKR, WHALE, MARCHE, CLUSTER, VIX, RESUME). PRIX/VOLUME/
  TECHNIQUE/INSIDER ne poussent JAMAIS → alerts.db (dashboard) + résumé du soir.
  Gating central : `discord_alert._push_allowed()` (send_custom_alert + send_alerts).
- **Résumé journalier** (`daily_summary.py`, accroché dans la boucle main.py) : UN message
  ~16h10 ET (tampon `data/last_summary.txt`, week-ends exclus) — marché SPY/QQQ/VIX +
  régime tendance, portefeuille Alpaca+IBKR (P&L jour, top positions), ordres ML exécutés
  (signaux non tradés juste comptés), activité watchlist agrégée depuis alerts.db.
  Test manuel : `daily_summary.py --print` (dry) / `--force` (envoi immédiat).
- Filtre de marché conservé (main.run_fast_checks) : alerte PRIX si |ticker%−SPY%| ≥ 2 pts
  ou |%| ≥ 4 % ; |SPY| ≥ 1.5 % → UNE alerte MARCHE. `price_monitor.get_pct_change(t)`.
- Tests : test_discord_digest.py + test_daily_summary.py. ⚠️ Redémarrer le stack pour appliquer.

## Fonctionnalités
- **Infra clés API** (api_keys.py) : 12 intégrations, `status()` n'expose jamais les valeurs.
  Requises : FINNHUB, DISCORD_WEBHOOK, ALPACA(+SECRET). Panneau "Intégrations" en page Config.
- **Whales 13F** (whale_tracker.py) : 10 fonds (Buffett, Burry, Ackman, Dalio, Tepper, Druckenmiller,
  Simons, Loeb, Einhorn, Coleman). Nouvelles positions/renforcements(>20%)/sorties → alertes. Scan 1×/j.
- **Stream** (stream_symbols.py) : 30 symboles max (limite Alpaca gratuit), priorisés intérêt whale.
- **Market Explainer** (discord_bot.py) : analyse IA toutes les notifs SAUF les passages d'ordres
  (`is_order_notification` filtre Ordre exécuté / Stop-loss / Take-profit).

## Module momentum/ — stratégie « Momentum + Filtre de Régime » (11/06/2026)
- **Indépendant du stack live** (start.py ne le lance pas, aucun ordre réel). Swing/position
  trading long only sans levier, règles pures (pas de ML en v1). Doc : `momentum/README.md`.
- Tout paramétré dans `momentum/config.yaml` (régime, screening, setups, sizing, sorties,
  kill-switch, coûts). Univers : 11 ETF + ~70 actions `momentum/universe.csv` (⚠️ biais survivant).
- Régime ^GSPC+^VIX (BULL/NEUTRE/RISK_OFF, hystérésis 3 j) → expo max 100/60/25 %.
  Entrées : setup A pullback / B breakout 55 j, exécution ouverture J+1 (anti look-ahead).
  Sorties : stop 3×ATR14 → BE +1R → 1/3 à +2R → chandelier 3.5×ATR22 ; EMA50 ; time stop 45 j.
  Kill-switch : DD −15 % expo/2, −18 % flat ; perte jour > 3 % → gel 5 j.
- **Validation 11/06** : DD 17.2 % ✅ PF 1.56 ✅ robustesse ±20 % ✅ MAIS Sharpe 0.57 < 1.0 ❌
  → PAS de live (règle du cahier des charges) ; paper OK. CAGR 7.75 % vs SPY 14.8 %.
  Itération A→F documentée dans momentum/README.md (goulot = rareté des signaux).
- **ML v2 (momentum/ml/, mode ml-train) : NON CONCLUANT** — AUC test 0.54, le filtre
  DÉGRADE l'expectancy (0.270R vs 0.283R) → `ml_filter.enabled: false`. Infra complète
  conservée (dataset triple barrière 6 525 signaux en cache parquet, intégration moteur).
- **Walk-forward (terminé 11/06 16h53)** : OOS concaténé 2015→2026 CAGR 7.19 % ·
  Sharpe 0.72 · max DD 11.6 % ; 9/11 années positives, vix_riskoff=26 unanime → adopté
  (28→26 dans config.yaml). Résultats : data/momentum/walk_forward.csv. Verdict inchangé
  (Sharpe < 1) : paper OK, live non. 47 tests momentum au total.
- CLI : `python -m momentum.main --mode backtest|paper|regime` (+ `--robustness`, `--walk-forward`).
  Paper : état `data/momentum/paper_state.json`, journal `data/momentum/journal_trades.csv`,
  alertes Discord. Live VERROUILLÉ (non câblé aux brokers volontairement).
- Tests : `tests/test_momentum_*.py` (42 tests — indicateurs, régime/hystérésis, sizing/plafonds, sorties).
- Cache OHLCV : `data/momentum_cache/*.parquet` (yfinance daily ajusté).

## Module scalping/ — intraday actions US (05/07/2026) — VERDICT : NON DÉPLOYABLE
- **Indépendant du stack live** (start.py ne le lance pas). Barres 1-min Alpaca IEX
  (historique depuis ~mi-2021, cache `data/scalping_cache/*.parquet`, index UTC).
  Doc complète : `scalping/README.md`. Config : `scalping/config.yaml`.
- Setups : ORB (cassure du range d'ouverture 15 min, filtres « stock in play »
  relvol/gap) + VWAP reversion (désactivé : PnL brut NÉGATIF). Moteur événementiel
  minute pessimiste (stop compté si stop+cible même barre, coûts 3 bps/côté),
  flat 15h55, stop journalier 2 %, live inexistant dans le CLI.
- **Backtests 2021→2026 : AUCUNE variante rentable net de coûts.** ORB a un edge
  brut réel (+30 k$ avant coûts, positif sur 10/10 tickers) mais ~1.5 bps/trade →
  dévoré par les frais. Meilleur cas (SPY+QQQ, coûts 1 bp) : PF 1.03, Sharpe 0.24.
  Tableau des itérations v0→C6 dans scalping/README.md. Ni live, NI PAPER.
  Rappel réel : règle PDT = 25 000 $ min pour day-trader un compte marge US.
- CLI : `python -m scalping.main --mode backtest|download` (+ `--no-refresh`,
  `--robustness`, `--set clé=valeur`). Résultats : `data/scalping/backtest_*.csv`.
- Tests : `tests/test_scalping_basic.py` (7 tests — config, VWAP/OR, remplissages
  pessimistes, stop même barre, flat EOD, jamais d'overnight).

## Schémas JSON
- **alerts.db** : `{ts, type, ticker, title, message, color, data}` — types PRIX VOLUME INSIDER CLUSTER TECHNIQUE VIX MARCHE WHALE ML IBKR
- **ml_signals.json** : `{ts, ticker, side, prob, model, kelly_f, notional, status, market, broker, features{}}`
- **portfolio_snapshots.json** : `{timestamp, portfolio_value, cash, daily_return, sharpe_30d, max_drawdown, pockets{nom:{market_value}}}`
- **whale_holdings.json** : `{cik:{name, manager, accession, filing_date, top[], n_positions, total_value, holdings{cusip:{issuer,value,shares}}}}`

## Pockets allocation cible
passive_etf 50% · active_stocks 25% · forex_options 15% · cash_reserve 10%
L'allocateur (allocator.py, tâche planifiée 20h) ne gère QUE la poche passive :
BUDGET_FRACTION = 0.50 × equity, univers SPY/IEF/GLD/DBC, et il ne liquide JAMAIS
les positions hors univers (bot ML, DCA). Avant le 07/07 il visait 100 % du compte
et vendait tout actif hors cible à chaque rééquilibrage (conflit inter-stratégies).

## Audit du 07/07/2026 — horaires, dashboard, config (corrigés)
- **Horaires notifs unifiés en heure LOCALE** : le digest horaire affichait l'heure de
  New York, les footers du bot ML l'heure UTC. Tous les embeds Discord portent
  désormais le champ `timestamp` (rendu par Discord dans le fuseau du lecteur).
- **ml_signals.json `ts`** : ISO local (`2026-07-07T14:02:00`) ; ancien format
  "YYYY-MM-DD HH:MM UTC" encore présent dans l'historique, toléré à l'affichage.
- **Dashboard** : alertes lisaient `a.timestamp` au lieu de `ts` (colonne HEURE vide) ;
  page ML → colonnes STATUT réel + HEURE ; nouvelle carte « Ordres Alpaca » (la route
  /api/trading/orders n'était affichée nulle part) ; secteur allocation_etf labellisé.
- **user_config.json enfin BRANCHÉ** : config.py surcharge watchlists/thresholds depuis
  user_config.json (écrit par les pages Config/Watchlist) ; main.py lit fast/slow_interval.
  Avant : réglages dashboard purement cosmétiques. Effet au redémarrage du process.
- **Rapport ML de 23h UTC retiré** (doublon du Résumé de séance ; il arrivait à 1h du
  matin) — seul le HTML data/portfolio_report.html est encore généré.
- **discord_bot.py retiré du lanceur** (voir section Process).
- Ménage : email_alert.py, test_push.py, data/alert_history.json supprimés.
- **Snapshots portefeuille : 1 PAR JOUR** (avant : 1 par cycle de 5 min → daily_return
  « +0.00% », Sharpe 30j calculé sur 2h30 de points, graphe « 90 j » couvrant ~30 h).
  update() remplace le snapshot du jour ; daily_return = vs la veille. Historique migré
  (backup : data/portfolio_snapshots.json.bak-avant-migration-20260707).
- **Garde anti « saut d'assiette »** (BASIS_JUMP_GUARD = 50 %) : IB Gateway on/off fait
  entrer/sortir ~1 M$ de paper IBKR de la valeur totale — ce n'est pas du P&L →
  daily_return neutralisé, drawdown calculé sur les rendements filtrés. ml_bot lisse
  aussi l'equity IBKR (_last_ibkr_equity, même pattern que _last_ibkr_cash).
  ⚠️ Le paper IBKR (~1 M$) écrase le paper Alpaca (~100 k$) dans la valeur combinée —
  envisager de réduire le cash du paper IBKR (Account Management) pour des stats lisibles.
- **Bilan mensuel** (monthly_report.py, appelé par main.py) : au premier passage d'un
  nouveau mois, récap Discord du mois écoulé (P&L ponté vs SPY + alpha, meilleure/pire
  journée, activité par stratégie, calibration ML, risque). Tampon data/last_monthly.txt.
  Test : `python monthly_report.py --month YYYY-MM --print`.
- **PIÈGE tests → données réelles (incident 08/07)** : test_market_regime mockait le
  broker mais pas log_trade → chaque pytest injectait ~10 faux ordres « DCA passif »
  (order_id='ok') dans le VRAI trade_log.json ; les 100 entrées du journal étaient de
  la pollution. Purgé (backup trade_log.json.bak-pollution-tests) + conftest.py :
  fixture AUTOUSE qui redirige TRADE_LOG_FILE/AUTO_TRADE_FILE vers tmp_path pour tous
  les tests. Règle : tout nouveau chemin d'état écrit par le bot doit être ajouté à
  cette fixture.

## Pièges connus
- app.py : `ROOT` est une str → `Path(ROOT) / ...`
- Jinja2 + Python 3.14 : `Environment(..., cache_size=0)`
- alpaca_stream : handlers `_on_trade`/`_on_bar` doivent être `async def`
- finnhub_client : stub gracieux sans clé (pas de crash import)
- Alpaca free IEX : max 30 symboles WebSocket (sinon 405)
- launch_bot.bat : DOIT appeler `venv\Scripts\python.exe` (pas `python` → Store/global sans deps)
- Clôture : ne tenter QUE marché ouvert (sinon Alpaca 403) ; annuler les ordres bracket avant
- ib_async verbeux → loggers passés en WARNING (sinon logs énormes)
- **FMP comptes récents : endpoints /stable/ UNIQUEMENT** (les /api/v3/ historiques → 403)
- Séries FRED : peuvent avoir des trous (oct. 2025) → YoY par date, pas par index ; NAPM n'existe plus

## Bugs corrigés (référence)
- **28/10/2026 — décalage de 5 séances des prédictions live** : ml_bot prédisait sur `build_feature_matrix(...).iloc[-1]`, matrice dont les 5 dernières lignes (cible inconnue) sont retirées → décisions prises avec les indicateurs de J-5. Corrigé par `FeatureEngineer.latest_features()` (dernière séance) ; ATR forex idem. Détecté par le rejeu juillet-septembre (rejeu_memoire/) : rendement 4,5 % corrigé contre 1,0 % avec le bug.
- WalkForward.split `or train_end > n` ; approve() attend `{ticker:{market_value}}` ; mode "observation"
- check_stop_hits `avg_entry_price` ; ml_model `MODELS_DIR`/`mean_precision` ; ExecutionEngine() sans arg
- ml_bot size_position `entry_price=` ; data_pipeline MultiIndex tuple[1]==ticker + casse préservée
- feature_engineering `X.fillna(0)` (macro NaN) ; ml_bot succès=`_OK_STATUSES` ; emoji cp1252→UTF-8
- /api/portfolio/metrics pockets[v]=dict ; alpaca handlers async ; FINNHUB stub
- IBKR : tick Euronext (`_round_to_tick`), routage SMART, symbole reconstruit (`_contract_to_ticker`),
  dedup ordres en attente, close_position match ticker complet + cancel orders avant
- Dashboard temps réel (KPI portefeuille n'étaient pas rafraîchis) ; clôture hors-séance → 403 (spam)

## Lancement / commandes
```
# Raccourci bureau "Market Agent" (recommandé) → launch_bot.bat
cd C:\Users\maxim\market_agent
.\venv\Scripts\python.exe start.py                  # tout (live paper)
.\venv\Scripts\python.exe dashboard\app.py          # dashboard seul
.\venv\Scripts\python.exe -m pytest tests\ -q       # 252 tests
.\venv\Scripts\python.exe whale_tracker.py --quiet  # scan whales manuel
activer_forex.bat                                   # tester+activer le forex IBKR
```

## .env
```
FINNHUB_API_KEY=  DISCORD_WEBHOOK_URL=  ALPACA_API_KEY=  ALPACA_SECRET_KEY=  ALPACA_MODE=paper
DISCORD_BOT_TOKEN=  DISCORD_CHANNEL_ID=  IBKR_HOST=127.0.0.1  IBKR_PORT=4002  IBKR_CLIENT_ID=1
FRED_API_KEY=  ALPHAVANTAGE_API_KEY=  NEWSAPI_KEY=  POLYGON_API_KEY=  FMP_API_KEY=   (toutes ACTIVES)
# Restantes optionnelles : QUIVER_API_KEY, SEC_EDGAR_USER_AGENT, ANTHROPIC_API_KEY, EMAIL_*
```

## Tests — 300+ ✅ (notify_scheme 16, trading_state 6, single_instance 4, market_data 17…)
```
alert_system 27 · api_keys 10 · data_pipeline 29 · discord_filter 11 · feature_engineering 27
forex_sizing 9 · ibkr_monitor 7 · ibkr_symbols 7 · ibkr_tick 6 · market_data 17 · market_hours 10
market_regime 16 · ml_model 18 · portfolio_tracker 26 · position_normalize 6 · risk_manager 32
single_instance 4 · stream_symbols 10 · whale_tracker 17
```

## Exploitation serveur (branche serveur-paper, 11/2026)
Objectif : ml_bot 24 h/24 sur le portable Ubuntu « dreamjob », en Docker, paper uniquement.
Paquet `exploitation/` = plomberie, aucune règle de stratégie :
- `chemins.py` : DOSSIER_DONNEES / DOSSIER_MODELES / DOSSIER_JOURNAUX (défauts = data/, models/,
  logs/). Les constantes des modules (MODELS_DIR, BOOK_FILE, TRADE_LOG_FILE…) en dérivent.
- `reglages.py` : MODE_TRADING (paper défaut) ; live REFUSÉ sans CONFIRMER_LIVE=oui ; ALPACA_MODE
  ne peut pas le contredire ; IB_HOST/IB_PORT/IB_CLIENT_ID (repli IBKR_*).
- `journaux.py` : stdout, une ligne par événement, « UTC | NY | PAR », secrets masqués.
- `interrupteur.py` : fichier <DONNEES>/STOP ou ARRET_ENTREES=oui → aucune entrée (signaux, DCA),
  sorties et protections continuent. Défense en profondeur dans execute_signal + trading_engine.
- `battement.py` : <DONNEES>/battement réécrit à chaque tour ; healthcheck
  `python -m exploitation.battement --age-max 600`.
- `planning.py` : cycle de décision à l'intervalle (5 min) OU dès l'ouverture d'Euronext/NYSE ;
  fenêtre d'entraînement de nuit (ENTRAINEMENT_HEURE, Paris, 3 h).
- IBKRBroker : reconnexion 5 s → 120 s max, état relu au retour (reqAllOpenOrders + positions),
  compte réel refusé en paper (numéro ne commençant pas par « D »).
- ml_bot : boucle rapide BOUCLE_RAPIDE_S (30 s) ; SIGTERM → arrêt propre en fin de tour.
- `limites.py` (étape 2) : LIMITE_POSITION_PCT 10 / LIMITE_EXPOSITION_PCT 95 / LIMITE_ORDRES_JOUR 15 /
  PERTE_MAX_JOUR_PCT 3 (en %). Vérifiées juste avant chaque achat (ML et DCA), au-dessus des règles
  de la stratégie. Perte du jour = comptes LUS vs 1re valeur du jour (Paris), état dans
  <DONNEES>/garde_fous.json ; franchie → plus d'entrée jusqu'au lendemain + alerte.
- Protection : `ensure_protection` exige un STOP couvrant la quantité (un objectif seul ne compte
  pas) ; sinon annule les sorties restantes et repose stop+objectif ; garde de 6 h anti-boucle
  (statut « invisible »). Brackets IBKR marqués orderRef « ml-entry-… », jambe rejetée détectée.
- Réconciliation (`MLBot._reconcilier`) au démarrage et au retour d'IBKR : stops vérifiés/reposés
  même marché fermé ; positions inconnues signalées (hors ETF du DCA), JAMAIS liquidées.
- Conteneurs (étape 3) : `docker-compose.yml` (projet « trading ») = `ib-gateway`
  (ghcr.io/gnzsnz/ib-gateway:10.50.1f, TRADING_MODE=paper en dur, redémarrage 07:00 AM Paris,
  1,5 Go) + `bot` (Dockerfile, python:3.14.5-slim, uid 10001, lecture seule, cap_drop ALL, 1 Go,
  volumes `donnees:/data` et `modeles:/modeles`). Bot → `ib-gateway:4004` (API paper relayée).
  Aucun port publié ; VNC de diagnostic : `docker-compose.vnc.yml` (127.0.0.1:5900 + tunnel SSH).
  Dépendances du conteneur : `requirements-bot.txt` (42 paquets figés, xgboost-cpu, sans dev).
  `.env` du serveur : modèle `deploiement/.env.example` ; chaque service ne reçoit que SES variables.
  SIMULATION=oui (défaut) = --dry-run. Chien de garde : battement > CHIEN_DE_GARDE_S (1800) → exit 3.
- Alertes (étape 4) : Telegram, bot DISTINCT de DreamJob (TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID).
  `ml/alert_system._pousser` → Telegram si configuré, sinon Discord (à supprimer en phase 2) ;
  en simulation, préfixe « 🧪 [SIMULATION] ». Le bot n'importe plus discord_alert.
  Poussé : ORDRE / STOP / SYSTEME (notify.realtime_types) + résumé 22:30 (lun-ven) + rappel dimanche
  19:00, avec `notifier(..., toujours=True)`. Régime de marché : dashboard seulement (comme avant).
  Nouvelles alertes : IBKR coupé > 5 min (puis toutes les heures) et retour, compte réel refusé,
  interrupteur actif/levé. Commandes (`exploitation/telegram.EcouteCommandes`, getUpdates) :
  /etat, /stop, /aide — conversation autorisée seulement, messages > 2 min ignorés, file sautée au
  démarrage ; PAS de reprise par Telegram (volontaire). Jeton jamais journalisé (type/code seulement).
  Test : `python -m exploitation.telegram`.
