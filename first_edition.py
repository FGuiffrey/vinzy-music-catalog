"""Contrôles du premier lot. Aucun droit de publication ni accès à la clé privée."""
import argparse
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from huggingface import remote_only
from remote_trial import BASE_DATE, BASE_INDEX, run
from simulate import Simulation, read_checked
from years import ASSET, MAX_INDEX, require

TAG = "years-v1-" + BASE_DATE
SOURCE = "81411da69e548362b89905385c3607936febda0861440a4867439cc50b34373a"
ORIGIN = {
    "provider": "huggingface",
    "revision": "ca3978aa7f6ec6ea3d511a24e046d5231cbd3ae2",
    "license": "cc0-1.0",
    "declaredDumpSHA256": "4243b6d393133f3c0867c5cd74cbae950140d20c9c08bd9be5c465ab099e40fb",
}
COUNTS = dict(masters=2619228, known=2444099, future=3, unknown=175126)
MANIFEST = "manifest.json"
SIGNATURE = "manifest.sig"


def check_first(folder, signed=False):
    limits = {MANIFEST: 4096, ASSET: MAX_INDEX * 2}
    if signed:
        limits[SIGNATURE] = 64
    require(not folder.is_symlink() and {p.name for p in folder.iterdir()} == set(limits),
            "Contenu du lot inattendu")
    for name, limit in limits.items():
        path = folder / name
        require(not path.is_symlink() and path.is_file() and 0 < path.stat().st_size <= limit,
                "Fichier incorrect")
    mode = "verify" if signed else "check-payload"
    subprocess.run(["node", str(Path(__file__).with_name("signature.mjs")), mode, str(folder)],
                   check=True, capture_output=True, timeout=15)
    info, _ = read_checked(folder)
    require(set(info) == set(COUNTS) | {"date", "origin", "index", "sourceSHA256",
                                        "compressed", "asset", "format"}, "Champ inattendu")
    require(info["date"] == BASE_DATE and info["origin"] == ORIGIN and
            info["sourceSHA256"] == SOURCE, "Édition ou origine différente")
    require(info["index"]["sha256"] == BASE_INDEX and
            all(info[k] == count for k, count in COUNTS.items()), "Socle différent")
    return info


def prepare(dest):
    remote_only()
    require(not dest.exists() and not dest.is_symlink(), "Destination déjà occupée")
    with TemporaryDirectory(dir=dest.parent) as work:
        session = Simulation(Path(work))
        result = run(session, BASE_DATE)
        require(result["status"] == "installed", "Préparation suspendue")
        folder = session.root / BASE_DATE
        info = check_first(folder)
        folder.rename(dest)
        return info


def compare_public(folder):
    from reference import download_reference

    remote_only()
    expected = check_first(folder, signed=True)
    with TemporaryDirectory() as work:
        copy = download_reference(Path(work) / "copy")
        require(check_first(copy, signed=True) == expected, "Manifeste différent")
        for name in (MANIFEST, SIGNATURE, ASSET):
            require((copy / name).read_bytes() == (folder / name).read_bytes(),
                    "Contenu public différent")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("step", choices=("prepare", "check-signed", "compare-public"))
    parser.add_argument("folder", type=Path)
    args = parser.parse_args()
    remote_only()
    if args.step == "prepare":
        prepare(args.folder)
    elif args.step == "check-signed":
        check_first(args.folder, signed=True)
    else:
        compare_public(args.folder)
    print(TAG, args.step, "OK")
