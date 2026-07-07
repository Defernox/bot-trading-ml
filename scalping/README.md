# Scalping intraday actions US — module `scalping/` de market_agent

Bot **intraday** (détention quelques minutes → quelques heures, **jamais de
position overnight**) sur méga-caps et ETF ultra-liquides US, barres 1 minute.
Deux setups : cassure du range d'ouverture (ORB) et retour à la VWAP.

> ## ⚠️ Avertissements — à lire avant tout
> - Outil **éducatif et expérimental**, pas un conseil en investissement.
> - **Règle PDT (Pattern Day Trader)** : aux États-Unis, faire plus de 3
>   allers-retours intraday par période de 5 jours ouvrés exige **≥ 25 000 $**
>   sur un compte marge. Un bot de scalping en fait des dizaines par jour →
>   **le réel est hors de portée sous 25 000 $**. Le paper trading, lui, est libre.
> - Le « vrai » scalping à la seconde est le territoire du trading haute
>   fréquence (serveurs co-localisés, données à ~10 000 $/mois). Depuis un PC
>   maison avec le flux IEX gratuit, l'échelle réaliste est la **minute** —
>   c'est ce que fait ce module, et c'est déjà très exigeant : les coûts
>   (spread + slippage) dévorent les petits gains visés.
> - Workflow obligatoire : **backtest validé (critères `acceptance` de
>   config.yaml) → paper trading ≥ 3 mois → seulement ensuite discuter réel.**

## Philosophie
- **Setup A — ORB** : le range des 15 premières minutes définit la bataille
  acheteurs/vendeurs ; on joue la cassure (long au-dessus, short en dessous),
  stop au milieu du range, objectif 1.5× le risque, une seule cassure par
  ticker et par jour.
- **Setup B — VWAP reversion** : prix étiré à ±2σ de la VWAP de séance →
  retour vers la VWAP (l'aimant intraday des institutionnels), stop 1.5×ATR.
- **Rien après 12h00** (l'edge intraday vit le matin), **tout est liquidé à
  15h55**, perte journalière > 2 % → on coupe tout et on arrête la journée.
- **Aucune décision discrétionnaire** : 100 % des règles dans
  [config.yaml](config.yaml).

## Modèle d'exécution (volontairement pessimiste)
Coûts 0.03 % par côté (demi-spread + slippage) ; entrées stop remplies au pire
de (open, niveau) ; stop et objectif touchés dans la même barre → on compte le
stop ; stop touché dans la barre d'entrée → compté aussi. Critère spécial
scalping : le profit factor doit **survivre à des coûts doublés** (0.06 %/côté).

## Usage CLI
```powershell
cd C:\Users\maxim\market_agent
.\venv\Scripts\python.exe -m scalping.main --mode download      # maj du cache 1-min
.\venv\Scripts\python.exe -m scalping.main --mode backtest      # 2021 → aujourd'hui
.\venv\Scripts\python.exe -m scalping.main --mode backtest --no-refresh  # sans appel Alpaca
.\venv\Scripts\python.exe -m scalping.main --mode backtest --robustness  # ±20 % + coûts×2
.\venv\Scripts\python.exe -m scalping.main --mode backtest --set orb.tp_r=2.0
.\venv\Scripts\python.exe -m pytest tests\test_scalping_basic.py -q
```

## Données
Barres 1 minute Alpaca, flux **IEX** (plan gratuit) : historique depuis
**~mi-2021**, volumes partiels (~2-3 % du consolidé → jamais de filtre en
volume absolu), minutes sans transaction absentes (le moteur tolère les
trous). Cache parquet : `data/scalping_cache/{TICKER}.parquet` (index UTC).

## Validation (critères d'acceptation — sinon itérer, ne PAS déployer)
Sharpe ≥ 1.0 · max DD ≤ 15 % · profit factor ≥ 1.3 · ≥ 500 trades ·
PF ≥ 1.1 avec coûts doublés. Résultats détaillés :
`data/scalping/backtest_trades.csv` + `backtest_daily.csv`.

### État de la validation (backtests 06/2021 → 07/2026, itérations du 05/07/2026)

**Verdict : NON DÉPLOYABLE — ni live, ni paper.** Aucune variante ne
s'approche des critères d'acceptation.

| Itération | Trades | PnL net | PF | Sharpe | Max DD |
|---|---|---|---|---|---|
| v0 : ORB (stop mi-range) + VWAP reversion, 10 tickers | 16 441 | −86 104 $ | 0.81 | −4.16 | 86 % |
| B : ORB seul, stop = range, entrées < 11h | 5 505 | −32 356 $ | 0.93 | −0.79 | 33 % |
| C2 : + filtres « in play » (relvol ≥ 1.5, gap ≥ 0.5 %) | 1 009 | −6 805 $ | 0.94 | −0.34 | 12 % |
| C6 : SPY+QQQ seuls, coûts optimistes 1 bp/côté | 2 504 | +4 225 $ | 1.03 | 0.24 | 6 % |

Ce que les données montrent :
- **VWAP reversion : aucun edge, même AVANT coûts** (−7 411 $ brut sur 8 100
  trades, négatif sur 8 tickers sur 10) → setup supprimé (`enabled: false`).
  Acheter un prix « étiré » sous la VWAP, c'est surtout acheter les jours de
  tendance baissière.
- **ORB : edge brut réel** (+30 333 $ avant coûts sur 8 341 trades, positif
  sur les 10 tickers — donc pas un artefact) **mais ~1.5 bps de notionnel par
  trade** : nos coûts de 6 bps l'aller-retour le dévorent 2×. Même à 2 bps
  l'aller-retour (hypothèse plancher SPY/QQQ), il reste PF 1.03 / Sharpe 0.24
  → indiscernable de zéro.
- Les filtres « stock in play » (volume relatif, gap) améliorent la qualité
  moyenne des trades (R moyen −0.05 → −0.02) mais ne changent pas le signe.
- Aucun paramètre testé (tp 1→10R, OR 5/15 min, stop 0.5/1×range, filtre
  VWAP) ne renverse la conclusion — c'est structurel, pas un problème de réglage.

Interprétation : sur méga-caps US en barres 1-min, l'edge intraday « règles
simples » est arbitré par les pros depuis longtemps. La version documentée qui
marche (Zarattini & Aziz 2023) repose sur des small caps en très forte
activité (relvol 5-10×), du levier et des données/exécution de qualité
professionnelle — hors de portée d'un compte retail avec flux IEX gratuit.
Le contraste avec momentum/ (PF 1.56 en tenant des jours/semaines) illustre la
règle : **plus l'horizon est court, plus les coûts pèsent et plus l'edge est
disputé.**

## Limites connues
- Barres IEX ≠ marché consolidé : les cassures/extrêmes peuvent différer
  légèrement du vrai marché (NBBO) — biais dans les deux sens.
- Pas de gestion des halts de cotation ni des jours de demi-séance
  (liquidation gérée par le filet de fin de journée).
- Shorts modélisés sans frais d'emprunt (négligeable sur ces méga-caps
  easy-to-borrow, mais réel).
- 1 seule cassure ORB par jour et par ticker : pas de re-entrée.

## Intégration market_agent
Module **indépendant** du stack live (`start.py` ne le lance pas) : aucun
ordre réel, aucun conflit avec ml_bot. Le mode live n'existe pas dans le CLI ;
`live.enabled: false` est un verrou de principe, comme momentum/.
