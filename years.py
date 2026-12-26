"""Extraction reproductible des seules années de masters Discogs."""
import datetime as dt
import gzip
import hashlib
import json
import re
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path
from tempfile import TemporaryDirectory

MAGIC = b"VZYR\x01"
ASSET = "years.v1.gz"
MAX_INDEX = 16 * 1024**2
MAX_SOURCE = 2 * 1024**3
MAX_XML = 16 * 1024**3
BLOCK = 256 * 1024
BASE = "https://data.discogs.com/?download=data%2F"


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def parse_date(value):
    require(re.fullmatch(r"[0-9]{8}", value), "Date attendue AAAAMMJJ")
    date = dt.datetime.strptime(value, "%Y%m%d").date()
    require(1800 <= date.year <= 2053 and date <= dt.datetime.utcnow().date(),
            "Date hors du format v1 ou future")
    return date


def download(name, directory, limit):
    url = BASE + name[8:12] + "%2F" + name
    subprocess.run(["curl", "--fail", "--silent", "--show-error", "--location",
                    "--proto", "=https", "--retry", "0", "--connect-timeout", "20",
                    "--max-time", "1200", "--max-filesize", str(limit),
                    "--user-agent", "VinzyCatalog/0.1 (+https://github.com/FGuiffrey/vinzy-music-catalog)",
                    "--write-out", "HTTP %{http_code} %{content_type} %{time_total}s\n",
                    "-o", str(directory / name), url], check=True)


def checksum(path, filename):
    require(path.stat().st_size <= 65536, "Sommes trop volumineuses")
    matches = re.findall(r"^([0-9a-fA-F]{64})[ \t]+\*?" + re.escape(filename) + r"[ \t]*$",
                         path.read_text(encoding="ascii"), re.M)
    require(len(matches) == 1, "Empreinte absente ou ambiguë")
    return matches[0].lower()


class Masters:
    """Cible XML en flux. Aucun arbre, texte de piste ou titre conservé."""
    def __init__(self, year):
        self.year = year
        self.index = bytearray(1)
        self.depth = self.future = self.unknown = self.count = 0
        self.reading = False

    def doctype(self, *args):
        raise ValueError("DOCTYPE interdit")

    def start(self, tag, attrs):
        self.depth += 1
        if self.depth == 1:
            require(tag == "masters", "Racine inattendue")
        elif self.depth == 2:
            key = attrs.get("id", "")
            require(tag == "master" and re.fullmatch(r"[0-9]{1,8}", key), "Master invalide")
            self.key = int(key)
            require(0 < self.key < MAX_INDEX, "Identifiant hors limites")
            self.text = None
        elif self.depth == 3 and tag == "year":
            require(self.text is None, "Année répétée")
            self.text = ""
            self.reading = True
        elif self.reading or tag == "master":
            raise ValueError("Structure de master invalide")

    def data(self, text):
        if self.reading:
            self.text += text
            require(len(self.text) <= 32, "Année trop longue")
        elif self.depth <= 2 and text.strip():
            raise ValueError("Texte inattendu")

    def end(self, tag):
        self.depth -= 1
        if self.reading:
            self.reading = False
        if self.depth != 1:
            return
        value = (self.text or "").strip()
        require(not value or re.fullmatch(r"[0-9]{1,4}", value), "Année invalide")
        year = int(value or 0)
        code = 1
        if year > self.year:
            self.future += 1
        elif year < 1800:
            self.unknown += 1
        else:
            code = year - 1798
        if self.key >= len(self.index):
            self.index.extend(bytes(self.key + 1 - len(self.index)))
        require(not self.index[self.key], "Identifiant en double")
        self.index[self.key] = code
        self.count += 1

    def close(self):
        known = self.count - self.future - self.unknown
        require(known > 0, "Aucune année exploitable")
        return MAGIC + bytes(self.index), dict(masters=self.count, known=known,
                                               unknown=self.unknown, future=self.future)


def extract(path, digest, year):
    require(0 < path.stat().st_size <= MAX_SOURCE, "Taille source invalide")
    with path.open("rb") as stream:
        sha = hashlib.sha256()
        for block in iter(lambda: stream.read(BLOCK), b""):
            sha.update(block)
        require(sha.hexdigest() == digest, "SHA-256 source incorrect")
        stream.seek(0)
        parser = ET.XMLParser(target=Masters(year))
        size = 0
        with gzip.GzipFile(fileobj=stream, mode="rb") as xml:
            for block in iter(lambda: xml.read(BLOCK), b""):
                size += len(block)
                require(size <= MAX_XML, "XML trop grand")
                parser.feed(block)
        return parser.close()


def describe(data):
    return {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def build(date, dest, source=None):
    year = parse_date(date).year
    stem = "discogs_" + date
    name = stem + "_masters.xml.gz"
    sums = stem + "_CHECKSUM.txt"
    with TemporaryDirectory(prefix="discogs-") as work:
        folder = Path(work) if source is None else source
        if source is None:
            download(sums, folder, 65536)
        digest = checksum(folder / sums, name)
        if source is None:
            download(name, folder, MAX_SOURCE)
        raw, stats = extract(folder / name, digest, year)
    packed = gzip.compress(raw, compresslevel=6, mtime=0)
    manifest = dict(format=1, date=date, sourceSHA256=digest, asset=ASSET,
                    compressed=describe(packed), index=describe(raw), **stats)
    dest.mkdir()
    (dest / ASSET).write_bytes(packed)
    (dest / "manifest.json").write_bytes(json.dumps(
        manifest, sort_keys=True, separators=(",", ":")).encode("ascii"))
    return manifest
