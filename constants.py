"""
constants.py — Constantes partagées (anti-fautes de frappe).

Les types d'alerte et statuts d'ordre circulaient en strings éparpillées :
une typo devenait un bug muet (filtre Discord qui laisse passer, résumé qui
rate un trade). Source unique ici ; config.yaml reste la référence pour les
listes PARAMÉTRABLES (notify.push_types).
"""

# ── Types d'alerte (colonne `type` d'alerts.db, gating Discord) ──
ALERT_PRIX      = "PRIX"
ALERT_VOLUME    = "VOLUME"
ALERT_INSIDER   = "INSIDER"
ALERT_CLUSTER   = "CLUSTER"
ALERT_TECHNIQUE = "TECHNIQUE"
ALERT_VIX       = "VIX"
ALERT_MARCHE    = "MARCHE"
ALERT_WHALE     = "WHALE"
ALERT_ML        = "ML"
ALERT_IBKR      = "IBKR"
ALERT_MOMENTUM  = "MOMENTUM"
ALERT_RESUME    = "RESUME"
ALERT_SYSTEME   = "SYSTEME"   # watchdog, crash-loop, réconciliation

ALL_ALERT_TYPES = frozenset({
    ALERT_PRIX, ALERT_VOLUME, ALERT_INSIDER, ALERT_CLUSTER, ALERT_TECHNIQUE,
    ALERT_VIX, ALERT_MARCHE, ALERT_WHALE, ALERT_ML, ALERT_IBKR,
    ALERT_MOMENTUM, ALERT_RESUME, ALERT_SYSTEME,
})

# ── Statuts des signaux/ordres ML (ml_signals.json) ──
# Un signal NON exécuté porte un de ces statuts :
ML_STATUS_SIGNAL_ONLY = frozenset({"signal", "skipped", "rejected"})
# Statuts Alpaca/IBKR considérés comme un ordre ACCEPTÉ par le broker :
ML_OK_STATUSES = frozenset({"accepted", "new", "filled", "partially_filled",
                            "pending_new", "submitted", "presubmitted"})
