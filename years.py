"""Extraction reproductible des seules années de masters Discogs."""
import datetime as dt
import gzip
import hashlib
import json
import re

MAGIC = b"VZYR\x01"
ASSET = "years.v1.gz"
MAX_INDEX = 16 * 1024**2
BLOCK = 256 * 1024


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def parse_date(value):
    require(isinstance(value, str) and re.fullmatch(r"[0-9]{8}", value), "Date attendue AAAAMMJJ")
    date = dt.datetime.strptime(value, "%Y%m%d").date()
    require(1800 <= date.year <= 2053 and date <= dt.datetime.now(dt.timezone.utc).date(),
            "Date hors du format v1 ou future")
    return date


class YearIndex:
    """Un octet par identifiant de master. Le code 0 marque une absence, 1 une année inconnue."""
    def __init__(self, year):
        require(type(year) is int and 1800 <= year <= 2053, "Année hors du format v1")
        self.year = year
        self.index = bytearray(1)
        self.future = self.unknown = self.count = 0

    def add(self, key, value):
        require(type(key) is int and 0 < key < MAX_INDEX, "Identifiant hors limites")
        require(isinstance(value, str), "Année invalide")
        value = value.strip()
        require(not value or re.fullmatch(r"[0-9]{1,4}", value), "Année invalide")
        require(key >= len(self.index) or not self.index[key], "Identifiant en double")
        year = int(value or 0)
        code = 1
        if year > self.year:
            self.future += 1
        elif year < 1800:
            self.unknown += 1
        else:
            code = year - 1798
        if key >= len(self.index):
            self.index.extend(bytes(key + 1 - len(self.index)))
        self.index[key] = code
        self.count += 1

    def close(self):
        known = self.count - self.future - self.unknown
        require(known > 0, "Aucune année exploitable")
        return MAGIC + bytes(self.index), dict(masters=self.count, known=known,
                                               unknown=self.unknown, future=self.future)


def describe(data):
    return {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def write_candidate(date, dest, digest, raw, stats, origin=None):
    parse_date(date)
    require(isinstance(digest, str) and re.fullmatch("[0-9a-f]{64}", digest), "Empreinte invalide")
    packed = gzip.compress(raw, compresslevel=6, mtime=0)
    manifest = dict(format=1, date=date, sourceSHA256=digest, asset=ASSET,
                    compressed=describe(packed), index=describe(raw), **stats)
    if origin is not None:
        manifest["origin"] = origin
    encoded = json.dumps(manifest, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")
    require(len(encoded) <= 4096, "Manifeste trop grand")
    dest.mkdir()
    (dest / ASSET).write_bytes(packed)
    (dest / "manifest.json").write_bytes(encoded)
    return manifest
