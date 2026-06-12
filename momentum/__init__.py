"""
momentum — Stratégie « Momentum + Filtre de Régime » (swing/position, long only).

Module autonome du bot market_agent :
  - backtest  : moteur événementiel J/J+1 avec coûts (engine via backtester.py)
  - paper     : exécution simulée quotidienne + journal CSV (paper_trader.py)
  - live      : DÉSACTIVÉ par défaut (flag LIVE=true + confirmation requis)

Lancement : `python -m momentum.main --mode backtest|paper`
"""
