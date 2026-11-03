"""
ml/portfolio_tracker.py — Suivi du portefeuille par poche
==========================================================
Fonctionnalités :
  - Snapshots quotidiens (JSON) avec P&L par poche
  - Métriques rolling : Sharpe 30j, max drawdown courant
  - Export CSV journalier
  - Rapport HTML interactif (Chart.js via CDN)
  - Alertes si une poche dépasse son allocation cible de ±5%
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import numpy as np
import pandas as pd
import yaml

log = logging.getLogger("portfolio_tracker")

from exploitation import chemins as _chemins  # noqa: E402
DATA_DIR     = _chemins.DONNEES
SNAPSHOT_FILE = DATA_DIR / "portfolio_snapshots.json"
CSV_FILE      = DATA_DIR / "portfolio_history.csv"
REPORT_FILE   = DATA_DIR / "portfolio_report.html"
DATA_DIR.mkdir(parents=True, exist_ok=True)


# ── Helpers ────────────────────────────────────────────────────────────────────

def _load_cfg(path: str = "config/config.yaml") -> dict:
    p = Path(__file__).parent.parent / path
    try:
        with open(p, encoding="utf-8") as f:
            return yaml.safe_load(f)
    except Exception:
        return {}


def rolling_sharpe(returns: pd.Series, window: int = 30, annual: float = 252) -> float:
    """Sharpe ratio glissant annualisé sur la dernière `window` observations."""
    tail = returns.dropna().tail(window)
    if len(tail) < 5 or tail.std() == 0:
        return 0.0
    risk_free_daily = 0.04 / 252
    return float(((tail.mean() - risk_free_daily) / tail.std()) * np.sqrt(annual))


def max_drawdown(values: pd.Series) -> float:
    """Max drawdown sur toute la série."""
    if len(values) < 2:
        return 0.0
    peak = values.cummax()
    dd   = (values - peak) / peak
    return float(dd.min())


def period_pnl(snaps: list[dict], start_iso: str) -> dict:
    """
    P&L cumulé ($ et %) sur les snapshots quotidiens datés >= start_iso,
    en PONT par broker : pour chaque paire de jours consécutifs, seuls les
    comptes présents des deux côtés comptent (IB Gateway on/off ≠ P&L).

    Le % est le produit des daily_return stockés (déjà pontés/gardés) ;
    le $ est la somme des deltas par broker. Sert au bloc P&L
    jour/semaine/mois/année du dashboard.
    """
    pnl, factor = 0.0, 1.0
    for prev, cur in zip(snaps, snaps[1:]):
        if str(cur.get("timestamp", ""))[:10] < start_iso:
            continue
        r = float(cur.get("daily_return", 0) or 0)
        factor *= 1.0 + (0.0 if abs(r) > 0.5 else r)

        ca, pa = cur.get("equity_alpaca"), prev.get("equity_alpaca")
        if ca is not None and pa is not None:
            for c, p in ((ca, pa), (cur.get("equity_ibkr"), prev.get("equity_ibkr"))):
                c, p = float(c or 0), float(p or 0)
                if c > 0 and p > 0:
                    pnl += c - p
        else:   # legacy sans détail broker : delta total, garde anti-assiette
            prev_v = float(prev.get("portfolio_value", 0) or 0)
            cur_v  = float(cur.get("portfolio_value", 0) or 0)
            if prev_v > 0 and abs(cur_v - prev_v) / prev_v <= 0.5:
                pnl += cur_v - prev_v
    return {"pnl": round(pnl, 2), "pct": round((factor - 1.0) * 100, 2)}


def benchmark_period_pct(dates: list[str], closes: list[float],
                         start_iso: str) -> float | None:
    """
    Variation % d'un benchmark (ex. SPY) depuis la dernière clôture AVANT
    start_iso jusqu'à la dernière clôture connue — même convention que
    period_pnl (le « jour » compare à la clôture de la veille).
    `dates` : ISO croissantes alignées sur `closes`. None si données inexploitables.
    """
    if not dates or len(dates) != len(closes):
        return None
    ref = None
    for d, c in zip(dates, closes):
        if str(d) < start_iso:
            ref = c
        else:
            break
    if ref is None:                    # période plus ancienne que l'historique
        ref = closes[0]
    last = closes[-1]
    if not ref or ref <= 0:
        return None
    return round((float(last) / float(ref) - 1.0) * 100, 2)


# ── Pocket (poche du portefeuille) ────────────────────────────────────────────

class Pocket:
    """Représente une poche d'allocation (ETF, actions, Forex, cash)."""

    def __init__(self, name: str, target_weight: float):
        self.name           = name
        self.target_weight  = target_weight
        self.positions:     dict[str, float] = {}   # {ticker: market_value}
        self.cash:          float = 0.0

    @property
    def market_value(self) -> float:
        return sum(self.positions.values()) + self.cash

    def add_position(self, ticker: str, market_value: float) -> None:
        self.positions[ticker] = market_value

    def to_dict(self) -> dict:
        return {
            "name":          self.name,
            "target_weight": self.target_weight,
            "market_value":  round(self.market_value, 2),
            "positions":     {k: round(v, 2) for k, v in self.positions.items()},
            "cash":          round(self.cash, 2),
        }


# ── Portfolio Tracker ──────────────────────────────────────────────────────────

class PortfolioTracker:
    """
    Suit le portefeuille en temps réel par poche.

    Usage :
        tracker = PortfolioTracker()
        tracker.update(account, positions, current_prices)
        report  = tracker.generate_report()
        alerts  = tracker.check_allocation_drift()
    """

    POCKET_MAP = {
        # Mapping ticker → poche (complété dynamiquement via config)
        "SPY": "passive_etf", "QQQ": "passive_etf",
        "IWDA.AS": "passive_etf", "GLD": "passive_etf",
        "EURUSD=X": "forex_options", "GBPUSD=X": "forex_options",
        "USDJPY=X": "forex_options",
    }

    def __init__(self, config_path: str = "config/config.yaml"):
        cfg = _load_cfg(config_path)
        pocket_cfg = cfg.get("portfolio", {}).get("pockets", {})

        self.pockets: dict[str, Pocket] = {
            "passive_etf":   Pocket("passive_etf",   pocket_cfg.get("passive_etf",   {}).get("weight", 0.50)),
            "active_stocks": Pocket("active_stocks",  pocket_cfg.get("active_stocks", {}).get("weight", 0.25)),
            "forex_options": Pocket("forex_options",  pocket_cfg.get("forex_options", {}).get("weight", 0.15)),
            "cash_reserve":  Pocket("cash_reserve",   pocket_cfg.get("cash_reserve",  {}).get("weight", 0.10)),
        }

        # Étendre le mapping depuis les univers config
        universes = cfg.get("universes", {})
        for etf in universes.get("passive_etf", []):
            self.POCKET_MAP[etf] = "passive_etf"
        for ticker in universes.get("us_stocks", []) + universes.get("cac40", []):
            self.POCKET_MAP[ticker] = "active_stocks"
        for ticker in universes.get("forex", []):
            self.POCKET_MAP[ticker] = "forex_options"

        self.snapshots: list[dict] = self._load_snapshots()
        self.drift_threshold = 0.05   # ±5% → alerte

    # ── Mise à jour ────────────────────────────────────────────────────────

    def update(
        self,
        account:        dict,
        positions:      list[dict],
        current_prices: Optional[dict[str, float]] = None,
    ) -> dict:
        """
        Met à jour le portefeuille avec les données broker actuelles.

        Args:
            account        : dict broker (portfolio_value, cash, ...)
            positions      : liste de positions broker
            current_prices : {ticker: price} pour recalcul MtM

        Returns:
            Snapshot courant (dict).
        """
        portfolio_value = float(account.get("portfolio_value", account.get("equity", 0)))
        cash            = float(account.get("cash", 0))
        # Détail par broker (None si l'appelant ne le fournit pas — legacy)
        eq_alpaca = account.get("equity_alpaca")
        eq_ibkr   = account.get("equity_ibkr")

        # Réinitialiser les poches
        for p in self.pockets.values():
            p.positions = {}
            p.cash = 0.0
        self.pockets["cash_reserve"].cash = cash

        # Assigner chaque position à sa poche
        for pos in positions:
            ticker = pos.get("symbol", pos.get("ticker", ""))
            raw_mv = pos.get("market_value", 0)

            # Recalcul MtM si prix fourni
            if current_prices and ticker in current_prices:
                qty = float(pos.get("qty", pos.get("position", 1)))
                mv  = qty * current_prices[ticker]
            else:
                mv = float(raw_mv) if raw_mv else 0.0

            pocket_name = self.POCKET_MAP.get(ticker, "active_stocks")
            self.pockets[pocket_name].add_position(ticker, mv)

        # UN snapshot PAR JOUR (corrigé 07/07/2026) : la dernière mise à jour du
        # jour remplace celle d'avant. Avant, un snapshot était AJOUTÉ à chaque
        # cycle (5 min) alors que toutes les métriques supposent des points
        # quotidiens → daily_return ≈ 0 (« +0.00% aujourd'hui »), Sharpe 30j
        # calculé sur 2h30 de données, graphe « 90 jours » couvrant ~30 h.
        # Le pop AVANT _build_snapshot garantit que snapshots[-1] = la veille
        # → daily_return/Sharpe/drawdown redeviennent réellement quotidiens.
        today = datetime.now(timezone.utc).date().isoformat()
        if self.snapshots and str(self.snapshots[-1].get("timestamp", ""))[:10] == today:
            self.snapshots.pop()
        snapshot = self._build_snapshot(portfolio_value, cash, eq_alpaca, eq_ibkr)
        self.snapshots.append(snapshot)
        self._save_snapshots()
        self._export_csv()

        log.info(
            f"Portfolio snapshot | "
            f"valeur={portfolio_value:,.0f} | "
            f"positions={len(positions)} | "
            f"sharpe30={snapshot.get('sharpe_30d', 0):.2f}"
        )
        return snapshot

    # |variation quotidienne| au-delà de ce seuil = changement d'ASSIETTE (ex.
    # IB Gateway on/off ajoute/retire ~1 M$ de paper IBKR), pas du P&L → return
    # neutralisé à 0 pour ne pas empoisonner Sharpe/drawdown. Aucun portefeuille
    # diversifié ne fait ±50 % en un jour.
    BASIS_JUMP_GUARD = 0.50

    def _bridged_return(self, prev: dict | None, portfolio_value: float,
                        equity_alpaca: float | None,
                        equity_ibkr: float | None) -> float:
        """Rendement quotidien « ponté » par broker : seuls les comptes présents
        la veille ET aujourd'hui comptent. La connexion/déconnexion d'un broker
        (IB Gateway on/off = ±1 M$ de paper) ne crée AUCUN P&L."""
        if not prev:
            return 0.0
        if equity_alpaca is not None and prev.get("equity_alpaca") is not None:
            delta = base = 0.0
            for cur, old in ((equity_alpaca, prev.get("equity_alpaca")),
                             (equity_ibkr,   prev.get("equity_ibkr"))):
                cur, old = float(cur or 0.0), float(old or 0.0)
                if cur > 0 and old > 0:          # présent des deux côtés
                    delta += cur - old
                    base  += old
            return delta / base if base > 0 else 0.0
        # Legacy (pas de détail par broker) : total vs total + garde-fou
        prev_value = float(prev.get("portfolio_value", 0) or 0)
        if prev_value <= 0:
            return 0.0
        r = (portfolio_value - prev_value) / prev_value
        if abs(r) > self.BASIS_JUMP_GUARD:
            log.warning(f"Saut d'assiette détecté ({r:+.0%} en 1 j — broker "
                        f"connecté/déconnecté ?) — daily_return neutralisé")
            return 0.0
        return r

    def _build_snapshot(self, portfolio_value: float, cash: float,
                        equity_alpaca: float | None = None,
                        equity_ibkr: float | None = None) -> dict:
        now = datetime.now(timezone.utc).isoformat()

        # P&L vs le snapshot précédent (= la veille, cf. update()), broker
        # par broker quand le détail existe
        prev = self.snapshots[-1] if self.snapshots else None
        daily_return = self._bridged_return(prev, portfolio_value,
                                            equity_alpaca, equity_ibkr)

        # Sharpe rolling 30j (sur les rendements quotidiens, sauts d'assiette exclus)
        returns_series = self._returns_series()
        sharpe30 = rolling_sharpe(returns_series, window=30)

        # Max drawdown global — calculé sur la courbe d'equity RECONSTITUÉE à
        # partir des rendements filtrés (les valeurs brutes sautent avec
        # l'assiette : 1,1 M$ ↔ 99 k$ selon que IB Gateway tourne ou non).
        curve = (1.0 + pd.concat([returns_series, pd.Series([daily_return])],
                                 ignore_index=True)).cumprod()
        dd = max_drawdown(curve)

        # Répartition par poche
        pocket_data = {}
        for name, pocket in self.pockets.items():
            mv       = pocket.market_value
            weight   = mv / portfolio_value if portfolio_value > 0 else 0.0
            drift    = weight - pocket.target_weight
            pocket_data[name] = {
                "market_value":   round(mv, 2),
                "current_weight": round(weight, 4),
                "target_weight":  pocket.target_weight,
                "drift":          round(drift, 4),
                "positions":      pocket.positions.copy(),
            }

        return {
            "timestamp":       now,
            "portfolio_value": round(portfolio_value, 2),
            "cash":            round(cash, 2),
            "daily_return":    round(daily_return, 6),
            "sharpe_30d":      round(sharpe30, 3),
            "max_drawdown":    round(dd, 4),
            "equity_alpaca":   round(float(equity_alpaca), 2) if equity_alpaca is not None else None,
            "equity_ibkr":     round(float(equity_ibkr), 2) if equity_ibkr is not None else None,
            "pockets":         pocket_data,
        }

    def equity_curve(self) -> pd.Series:
        """Courbe de valeur RECONSTITUÉE (base 1) à partir des rendements
        quotidiens pontés — insensible aux connexions/déconnexions de broker."""
        rets = self._returns_series()
        return (1.0 + pd.concat([pd.Series([0.0]), rets], ignore_index=True)).cumprod()

    def current_drawdown(self) -> float:
        """Drawdown courant (≤ 0) : écart entre la dernière valeur et le plus haut.
        Alimente le coupe-circuit du bot ML (avant le 28/10 il était toujours 0 :
        aucun historique n'était transmis au gestionnaire de risque)."""
        curve = self.equity_curve()
        if len(curve) < 2:
            return 0.0
        peak = float(curve.max())
        return float(curve.iloc[-1] / peak - 1.0) if peak > 0 else 0.0

    def _returns_series(self) -> pd.Series:
        if len(self.snapshots) < 2:
            return pd.Series(dtype=float)
        # Rendements STOCKÉS (pontés par broker à l'écriture) — recalculer sur
        # les valeurs brutes mélangeait P&L et connexions/déconnexions broker.
        rets = pd.Series([float(s.get("daily_return", 0) or 0)
                          for s in self.snapshots[1:]], dtype=float)
        # Ceinture-bretelles pour d'éventuelles entrées legacy non pontées
        return rets.mask(rets.abs() > self.BASIS_JUMP_GUARD, 0.0)

    # ── Alertes d'allocation ───────────────────────────────────────────────

    def check_allocation_drift(self) -> list[dict]:
        """
        Vérifie si les poches ont dérivé de leur allocation cible.

        Returns:
            Liste d'alertes {pocket, current, target, drift, severity}.
        """
        if not self.snapshots:
            return []

        latest = self.snapshots[-1]
        alerts = []

        for name, data in latest.get("pockets", {}).items():
            drift = data.get("drift", 0.0)
            if abs(drift) >= self.drift_threshold:
                severity = "CRITIQUE" if abs(drift) >= self.drift_threshold * 2 else "ATTENTION"
                alerts.append({
                    "pocket":   name,
                    "current":  round(data["current_weight"], 3),
                    "target":   data["target_weight"],
                    "drift":    round(drift, 3),
                    "severity": severity,
                    "message":  (
                        f"Poche '{name}' : {data['current_weight']:.1%} "
                        f"(cible {data['target_weight']:.1%}, "
                        f"dérive {drift:+.1%})"
                    ),
                })
                log.warning(f"  ⚠️  Dérive allocation — {alerts[-1]['message']}")

        return alerts

    # ── Métriques courantes ────────────────────────────────────────────────

    def current_metrics(self) -> dict:
        """Retourne les métriques clés du portefeuille."""
        if not self.snapshots:
            return {}
        latest = self.snapshots[-1]

        return {
            "portfolio_value": latest["portfolio_value"],
            "daily_return":    latest["daily_return"],
            "sharpe_30d":      latest["sharpe_30d"],
            "max_drawdown":    latest["max_drawdown"],
            "n_snapshots":     len(self.snapshots),
            "cumulative_return": (
                (latest["portfolio_value"] / self.snapshots[0]["portfolio_value"] - 1)
                if len(self.snapshots) > 1 else 0.0
            ),
            "total_return_pct": round(
                (latest["portfolio_value"] / self.snapshots[0]["portfolio_value"] - 1) * 100
                if len(self.snapshots) > 1 else 0.0, 2
            ),
        }

    # ── Export ────────────────────────────────────────────────────────────

    def _export_csv(self) -> None:
        """Exporte l'historique en CSV."""
        if not self.snapshots:
            return
        rows = []
        for s in self.snapshots:
            row = {
                "timestamp":       s["timestamp"],
                "portfolio_value": s["portfolio_value"],
                "cash":            s["cash"],
                "daily_return":    s["daily_return"],
                "sharpe_30d":      s["sharpe_30d"],
                "max_drawdown":    s["max_drawdown"],
            }
            for pocket_name, pdata in s.get("pockets", {}).items():
                row[f"{pocket_name}_value"]  = pdata.get("market_value", 0)
                row[f"{pocket_name}_weight"] = pdata.get("current_weight", 0)
            rows.append(row)

        pd.DataFrame(rows).to_csv(CSV_FILE, index=False)

    def generate_html_report(self) -> Path:
        """
        Génère un rapport HTML interactif avec Chart.js.
        Ouvrir dans un navigateur : file:///data/portfolio_report.html
        """
        if not self.snapshots:
            log.warning("Pas de snapshot — rapport non généré")
            return REPORT_FILE

        labels  = [s["timestamp"][:10] for s in self.snapshots]
        values  = [s["portfolio_value"] for s in self.snapshots]
        returns = [round(s["daily_return"] * 100, 3) for s in self.snapshots]
        metrics = self.current_metrics()

        # Données par poche pour le dernier snapshot
        latest = self.snapshots[-1]
        pocket_labels  = list(latest["pockets"].keys())
        pocket_values  = [v["market_value"] for v in latest["pockets"].values()]
        pocket_targets = [v["target_weight"] * metrics["portfolio_value"]
                          for v in latest["pockets"].values()]

        html = f"""<!DOCTYPE html>
<html lang="fr">
<head>
<meta charset="UTF-8">
<title>Portfolio ML — Rapport</title>
<script src="https://cdn.jsdelivr.net/npm/chart.js@4"></script>
<style>
  body {{ font-family: 'Segoe UI', sans-serif; background:#0d1117; color:#e6edf3; margin:20px; }}
  h1   {{ color:#58a6ff; }} h2 {{ color:#8b949e; margin-top:30px; }}
  .grid {{ display:grid; grid-template-columns:repeat(4,1fr); gap:15px; margin:20px 0; }}
  .card {{ background:#161b22; border:1px solid #30363d; border-radius:8px; padding:15px; text-align:center; }}
  .card .val {{ font-size:2em; font-weight:bold; color:#58a6ff; }}
  .card .lbl {{ font-size:.85em; color:#8b949e; margin-top:5px; }}
  .positive {{ color:#3fb950!important; }} .negative {{ color:#f85149!important; }}
  canvas {{ max-height:300px; }}
  .charts {{ display:grid; grid-template-columns:repeat(2,1fr); gap:20px; margin:20px 0; }}
  .chart-box {{ background:#161b22; border:1px solid #30363d; border-radius:8px; padding:15px; }}
</style>
</head>
<body>
<h1>📈 Portfolio ML — Rapport de performance</h1>
<p style="color:#8b949e">Généré le {datetime.now().strftime('%d/%m/%Y %H:%M')}</p>

<div class="grid">
  <div class="card">
    <div class="val">${metrics.get('portfolio_value',0):,.0f}</div>
    <div class="lbl">Valeur totale</div>
  </div>
  <div class="card">
    <div class="val {'positive' if metrics.get('total_return_pct',0)>=0 else 'negative'}">
      {metrics.get('total_return_pct',0):+.2f}%
    </div>
    <div class="lbl">Rendement total</div>
  </div>
  <div class="card">
    <div class="val {'positive' if metrics.get('sharpe_30d',0)>=1 else ''}">{metrics.get('sharpe_30d',0):.2f}</div>
    <div class="lbl">Sharpe 30j</div>
  </div>
  <div class="card">
    <div class="val negative">{metrics.get('max_drawdown',0)*100:.1f}%</div>
    <div class="lbl">Max Drawdown</div>
  </div>
</div>

<div class="charts">
  <div class="chart-box"><h2>Valeur du portefeuille</h2><canvas id="c1"></canvas></div>
  <div class="chart-box"><h2>Rendements quotidiens (%)</h2><canvas id="c2"></canvas></div>
  <div class="chart-box"><h2>Allocation actuelle</h2><canvas id="c3"></canvas></div>
  <div class="chart-box"><h2>Allocation vs Cible</h2><canvas id="c4"></canvas></div>
</div>

<script>
const labels = {json.dumps(labels)};
const vals   = {json.dumps(values)};
const rets   = {json.dumps(returns)};
const pLabels = {json.dumps(pocket_labels)};
const pVals   = {json.dumps(pocket_values)};
const pTarget = {json.dumps(pocket_targets)};
const colors  = ['#58a6ff','#3fb950','#d29922','#f85149'];

new Chart(document.getElementById('c1'), {{
  type:'line', data:{{labels, datasets:[{{data:vals, borderColor:'#58a6ff',
  backgroundColor:'rgba(88,166,255,.1)', fill:true, pointRadius:0, tension:.3}}]}},
  options:{{plugins:{{legend:{{display:false}}}}, scales:{{x:{{ticks:{{maxTicksLimit:8,color:'#8b949e'}}}},
  y:{{ticks:{{color:'#8b949e'}}}}}}}}
}});
new Chart(document.getElementById('c2'), {{
  type:'bar', data:{{labels, datasets:[{{data:rets,
  backgroundColor: rets.map(v=>v>=0?'rgba(63,185,80,.7)':'rgba(248,81,73,.7)'),
  borderRadius:2}}]}},
  options:{{plugins:{{legend:{{display:false}}}},scales:{{x:{{ticks:{{maxTicksLimit:8,color:'#8b949e'}}}},
  y:{{ticks:{{color:'#8b949e'}}}}}}}}
}});
new Chart(document.getElementById('c3'), {{
  type:'doughnut', data:{{labels:pLabels, datasets:[{{data:pVals,
  backgroundColor:colors}}]}},
  options:{{plugins:{{legend:{{labels:{{color:'#e6edf3'}}}}}}}}
}});
new Chart(document.getElementById('c4'), {{
  type:'bar', data:{{labels:pLabels, datasets:[
    {{label:'Actuel', data:pVals, backgroundColor:'rgba(88,166,255,.7)'}},
    {{label:'Cible',  data:pTarget, backgroundColor:'rgba(63,185,80,.5)'}}
  ]}}, options:{{plugins:{{legend:{{labels:{{color:'#e6edf3'}}}}}},
  scales:{{x:{{ticks:{{color:'#8b949e'}}}}, y:{{ticks:{{color:'#8b949e'}}}}}}}}
}});
</script>
</body></html>"""

        REPORT_FILE.write_text(html, encoding="utf-8")
        log.info(f"Rapport HTML généré : {REPORT_FILE}")
        return REPORT_FILE

    # ── Persistance ────────────────────────────────────────────────────────

    def _load_snapshots(self) -> list[dict]:
        if SNAPSHOT_FILE.exists():
            try:
                data = json.loads(SNAPSHOT_FILE.read_text(encoding="utf-8"))
                return data[-365:]   # garder 1 an max
            except Exception:
                return []
        return []

    def _save_snapshots(self) -> None:
        from safe_json import dump_atomic
        dump_atomic(SNAPSHOT_FILE, self.snapshots[-365:], indent=2)


# ── Point d'entrée ─────────────────────────────────────────────────────────────

if __name__ == "__main__":
    print("=" * 60)
    print("  PortfolioTracker — Test avec données simulées")
    print("=" * 60)

    tracker = PortfolioTracker()

    # Simuler 30 jours
    import random
    base_value = 10000.0

    for day in range(30):
        base_value *= (1 + random.gauss(0.0003, 0.012))

        fake_account = {
            "portfolio_value": round(base_value, 2),
            "cash": round(base_value * 0.10, 2),
        }
        fake_positions = [
            {"symbol": "NVDA", "market_value": round(base_value * 0.15, 2), "qty": 5},
            {"symbol": "MSFT", "market_value": round(base_value * 0.10, 2), "qty": 3},
            {"symbol": "SPY",  "market_value": round(base_value * 0.45, 2), "qty": 8},
            {"symbol": "EURUSD=X", "market_value": round(base_value * 0.08, 2), "qty": 1000},
        ]
        snapshot = tracker.update(fake_account, fake_positions)

    metrics = tracker.current_metrics()
    print("\nMétriques après 30 jours :")
    for k, v in metrics.items():
        print(f"  {k:<25} : {v}")

    print("\nAlertes d'allocation :")
    alerts = tracker.check_allocation_drift()
    for a in alerts:
        print(f"  [{a['severity']}] {a['message']}")
    if not alerts:
        print("  Aucune dérive significative")

    report_path = tracker.generate_html_report()
    print(f"\nRapport HTML : {report_path}")
    print("\n✅ PortfolioTracker OK")
