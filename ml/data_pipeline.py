"""
ml/data_pipeline.py — Collecte et normalisation des données de marché
======================================================================
Sources :
  - yfinance  : OHLCV actions US, CAC 40 (.PA), ETF, Forex (=X)
  - fredapi   : Données macro FRED (taux, CPI, VIX, DXY, PMI)

Fonctionnalités :
  - Cache Parquet local (TTL configurable) pour limiter les appels API
  - Normalisation : index DatetimeIndex UTC, colonnes OHLCV standardisées
  - Gestion des manquants : forward-fill limité + flag de qualité
  - Détection d'anomalies par z-score sur les rendements journaliers
  - API unifiée quel que soit l'actif (actions, forex, macro)
"""

from __future__ import annotations

import hashlib
import logging
import logging.handlers
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import pandas as pd
import numpy as np
import yaml
import yfinance as yf
from dotenv import load_dotenv

load_dotenv()

# ── Logging ────────────────────────────────────────────────────────────────────

def _setup_logger(name: str, log_dir: str = "logs") -> logging.Logger:
    Path(log_dir).mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger(name)
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s — %(message)s",
                            datefmt="%Y-%m-%d %H:%M:%S")
    # Console
    ch = logging.StreamHandler()
    ch.setFormatter(fmt)
    logger.addHandler(ch)
    # Fichier rotatif
    fh = logging.handlers.RotatingFileHandler(
        Path(log_dir) / "data_pipeline.log",
        maxBytes=10 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    fh.setFormatter(fmt)
    logger.addHandler(fh)
    return logger


log = _setup_logger("data_pipeline")


# ── Configuration ──────────────────────────────────────────────────────────────

def load_config(path: str = "config/config.yaml") -> dict:
    """Charge config.yaml depuis la racine du projet."""
    base = Path(__file__).parent.parent
    cfg_path = base / path
    if not cfg_path.exists():
        raise FileNotFoundError(f"config.yaml introuvable : {cfg_path}")
    with open(cfg_path, encoding="utf-8") as f:
        return yaml.safe_load(f)


# ── Cache Parquet ──────────────────────────────────────────────────────────────

class DataCache:
    """
    Cache fichier Parquet avec TTL.

    Chaque entrée est stockée dans data/cache/<hash_clé>.parquet
    Un fichier <hash_clé>.meta contient le timestamp d'écriture.
    """

    def __init__(self, cache_dir: str = "data/cache"):
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    def _key(self, identifier: str) -> str:
        return hashlib.md5(identifier.encode()).hexdigest()

    def _parquet_path(self, key: str) -> Path:
        return self.cache_dir / f"{key}.parquet"

    def _meta_path(self, key: str) -> Path:
        return self.cache_dir / f"{key}.meta"

    def is_fresh(self, identifier: str, ttl_hours: float) -> bool:
        """True si le cache existe et n'a pas dépassé le TTL."""
        k = self._key(identifier)
        meta = self._meta_path(k)
        if not self._parquet_path(k).exists() or not meta.exists():
            return False
        written_at = float(meta.read_text())
        age_hours = (time.time() - written_at) / 3600
        return age_hours < ttl_hours

    def read(self, identifier: str) -> Optional[pd.DataFrame]:
        k = self._key(identifier)
        p = self._parquet_path(k)
        if p.exists():
            return pd.read_parquet(p)
        return None

    def write(self, identifier: str, df: pd.DataFrame) -> None:
        k = self._key(identifier)
        df.to_parquet(self._parquet_path(k))
        self._meta_path(k).write_text(str(time.time()))
        log.debug(f"Cache écrit : {identifier[:50]}")

    def invalidate(self, identifier: str) -> None:
        k = self._key(identifier)
        for p in [self._parquet_path(k), self._meta_path(k)]:
            if p.exists():
                p.unlink()


# ── Normalisation ──────────────────────────────────────────────────────────────

def normalize_ohlcv(df: pd.DataFrame, ticker: str = "") -> pd.DataFrame:
    """
    Standardise un DataFrame OHLCV :
      - Index DatetimeIndex UTC (tz-aware)
      - Colonnes : open, high, low, close, volume (minuscules)
      - Supprime les colonnes inutiles (Adj Close, dividendes…)
      - Arrondi à 6 décimales (forex)
    """
    if df is None or df.empty:
        return pd.DataFrame()

    # Aplatir les MultiIndex colonnes (yfinance >= 0.2.x retourne MultiIndex
    # même pour les tickers simples : ('Close','NVDA'), ('Close','MC.PA'), etc.)
    if isinstance(df.columns, pd.MultiIndex):
        if ticker:
            t_low = ticker.lower()
            # Sélectionner uniquement les colonnes de ce ticker (2e niveau du tuple)
            selected_cols = [
                col for col in df.columns
                if len(col) > 1 and col[1].lower() == t_low
            ]
            if selected_cols:
                sub = df[selected_cols].copy()
                # Assigner directement les noms (1er niveau, en minuscules)
                sub.columns = [col[0].lower() for col in selected_cols]
                df = sub
            else:
                # Fallback : flatten et chercher par sous-chaîne
                flat = ["_".join(str(x) for x in c).lower() for c in df.columns]
                keep_idx = [i for i, c in enumerate(flat) if t_low in c]
                if keep_idx:
                    sub = df.iloc[:, keep_idx].copy()
                    sub.columns = [flat[i].split("_")[0] for i in keep_idx]
                    df = sub
                else:
                    df.columns = flat  # rien ne match, on flatten quand même
        else:
            # Sans ticker cible : on prend juste le premier niveau
            df.columns = [col[0].lower() for col in df.columns]
    else:
        df.columns = [c.lower().strip() for c in df.columns]

    # Renommage standard
    rename_map = {
        "adj close": "close",
        "adj_close": "close",
    }
    df = df.rename(columns=rename_map)

    # Garder uniquement les colonnes OHLCV
    keep = [c for c in ["open", "high", "low", "close", "volume"] if c in df.columns]
    df = df[keep].copy()

    # Index UTC
    if df.index.tzinfo is None:
        df.index = df.index.tz_localize("UTC")
    else:
        df.index = df.index.tz_convert("UTC")

    df.index.name = "datetime"
    df = df.sort_index()

    # Arrondir (évite les imprécisions float sur le forex)
    for col in ["open", "high", "low", "close"]:
        if col in df.columns:
            df[col] = df[col].round(6)

    return df


def handle_missing(df: pd.DataFrame, max_ffill: int = 5) -> pd.DataFrame:
    """
    Gestion des valeurs manquantes :
      - Forward-fill limité à max_ffill jours (week-end, jours fériés)
      - Supprime les lignes initiales sans données
      - Ajoute une colonne 'data_quality' : 1.0 = ok, <1 = imputé
    """
    if df.empty:
        return df

    # Flag avant imputation
    missing_mask = df[["open", "high", "low", "close"]].isna().any(axis=1)
    df = df.ffill(limit=max_ffill)

    # Supprimer les lignes encore manquantes en début de série
    df = df.dropna(subset=["open", "high", "low", "close"])

    # Colonne qualité : 0.8 si imputé, 1.0 sinon
    df["data_quality"] = 1.0
    df.loc[missing_mask & ~df["close"].isna(), "data_quality"] = 0.8

    return df


def detect_anomalies(df: pd.DataFrame, zscore_threshold: float = 5.0) -> pd.DataFrame:
    """
    Détecte les anomalies par z-score sur les rendements journaliers.
    Ajoute une colonne 'anomaly' (bool) et 'return_1d'.
    Les anomalies sont loggées mais PAS supprimées (décision au caller).
    """
    if df.empty or "close" not in df.columns:
        return df

    df = df.copy()
    df["return_1d"] = df["close"].pct_change()
    returns = df["return_1d"].dropna()

    if len(returns) < 10:
        df["anomaly"] = False
        return df

    mean = returns.mean()
    std  = returns.std()

    if std == 0:
        df["anomaly"] = False
        return df

    zscores = (df["return_1d"] - mean) / std
    df["anomaly"] = zscores.abs() > zscore_threshold

    n_anomalies = df["anomaly"].sum()
    if n_anomalies > 0:
        log.warning(f"  {n_anomalies} anomalie(s) détectée(s) (|z| > {zscore_threshold})")

    return df


# ── DataPipeline ───────────────────────────────────────────────────────────────

class DataPipeline:
    """
    Pipeline principal de collecte de données.

    Usage :
        pipeline = DataPipeline()
        df = pipeline.fetch_ohlcv("NVDA", period="2y")
        macro = pipeline.fetch_macro(["T10Y2Y", "VIXCLS"])
        universe = pipeline.fetch_universe("us_stocks")
    """

    def __init__(self, config_path: str = "config/config.yaml"):
        self.cfg    = load_config(config_path)
        self.cache  = DataCache(self.cfg["data"]["cache_dir"])
        self.ttl    = self.cfg["data"]["cache_ttl_hours"]
        self.macro_ttl = self.cfg["data"]["macro_ttl_hours"]
        self.zscore = self.cfg["data"]["anomaly_zscore"]
        self._fred  = None  # lazy init

    # ── OHLCV (actions, ETF, Forex) ────────────────────────────────────────

    def fetch_ohlcv(
        self,
        ticker: str,
        period: str = "2y",
        interval: str = "1d",
        force_refresh: bool = False,
    ) -> pd.DataFrame:
        """
        Télécharge les données OHLCV pour un ticker.

        Args:
            ticker   : symbole yfinance (ex: "NVDA", "MC.PA", "EURUSD=X")
            period   : "1y", "2y", "5y", etc.
            interval : "1d", "1h", "4h" (données intraday limitées à 60j)
            force_refresh : ignorer le cache

        Returns:
            DataFrame normalisé avec colonnes open/high/low/close/volume,
            data_quality, return_1d, anomaly.
        """
        cache_key = f"ohlcv_{ticker}_{period}_{interval}"

        if not force_refresh and self.cache.is_fresh(cache_key, self.ttl):
            df = self.cache.read(cache_key)
            log.debug(f"Cache hit : {ticker}")
            return df

        log.info(f"Téléchargement : {ticker} [{period} / {interval}]")
        try:
            raw = yf.download(
                ticker,
                period=period,
                interval=interval,
                auto_adjust=True,
                progress=False,
                threads=False,
            )
        except Exception as e:
            log.error(f"Erreur yfinance {ticker} : {e}")
            # Retourner le cache périmé s'il existe
            cached = self.cache.read(cache_key)
            if cached is not None:
                log.warning(f"  → utilisation du cache périmé pour {ticker}")
                return cached
            return pd.DataFrame()

        if raw is None or raw.empty:
            log.warning(f"  Aucune donnée pour {ticker}")
            return pd.DataFrame()

        df = normalize_ohlcv(raw, ticker)
        df = handle_missing(df)
        df = detect_anomalies(df, self.zscore)

        if df.empty:
            log.warning(f"  DataFrame vide après nettoyage : {ticker}")
            return df

        self.cache.write(cache_key, df)
        log.info(f"  ✓ {ticker} — {len(df)} barres ({df.index[0].date()} → {df.index[-1].date()})")
        return df

    def fetch_multiple(
        self,
        tickers: list[str],
        period: str = "2y",
        interval: str = "1d",
        force_refresh: bool = False,
    ) -> dict[str, pd.DataFrame]:
        """
        Télécharge plusieurs tickers en batch (plus rapide que ticker par ticker).

        Returns:
            dict {ticker: DataFrame}
        """
        results: dict[str, pd.DataFrame] = {}

        # Séparer les tickers en cache des tickers à télécharger
        to_download = []
        for t in tickers:
            key = f"ohlcv_{t}_{period}_{interval}"
            if not force_refresh and self.cache.is_fresh(key, self.ttl):
                cached = self.cache.read(key)
                if cached is not None:
                    results[t] = cached
                    continue
            to_download.append(t)

        log.info(f"Cache : {len(results)}/{len(tickers)} tickers. Téléchargement : {len(to_download)}")

        if to_download:
            try:
                raw_batch = yf.download(
                    to_download,
                    period=period,
                    interval=interval,
                    auto_adjust=True,
                    progress=False,
                    group_by="ticker",
                    threads=True,
                )
            except Exception as e:
                log.error(f"Erreur batch yfinance : {e}")
                raw_batch = None

            for t in to_download:
                try:
                    if raw_batch is None or raw_batch.empty:
                        df = pd.DataFrame()
                    elif len(to_download) == 1:
                        df = normalize_ohlcv(raw_batch, t)
                    else:
                        df = normalize_ohlcv(raw_batch[t], t) if t in raw_batch.columns.get_level_values(0) else pd.DataFrame()

                    if not df.empty:
                        df = handle_missing(df)
                        df = detect_anomalies(df, self.zscore)
                        self.cache.write(f"ohlcv_{t}_{period}_{interval}", df)
                        log.info(f"  ✓ {t} — {len(df)} barres")
                    else:
                        # Fallback ticker individuel
                        log.debug(f"  Fallback individuel pour {t}")
                        df = self.fetch_ohlcv(t, period, interval, force_refresh=True)

                    results[t] = df

                except Exception as e:
                    log.warning(f"  Erreur traitement {t} : {e} — fallback individuel")
                    results[t] = self.fetch_ohlcv(t, period, interval, force_refresh=True)

        return results

    # ── Macro FRED ─────────────────────────────────────────────────────────

    @property
    def fred(self):
        """Initialisation lazy du client FRED."""
        if self._fred is None:
            fred_key = os.getenv("FRED_API_KEY", "")
            try:
                from fredapi import Fred
                if fred_key:
                    self._fred = Fred(api_key=fred_key)
                else:
                    log.warning("FRED_API_KEY absent — accès anonyme (limité)")
                    self._fred = Fred()
            except ImportError:
                raise ImportError("fredapi non installé : pip install fredapi")
        return self._fred

    def fetch_macro(
        self,
        series_ids: list[str] | None = None,
        start_date: str = "2020-01-01",
        force_refresh: bool = False,
    ) -> pd.DataFrame:
        """
        Télécharge les séries macro FRED et les assemble dans un DataFrame.

        Args:
            series_ids  : liste d'IDs FRED (ex: ["T10Y2Y", "VIXCLS", "CPIAUCSL"])
                          Si None, utilise les séries définies dans config.yaml
            start_date  : date de début ISO
            force_refresh : ignorer le cache

        Returns:
            DataFrame avec une colonne par série, index DatetimeIndex UTC,
            forward-fillé (les séries macro sont publiées moins fréquemment).
        """
        if series_ids is None:
            series_ids = list(self.cfg.get("fred_series", {}).keys())

        cache_key = f"fred_{'_'.join(sorted(series_ids))}_{start_date}"

        if not force_refresh and self.cache.is_fresh(cache_key, self.macro_ttl):
            df = self.cache.read(cache_key)
            log.debug("Cache hit : FRED macro")
            return df

        # Sans clé FRED, l'accès anonyme échoue sur chaque série → on évite le bruit
        # (le bot fonctionne sans macro : les features macro sont remplies à 0).
        if not os.getenv("FRED_API_KEY", ""):
            if not getattr(self, "_fred_warned", False):
                log.warning(
                    "FRED_API_KEY absent — features macro désactivées "
                    "(ajoutez la clé dans .env pour les réactiver). "
                    "Obtenir une clé gratuite : https://fred.stlouisfed.org/docs/api/api_key.html"
                )
                self._fred_warned = True
            return pd.DataFrame()

        log.info(f"Téléchargement FRED : {series_ids}")
        frames: dict[str, pd.Series] = {}

        for sid in series_ids:
            try:
                s = self.fred.get_series(sid, observation_start=start_date)
                s.name = sid
                frames[sid] = s
                log.info(f"  ✓ {sid} — {len(s)} observations")
                time.sleep(0.3)   # respecter le rate limit FRED
            except Exception as e:
                log.warning(f"  Erreur FRED {sid} : {e}")

        if not frames:
            log.error("Aucune série FRED récupérée")
            return pd.DataFrame()

        df = pd.DataFrame(frames)

        # Index UTC
        if df.index.tzinfo is None:
            df.index = pd.to_datetime(df.index).tz_localize("UTC")
        else:
            df.index = df.index.tz_convert("UTC")
        df.index.name = "datetime"
        df = df.sort_index()

        # Forward-fill (données publiées mensuel/hebdo → quotidien)
        df = df.ffill(limit=30)

        # Dériver le spread 10Y–2Y si les deux séries sont présentes
        if "DGS10" in df.columns and "DGS2" in df.columns and "T10Y2Y" not in df.columns:
            df["T10Y2Y_calc"] = df["DGS10"] - df["DGS2"]
            log.info("  → Spread T10Y2Y calculé depuis DGS10 - DGS2")

        self.cache.write(cache_key, df)
        log.info(f"  Macro FRED : {len(df)} lignes × {len(df.columns)} séries")
        return df

    # ── Univers complet ────────────────────────────────────────────────────

    def fetch_universe(
        self,
        universe_name: str,
        period: str = "2y",
        interval: str = "1d",
        force_refresh: bool = False,
    ) -> dict[str, pd.DataFrame]:
        """
        Télécharge tous les tickers d'un univers défini dans config.yaml.

        Args:
            universe_name : "us_stocks", "cac40", "forex", "passive_etf"

        Returns:
            dict {ticker: DataFrame}
        """
        universes = self.cfg.get("universes", {})
        if universe_name not in universes:
            raise ValueError(
                f"Univers '{universe_name}' inconnu. "
                f"Disponibles : {list(universes.keys())}"
            )

        tickers = universes[universe_name]
        log.info(f"Univers '{universe_name}' : {len(tickers)} tickers")
        return self.fetch_multiple(tickers, period, interval, force_refresh)

    def fetch_all_universes(
        self,
        period: str = "2y",
        interval: str = "1d",
    ) -> dict[str, dict[str, pd.DataFrame]]:
        """
        Télécharge tous les univers définis dans config.yaml.

        Returns:
            dict {universe_name: {ticker: DataFrame}}
        """
        universes = self.cfg.get("universes", {})
        result: dict[str, dict[str, pd.DataFrame]] = {}
        for name in universes:
            log.info(f"\n{'='*50}\nUnivers : {name}\n{'='*50}")
            result[name] = self.fetch_universe(name, period, interval)
        return result

    # ── Statistiques de qualité ────────────────────────────────────────────

    def quality_report(self, data: dict[str, pd.DataFrame]) -> pd.DataFrame:
        """
        Génère un rapport de qualité sur un univers de DataFrames.

        Returns:
            DataFrame avec nb_barres, manquants, anomalies, première date, dernière date.
        """
        rows = []
        for ticker, df in data.items():
            if df.empty:
                rows.append({"ticker": ticker, "status": "VIDE", "barres": 0,
                             "manquants": 0, "anomalies": 0})
                continue

            rows.append({
                "ticker":    ticker,
                "status":    "OK",
                "barres":    len(df),
                "manquants": int((df.get("data_quality", pd.Series([1.0])) < 1.0).sum()),
                "anomalies": int(df.get("anomaly", pd.Series([False])).sum()),
                "debut":     str(df.index[0].date()),
                "fin":       str(df.index[-1].date()),
                "derniere_cloture": round(float(df["close"].iloc[-1]), 4),
            })

        report = pd.DataFrame(rows).set_index("ticker")
        return report


# ── Point d'entrée ─────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import sys

    print("=" * 60)
    print("  DataPipeline — Test de collecte")
    print("=" * 60)

    pipeline = DataPipeline()

    # ── Test 1 : Actions US
    print("\n[1] Actions US — batch")
    us_data = pipeline.fetch_universe("us_stocks", period="1y")
    report  = pipeline.quality_report(us_data)
    print(report.to_string())

    # ── Test 2 : CAC 40
    print("\n[2] CAC 40")
    cac_data = pipeline.fetch_universe("cac40", period="1y")
    cac_report = pipeline.quality_report(cac_data)
    print(cac_report.to_string())

    # ── Test 3 : Forex
    print("\n[3] Forex")
    fx_data = pipeline.fetch_universe("forex", period="1y")
    fx_report = pipeline.quality_report(fx_data)
    print(fx_report.to_string())

    # ── Test 4 : Macro FRED (nécessite FRED_API_KEY dans .env)
    print("\n[4] Macro FRED")
    fred_key = os.getenv("FRED_API_KEY", "")
    if not fred_key:
        print("  ⚠️  FRED_API_KEY absent dans .env — test macro ignoré")
        print("  → Obtenir une clé gratuite sur https://fred.stlouisfed.org/docs/api/api_key.html")
    else:
        macro = pipeline.fetch_macro(["T10Y2Y", "VIXCLS", "FEDFUNDS", "CPIAUCSL"])
        print(f"  Macro : {macro.shape} | dernière ligne :\n{macro.tail(3)}")

    # ── Test 5 : Ticker individuel avec anomalie forcée
    print("\n[5] NVDA — détail")
    nvda = pipeline.fetch_ohlcv("NVDA", period="2y")
    if not nvda.empty:
        print(f"  Barres : {len(nvda)}")
        print(f"  Rendement moyen : {nvda['return_1d'].mean():.4f}")
        print(f"  Anomalies : {nvda['anomaly'].sum()}")
        print(f"  Dernières lignes :\n{nvda.tail(3)[['close','return_1d','anomaly','data_quality']]}")

    print("\n✅ DataPipeline OK")
