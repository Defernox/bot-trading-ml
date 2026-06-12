"""conftest.py — met la racine du projet (et tools/) sur sys.path AVANT la
collecte, pour tous les tests. Avant, chaque test comptait sur l'insert d'un
module collecté plus tôt dans l'ordre alphabétique : fragile (cassé en CI dès
qu'un test 'test_a*' importait un module racine)."""

import sys
from pathlib import Path

ROOT = Path(__file__).parent.parent
for p in (str(ROOT), str(ROOT / "tools")):
    if p not in sys.path:
        sys.path.insert(0, p)
