"""
main.py — CLI de la stratégie Momentum + Filtre de Régime.

Usage (depuis C:\\Users\\maxim\\market_agent) :
  .\\venv\\Scripts\\python.exe -m momentum.main --mode backtest [--start 2012-01-01] [--end ...]
  .\\venv\\Scripts\\python.exe -m momentum.main --mode backtest --robustness
  .\\venv\\Scripts\\python.exe -m momentum.main --mode backtest --walk-forward
  .\\venv\\Scripts\\python.exe -m momentum.main --mode paper
  .\\venv\\Scripts\\python.exe -m momentum.main --mode regime     # affiche le régime du jour

Le mode `live` est DÉSACTIVÉ : il exige live.enabled=true dans config.yaml,
LIVE=true en variable d'environnement ET une confirmation interactive — et
même alors, il n'est volontairement pas câblé aux brokers dans cette version
(validation backtest puis ≥ 3 mois de paper trading d'abord, cf. README).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # console Windows

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(name)s %(levelname)s %(message)s")
log = logging.getLogger("momentum.main")


def run_backtest(cfg: dict, args) -> int:
    from momentum.backtester import Backtester, robustness, walk_forward
    from momentum.report import (acceptance, compute_metrics, monte_carlo,
                                 render_console, render_html)

    bt = Backtester(cfg, start=args.start, end=args.end)

    if args.walk_forward:
        df = walk_forward(cfg, bt.data)
        print(df.to_string(index=False))
        return 0
    if args.robustness:
        df = robustness(cfg, bt.data)
        print(df.to_string(index=False))
        ok = (df["profit_factor"] > 1.0).all()
        print(f"\nRobustesse ±20 % : {'OK — profitable partout' if ok else 'ÉCHEC'}")
        return 0 if ok else 1

    result = bt.run()
    metrics = compute_metrics(result, cfg)
    mc = monte_carlo(result, cfg)
    checks = acceptance(metrics, mc)
    print(render_console(metrics, mc))
    print("  Critères d'acceptation :",
          " · ".join(f"{k}={'✅' if v else '❌'}" for k, v in checks.items()))
    render_html(result, metrics, mc, checks)
    if args.tearsheet:
        import tearsheet
        path = tearsheet.generate(result.equity, name="momentum",
                                  benchmark=result.benchmark,
                                  title="Momentum — backtest")
        print(f"  Tearsheet HTML : {path}")
    return 0 if checks["ALL_PASS"] else 1


def run_paper(cfg: dict) -> int:
    from momentum.paper_trader import PaperTrader
    summary = PaperTrader(cfg).run_once()
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


def run_live(cfg: dict) -> int:
    from momentum.cfg import get
    if not get(cfg, "live.enabled", False):
        print("Mode live DÉSACTIVÉ (live.enabled=false dans momentum/config.yaml).")
        return 1
    if os.environ.get("LIVE", "").lower() != "true":
        print("Mode live refusé : variable d'environnement LIVE=true absente.")
        return 1
    try:
        answer = input("⚠️  CONFIRMATION : taper exactement 'JE CONFIRME LE LIVE' : ")
    except EOFError:
        answer = ""
    if answer.strip() != "JE CONFIRME LE LIVE":
        print("Confirmation invalide — abandon.")
        return 1
    print("Le routage live vers les brokers n'est volontairement PAS câblé dans "
          "cette version. Valider : backtest (critères §12) puis ≥ 3 mois de "
          "paper trading. Voir momentum/README.md.")
    return 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Bot Momentum + Filtre de Régime")
    parser.add_argument("--mode",
                        choices=["backtest", "paper", "live", "regime", "ml-train"],
                        default="paper")
    parser.add_argument("--refresh-dataset", action="store_true",
                        help="ml-train : reconstruire le dataset au lieu du cache")
    parser.add_argument("--start", default=None)
    parser.add_argument("--end", default=None)
    parser.add_argument("--walk-forward", action="store_true")
    parser.add_argument("--robustness", action="store_true")
    parser.add_argument("--tearsheet", action="store_true",
                        help="backtest : génère un tearsheet HTML (quantstats)")
    parser.add_argument("--config", default=None, help="chemin config.yaml alternatif")
    parser.add_argument("--set", action="append", default=[], metavar="CLE=VALEUR",
                        help="surcharge ponctuelle, ex. --set risk.risk_per_trade=0.012")
    args = parser.parse_args()

    import yaml as _yaml
    from momentum.cfg import load_config, set_
    cfg = load_config(args.config)
    for override in args.set:
        key, _, raw = override.partition("=")
        cfg = set_(cfg, key.strip(), _yaml.safe_load(raw))
        log.info(f"Override config : {key.strip()} = {raw}")

    if args.mode == "backtest":
        return run_backtest(cfg, args)
    if args.mode == "paper":
        return run_paper(cfg)
    if args.mode == "live":
        return run_live(cfg)
    if args.mode == "ml-train":
        from momentum.ml.dataset import build_dataset
        from momentum.ml.model import render_report, train_model
        df = build_dataset(cfg, refresh=args.refresh_dataset)
        print(f"Dataset : {len(df)} signaux "
              f"({df['date'].min().date()} → {df['date'].max().date()}), "
              f"taux de label positif {df['label'].mean():.1%}")
        report = train_model(df, cfg)
        print(render_report(report))
        return 0
    if args.mode == "regime":
        from momentum.regime import current_regime
        print(json.dumps(current_regime(cfg), indent=2, ensure_ascii=False))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
