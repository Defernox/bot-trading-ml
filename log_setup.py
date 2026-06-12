"""
log_setup.py — Logging structuré commun à tous les process du bot.

Applique la section `logging:` de config/config.yaml (niveau, dossier,
rotation) qui existait mais n'était utilisée nulle part :
  - fichier rotatif logs/<process>.log (10 MB × 5, UTF-8) — historique
    exploitable après coup (diagnostic post-mortem, grep des erreurs) ;
  - console inchangée (mêmes messages qu'avant).

Usage en tête d'entry point :
    from log_setup import setup_logging
    log = setup_logging("main")          # → logs/main.log
    log.info("démarrage")
"""

from __future__ import annotations

import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

_FORMAT = "%(asctime)s %(levelname)-7s %(name)s %(message)s"
_DATEFMT = "%Y-%m-%d %H:%M:%S"


def _cfg() -> dict:
    try:
        import yaml
        path = Path(__file__).parent / "config" / "config.yaml"
        cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        return dict(cfg.get("logging") or {})
    except Exception:
        return {}


def setup_logging(process_name: str) -> logging.Logger:
    """Configure le root logger (console + fichier rotatif). Idempotent."""
    cfg = _cfg()
    level = getattr(logging, str(cfg.get("level", "INFO")).upper(), logging.INFO)
    log_dir = Path(__file__).parent / cfg.get("dir", "logs")
    log_dir.mkdir(exist_ok=True)

    root = logging.getLogger()
    root.setLevel(level)
    fmt = logging.Formatter(_FORMAT, datefmt=_DATEFMT)

    # Idempotence : ne pas empiler les handlers si déjà configuré
    marker = f"_market_agent_{process_name}"
    if not any(getattr(h, "_ma_marker", "") == marker for h in root.handlers):
        fh = RotatingFileHandler(
            log_dir / f"{process_name}.log",
            maxBytes=int(cfg.get("max_bytes", 10_485_760)),
            backupCount=int(cfg.get("backup_count", 5)),
            encoding="utf-8",
        )
        fh.setFormatter(fmt)
        fh._ma_marker = marker
        root.addHandler(fh)

        if not any(isinstance(h, logging.StreamHandler)
                   and not isinstance(h, RotatingFileHandler)
                   for h in root.handlers):
            sh = logging.StreamHandler(sys.stdout)
            sh.setFormatter(fmt)
            root.addHandler(sh)

    # Bibliothèques bavardes → WARNING (cf. piège ib_insync dans CONTEXT.md)
    for noisy in ("urllib3", "peewee", "yfinance", "ib_insync", "asyncio",
                  "websockets", "httpx"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    return logging.getLogger(process_name)
