"""Unique édition de décembre. Aucun remplacement ni suppression de publication."""
import argparse
import hashlib
import json
import os
import subprocess
import tempfile
from pathlib import Path

from first_edition import ASSET, MANIFEST, SIGNATURE, TAG, check_first
from huggingface import remote_only
from reference import REPO
from years import require

BASE = f"repos/{REPO}/releases"
FILES = (MANIFEST, ASSET)
NOTES = """Années originales des albums, édition du 1er décembre 2026.
2 444 099 années renseignées pour 2 619 228 masters.
Données issues des exports Discogs, converties par [tompipe/discogs](https://huggingface.co/datasets/tompipe/discogs/tree/ca3978aa7f6ec6ea3d511a24e046d5231cbd3ae2/data/masters).
[CC0 1.0](https://creativecommons.org/publicdomain/zero/1.0/). Index Vinzy v1, manifeste et signature Ed25519.
"""


def gh(*args):
    return subprocess.run(["gh", *args], check=True, stdout=subprocess.PIPE,
                          timeout=90).stdout


def draft():
    releases = json.loads(gh("api", BASE + "?per_page=100"))
    require(len(releases) == 1, "Publication absente ou historique inattendu")
    entry = releases[0]
    require(entry["tag_name"] == TAG and entry["draft"] is True and
            entry["prerelease"] is False and entry["target_commitish"] == os.environ["GITHUB_SHA"]
            and type(entry["id"]) is int, "Brouillon inattendu")
    return entry


def retrieve(folder, signed=False):
    entry = draft()
    names = FILES + ((SIGNATURE,) if signed else ())
    assets = entry["assets"]
    require(len(assets) == len(names) and {a["name"] for a in assets} == set(names),
            "Contenu du brouillon incorrect")
    folder.mkdir()
    for asset in assets:
        name = asset["name"]
        limit = {ASSET: 32 * 1024**2, MANIFEST: 4096, SIGNATURE: 64}[name]
        require(asset["state"] == "uploaded" and type(asset["id"]) is int and
                0 < asset["size"] <= limit, "Ressource invalide")
        data = gh("api", f"{BASE}/assets/{asset['id']}", "-H", "Accept: application/octet-stream")
        require(len(data) == asset["size"], "Ressource incomplète")
        if asset.get("digest"):
            require(asset["digest"] == "sha256:" + hashlib.sha256(data).hexdigest(),
                    "Empreinte distante différente")
        (folder / name).write_bytes(data)
    check_first(folder, signed=signed)
    return entry["id"]


def stage(folder):
    check_first(folder)
    require(json.loads(gh("api", BASE)) == [], "Édition existante")
    gh("release", "create", TAG, "--repo", REPO, "--draft", "--target", os.environ["GITHUB_SHA"],
       "--title", "Vinzy • Années originales • Décembre 2026", "--notes", NOTES,
       *(str(folder / name) for name in FILES))


def publish(folder):
    check_first(folder, signed=True)
    release_id = draft()["id"]
    gh("release", "upload", TAG, str(folder / SIGNATURE), "--repo", REPO)
    with tempfile.TemporaryDirectory() as work:
        copy = Path(work) / "copy"
        require(retrieve(copy, signed=True) == release_id, "Brouillon remplacé")
        for name in (*FILES, SIGNATURE):
            require((copy / name).read_bytes() == (folder / name).read_bytes(), "Contenu différent")
    result = json.loads(gh("api", "--method", "PATCH", f"{BASE}/{release_id}",
                           "-F", "draft=false", "-f", "make_latest=true"))
    require(result["draft"] is False and result["tag_name"] == TAG, "Publication à vérifier")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("step", choices=("stage", "retrieve", "publish"))
    parser.add_argument("folder", type=Path)
    args = parser.parse_args()
    remote_only()
    require(os.getenv("GITHUB_REF") == "refs/heads/main" and
            os.getenv("GITHUB_EVENT_NAME") == "push" and
            os.getenv("GITHUB_ACTOR_ID") == "22646126", "Déclenchement interdit")
    {"stage": stage, "retrieve": retrieve, "publish": publish}[args.step](args.folder)
    print(TAG, args.step, "OK")
