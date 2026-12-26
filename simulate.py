"""Simulation locale, sans écriture sur un service distant."""
import gzip
import json
import re
import shutil
import tempfile
from pathlib import Path

from years import ASSET, MAGIC, MAX_INDEX, describe, parse_date, require


def unique_fields(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs), "Champ du manifeste répété")
    return result


def read_checked(folder):
    path = folder / "manifest.json"
    require(path.stat().st_size <= 4096, "Manifeste trop grand")
    info = json.loads(path.read_bytes().decode("utf-8"), object_pairs_hook=unique_fields)
    require(isinstance(info, dict) and type(info.get("format")) is int
            and info["format"] == 1 and info.get("asset") == ASSET, "Format incompatible")
    digest = info.get("sourceSHA256")
    require(isinstance(digest, str) and re.fullmatch("[0-9a-f]{64}", digest), "Empreinte invalide")
    for field in ("compressed", "index"):
        data = info.get(field)
        require(isinstance(data, dict) and type(data.get("bytes")) is int,
                "Description de fichier invalide")
    require(all(type(info.get(k)) is int and info[k] >= 0
                for k in ("masters", "known", "unknown", "future")), "Compteurs invalides")
    year = parse_date(info.get("date")).year
    path = folder / ASSET
    require(path.stat().st_size <= MAX_INDEX * 2, "Archive trop grande")
    require(describe(path.read_bytes()) == info["compressed"], "Archive incorrecte")
    with gzip.open(path) as stream:
        raw = stream.read(MAX_INDEX + len(MAGIC) + 1)
    require(len(raw) <= MAX_INDEX + len(MAGIC) and describe(raw) == info["index"],
            "Index incorrect")
    require(raw.startswith(MAGIC + b"\0") and raw[-1] != 0, "En-tête ou fin invalide")
    codes = raw[len(MAGIC):]
    missing = codes.count(1)
    total = len(codes) - codes.count(0)
    require(max(codes) <= year - 1798 and total == info["masters"]
            and missing == info["unknown"] + info["future"]
            and total - missing == info["known"] > 0, "Statistiques incohérentes")
    return info, codes


def compare(previous, current):
    old, before = read_checked(previous)
    new, after = read_checked(current)
    a, b = parse_date(old["date"]), parse_date(new["date"])
    require((b.year, b.month) > (a.year, a.month), "Mois antérieur ou identique")
    changes = dict(added=0, removed=0, gained=0, lost=0, corrected=0, decades=0)
    for i in range(max(len(before), len(after))):
        x = before[i] if i < len(before) else 0
        y = after[i] if i < len(after) else 0
        if x == y:
            continue
        if not x:
            changes["added"] += 1
        elif not y:
            changes["removed"] += 1
        elif x == 1:
            changes["gained"] += 1
        elif y == 1:
            changes["lost"] += 1
        else:
            changes["corrected"] += 1
            changes["decades"] += (x + 1798)//10 != (y + 1798)//10
    # Alertes de revue, distinctes des limites techniques du lecteur.
    alerts = []
    if new["masters"] < old["masters"] or new["known"] < old["known"]:
        alerts.append("baisse du nombre de masters ou des années")
    if new["known"]/new["masters"] < old["known"]/old["masters"] - .005:
        alerts.append("baisse de couverture")
    if any(new[k]["bytes"] > old[k]["bytes"] * 1.05 for k in ("compressed", "index")):
        alerts.append("croissance du fichier")
    if changes["removed"] + changes["lost"] + changes["corrected"] > old["masters"] * .005:
        alerts.append("forte révision du contenu")
    return dict(previous=old, current=new, changes=changes, alerts=alerts,
                unchanged=old["index"] == new["index"])


class Simulation:
    """Uniquement dans une session jetable. Aucun accès aux versions réelles."""
    def __init__(self, root):
        self.root = root
        self.valid = {}
        self.protected = set()

    def install(self, folder, transfer=shutil.copytree):
        info, _ = read_checked(folder)
        date = info["date"]
        if date in self.valid:
            require(self.valid[date] == info, "Version déjà occupée")
            require(read_checked(self.root / date)[0] == info, "Copie locale altérée")
            return
        if self.valid:
            latest = max(self.valid)
            report = compare(self.root / latest, folder)
            require(report["previous"] == self.valid[latest], "Référence altérée")
            require(not report["alerts"], "Validation humaine requise")
        with tempfile.TemporaryDirectory(dir=self.root) as work:
            stage = Path(work) / "candidate"
            transfer(folder, stage)
            require(read_checked(stage)[0] == info, "Relecture différente")
            stage.rename(self.root / date)
        self.valid[date] = info
        self.clean()

    def clean(self):
        keep = set(sorted(self.valid)[-3:]) | self.protected
        for date in keep:
            require(date in self.valid and read_checked(self.root / date)[0] == self.valid[date],
                    "Nettoyage suspendu")
        for date in sorted(set(self.valid) - keep):
            shutil.rmtree(self.root / date)
            del self.valid[date]
