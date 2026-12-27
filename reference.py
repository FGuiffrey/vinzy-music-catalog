"""Lecture anonyme de la dernière référence signée, sur GitHub Actions uniquement."""
import json
import re
import subprocess
import urllib.request
from http.client import HTTPException
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from huggingface import remote_only
from simulate import read_checked, unique_fields
from years import ASSET, BLOCK, MAX_INDEX, parse_date, require

REPO = "FGuiffrey/vinzy-music-catalog"
LATEST = f"https://api.github.com/repos/{REPO}/releases/latest"
LIMITS = {"manifest.json": 4096, "manifest.sig": 64, ASSET: MAX_INDEX * 2}
HOSTS = {"github.com", "api.github.com", "release-assets.githubusercontent.com",
         "objects.githubusercontent.com", "github-releases.githubusercontent.com"}


def check_url(url):
    address = urlsplit(url)
    require(address.scheme == "https" and address.netloc in HOSTS, "Hôte GitHub inattendu")


class GitHubRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def receive(opener, url, limit, output, exact=False):
    check_url(url)
    try:
        with opener.open(url, timeout=30) as response:
            check_url(response.url)
            require(response.status == 200, "Réponse GitHub inattendue")
            length = response.headers.get("Content-Length")
            if length is not None:
                require(0 < int(length) <= limit and (not exact or int(length) == limit),
                        "Taille HTTP incorrecte")
            while True:
                block = response.read(min(BLOCK, limit - output.tell() + 1))
                if not block:
                    break
                require(output.tell() + len(block) <= limit, "Transfert trop volumineux")
                output.write(block)
            require(output.tell() and (not exact or output.tell() == limit)
                    and (length is None or output.tell() == int(length)), "Transfert incomplet")
    except (OSError, HTTPException) as error:
        # Les liens temporaires de redirection ne doivent pas apparaître dans les journaux.
        raise ValueError(f"Lecture GitHub interrompue ({type(error).__name__})") from None


def release_files(release):
    require(isinstance(release, dict) and release.get("draft") is False
            and release.get("prerelease") is False, "Publication stable requise")
    tag = release.get("tag_name")
    require(isinstance(tag, str) and re.fullmatch(r"years-v1-[0-9]{8}", tag), "Tag incompatible")
    date = tag[-8:]
    parse_date(date)
    require(isinstance(release.get("assets"), list), "Liste de fichiers absente")
    sizes = {}
    for entry in release["assets"]:
        require(isinstance(entry, dict), "Fichier indéfini")
        name, size = entry.get("name"), entry.get("size")
        if not isinstance(name, str) or name not in LIMITS:
            continue
        require(name not in sizes and entry.get("state") == "uploaded"
                and type(size) is int and 0 < size <= LIMITS[name], "Fichier invalide ou ambigu")
        sizes[name] = size
    require(sizes.keys() == LIMITS.keys() and sizes["manifest.sig"] == 64,
            "Référence incomplète")
    return tag, date, sizes


def download_reference(folder, expected_tag=None):
    """Crée un dossier neuf après vérification. Toute erreur suspend la simulation."""
    remote_only()
    require(not folder.exists() and not folder.is_symlink(), "Destination déjà occupée")
    opener = urllib.request.build_opener(GitHubRedirects())
    with TemporaryDirectory(dir=folder.parent) as temp:
        meta = Path(temp) / "latest.json"
        endpoint = LATEST
        if expected_tag is not None:
            require(re.fullmatch(r"years-v1-[0-9]{8}", expected_tag), "Version demandée invalide")
            endpoint = f"https://api.github.com/repos/{REPO}/releases/tags/{expected_tag}"
        with meta.open("xb") as output:
            receive(opener, endpoint, 256 * 1024, output)
        tag, date, sizes = release_files(json.loads(meta.read_text(), object_pairs_hook=unique_fields))
        require(expected_tag is None or tag == expected_tag, "Version demandée différente")
        base = f"https://github.com/{REPO}/releases/download/{tag}/"
        stage = Path(temp) / "reference"
        stage.mkdir()

        def download(name):
            with (stage / name).open("xb") as output:
                receive(opener, base + name, sizes[name], output, exact=True)

        download("manifest.json")
        download("manifest.sig")
        subprocess.run(["node", str(Path(__file__).with_name("signature.mjs")),
                        "verify-manifest", str(stage)], check=True, capture_output=True, timeout=15)
        info = json.loads((stage / "manifest.json").read_text(), object_pairs_hook=unique_fields)
        require(isinstance(info, dict) and info.get("date") == date and info.get("asset") == ASSET
                and info.get("format") == 1 and isinstance(info.get("compressed"), dict)
                and info["compressed"].get("bytes") == sizes[ASSET], "Publication incohérente")
        download(ASSET)
        read_checked(stage)
        stage.rename(folder)
    return folder
