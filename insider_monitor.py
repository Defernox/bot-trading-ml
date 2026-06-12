"""
Surveillance des transactions insiders via Finnhub (SEC Form 4 en direct).
Plus fiable et plus rapide que yfinance — donnees directement depuis la SEC.

Codes de transaction Finnhub :
  P = Purchase (achat)     → ACHAT
  S = Sale (vente)         → VENTE
  D = Disposition          → VENTE
  A, F, G, M, U, V        → ignores (options, grants, dons...)
"""

from datetime import datetime, timedelta
from finnhub_client import client, finnhub_cb
from config import THRESHOLDS, INSIDER_LOOKBACK_DAYS, ETF_NO_INSIDER

BUY_CODES  = {"P"}        # Purchase
SELL_CODES = {"S", "D"}   # Sale, Disposition


def check_insider_trades(ticker: str) -> list[dict]:
    if ticker.upper() in ETF_NO_INSIDER:
        return []
    try:
        from_date = (datetime.now() - timedelta(days=INSIDER_LOOKBACK_DAYS)).strftime("%Y-%m-%d")
        to_date   = datetime.now().strftime("%Y-%m-%d")

        result = finnhub_cb.call(client.stock_insider_transactions, ticker, from_date, to_date)
        data   = result.get("data") or []

        if not data:
            return []

        alerts = []
        for tx in data:
            code  = tx.get("transactionCode", "")
            value = abs(tx.get("value", 0) or 0)

            if code in BUY_CODES:
                transaction_type = "ACHAT"
            elif code in SELL_CODES:
                transaction_type = "VENTE"
            else:
                continue  # Options, grants, dons, etc.

            if value < THRESHOLDS["min_insider_value"]:
                continue

            alerts.append({
                "type":        "INSIDER",
                "ticker":      ticker,
                "insider":     tx.get("name", "Inconnu"),
                "position":    "N/A",   # Finnhub ne fournit pas le titre du dirigeant
                "transaction": transaction_type,
                "shares":      int(tx.get("share", 0) or 0),
                "value":       int(value),
                "date":        str(tx.get("transactionDate", ""))[:10],
            })

        return alerts
    except RuntimeError as e:
        print(f"[INSIDER CB] {ticker}: {e}")
        return []
    except Exception as e:
        print(f"[INSIDER ERROR] {ticker}: {e}")
        return []
