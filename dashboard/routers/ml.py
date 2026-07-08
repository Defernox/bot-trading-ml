"""Routes ML (signaux du bot) et chat IA (Ollama, streaming).

Lecture du journal de signaux et fetch yfinance hors boucle (`_cached_swr` /
`to_thread`) — le fichier de signaux grossit et bloquait la boucle. (Audit 16/06.)
"""

import asyncio
import json

import requests
import yfinance as yf
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse

from services import (ML_SIGNAL_LOG, OLLAMA_MODEL, OLLAMA_URL, _cached_swr,
                      _classify_market)

router = APIRouter(tags=["ml"])

_EMPTY_SIGNALS = {"signals": [], "groups": {"us": [], "forex": [], "eu": []},
                  "counts": {"us": 0, "forex": 0, "eu": 0}, "total": 0,
                  "avg_prob": 0, "notional": 0}


def _build_ml_signals(limit: int, dedupe: bool) -> dict:
    """Producteur SYNCHRONE (hors boucle) : lit ml_signals.json + classe."""
    if not ML_SIGNAL_LOG.exists():
        return dict(_EMPTY_SIGNALS)
    data = json.loads(ML_SIGNAL_LOG.read_text(encoding="utf-8"))  # plus récent en tête
    if dedupe:
        seen: dict = {}
        for s in data:
            t = s.get("ticker", "")
            if t and t not in seen:
                seen[t] = s
        data = list(seen.values())
    data = data[:limit]
    for s in data:
        s["market"] = _classify_market(s.get("ticker", ""))
        s["broker"] = "IBKR" if s["market"] in ("forex", "eu") else "Alpaca"
    groups = {"us": [], "forex": [], "eu": []}
    for s in data:
        groups[s["market"]].append(s)
    probs    = [s.get("prob", 0) for s in data if s.get("prob")]
    avg_prob = round(sum(probs) / len(probs), 4) if probs else 0
    notional = round(sum(s.get("notional", 0) or 0 for s in data), 2)
    return {"signals": data, "groups": groups,
            "counts": {k: len(v) for k, v in groups.items()},
            "total": len(data), "avg_prob": avg_prob, "notional": notional}


@router.get("/api/ml/signals")
async def get_ml_signals(limit: int = 100, dedupe: bool = True):
    try:
        return await _cached_swr(f"ml_signals_{limit}_{dedupe}", 8.0,
                                 lambda: _build_ml_signals(limit, dedupe))
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


def _build_calibration() -> dict:
    """Résumé de calibration depuis le store (AUCUN appel réseau — l'évaluation
    yfinance tourne 1×/jour dans main.py, ici on ne fait que lire)."""
    from ml.calibration import summary
    return summary()


@router.get("/api/ml/calibration")
async def get_ml_calibration():
    """Calibration des signaux ML : prob annoncée vs réussite réelle à J+5."""
    try:
        return await _cached_swr("ml_calibration", 60.0, _build_calibration)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@router.post("/api/chat")
async def chat(request: Request):
    body    = await request.json()
    message = body.get("message", "")
    ticker  = body.get("ticker", "")

    context = ""
    if ticker:
        def _ctx() -> str:
            try:
                hist    = yf.Ticker(ticker).history(period="1mo", interval="1d")
                current = round(float(hist["Close"].iloc[-1]), 2)
                change  = round(float(hist["Close"].iloc[-1] - hist["Close"].iloc[-2]), 2)
                pct     = round((change / hist["Close"].iloc[-2]) * 100, 2)
                return (f"\nContexte {ticker} : Prix actuel ${current}, "
                        f"variation journalière {pct:+.2f}% ({change:+.2f}$), "
                        f"données sur 1 mois disponibles.")
            except Exception:
                return ""
        context = await asyncio.to_thread(_ctx)   # yfinance bloquant → hors boucle

    def stream_response():
        payload = {
            "model":  OLLAMA_MODEL,
            "stream": True,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "Tu es un analyste financier senior. Tu analyses les marchés boursiers, "
                        "les rapports financiers, les indicateurs techniques et macroéconomiques. "
                        "Réponds en français, de façon précise et structurée. "
                        "Rappelle que tes analyses ne sont pas des conseils financiers."
                    ),
                },
                {
                    "role": "user",
                    "content": f"{message}{context}",
                },
            ],
        }
        try:
            with requests.post(OLLAMA_URL, json=payload, stream=True, timeout=120) as resp:
                for line in resp.iter_lines():
                    if line:
                        data = json.loads(line)
                        token = data.get("message", {}).get("content", "")
                        if token:
                            yield token
        except Exception as e:
            yield f"\n[Erreur Ollama : {e}]"

    return StreamingResponse(stream_response(), media_type="text/plain")
