"""Simulation en lecture seule sur GitHub Actions. Aucune diffusion."""
import argparse
import datetime as dt
import json
import subprocess
import tempfile
from pathlib import Path

from huggingface import fetch, remote_only, resolve
from monthly import trial
from simulate import Simulation, read_checked
from years import ASSET, MAX_INDEX, parse_date, require

# Index M1 de décembre vérifié contre l'export officiel avant la migration.
BASE_DATE = "20261201"
BASE_INDEX = "8d7ac798a1375c0aa959f149ed43542517f071adcd5211db306072a69f63f02b"


def import_signed(session, folder):
    for name, limit in (("manifest.json", 4096), ("manifest.sig", 64),
                        (ASSET, 2 * MAX_INDEX)):
        path = folder / name
        require(path.is_file() and not path.is_symlink() and 0 < path.stat().st_size <= limit,
                "Fichier de référence absent ou invalide")
    require({p.name for p in folder.iterdir()} == {"manifest.json", "manifest.sig", ASSET},
            "Référence inattendue")
    subprocess.run(["node", str(Path(__file__).with_name("signature.mjs")), "verify",
                    str(folder)], check=True, capture_output=True)
    info, _ = read_checked(folder)
    require(info["date"] >= BASE_DATE, "Référence trop ancienne")
    if info["date"] == BASE_DATE:
        require(info["index"]["sha256"] == BASE_INDEX, "Socle différent")
    session.install(folder)


def run(session, date, reference=None):
    parse_date(date)
    require(date >= BASE_DATE, "Édition antérieure au socle")
    if reference is not None:
        import_signed(session, reference)
    else:
        # Uniquement pour la simulation initiale sans release signée.
        base = trial(session, BASE_DATE, resolve, fetch, expected_index=BASE_INDEX)
        if date == BASE_DATE or base["status"] != "installed":
            return base
    latest = max(session.valid)
    if date == latest:
        return dict(status="unchanged", date=latest)
    return trial(session, date, resolve, fetch)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", help="Date de l'édition, premier du mois UTC par défaut")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--bootstrap", action="store_true", help="Essai initial sans publication")
    mode.add_argument("--reference", type=Path, help="Dernière version signée")
    mode.add_argument("--latest", action="store_true", help="Dernière référence publique signée")
    args = parser.parse_args()
    remote_only()
    date = args.date or dt.datetime.now(dt.timezone.utc).strftime("%Y%m01")
    with tempfile.TemporaryDirectory() as work:
        reference = args.reference
        if args.latest:
            from reference import download_reference
            reference = download_reference(Path(work) / "reference")
        session = Simulation(Path(work))
        result = run(session, date, reference)
        if result["status"] == "installed":
            folder = session.root / result["date"]
            subprocess.run(["node", str(Path(__file__).with_name("signature.mjs")),
                            "check-payload", str(folder)], check=True)
            info = session.valid[result["date"]]
            result["masters"] = info["masters"]
            result["known"] = info["known"]
            result["transferBytes"] = info["compressed"]["bytes"]
        print(json.dumps(result, sort_keys=True))
        if result["status"] == "retained":
            raise SystemExit("Contrôle suspendu. Conserver la dernière édition valide.")


if __name__ == "__main__":
    main()
