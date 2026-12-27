"""Résolution d'une édition datée. Les adresses de lecture sont construites ici."""
import datetime as dt
import json
import os
import re
import urllib.request
from http.client import HTTPException
from typing import Optional
from urllib.parse import urlsplit

from monthly import Snapshot
from simulate import unique_fields
from years import BLOCK, parse_date, require

HUB = "https://huggingface.co/datasets/tompipe/discogs"
API = "https://huggingface.co/api/datasets/tompipe/discogs"
TABLE = "data/masters/masters-00000.parquet"


# Les URL temporaires de téléchargement ne doivent ni sortir du réseau HF
# ni apparaître dans les journaux des exécutions publiques.
HOSTS = {"huggingface.co", "us.aws.cdn.hf.co", "cas-bridge.xethub.hf.co", "cdn-lfs.huggingface.co",
         "cdn-lfs.hf.co", "cdn-lfs-us-1.hf.co", "cdn-lfs-eu-1.hf.co"}


def check_url(url):
    address = urlsplit(url)
    require(address.scheme == "https" and address.netloc in HOSTS, "Hôte Hugging Face inattendu")


class HubRedirects(urllib.request.HTTPRedirectHandler):
    max_redirections = 5
    max_repeats = 2

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check_url(newurl)
        # urllib lit entièrement le corps intermédiaire avant de suivre le lien.
        require(len(fp.read(65_537)) <= 65_536, "Redirection trop volumineuse")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def open_hub(url, timeout):
    check_url(url)
    try:
        return urllib.request.build_opener(HubRedirects()).open(url, timeout=timeout)
    except (OSError, HTTPException, ValueError):
        raise ValueError("Lecture Hugging Face interrompue") from None


def remote_only():
    require(os.getenv("GITHUB_ACTIONS") == "true" and
            os.getenv("GITHUB_REPOSITORY") == "FGuiffrey/vinzy-music-catalog" and
            os.getenv("RUNNER_ENVIRONMENT") == "github-hosted", "Exécution distante uniquement")


def metadata(url):
    remote_only()
    with open_hub(url, timeout=30) as response:
        check_url(response.url)
        require(response.status == 200, "HTTP")
        require(not re.search(r'\brel\s*=\s*"?next\b', response.headers.get("Link", ""), re.I),
                "Liste incomplète")
        body = response.read(1_000_001)
        require(len(body) <= 1_000_000, "Métadonnées trop volumineuses")
        return body.decode("utf-8")


def unique(items):
    values = list(items)
    require(len(values) == 1, "Valeur absente ou ambiguë")
    return values[0]


def read_tags(read):
    payload = json.loads(read(API + "/refs"), object_pairs_hook=unique_fields)
    require(isinstance(payload, dict) and isinstance(payload.get("tags"), list),
            "Liste des éditions absente")
    tags = payload["tags"]
    require(all(isinstance(t, dict) and isinstance(t.get("name"), str) for t in tags),
            "Liste des éditions invalide")
    return tags


def latest_after(previous: str, today: dt.date, read=metadata) -> Optional[Snapshot]:
    """Choisit une seule révision. Une anomalie ne déclenche aucun repli sur un autre mois."""
    require(parse_date(previous) <= today, "Référence future")
    tags = read_tags(read)
    dates = [t["name"] for t in tags if re.fullmatch("[0-9]{8}", t["name"])]
    require(dates, "Aucune édition datée")
    latest = max(dates)
    require(parse_date(latest) <= today, "Édition future")
    if latest[:6] <= previous[:6]:
        return None
    return resolve_tag(latest, tags, read)


def resolve(date, read=metadata):
    parse_date(date)
    return resolve_tag(date, read_tags(read), read)


def resolve_tag(date, tags, read):
    try:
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
                type(entry["size"]) is int and type(entry["lfs"]["size"]) is int and
                entry["size"] == entry["lfs"]["size"],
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
    with open_hub(url, timeout=100) as response, path.open("xb") as out:
        check_url(response.url)
        require(response.status == 200, "HTTP")
        while True:
            block = response.read(min(BLOCK, source.size - out.tell() + 1))
            if not block:
                break
            require(out.tell() + len(block) <= source.size, "Transfert trop grand")
            out.write(block)
        require(out.tell() == source.size, "Transfert incomplet")
