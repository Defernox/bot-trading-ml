"""Routes ML (signaux du bot) et chat IA (Ollama, streaming)."""

import json

import requests
import yfinance as yf
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse

from services import ML_SIGNAL_LOG, OLLAMA_MODEL, OLLAMA_URL, _classify_market

router = APIRouter(tags=["ml"])


@router.get("/api/ml/signals")
async def get_ml_signals(limit: int = 100, dedupe: bool = True):
    if not ML_SIGNAL_LOG.exists():
        return {"signals": [], "groups": {"us": [], "forex": [], "eu": []},
                "counts": {"us": 0, "forex": 0, "eu": 0}, "total": 0, "avg_prob": 0, "notional": 0}
    try:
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

        return {
            "signals":  data,
            "groups":   groups,
            "counts":   {k: len(v) for k, v in groups.items()},
            "total":    len(data),
            "avg_prob": avg_prob,
            "notional": notional,
        }
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@router.post("/api/chat")
async def chat(request: Request):
    body    = await request.json()
    message = body.get("message", "")
    ticker  = body.get("ticker", "")

    context = ""
    if ticker:
        try:
            hist    = yf.Ticker(ticker).history(period="1mo", interval="1d")
            current = round(float(hist["Close"].iloc[-1]), 2)
            change  = round(float(hist["Close"].iloc[-1] - hist["Close"].iloc[-2]), 2)
            pct     = round((change / hist["Close"].iloc[-2]) * 100, 2)
            context = (
                f"\nContexte {ticker} : Prix actuel ${current}, "
                f"variation journalière {pct:+.2f}% ({change:+.2f}$), "
                f"données sur 1 mois disponibles."
            )
        except Exception:
            pass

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
