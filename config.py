# ============================================================
# WATCHLISTS PAR SECTEUR
# ============================================================
WATCHLISTS = {
    "tech_ia": [
        "NVDA",   # Nvidia — leader puces IA
        "MSFT",   # Microsoft — Azure + OpenAI
        "GOOGL",  # Alphabet — Gemini + Cloud
        "AMZN",   # Amazon — AWS
        "META",   # Meta — LLMs
        "AAPL",   # Apple
        "TSLA",   # Tesla — FSD + Optimus
        "AMD",    # AMD — GPUs
        "AVGO",   # Broadcom — networking IA
    ],
    "semis": [
        "ASML",   # Monopole EUV (Nasdaq)
        "TSM",    # TSMC — fondeur 2nm (NYSE ADR)
        "AMAT",   # Applied Materials
        "LRCX",   # Lam Research
        "KLAC",   # KLA Corporation
    ],
    "defense": [
        "LMT",    # Lockheed Martin
        "RTX",    # Raytheon Technologies
        "NOC",    # Northrop Grumman
        "HII",    # Huntington Ingalls
    ],
    "matieres_premieres": [
        "CCJ",    # Cameco — uranium
        "FCX",    # Freeport-McMoRan — cuivre
        "ALB",    # Albemarle — lithium
        "RIO",    # Rio Tinto (NYSE ADR)
        "BHP",    # BHP Group (NYSE ADR)
        "MP",     # MP Materials — terres rares
    ],
    "energie_ia": [
        "VRT",    # Vertiv — refroidissement data centers
        "ETN",    # Eaton — power management
        "CEG",    # Constellation Energy — nucleaire
        "VST",    # Vistra — electricite
        "NEE",    # NextEra Energy
        "GEV",    # GE Vernova
    ],
    "indices_etf": [
        "SPY",    # S&P 500 (pondere par capi)
        "RSP",    # S&P 500 equipondere (signal concentration)
        "QQQ",    # Nasdaq 100
        "BRK-B",  # Berkshire — indicateur cash Buffett
    ],
}

# Liste plate pour monitoring prix/volume/technique
STOCKS = [ticker for tickers in WATCHLISTS.values() for ticker in tickers]

# Tickers sans insiders (ETFs et indices)
ETF_NO_INSIDER = {
    "SPY", "QQQ", "RSP", "IWM", "DIA",
    "VTI", "VOO", "GLD", "SLV", "GEV",
}

# ============================================================
# SEUILS D'ALERTE
# ============================================================
THRESHOLDS = {
    # --- Prix ---
    "price_change_pct": 2.0,        # % variation significative
    "price_change_small": 3.0,

    # --- Volume ---
    "volume_multiplier": 2.0,       # Volume 2x la moyenne 20j

    # --- Insiders individuels ---
    "min_insider_value": 50_000,    # Transactions > 50k$

    # --- Cluster insiders ---
    "insider_cluster_min": 2,
    "insider_cluster_days": 30,

    # --- VIX ---
    "vix_low": 15,                  # Marché complaisant
    "vix_stress": 20,               # Zone de stress
    "vix_panic": 30,                # Panique — opportunité contrarian
    "vix_crash": 40,                # Crash
    "vix_spike_pct": 10,            # Spike brutal +10%

    # --- RSI ---
    "rsi_oversold": 30,             # Survente classique
    "rsi_overbought": 70,           # Surachat classique

    # --- Concentration marché ---
    "concentration_spread": 5,
}

# ============================================================
# NOTIFICATIONS DISCORD — réduction du bruit (11/06/2026)
# Tout reste enregistré dans alerts.db (dashboard) ; ces réglages ne
# concernent QUE ce qui part sur Discord.
# ============================================================
NOTIFY = {
    # --- PRIX : ne notifier que ce qui se DISTINGUE du marché ---
    "price_rel_market_pct": 2.0,   # |variation ticker − variation SPY| ≥ 2 pts
    "price_abs_pct": 4.0,          # ...ou mouvement absolu ≥ 4 %
    "market_move_pct": 1.5,        # |SPY| ≥ 1.5 % → UNE alerte MARCHE globale
                                   # (au lieu de 25 alertes tickers individuelles)

    # --- TECHNIQUE : seuls ces signaux partent sur Discord ---
    # (MACD/Bollinger quotidiens = bruit → dashboard uniquement)
    "technical_discord": ["GOLDEN_CROSS", "DEATH_CROSS",
                          "RSI_OVERSOLD", "RSI_OVERBOUGHT"],

    # --- Digest : embeds groupés par catégorie (1 embed = N tickers) ---
    "digest": True,
}

# ============================================================
# PARAMETRES GENERAUX
# ============================================================

# Mode continu — voir main.py
# La vérification temps réel tourne à chaque passage (~35s/34 stocks)
# La vérification journalière se déclenche toutes les 60 min max

INSIDER_LOOKBACK_DAYS = 3
