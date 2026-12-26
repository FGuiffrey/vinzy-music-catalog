"""Simulation locale, sans écriture sur un service distant."""
import argparse
import datetime as dt
import gzip
import json
import shutil
import signal
import sys
import tempfile
from pathlib import Path

from years import ASSET, MAGIC, MAX_INDEX, build, describe, parse_date, require


def read_checked(folder):
    path = folder / "manifest.json"
    require(path.stat().st_size <= 4096, "Manifeste trop grand")
    info = json.loads(path.read_bytes())
    require(info["format"] == 1 and info["asset"] == ASSET, "Format incompatible")
    year = parse_date(info["date"]).year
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
    require((b.year-a.year)*12 + b.month-a.month == 1, "Mois non consécutifs")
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
            report = compare(self.root / max(self.valid), folder)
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


def run(previous, current, work, source=None):
    old, new = work / "previous", work / "candidate"
    build(previous, old, source)
    build(current, new, source)
    report = compare(old, new)
    print(json.dumps(report, ensure_ascii=False, sort_keys=True), flush=True)
    require(not report["alerts"], "Publication simulée suspendue")
    with tempfile.TemporaryDirectory(dir=work) as releases:
        session = Simulation(Path(releases))
        session.install(old)
        session.install(new)


def stop(*_):
    raise KeyboardInterrupt


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--previous")
    parser.add_argument("--current")
    parser.add_argument("--source", type=Path, help="Exports préexistants, laissés intacts")
    parser.add_argument("--stage", type=Path, help="Dossier neuf réservé au traitement GitHub")
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, stop)
    try:
        date = parse_date(args.current) if args.current else dt.datetime.utcnow().date().replace(day=1)
        prior = date.replace(day=1) - dt.timedelta(days=1)
        previous = args.previous or prior.replace(day=1).strftime("%Y%m%d")
        require(parse_date(previous).replace(day=1) == prior.replace(day=1), "Mois incorrect")
        with tempfile.TemporaryDirectory(prefix="vinzy-years-") as temp:
            run(previous, date.strftime("%Y%m%d"), Path(temp), args.source)
            if args.stage:
                require(not args.stage.exists(), "Destination existante")
                (Path(temp) / "candidate").rename(args.stage)
    except KeyboardInterrupt:
        sys.exit("Simulation interrompue")
