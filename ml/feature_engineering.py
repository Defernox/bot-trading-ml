"""
ml/feature_engineering.py — Feature engineering pour les signaux ML
=====================================================================
Construit la matrice de features à partir des données OHLCV + macro.

Features calculées :
  Tendance   : EMA 20/50/200, MACD, ADX
  Momentum   : RSI(14), Stochastique(14,3), ROC(10)
  Volatilité : ATR(14), Bollinger Bands(20,2), vol réalisée
  Volume     : OBV, ratio volume/moyenne 20j
  Relatives  : price vs EMA200, EMA20 vs EMA50, EMA50 vs EMA200
  Macro      : spread T10Y2Y, VIX, DXY, Fed Funds (si disponibles)
  Cible (y)  : rendement forward N jours > seuil → signal long (1/0)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import numpy as np
import pandas as pd
import ta
import yaml

log = logging.getLogger("feature_engineering")


# ── Configuration ──────────────────────────────────────────────────────────────

def _load_cfg(path: str = "config/config.yaml") -> dict:
    p = Path(__file__).parent.parent / path
    with open(p, encoding="utf-8") as f:
        return yaml.safe_load(f)


# ── Contexte des features relatives ────────────────────────────────────────────

def _dates(index) -> pd.DatetimeIndex:
    """Index de barres → dates de séance sans fuseau (convention du bot : date UTC)."""
    idx = pd.DatetimeIndex(index)
    if idx.tz is not None:
        idx = idx.tz_convert("UTC").tz_localize(None)
    return idx.normalize()


def _par_date(s: pd.Series) -> pd.Series:
    s = pd.Series(s.to_numpy(dtype=float), index=_dates(s.index))
    return s[~s.index.duplicated(keep="last")].sort_index()


@dataclass
class ContexteRelatif:
    """Références d'un titre pour les features relatives : clôtures de son
    indice (SPY pour les US, ^FCHI pour le CAC) et son rang centile dans son
    univers (rendement sur `horizon` séances, le jour même)."""
    indice: pd.Series
    rang:   pd.Series


def contexte_relatif(ticker: str, indice_close: Optional[pd.Series],
                     univers_closes: dict[str, pd.Series], horizon: int = 20) -> ContexteRelatif:
    ind = _par_date(indice_close) if indice_close is not None and len(indice_close) \
        else pd.Series(dtype=float)
    cols = {t: _par_date(s) for t, s in univers_closes.items() if s is not None and len(s)}
    if ticker not in cols:
        return ContexteRelatif(indice=ind, rang=pd.Series(dtype=float))
    closes = pd.DataFrame(cols).sort_index()
    rets = closes / closes.shift(horizon) - 1
    rang = rets.rank(axis=1, pct=True)[ticker]
    return ContexteRelatif(indice=ind, rang=rang)


def indice_de_reference(ticker: str) -> str:
    """Indice de référence des features relatives."""
    return "^FCHI" if ticker.upper().endswith(".PA") else "SPY"


# ── Feature Engineering ────────────────────────────────────────────────────────

class FeatureEngineer:
    """
    Calcule les features techniques, macro et le signal cible.

    Usage :
        fe = FeatureEngineer()
        X, y = fe.build_feature_matrix(ohlcv_df, macro_df)
        # X : DataFrame features, y : Series 0/1
    """

    # Features sélectionnées pour le modèle (ordre fixe)
    FEATURE_COLS: list[str] = [
        # Tendance
        "ema_20", "ema_50", "ema_200",
        "macd", "macd_signal", "macd_diff",
        "adx", "adx_pos", "adx_neg",
        # Momentum
        "rsi", "stoch_k", "stoch_d", "roc_10",
        # Volatilité
        "atr_14", "bb_pct", "bb_width", "volatility_20d",
        # Volume
        "obv_norm", "volume_ratio_20",
        # Relatives (sans unité)
        "price_vs_ema200", "ema20_vs_ema50", "ema50_vs_ema200",
        # Rendements passés
        "return_1d", "return_5d", "return_20d",
        # Macro (optionnel — rempli si dispo)
        "spread_10y2y", "vix", "vix_momentum_5d",
        "fedfunds", "dxy_momentum_5d",
    ]

    # Features de prix RELATIF (opt-in : strategy.features.relatives, false par
    # défaut). Ajoutées seulement si l'option est vraie ET qu'un contexte
    # (indice de référence + univers) est fourni : le rejeu du mémoire, qui
    # n'en fournit jamais, garde exactement ses features.
    RELATIVE_COLS: list[str] = ["rel_ret_5d", "rel_ret_20d", "rel_ret_60d", "rang_univers"]
    RELATIVE_HORIZONS = (5, 20, 60)

    def __init__(self, config_path: str = "config/config.yaml"):
        try:
            self.cfg = _load_cfg(config_path)
        except Exception:
            self.cfg = {}
        self.forward_days: int  = 5     # horizon de prédiction en jours
        self.signal_threshold: float = 0.01  # rendement minimum pour signal=1
        feats = ((self.cfg or {}).get("strategy") or {}).get("features") or {}
        self.relatives: bool = bool(feats.get("relatives", False))
        self.rang_horizon: int = int(feats.get("rang_horizon", 20))

    # ── Features relatives (indice de référence, rang dans l'univers) ──────

    def _colonnes(self, contexte: Optional["ContexteRelatif"]) -> list[str]:
        if self.relatives and contexte is not None:
            return self.FEATURE_COLS + self.RELATIVE_COLS
        return self.FEATURE_COLS

    def ajouter_relatives(self, feat: pd.DataFrame,
                          contexte: Optional["ContexteRelatif"]) -> pd.DataFrame:
        """Rendement du titre moins celui de son indice (5, 20, 60 séances) et
        rang centile du titre dans son univers. Tout est connu à la clôture de
        la séance (aucune information future)."""
        if not self.relatives or contexte is None:
            return feat
        out = feat.copy()
        dates = _dates(out.index)
        close = out["close"].astype(float)
        ind = contexte.indice
        for n in self.RELATIVE_HORIZONS:
            r_titre = (close / close.shift(n) - 1).to_numpy()
            r_ind = (ind / ind.shift(n) - 1) if len(ind) else ind
            r_ind = r_ind.reindex(dates, method="ffill", limit=3).to_numpy() if len(ind) \
                else np.full(len(out), np.nan)
            out[f"rel_ret_{n}d"] = r_titre - r_ind
        rang = contexte.rang
        out["rang_univers"] = (rang.reindex(dates).to_numpy() if len(rang)
                               else np.full(len(out), np.nan))
        return out

    # ── Indicateurs techniques ─────────────────────────────────────────────

    def compute_technical(self, df: pd.DataFrame) -> pd.DataFrame:
        """
        Ajoute tous les indicateurs techniques au DataFrame OHLCV.

        Args:
            df : DataFrame avec colonnes open/high/low/close/volume, index UTC

        Returns:
            DataFrame enrichi avec les features techniques.
        """
        if df.empty or "close" not in df.columns:
            return df

        result = df.copy()
        close  = result["close"]
        high   = result["high"]
        low    = result["low"]
        vol    = result.get("volume", pd.Series(0.0, index=result.index))
        has_vol = "volume" in df.columns and df["volume"].sum() > 0

        # ── Tendance ────────────────────────────────────────────────────
        for w in [20, 50, 200]:
            try:
                result[f"ema_{w}"] = ta.trend.EMAIndicator(
                    close=close, window=w
                ).ema_indicator()
            except Exception:
                result[f"ema_{w}"] = np.nan

        try:
            macd_ind          = ta.trend.MACD(close=close)
            result["macd"]        = macd_ind.macd()
            result["macd_signal"] = macd_ind.macd_signal()
            result["macd_diff"]   = macd_ind.macd_diff()
        except Exception:
            result["macd"] = result["macd_signal"] = result["macd_diff"] = np.nan

        try:
            adx_ind           = ta.trend.ADXIndicator(
                high=high, low=low, close=close, window=14
            )
            result["adx"]     = adx_ind.adx()
            result["adx_pos"] = adx_ind.adx_pos()
            result["adx_neg"] = adx_ind.adx_neg()
        except Exception:
            result["adx"] = result["adx_pos"] = result["adx_neg"] = np.nan

        # ── Momentum ────────────────────────────────────────────────────
        try:
            result["rsi"] = ta.momentum.RSIIndicator(
                close=close, window=14
            ).rsi()
        except Exception:
            result["rsi"] = np.nan

        try:
            stoch = ta.momentum.StochasticOscillator(
                high=high, low=low, close=close, window=14, smooth_window=3
            )
            result["stoch_k"] = stoch.stoch()
            result["stoch_d"] = stoch.stoch_signal()
        except Exception:
            result["stoch_k"] = result["stoch_d"] = np.nan

        try:
            result["roc_10"] = ta.momentum.ROCIndicator(
                close=close, window=10
            ).roc()
        except Exception:
            result["roc_10"] = np.nan

        # ── Volatilité ──────────────────────────────────────────────────
        try:
            result["atr_14"] = ta.volatility.AverageTrueRange(
                high=high, low=low, close=close, window=14
            ).average_true_range()
        except Exception:
            result["atr_14"] = np.nan

        try:
            bb = ta.volatility.BollingerBands(close=close, window=20, window_dev=2)
            result["bb_high"]  = bb.bollinger_hband()
            result["bb_low"]   = bb.bollinger_lband()
            result["bb_mid"]   = bb.bollinger_mavg()
            result["bb_pct"]   = bb.bollinger_pband()   # 0–1 position dans les bandes
            result["bb_width"] = bb.bollinger_wband()   # largeur relative
        except Exception:
            for col in ["bb_high", "bb_low", "bb_mid", "bb_pct", "bb_width"]:
                result[col] = np.nan

        # Volatilité réalisée (rolling std des rendements journaliers)
        result["volatility_20d"] = close.pct_change().rolling(20).std()

        # ── Volume ──────────────────────────────────────────────────────
        if has_vol:
            try:
                obv_raw = ta.volume.OnBalanceVolumeIndicator(
                    close=close, volume=vol
                ).on_balance_volume()
                # Normaliser OBV par son écart-type 50j pour le rendre comparable
                obv_std = obv_raw.rolling(50).std().replace(0, np.nan)
                result["obv_norm"]        = obv_raw / obv_std
                result["volume_ratio_20"] = vol / vol.rolling(20).mean()
            except Exception:
                result["obv_norm"] = result["volume_ratio_20"] = np.nan
        else:
            result["obv_norm"] = result["volume_ratio_20"] = np.nan

        # ── Features relatives (sans unité — robustes à l'échelle de prix) ──
        ema_200 = result["ema_200"].replace(0, np.nan)
        ema_50  = result["ema_50"].replace(0, np.nan)
        result["price_vs_ema200"] = (close - ema_200) / ema_200
        result["ema20_vs_ema50"]  = (result["ema_20"] - ema_50) / ema_50
        result["ema50_vs_ema200"] = (ema_50 - ema_200) / ema_200

        # ── Rendements passés ────────────────────────────────────────────
        result["return_1d"]  = close.pct_change(1)
        result["return_5d"]  = close.pct_change(5)
        result["return_20d"] = close.pct_change(20)

        return result

    # ── Données macro ──────────────────────────────────────────────────────

    MACRO_COLS = ["spread_10y2y", "vix", "vix_momentum_5d", "fedfunds", "dxy_momentum_5d"]

    @staticmethod
    def _is_point_in_time(macro: pd.DataFrame) -> bool:
        """Format de DataPipeline.fetch_macro_features (colonnes = features, index =
        instant de disponibilité) — par opposition à l'ancien format FRED brut."""
        return bool(macro.attrs.get("point_in_time")) or (
            "vix" in macro.columns and "VIXCLS" not in macro.columns)

    def _merge_point_in_time(self, df: pd.DataFrame, macro: pd.DataFrame,
                             ticker: Optional[str]) -> pd.DataFrame:
        """Pour chaque barre : dernière valeur macro DISPONIBLE au moment de décider
        (ouverture de la séance suivante du titre). Même règle à l'entraînement et
        en live → plus d'écart entre ce que le modèle apprend et ce qu'il voit."""
        from ml import market_calendar as mcal

        result = df.copy()
        sym = ticker or "SPY"
        decide = pd.DatetimeIndex(
            [mcal.decision_time(sym, d.date()) for d in result.index])
        right = macro.sort_index()
        right.index = pd.DatetimeIndex(right.index).tz_convert("UTC") \
            if right.index.tz is not None else pd.DatetimeIndex(right.index).tz_localize("UTC")
        pos = right.index.searchsorted(decide, side="right") - 1
        for col in self.MACRO_COLS:
            if col in right.columns:
                vals = right[col].to_numpy(dtype=float)
                result[col] = np.where(pos >= 0, vals[np.clip(pos, 0, None)], np.nan)
            else:
                result[col] = np.nan
        return result

    def merge_macro(
        self,
        df: pd.DataFrame,
        macro: pd.DataFrame,
        ticker: Optional[str] = None,
    ) -> pd.DataFrame:
        """
        Fusionne les features macro avec le DataFrame ticker.

        Deux formats acceptés :
          - point-in-time (DataPipeline.fetch_macro_features) : jointure sur
            l'instant de disponibilité → format du bot et du backtest ;
          - FRED brut (DataPipeline.fetch_macro, ancien) : reindex + ffill sur la
            date — conservé tel quel pour la reproductibilité du rejeu figé
            (rejeu_memoire/), à NE PLUS utiliser ailleurs (retards de publication
            masqués, voir CONTEXT.md 28/10/2026).

        Args:
            df     : DataFrame avec features techniques
            macro  : DataFrame macro (l'un des deux formats)
            ticker : symbole (place de cotation → instant de décision) ; défaut US

        Returns:
            DataFrame enrichi avec les colonnes macro.
        """
        if macro is None or macro.empty:
            for col in self.MACRO_COLS:
                df[col] = np.nan
            return df

        if self._is_point_in_time(macro):
            return self._merge_point_in_time(df, macro, ticker)

        result = df.copy()

        # Aligner les index (reindex + ffill)
        macro_aligned = macro.reindex(result.index, method="ffill")

        # Spread 10Y–2Y (indicateur de récession)
        if "T10Y2Y" in macro_aligned.columns:
            result["spread_10y2y"] = macro_aligned["T10Y2Y"]
        elif "T10Y2Y_calc" in macro_aligned.columns:
            result["spread_10y2y"] = macro_aligned["T10Y2Y_calc"]
        else:
            result["spread_10y2y"] = np.nan

        # VIX et momentum VIX 5j
        if "VIXCLS" in macro_aligned.columns:
            result["vix"]              = macro_aligned["VIXCLS"]
            result["vix_momentum_5d"]  = macro_aligned["VIXCLS"].pct_change(5)
        else:
            result["vix"] = result["vix_momentum_5d"] = np.nan

        # Fed Funds Rate
        if "FEDFUNDS" in macro_aligned.columns:
            result["fedfunds"] = macro_aligned["FEDFUNDS"]
        else:
            result["fedfunds"] = np.nan

        # DXY momentum 5j
        if "DTWEXBGS" in macro_aligned.columns:
            result["dxy_momentum_5d"] = macro_aligned["DTWEXBGS"].pct_change(5)
        else:
            result["dxy_momentum_5d"] = np.nan

        return result

    # ── Cible (variable à prédire) ────────────────────────────────────────

    def compute_target(
        self,
        df: pd.DataFrame,
        forward_days: Optional[int] = None,
        threshold: Optional[float] = None,
    ) -> pd.DataFrame:
        """
        Calcule la variable cible binaire (sans lookahead).

        y = 1 si le rendement forward_days jours est > threshold
        y = 0 sinon (flat ou négatif)

        ⚠️  Les dernières forward_days lignes auront y = NaN
           et devront être exclues de l'entraînement.

        Args:
            df           : DataFrame avec colonne 'close'
            forward_days : horizon de prédiction (défaut : self.forward_days)
            threshold    : rendement minimum (défaut : self.signal_threshold)

        Returns:
            DataFrame avec colonnes 'forward_return' et 'y'.
        """
        # `is None` et non `or` : un seuil explicite de 0.0 doit être respecté
        n = self.forward_days if forward_days is None else forward_days
        t = self.signal_threshold if threshold is None else threshold

        result = df.copy()
        # Rendement futur calculé sur la clôture (sans lookahead)
        result["forward_return"] = result["close"].shift(-n) / result["close"] - 1
        result["y"] = (result["forward_return"] > t).astype(float)
        # Les n dernières lignes n'ont pas de futur → NaN
        result.loc[result.index[-n:], ["forward_return", "y"]] = np.nan

        pos_rate = result["y"].dropna().mean()
        log.debug(f"  Taux de signal positif : {pos_rate:.1%} ({n}j, seuil {t:.1%})")

        return result

    # ── Matrice de features finale ────────────────────────────────────────

    def build_feature_matrix(
        self,
        df: pd.DataFrame,
        macro: Optional[pd.DataFrame] = None,
        forward_days: int = 5,
        threshold: float = 0.01,
        ticker: Optional[str] = None,
        contexte: Optional[ContexteRelatif] = None,
    ) -> tuple[pd.DataFrame, pd.Series]:
        """
        Pipeline complet : OHLCV → features techniques + macro + cible.

        Args:
            df           : DataFrame OHLCV normalisé (de data_pipeline)
            macro        : DataFrame macro (fetch_macro_features ; optionnel)
            forward_days : horizon de prédiction
            threshold    : seuil de rendement positif
            ticker       : symbole (instant de décision pour la macro)

        Returns:
            (X, y) prêts pour l'entraînement :
              X : DataFrame features (FEATURE_COLS disponibles)
              y : Series 0/1 (NaN supprimés)
        """
        if df.empty:
            return pd.DataFrame(), pd.Series(dtype=float)

        # 1. Indicateurs techniques
        feat = self.compute_technical(df)

        # 2. Features macro (+ relatives si l'option est active et le contexte fourni)
        feat = self.merge_macro(feat, macro, ticker=ticker)
        feat = self.ajouter_relatives(feat, contexte)

        # 3. Cible
        feat = self.compute_target(feat, forward_days, threshold)

        # 4. Sélection des colonnes disponibles
        available = [c for c in self._colonnes(contexte) if c in feat.columns]
        X_raw = feat[available + ["y"]].copy()

        # 5. Supprimer les lignes avec cible NaN (fin de série)
        X_raw = X_raw.dropna(subset=["y"])

        # 6. Supprimer les lignes avec trop de NaN dans les features (début de série)
        #    (les indicateurs longs comme EMA200 ont besoin de ~200 barres)
        feature_cols = [c for c in available if c != "y"]
        X_raw = X_raw.dropna(subset=feature_cols, thresh=int(len(feature_cols) * 0.7))

        if X_raw.empty:
            log.warning("Matrice de features vide après nettoyage")
            return pd.DataFrame(), pd.Series(dtype=float)

        # 7. Remplir les NaN restants par la médiane de chaque colonne
        #    Fallback 0 pour les colonnes 100% NaN (ex: macro sans FRED_API_KEY)
        X = X_raw[feature_cols].copy()
        X = X.fillna(X.median(numeric_only=True))
        X = X.fillna(0)  # colonnes entièrement NaN → 0 (macro indisponible)

        y = X_raw["y"].astype(int)

        log.info(
            f"Matrice features : {X.shape[0]} échantillons × {X.shape[1]} features | "
            f"signal=1 : {y.mean():.1%}"
        )
        return X, y

    # ── Ligne de prédiction live (dernière séance) ────────────────────────

    def latest_features(
        self,
        df: pd.DataFrame,
        macro: Optional[pd.DataFrame] = None,
        fill_values: Optional[pd.Series] = None,
        ticker: Optional[str] = None,
        contexte: Optional[ContexteRelatif] = None,
    ) -> pd.DataFrame:
        """
        Indicateurs de la DERNIÈRE séance disponible, pour la prédiction live.

        ⚠️  Ne jamais prédire sur build_feature_matrix(...).iloc[-1] : cette matrice
           retire les forward_days dernières lignes (cible inconnue), sa dernière
           ligne a donc forward_days séances de retard (bug corrigé le 28/10/2026).

        Args:
            df          : DataFrame OHLCV normalisé (barres terminées)
            macro       : DataFrame macro (fetch_macro_features ; optionnel)
            fill_values : remplacement des NaN (ex. médianes de la matrice
                          d'entraînement) ; à défaut, médianes de l'historique fourni
            ticker      : symbole (instant de décision pour la macro)

        Returns:
            DataFrame d'une ligne (index = dernière date), mêmes colonnes que X.
        """
        if df.empty or "close" not in df.columns:
            return pd.DataFrame()

        feat = self.compute_technical(df)
        feat = self.merge_macro(feat, macro, ticker=ticker)
        feat = self.ajouter_relatives(feat, contexte)

        cols = [c for c in self._colonnes(contexte) if c in feat.columns]
        X = feat[cols]
        fill = fill_values if fill_values is not None else X.median(numeric_only=True)
        return X.iloc[[-1]].fillna(fill).fillna(0)

    # ── Utilitaire ────────────────────────────────────────────────────────

    def feature_names(self, df: pd.DataFrame) -> list[str]:
        """Retourne la liste des features effectivement présentes."""
        return [c for c in self.FEATURE_COLS if c in df.columns]


# ── Point d'entrée ─────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import sys
    sys.path.insert(0, str(Path(__file__).parent.parent))

    from ml.data_pipeline import DataPipeline

    print("=" * 60)
    print("  FeatureEngineer — Test")
    print("=" * 60)

    pipeline = DataPipeline()
    fe = FeatureEngineer()

    print("\n[1] Chargement NVDA 2 ans...")
    df = pipeline.fetch_ohlcv("NVDA", period="2y")
    print(f"  Barres brutes : {len(df)}")

    print("\n[2] Calcul des features techniques...")
    feat = fe.compute_technical(df)
    tech_cols = [c for c in feat.columns if c not in df.columns]
    print(f"  Features ajoutées : {len(tech_cols)}")
    print(f"  Colonnes : {tech_cols[:10]}...")

    print("\n[3] Construction matrice features + cible...")
    X, y = fe.build_feature_matrix(df, forward_days=5, threshold=0.01)
    if not X.empty:
        print(f"  X : {X.shape}")
        print(f"  y : {y.shape} | signal=1 : {y.mean():.1%}")
        print(f"  NaN dans X : {X.isna().sum().sum()}")
        print(f"\nAperçu (5 dernières lignes) :\n{X.tail(3).to_string()}")
    else:
        print("  ⚠️  Matrice vide")

    print("\n✅ FeatureEngineer OK")
