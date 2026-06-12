"""
Detection de clusters d'insiders via Finnhub (SEC Form 4).
Alerte quand 3+ dirigeants differents achtent sur la meme periode de 30 jours.
Signal historiquement tres fiable.
"""

from datetime import datetime, timedelta
from finnhub_client import client, finnhub_cb
from config import THRESHOLDS, ETF_NO_INSIDER

BUY_CODES = {"P"}  # Purchase uniquement (pas les options ni dons)


def check_insider_cluster(ticker: str) -> dict | None:
    if ticker.upper() in ETF_NO_INSIDER:
        return None
    try:
        days      = THRESHOLDS["insider_cluster_days"]
        from_date = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
        to_date   = datetime.now().strftime("%Y-%m-%d")

        result = finnhub_cb.call(client.stock_insider_transactions, ticker, from_date, to_date)
        data   = result.get("data") or []

        if not data:
            return None

        # Filtrer achats uniquement
        buys = [tx for tx in data if tx.get("transactionCode") in BUY_CODES]

        if not buys:
            return None

        unique_insiders = len(set(tx.get("name", "") for tx in buys if tx.get("name")))

        if unique_insiders < THRESHOLDS["insider_cluster_min"]:
            return None

        total_value   = int(sum(abs(tx.get("value", 0) or 0) for tx in buys))
        insiders_list = list({tx.get("name", "") for tx in buys if tx.get("name")})[:6]

        return {
            "type":              "INSIDER_CLUSTER",
            "ticker":            ticker,
            "insider_count":     unique_insiders,
            "transaction_count": len(buys),
            "days_window":       days,
            "insiders":          insiders_list,
            "total_value":       total_value,
        }
    except RuntimeError as e:
        print(f"[CLUSTER CB] {ticker}: {e}")
        return None
    except Exception as e:
        print(f"[CLUSTER ERROR] {ticker}: {e}")
        return None
