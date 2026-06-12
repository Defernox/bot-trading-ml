"""
safe_json.py — Écriture JSON atomique (anti-corruption).

Un crash/kill au milieu d'un json.dump laisse un fichier tronqué qui fait
planter le prochain démarrage. Ici : écriture dans un .tmp puis os.replace()
— atomique sur Windows et POSIX (même volume). Le fichier est soit l'ancien,
soit le nouveau, jamais un état intermédiaire.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any


def dump_atomic(path: str | Path, obj: Any, *, indent: int | None = None) -> None:
    path = Path(path)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=indent),
                   encoding="utf-8")
    os.replace(tmp, path)
