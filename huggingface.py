"""Résolution d'une édition datée. Les adresses de lecture sont construites ici."""
import json
import os
import re
import urllib.request

from monthly import Snapshot
from simulate import unique_fields
from years import BLOCK, parse_date, require

HUB = "https://huggingface.co/datasets/tompipe/discogs"
API = "https://huggingface.co/api/datasets/tompipe/discogs"
TABLE = "data/masters/masters-00000.parquet"


def remote_only():
    require(os.getenv("GITHUB_ACTIONS") == "true" and
            os.getenv("GITHUB_REPOSITORY") == "FGuiffrey/vinzy-music-catalog" and
            os.getenv("RUNNER_ENVIRONMENT") == "github-hosted", "Exécution distante uniquement")


def metadata(url):
    remote_only()
    with urllib.request.urlopen(url, timeout=30) as response:
        require(response.status == 200 and response.url.startswith("https://"), "HTTP")
        require('rel="next"' not in response.headers.get("Link", ""), "Liste incomplète")
        body = response.read(1_000_001)
        require(len(body) <= 1_000_000, "Métadonnées trop volumineuses")
        return body.decode("utf-8")


def unique(items):
    values = list(items)
    require(len(values) == 1, "Valeur absente ou ambiguë")
    return values[0]


def resolve(date, read=metadata):
    parse_date(date)
    try:
        tags = json.loads(read(API + "/refs"), object_pairs_hook=unique_fields)["tags"]
        tag = unique(t for t in tags if t["name"] == date)
        revision = tag["targetCommit"]
        require(tag["ref"] == "refs/tags/" + date and re.fullmatch("[a-f0-9]{40}", revision),
                "Étiquette invalide")
        card = read(f"{HUB}/raw/{revision}/data/masters/README.md")
        front, sep, body = card.replace("\r\n", "\n").partition("\n---\n")
        require(sep and front.startswith("---\n"), "Fiche absente")
        require(unique(re.findall(r"^license: *(.*)$", front, re.M)) == "cc0-1.0",
                "Licence inattendue")
        require(unique(re.findall(r'^discogs_dump: *"?([0-9]+)"?$', front, re.M)) == date,
                "Mois incorrect")
        filename = f"discogs_{date}_masters.xml.gz"
        require(unique(re.findall(r"^- File: `([^`]+)`", body, re.M)) == filename and
                unique(re.findall(r"^- Checksum file: (.+)$", body, re.M)) == "match",
                "Provenance inattendue")
        dump = unique(re.findall(r"^- SHA-256: `([0-9a-f]{64})`", body, re.M))
        count = unique(re.findall(r"([0-9,]+) records from `" + re.escape(filename) + "`", body))
        files = json.loads(read(f"{API}/tree/{revision}/data/masters"),
                           object_pairs_hook=unique_fields)
        entry = unique(f for f in files if f["path"].startswith("data/masters/masters-")
                       and f["path"].endswith(".parquet"))
        require(entry["type"] == "file" and entry["path"] == TABLE and
                type(entry["size"]) is int and entry["size"] == entry["lfs"]["size"],
                "Table incohérente")
        source = Snapshot(date, revision, entry["size"], entry["lfs"]["oid"],
                          int(count.replace(",", "")), dump)
        source.validate(date)
        return source
    except (TypeError, KeyError, AttributeError) as error:
        raise ValueError("Format des métadonnées inconnu") from error


def fetch(source, path):
    remote_only()
    source.validate(source.date)
    url = f"{HUB}/resolve/{source.revision}/{TABLE}"
    with urllib.request.urlopen(url, timeout=100) as response, path.open("xb") as out:
        require(response.status == 200 and response.url.startswith("https://"), "HTTP")
        while True:
            block = response.read(BLOCK)
            if not block:
                break
            require(out.tell() + len(block) <= source.size, "Transfert trop grand")
            out.write(block)
