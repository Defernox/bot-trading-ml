# Momentum + Filtre de Régime — module `momentum/` de market_agent

Bot de **swing / position trading** (détention 2 semaines – 6 mois), **long only,
sans levier**, sur actions et ETF liquides US. Profil de risque moyen :
volatilité cible 10–14 % annualisée, drawdown max toléré ~15 %.

> ## ⚠️ Avertissement
> Outil **éducatif et expérimental** — ce n'est **pas un conseil en
> investissement**. Tout capital exposé est à risque de perte. Workflow
> obligatoire : **backtest validé (critères §Validation) → paper trading
> ≥ 3 mois → seulement ensuite envisager du capital réel.**

## Philosophie
- **Cœur** : suivi de tendance + momentum relatif — acheter les titres les plus
  forts d'un univers liquide, uniquement en tendance haussière confirmée, les
  garder tant que la tendance tient.
- **Protection** : filtre de régime (^GSPC SMA50/200 + ^VIX, hystérésis 3 j)
  qui module l'exposition : BULL 100 % · NEUTRE 60 % · RISK_OFF 25 % et zéro
  nouvelle entrée. On accepte de rater le début des rebonds pour éviter les -30 %.
- **Dimensionnement** : risque fixe 0.8 % de l'equity par trade, converti en
  taille via la distance au stop (2.2 × ATR14). Les titres volatils reçoivent
  mécaniquement moins de capital.
- **Aucune décision discrétionnaire** : 100 % des règles sont dans
  [config.yaml](config.yaml) et les modules.

## Installation
Le module vit dans `market_agent` et utilise son venv (Python 3.14, pandas,
numpy, yfinance, pyyaml, matplotlib déjà installés). Aucune dépendance
supplémentaire.

## Usage CLI
```powershell
cd C:\Users\maxim\market_agent
.\venv\Scripts\python.exe -m momentum.main --mode regime       # régime du jour
.\venv\Scripts\python.exe -m momentum.main --mode backtest     # 2012 → aujourd'hui
.\venv\Scripts\python.exe -m momentum.main --mode backtest --start 2020-01-01
.\venv\Scripts\python.exe -m momentum.main --mode backtest --robustness   # ±20 % sur 3 params
.\venv\Scripts\python.exe -m momentum.main --mode backtest --walk-forward # opti 3 ans / test 1 an
.\venv\Scripts\python.exe -m momentum.main --mode paper        # run quotidien (22h15 Paris)
.\venv\Scripts\python.exe -m pytest tests\test_momentum_*.py -q
```

## Modes
| Mode | Description |
|---|---|
| `backtest` | Moteur événementiel J/J+1 : signaux à la clôture J, exécution à l'**ouverture J+1**, frais 0.10 % + slippage 0.05 %. Rapport console + HTML (`data/momentum/backtest_report.html`) avec Monte Carlo (1000 runs) et critères d'acceptation. |
| `paper` | Run quotidien : exécute les ordres décidés la veille, gère stops/sorties, scanne les signaux pour demain. État persisté (`data/momentum/paper_state.json`), journal `data/momentum/journal_trades.csv`, alertes Discord via l'infra du bot. |
| `live` | **DÉSACTIVÉ.** Exige `live.enabled=true` + variable d'env `LIVE=true` + confirmation interactive — et même alors le routage broker n'est volontairement pas câblé dans cette version. |

## Stratégie (résumé)
- **Univers** : 11 ETF cœur + ~70 grandes valeurs ([universe.csv](universe.csv)).
  Filtres hebdo : prix > 10 $, volume 20 j × prix > 50 M$, ≥ 300 j d'historique,
  pas de gap > 15 % sur 90 j.
- **Watchlist hebdo (vendredi)** : Close > SMA200, Close > EMA50, ADX > 20,
  < 25 % du plus haut 52 sem ; top 20 par
  `score = (0.5·perf126 + 0.3·perf63 + 0.2·perf21) / vol63 annualisée`.
- **Entrées** : Setup A (pullback EMA20–50 en tendance + re-cassement RSI 50 +
  déclencheur) ou Setup B (breakout 55 j + volume 1.5× + ATR% < 6 %).
  Gap d'ouverture > 4 % → ordre annulé.
- **Sorties** : stop initial 2.2×ATR14 → break-even à +1R → 1/3 vendu à +2R →
  chandelier 3×ATR22 (2× en RISK_OFF pour les gagnants) ; 2 clôtures sous EMA50 ;
  time stop 45 j sans +0.5R ; sorties défensives au passage RISK_OFF.
- **Kill-switch** : DD −12 % → expo/2 + entrées gelées 10 j ; DD −18 % → tout
  liquider, reprise après BULL confirmé + 10 j. Perte journalière > 3 % →
  entrées gelées 5 j. Blackout FOMC/CPI via `kill_switch.event_blackout_dates`.

## Validation (critères d'acceptation — sinon itérer, ne pas déployer)
Sharpe ≥ 1.0 · max DD ≤ 18 % · profit factor ≥ 1.4 · profitable quand chaque
paramètre optimisé varie de ±20 % (`--robustness`). Walk-forward : seules les
performances **out-of-sample** comptent (`--walk-forward`).

### État de la validation (backtests 2012 → 06/2026, itération du 11/06/2026)
Les défauts de `config.yaml` sont le résultat de 6 itérations (A→F) :
risque/trade 0.8→1.2 %, stop 2.2→3×ATR, trailing 3→3.5×ATR, kill-switch
−12→−15 %, ADX 20→15, top 20→30, volume breakout 1.5→1.2×. Le goulot initial
était la **rareté des signaux** (exposition moyenne 36 %).

| Critère | Résultat | Verdict |
|---|---|---|
| Max DD ≤ 18 % | 17.2 % | ✅ |
| Profit factor ≥ 1.4 | 1.56 | ✅ |
| Sharpe ≥ 1.0 | 0.57 | ❌ |
| Robustesse ±20 % (6 variantes) | CAGR 7.0–8.0 %, PF 1.50–1.62, toutes profitables | ✅ |

**Walk-forward (11 fenêtres opti 3 ans / test 1 an, `data/momentum/walk_forward.csv`)** :
OOS concaténé 2015→2026 : **CAGR 7.19 % · Sharpe 0.72 · max DD 11.6 %**.
9/11 années positives (pire : -9.3 % en 2015 ; 2022 : -6.6 % quand SPY faisait -18 %),
aucune fenêtre au-delà de 10.3 % de DD. Paramètres choisis stables (trailing
3.5-4.2 · vol_window 50-76) et `vix_riskoff=26` à l'UNANIMITÉ des 11 fenêtres
→ adopté dans config.yaml (28 → 26). Sharpe OOS 0.72 < 1.0 : verdict inchangé.

CAGR 7.75 % vs SPY B&H 14.8 % — volatilité 10.7 % (dans la cible 10–14 %),
Monte Carlo DD p95 22 %. **Verdict : critère Sharpe non atteint → pas de
déploiement live.** Paper trading OK pour collecter des données réelles.

### Module ML v2 (§13) — testé le 11/06/2026, NON CONCLUANT
Classifieur XGBoost (triple barrière +2R/−1R/45 j, 15 features, split temporel
train ≤ 2021 / val 2022-23 / test 2024+, purge 65 j). Dataset : 6 525 signaux,
27 % de labels positifs. Résultats sur le test set :
- **AUC 0.52 (val) / 0.54 (test)** — à peine mieux que le hasard ;
- déciles non monotones (les déciles 7-9 font MOINS bien que les déciles 4-6) ;
- seuil 0.55 du cahier des charges inatteignable (proba max ~0.37 avec un taux
  de base de 27 %) ; à seuil 0.28 : expectancy 0.270R AVEC filtre vs 0.283R
  SANS, en supprimant 60 % des signaux → **le filtre dégrade**.

Interprétation : les règles A/B filtrent déjà l'essentiel ; les features
momentum résiduelles ne contiennent plus de signal exploitable. Le filtre
reste donc **désactivé** (`ml_filter.enabled: false`). L'infra complète est
en place (`momentum/ml/`, mode `ml-train`, intégration moteur+paper) si on
veut retenter avec d'autres features (fondamentaux, flux, sentiment).
⚠️ Itération au-delà des 3 paramètres « autorisés » par le cahier des
charges → risque de sur-ajustement ; la robustesse ±20 % et le walk-forward
sont là pour le contrôler.

## Limites connues
- **Biais du survivant** : `universe.csv` = composition actuelle des indices ;
  les performances backtestées sont **surestimées**.
- Données yfinance : qualité variable (splits tardifs, trous) ; le loader
  retry + cache parquet (`data/momentum_cache/`) et dégrade proprement.
- Calendrier earnings non branché : le filtre « pas d'entrée à < 3 j des
  résultats » est ignoré proprement tant qu'aucun calendrier n'est fourni.
- Secteurs : mapping simplifié dans `risk.SECTOR_MAP` (pas du vrai GICS).
- Module ML (filtre de probabilité ≥ 0.55, triple barrier) : prévu en **v2**,
  uniquement après validation complète de la v1 règles pures.

## Intégration market_agent
Module **indépendant** du stack live (`start.py` ne le lance pas) : aucun ordre
réel, aucun conflit avec ml_bot. Seul point de contact : les alertes Discord
(`discord_alert.send_custom_alert`). Pour planifier le run paper quotidien :
Planificateur de tâches Windows → 22h15, commande
`C:\Users\maxim\market_agent\venv\Scripts\python.exe -m momentum.main --mode paper`.
