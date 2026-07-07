"""
main.py — CLI du bot scalping intraday (paper-only, live verrouillé).

Usage (depuis C:\\Users\\maxim\\market_agent) :
  .\\venv\\Scripts\\python.exe -m scalping.main --mode download
  .\\venv\\Scripts\\python.exe -m scalping.main --mode backtest [--start 2023-01-01]
  .\\venv\\Scripts\\python.exe -m scalping.main --mode backtest --robustness
  .\\venv\\Scripts\\python.exe -m scalping.main --mode backtest --no-refresh
  .\\venv\\Scripts\\python.exe -m scalping.main --mode backtest --set orb.tp_r=2.0

Le mode live n'existe volontairement PAS : validation backtest (critères
acceptance de config.yaml) puis paper trading d'abord — et la règle PDT
impose ≥ 25 000 $ pour day-trader en réel sur un compte marge US.
"""

from __future__ import annotations

import argparse
import logging
import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # console Windows

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(name)s %(levelname)s %(message)s")
log = logging.getLogger("scalping.main")


def run_download(cfg: dict) -> int:
    from scalping.cfg import get
    from scalping.data_loader import _client, update_cache
    client = _client()
    for t in get(cfg, "universe.tickers", []):
        df = update_cache(t, cfg, client)
        n = 0 if df is None else len(df)
        print(f"  {t}: {n} barres 1-min en cache")
    return 0


def run_backtest(cfg: dict, args) -> int:
    from scalping.backtester import Backtester, robustness
    from scalping.cfg import set_
    from scalping.report import acceptance, compute_metrics, render_console

    bt = Backtester(cfg, start=args.start, end=args.end,
                    refresh=not args.no_refresh)

    if args.robustness:
        df = robustness(cfg, bt)
        print(df.to_string(index=False))
        ok = (df["profit_factor"] > 1.0).all()
        print(f"\nRobustesse ±20 % + coûts×2 : {'OK — profitable partout' if ok else 'ÉCHEC'}")
        return 0 if ok else 1

    result = bt.run()
    metrics = compute_metrics(result, cfg)

    # PF avec coûts doublés (critère de survie aux frais — vital en scalping)
    from scalping.cfg import get
    cfg_x2 = set_(cfg, "costs.cost_bps_per_side",
                  float(get(cfg, "costs.cost_bps_per_side", 3)) * 2)
    pf_x2 = compute_metrics(bt.run(cfg_x2), cfg_x2)["profit_factor"]

    checks = acceptance(metrics, cfg, pf_cost_x2=pf_x2)
    print(render_console(metrics, cfg))
    print(f"\n  PF avec coûts ×2     : {pf_x2:.2f}")
    print("  Critères d'acceptation :",
          " · ".join(f"{k}={'✅' if v else '❌'}" for k, v in checks.items()))

    if len(result.trades):
        from pathlib import Path
        out = Path(__file__).parent.parent / "data" / "scalping"
        out.mkdir(parents=True, exist_ok=True)
        result.trades.to_csv(out / "backtest_trades.csv", index=False)
        result.daily.to_csv(out / "backtest_daily.csv")
        print(f"  Détail : data/scalping/backtest_trades.csv ({len(result.trades)} trades)")
    return 0 if checks["ALL_PASS"] else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Bot scalping intraday actions US")
    parser.add_argument("--mode", choices=["backtest", "download"], default="backtest")
    parser.add_argument("--start", default=None)
    parser.add_argument("--end", default=None)
    parser.add_argument("--robustness", action="store_true")
    parser.add_argument("--no-refresh", action="store_true",
                        help="utiliser le cache parquet sans appeler Alpaca")
    parser.add_argument("--config", default=None, help="chemin config.yaml alternatif")
    parser.add_argument("--set", action="append", default=[], metavar="CLE=VALEUR",
                        help="surcharge ponctuelle, ex. --set orb.tp_r=2.0")
    args = parser.parse_args()

    import yaml as _yaml
    from scalping.cfg import load_config, set_
    cfg = load_config(args.config)
    for override in args.set:
        key, _, raw = override.partition("=")
        cfg = set_(cfg, key.strip(), _yaml.safe_load(raw))
        log.info(f"Override config : {key.strip()} = {raw}")

    if args.mode == "download":
        return run_download(cfg)
    return run_backtest(cfg, args)


if __name__ == "__main__":
    raise SystemExit(main())
