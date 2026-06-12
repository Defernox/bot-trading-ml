"""
momentum.ml — Module ML v2 : filtre de probabilité sur les signaux (§13).

Classifieur XGBoost estimant la probabilité qu'un signal atteigne +2R avant
−1R (labels = triple barrière). Usage : PUR FILTRE — n'exécuter un signal que
si probabilité ≥ ml_filter.min_proba. Le ML ne crée jamais de trade hors des
règles des setups A/B et ne modifie jamais les stops.

  dataset.py — récolte des signaux historiques + features + labels
  model.py   — entraînement XGBoost, validation temporelle, rapport
  filter.py  — chargement du modèle et scoring au runtime (moteur/paper)
"""
