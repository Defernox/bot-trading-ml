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

Règles de qualité (refonte 28/10/2026) :
  - BARRES TERMINÉES UNIQUEMENT : fetch_ohlcv retire la barre de la séance en
    cours (volume partiel, plus haut/bas provisoires) ; un cache écrit avant la
    dernière clôture est rafraîchi (il pouvait contenir une barre partielle).
  - MACRO À LA BONNE DATE : fetch_macro_features() indexe chaque valeur par son
    instant de DISPONIBILITÉ (clôture du marché pour Yahoo, date de publication
    pour FRED). Plus de valeur recopiée en silence quand une source prend du
    retard : le retard est mesuré (attrs["health"]) et signalé.
  - data_health() : séances manquantes d'une série → le bot s'abstient sur un
    titre dont les cours ne sont pas à jour.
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
import yaml
import yfinance as yf
from dotenv import load_dotenv

from ml import market_calendar as mcal

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

from exploitation import chemins as _chemins  # noqa: E402

# ── Logging ────────────────────────────────────────────────────────────────────

def _setup_logger(name: str, log_dir: str | Path | None = None) -> logging.Logger:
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
    # Serveur : journaux sur la console uniquement (Docker les récupère)
    if os.getenv("JOURNAUX_CONSOLE_SEULE", "").strip().lower() in ("oui", "1", "true"):
        return logger
    # Fichier rotatif
    log_dir = Path(log_dir) if log_dir else _chemins.JOURNAUX
    log_dir.mkdir(parents=True, exist_ok=True)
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

    def written_at(self, identifier: str) -> Optional[float]:
        """Horodatage (epoch) d'écriture du cache, None si absent/illisible."""
        k = self._key(identifier)
        meta = self._meta_path(k)
        if not self._parquet_path(k).exists() or not meta.exists():
            return None
        try:
            return float(meta.read_text())
        except (ValueError, OSError):
            return None

    def is_fresh(self, identifier: str, ttl_hours: float) -> bool:
        """True si le cache existe et n'a pas dépassé le TTL."""
        written_at = self.written_at(identifier)
        if written_at is None:
            return False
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


def detect_anomalies(df: pd.DataFrame, zscore_threshold: float = 5.0,
                     ticker: str = "", recent_bars: int = 5) -> pd.DataFrame:
    """
    Détecte les anomalies par z-score sur les rendements journaliers.
    Ajoute une colonne 'anomaly' (bool) et 'return_1d'.
    Les anomalies sont marquées mais PAS supprimées (décision au caller).
    Seules les anomalies RÉCENTES (recent_bars dernières barres) sont loggées :
    l'historique était re-signalé à chaque téléchargement (1 300 alertes inutiles).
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

    recent = df["anomaly"].iloc[-recent_bars:]
    if recent.any():
        dates = ", ".join(str(d.date()) for d in recent.index[recent.to_numpy()])
        log.warning(f"  {ticker or '?'} : variation anormale récente (|z| > "
                    f"{zscore_threshold}) le {dates} — à vérifier (split, erreur de cours ?)")

    return df


def data_health(ticker: str, df: Optional[pd.DataFrame],
                now: Optional[datetime] = None) -> dict:
    """
    Fraîcheur d'une série quotidienne de cours.

    Returns:
        {"ticker", "last_bar" (YYYY-MM-DD|None), "expected" (dernière séance
         terminée), "missing" (séances absentes), "stale_cache" (bool), "ok"}
    """
    expected = mcal.last_complete_session(ticker, now)
    if df is None or df.empty:
        return {"ticker": ticker, "last_bar": None, "expected": str(expected),
                "missing": None, "stale_cache": False, "ok": False}
    last = df.index[-1]
    missing = mcal.missing_sessions(ticker, last, now)
    stale_cache = bool(df.attrs.get("stale_cache", False))
    return {"ticker": ticker, "last_bar": str(last.date()), "expected": str(expected),
            "missing": missing, "stale_cache": stale_cache,
            "ok": missing == 0 and not stale_cache}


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
        self.cache  = DataCache(_chemins.dans_donnees(self.cfg["data"]["cache_dir"]))
        self.ttl    = self.cfg["data"]["cache_ttl_hours"]
        self.macro_ttl = self.cfg["data"]["macro_ttl_hours"]
        self.zscore = self.cfg["data"]["anomaly_zscore"]
        self._fred  = None  # lazy init

    # ── OHLCV (actions, ETF, Forex) ────────────────────────────────────────

    def _cache_usable(self, cache_key: str, ticker: str, interval: str,
                      now: Optional[datetime]) -> bool:
        """Cache utilisable : dans le TTL ET (en quotidien) écrit APRÈS la dernière
        clôture définitive — sinon il peut contenir une barre partielle ou manquer
        la séance qui vient de se terminer."""
        if not self.cache.is_fresh(cache_key, self.ttl):
            return False
        if interval != "1d":
            return True
        written = self.cache.written_at(cache_key)
        if written is None:
            return False
        boundary = mcal.completion_boundary(ticker, now)
        return datetime.fromtimestamp(written, timezone.utc) >= boundary

    @staticmethod
    def _finalize(df: pd.DataFrame, ticker: str, interval: str,
                  completed_only: bool, now: Optional[datetime]) -> pd.DataFrame:
        """Barres terminées uniquement (quotidien) — la barre du jour en cours n'a
        rien à voir avec celles sur lesquelles le modèle a été entraîné."""
        if df is None or df.empty or interval != "1d" or not completed_only:
            return df
        attrs = dict(df.attrs)
        out = mcal.drop_incomplete(df, ticker, now)
        out.attrs.update(attrs)
        return out

    def fetch_ohlcv(
        self,
        ticker: str,
        period: str = "2y",
        interval: str = "1d",
        force_refresh: bool = False,
        completed_only: bool = True,
        now: Optional[datetime] = None,
    ) -> pd.DataFrame:
        """
        Télécharge les données OHLCV pour un ticker.

        Args:
            ticker   : symbole yfinance (ex: "NVDA", "MC.PA", "EURUSD=X")
            period   : "1y", "2y", "5y", etc.
            interval : "1d", "1h", "4h" (données intraday limitées à 60j)
            force_refresh  : ignorer le cache
            completed_only : (quotidien) retirer la barre de la séance en cours
            now      : instant de référence (tests) — défaut maintenant

        Returns:
            DataFrame normalisé avec colonnes open/high/low/close/volume,
            data_quality, return_1d, anomaly. attrs["stale_cache"]=True si le
            téléchargement a échoué et qu'un cache périmé a été servi.
        """
        cache_key = f"ohlcv_{ticker}_{period}_{interval}"

        if not force_refresh and self._cache_usable(cache_key, ticker, interval, now):
            df = self.cache.read(cache_key)
            if df is not None:
                log.debug(f"Cache hit : {ticker}")
                return self._finalize(df, ticker, interval, completed_only, now)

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
            raw = None

        if raw is None or raw.empty:
            # Échec ou réponse vide : servir le cache périmé, MARQUÉ comme tel
            # (data_health le signale → pas de décision sur des cours anciens).
            cached = self.cache.read(cache_key)
            if cached is not None:
                log.warning(f"  {ticker} : téléchargement impossible → cache périmé servi")
                cached.attrs["stale_cache"] = True
                return self._finalize(cached, ticker, interval, completed_only, now)
            log.warning(f"  Aucune donnée pour {ticker}")
            return pd.DataFrame()

        df = normalize_ohlcv(raw, ticker)
        df = handle_missing(df)
        df = detect_anomalies(df, self.zscore, ticker=ticker)

        if df.empty:
            log.warning(f"  DataFrame vide après nettoyage : {ticker}")
            return df

        self.cache.write(cache_key, df)
        log.info(f"  ✓ {ticker} — {len(df)} barres ({df.index[0].date()} → {df.index[-1].date()})")
        return self._finalize(df, ticker, interval, completed_only, now)

    def fetch_multiple(
        self,
        tickers: list[str],
        period: str = "2y",
        interval: str = "1d",
        force_refresh: bool = False,
        completed_only: bool = True,
        now: Optional[datetime] = None,
    ) -> dict[str, pd.DataFrame]:
        """
        Télécharge plusieurs tickers en batch (plus rapide que ticker par ticker).

        Returns:
            dict {ticker: DataFrame} (barres terminées uniquement en quotidien)
        """
        results: dict[str, pd.DataFrame] = {}

        # Séparer les tickers en cache des tickers à télécharger
        to_download = []
        for t in tickers:
            key = f"ohlcv_{t}_{period}_{interval}"
            if not force_refresh and self._cache_usable(key, t, interval, now):
                cached = self.cache.read(key)
                if cached is not None:
                    results[t] = self._finalize(cached, t, interval, completed_only, now)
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
                        df = detect_anomalies(df, self.zscore, ticker=t)
                        self.cache.write(f"ohlcv_{t}_{period}_{interval}", df)
                        log.info(f"  ✓ {t} — {len(df)} barres")
                        df = self._finalize(df, t, interval, completed_only, now)
                    else:
                        # Fallback ticker individuel
                        log.debug(f"  Fallback individuel pour {t}")
                        df = self.fetch_ohlcv(t, period, interval, force_refresh=True,
                                              completed_only=completed_only, now=now)

                    results[t] = df

                except Exception as e:
                    log.warning(f"  Erreur traitement {t} : {e} — fallback individuel")
                    results[t] = self.fetch_ohlcv(t, period, interval, force_refresh=True,
                                                  completed_only=completed_only, now=now)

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

    # ── Macro « point-in-time » (source unique du bot et du backtest) ──────

    # Définition par défaut (surchargée par la section macro_features de config.yaml).
    # source yahoo : cotation quotidienne, disponible à la clôture de son marché.
    # source fred  : disponible `lag_sessions` séances NYSE après la date de l'observation.
    DEFAULT_MACRO_FEATURES: dict = {
        "vix":          {"source": "yahoo", "symbol": "^VIX"},
        "dxy":          {"source": "yahoo", "symbol": "DX-Y.NYB"},
        "spread_10y2y": {"source": "fred", "series": "T10Y2Y", "lag_sessions": 1},
        "fedfunds":     {"source": "fred", "series": "DFF", "lag_sessions": 2},
    }
    # Séries dont on dérive le momentum 5 séances (calculé sur la série native)
    MOMENTUM_FEATURES = {"vix": "vix_momentum_5d", "dxy": "dxy_momentum_5d"}
    # Retard toléré (séances) avant de déclarer une série en retard
    MACRO_MAX_MISSING = {"yahoo": 0, "fred": 2}

    def _fred_series(self, sid: str, start_date: str,
                     force_refresh: bool) -> Optional[pd.Series]:
        """Une série FRED brute (sans recopie), cache par série."""
        key = f"fred_series_{sid}_{start_date}"
        if not force_refresh and self.cache.is_fresh(key, self.macro_ttl):
            cached = self.cache.read(key)
            if cached is not None and not cached.empty:
                return cached.iloc[:, 0]
        if not os.getenv("FRED_API_KEY", ""):
            if not getattr(self, "_fred_warned", False):
                log.warning("FRED_API_KEY absent — séries FRED indisponibles "
                            "(clé gratuite : https://fred.stlouisfed.org/docs/api/api_key.html)")
                self._fred_warned = True
            return None
        try:
            s = self.fred.get_series(sid, observation_start=start_date).dropna()
            s.index = pd.to_datetime(s.index)
            s.name = sid
            self.cache.write(key, s.to_frame())
            time.sleep(0.3)   # rate limit FRED
            return s
        except Exception as e:
            log.warning(f"  FRED {sid} indisponible : {e}")
            cached = self.cache.read(key)
            return cached.iloc[:, 0] if cached is not None and not cached.empty else None

    def fetch_macro_features(
        self,
        start_date: str = "2008-01-01",
        force_refresh: bool = False,
        now: Optional[datetime] = None,
    ) -> pd.DataFrame:
        """
        Features macro indexées par leur instant de DISPONIBILITÉ (UTC).

        Chaque valeur n'apparaît qu'à partir du moment où elle était réellement
        connue : clôture du marché pour ^VIX / DX-Y.NYB (Yahoo, mêmes barres
        terminées que les actions), date d'observation + délai de publication pour
        FRED. FeatureEngineer.merge_macro fait ensuite une jointure « dernière valeur
        connue au moment de décider » — identique à l'entraînement et en live.

        Returns:
            DataFrame (index = available_at UTC, trié) avec les colonnes
            vix, vix_momentum_5d, dxy, dxy_momentum_5d, spread_10y2y, fedfunds
            (selon config). attrs["point_in_time"]=True ; attrs["health"] =
            {feature: {source, last_obs, missing, stale}}.
        """
        specs = self.cfg.get("macro_features") or self.DEFAULT_MACRO_FEATURES
        nyse = mcal.VENUES["XNYS"]
        cols: dict[str, pd.Series] = {}
        health: dict[str, dict] = {}

        for name, spec in specs.items():
            src = str(spec.get("source", "")).lower()
            raw: Optional[pd.Series] = None
            avail: list = []
            try:
                if src == "yahoo":
                    sym = spec["symbol"]
                    df = self.fetch_ohlcv(sym, period="max", force_refresh=force_refresh, now=now)
                    if not df.empty:
                        raw = df["close"].dropna()
                        v = mcal.venue_for(sym)
                        avail = [mcal.session_close(v, d.date()) + mcal.SETTLE_BUFFER
                                 for d in raw.index]
                        last = raw.index[-1]
                        missing = mcal.missing_sessions(sym, last, now)
                        label = f"yahoo:{sym}"
                elif src == "fred":
                    sid = spec["series"]
                    lag = int(spec.get("lag_sessions", 1))
                    raw = self._fred_series(sid, start_date, force_refresh)
                    if raw is not None and not raw.empty:
                        avail = [mcal.session_close(nyse, mcal.add_sessions(nyse, d.date(), lag))
                                 + mcal.SETTLE_BUFFER for d in raw.index]
                        last = raw.index[-1]
                        missing = self._fred_missing(last.date(), lag, now)
                        label = f"fred:{sid}"
                else:
                    log.warning(f"  macro {name} : source inconnue '{src}'")
            except Exception as e:
                log.warning(f"  macro {name} indisponible : {e}")
                raw = None

            if raw is None or raw.empty:
                health[name] = {"source": src, "last_obs": None, "missing": None,
                                "stale": True}
                continue

            s = pd.Series(raw.to_numpy(dtype=float),
                          index=pd.DatetimeIndex(avail, name="available_at"))
            s = s[~s.index.duplicated(keep="last")].sort_index()
            cols[name] = s
            if name in self.MOMENTUM_FEATURES:
                cols[self.MOMENTUM_FEATURES[name]] = s.pct_change(5)
            tol = int(spec.get("max_missing", self.MACRO_MAX_MISSING.get(src, 1)))
            health[name] = {"source": label, "last_obs": str(last.date()),
                            "missing": int(missing), "stale": missing > tol}

        if not cols:
            out = pd.DataFrame()
        else:
            # Union des instants de disponibilité + « dernière valeur connue » :
            # sémantique as-of exacte (aucune limite arbitraire de recopie).
            out = pd.concat(cols, axis=1, sort=True).ffill()
        out.attrs["point_in_time"] = True
        out.attrs["health"] = health
        stale = [f"{k} ({h['source']}, dernière obs {h['last_obs']}, "
                 f"{h['missing']} séance(s) manquante(s))"
                 for k, h in health.items() if h.get("stale")]
        if stale:
            log.warning("  Macro EN RETARD : " + " ; ".join(stale))
        return out

    @staticmethod
    def _fred_missing(last_obs, lag: int, now: Optional[datetime]) -> int:
        """Séances NYSE manquantes entre la dernière observation FRED reçue et la
        plus récente qui DEVRAIT être publiée (compte tenu du délai `lag`)."""
        nyse = mcal.VENUES["XNYS"]
        now_utc = now or datetime.now(timezone.utc)
        expected = mcal.last_complete_session("SPY", now_utc)
        while (mcal.session_close(nyse, mcal.add_sessions(nyse, expected, lag))
               + mcal.SETTLE_BUFFER) > now_utc:
            expected = mcal.previous_session(nyse, expected)
        n, d = 0, last_obs
        while d < expected and n <= 400:
            d = mcal.next_session(nyse, d)
            n += 1
        return n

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
