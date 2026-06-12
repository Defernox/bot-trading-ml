# market_agent — Contexte projet

Bot de surveillance des marchés + trading ML multi-broker + suivi institutionnel (whales 13F).
**Lancement : double-clic sur le raccourci bureau "Market Agent"** (→ `launch_bot.bat`).
État au 10/06/2026 : opérationnel, **US (Alpaca) + actions EU (IBKR) en live paper**, forex désactivé (permission IBKR en attente). 269 tests OK.
Clés data TOUTES actives : FRED, NewsAPI, FMP, Alpha Vantage, Polygon (vérif : `check_api_keys_live.py`).

## Stack
- Python 3.14 / Windows / `C:\Users\maxim\market_agent\` — venv : `venv\Scripts\python.exe`
- FastAPI + uvicorn dashboard → `http://localhost:8000` (Bootstrap 5 + Chart.js, thème terminal, **temps réel 8 s**)
- Alpaca paper (actions US, bracket orders, qty entière) + WebSocket IEX (30 symboles max)
- IBKR paper via ib_insync 0.9.86 + IB Gateway port 4002 (actions EU ; forex prêt mais désactivé)
- XGBoost + RandomForest, Kelly (fraction 0.25), walk-forward CV
- Discord webhook (alertes) + bot Discord interactif (Ollama llama3.2 local)
- `ta` lib (PAS pandas-ta — incompat 3.14), yfinance, Finnhub (insiders/prix)
- Alertes en SQLite `data/alerts.db`. Tous les entry points : `sys.stdout.reconfigure(utf-8)`

## Process (lancés par start.py, supervisés + relance auto)
```
launch_bot.bat → venv\Scripts\python.exe start.py        (live paper ; PAS --ml-dry-run)
  ├─ main.py         Surveillance prix/volume/VIX/insiders + scan whale 1×/j (thread bg)
  ├─ ml_bot.py       Bot ML (signaux XGBoost → risk manager → exécution dual-broker)
  ├─ discord_bot.py  Bot Discord (Market Explainer Ollama)
  └─ dashboard/app.py  Interface web :8000
start.py : PYTHONUTF8=1 aux enfants + garde anti-boucle-de-crash (5 relances/2min → pause 5min)
⚠️ Le venv python.exe est un LAUNCHER → 2 process/script dans Get-Process (1 launcher + 1 réel). NORMAL.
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

## Trading — état actuel
- **Seul trader = bot ML** (ml_bot.py). Le système à règles (trading_engine.auto_execute) est
  DÉSACTIVÉ (`auto_trade.json` enabled=false). ⚠️ Le toggle "auto-trading" du dashboard réactive
  les RÈGLES (pas le ML) — laisser OFF.
- **Routage** (execution_engine) : US (pas de suffixe) → Alpaca ; EU (.PA/.AS…) + forex (=X) → IBKR.
- **Flags ml_bot** : `TRADE_IBKR=True` (EU validé live), `TRADE_FOREX=False` (forex rejeté par IBKR,
  voir + bas). Forex activable sans redémarrage via `data/forex_enabled.flag` (→ `_forex_allowed()`).
- **Garde-fous** : `MAX_ORDERS_PER_CYCLE=3`, `MIN_CASH_RESERVE=10%`, cash décrémenté par broker
  et par cycle ; dedup sur positions + ordres en attente ; heures de marché vérifiées avant ordre/clôture.
- **Compta multi-compte unifiée** : capital total = Alpaca equity + IBKR NetLiquidation ; sizing
  par broker (ordre US → cash Alpaca, ordre EU → cash IBKR $1M). Ex. position EU ~$54k (pas $5k).

## Multi-broker IBKR (ib_insync) — points clés
- **Python 3.14** : créer une boucle asyncio AVANT d'importer ib_insync (eventkit get_event_loop).
  Fait dans ibkr_account.py ET ml/execution_engine.py (`except Exception`, pas ImportError).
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
  jamais via les signaux ML → tranche de 2% du cash Alpaca/jour vers SPY si dérive
  >20 pts sous la cible, demi-tranche en stress, rien en crise, marché US ouvert requis,
  1 tranche/jour (tampon `data/last_dca.txt`). Ordre via
  `trading_engine.place_simple_order` (market notional SANS bracket — un stop -8%
  n'a pas de sens sur de l'accumulation).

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

## Schémas JSON
- **alerts.db** : `{ts, type, ticker, title, message, color, data}` — types PRIX VOLUME INSIDER CLUSTER TECHNIQUE VIX MARCHE WHALE ML IBKR
- **ml_signals.json** : `{ts, ticker, side, prob, model, kelly_f, notional, status, market, broker, features{}}`
- **portfolio_snapshots.json** : `{timestamp, portfolio_value, cash, daily_return, sharpe_30d, max_drawdown, pockets{nom:{market_value}}}`
- **whale_holdings.json** : `{cik:{name, manager, accession, filing_date, top[], n_positions, total_value, holdings{cusip:{issuer,value,shares}}}}`

## Pockets allocation cible
passive_etf 50% · active_stocks 25% · forex_options 15% · cash_reserve 10%

## Pièges connus
- app.py : `ROOT` est une str → `Path(ROOT) / ...`
- Jinja2 + Python 3.14 : `Environment(..., cache_size=0)`
- alpaca_stream : handlers `_on_trade`/`_on_bar` doivent être `async def`
- finnhub_client : stub gracieux sans clé (pas de crash import)
- Alpaca free IEX : max 30 symboles WebSocket (sinon 405)
- launch_bot.bat : DOIT appeler `venv\Scripts\python.exe` (pas `python` → Store/global sans deps)
- Clôture : ne tenter QUE marché ouvert (sinon Alpaca 403) ; annuler les ordres bracket avant
- ib_insync verbeux → loggers passés en WARNING (sinon logs énormes)
- **FMP comptes récents : endpoints /stable/ UNIQUEMENT** (les /api/v3/ historiques → 403)
- Séries FRED : peuvent avoir des trous (oct. 2025) → YoY par date, pas par index ; NAPM n'existe plus

## Bugs corrigés (référence)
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

## Tests — 289/289 ✅
```
alert_system 27 · api_keys 10 · data_pipeline 29 · discord_filter 11 · feature_engineering 27
forex_sizing 9 · ibkr_monitor 7 · ibkr_symbols 7 · ibkr_tick 6 · market_data 17 · market_hours 10
market_regime 16 · ml_model 18 · portfolio_tracker 26 · position_normalize 6 · risk_manager 32
single_instance 4 · stream_symbols 10 · whale_tracker 17
```
