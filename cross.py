"""One-off comparison. Only aggregate metrics leave the runner."""
import csv
import gzip
import hashlib
import io
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from array import array
from contextlib import ExitStack
from pathlib import Path

from years import MAGIC, require

MONTHS = {
    "20261101": ("november", "b97f5fd07789e1f6b83e03e2fee6057a94c27cdb",
                 "b85d74d43ecc0e335f31157aacdac3db34cf0bff9ffb9797b127e8322799227c",
                 2608936, 2434304, 4393515),
    "20261201": ("december", "ca3978aa7f6ec6ea3d511a24e046d5231cbd3ae2",
                 "81411da69e548362b89905385c3607936febda0861440a4867439cc50b34373a",
                 2619228, 2444099, 4425249),
}
DECEMBER = "8d7ac798a1375c0aa959f149ed43542517f071adcd5211db306072a69f63f02b"


def fetch(url, path, limit):
    start = time.monotonic()
    digest = hashlib.sha256()
    with urllib.request.urlopen(url, timeout=100) as response, path.open("wb") as out:
        require(response.status == 200 and response.url.startswith("https://"), "HTTP")
        while block := response.read(1024 * 1024):
            require(out.tell() + len(block) <= limit, "size limit")
            digest.update(block)
            out.write(block)
        print("HTTP", response.status, response.headers.get_content_type(),
              "bytes", out.tell(), "seconds", round(time.monotonic()-start, 2),
              "sha256", digest.hexdigest())
    return digest.hexdigest()


def parquet(path):
    import pyarrow.parquet as pq
    for batch in pq.ParquetFile(path).iter_batches(columns=["id", "year"]):
        yield from zip(batch.column(0).to_pylist(), batch.column(1).to_pylist(), strict=True)


def kaggle(path, name):
    csv.field_size_limit(8 * 1024**2)
    with ExitStack() as stack:
        raw = stack.enter_context(path.open("rb"))
        prefix = raw.peek(8)[:4]
        if prefix == b"PK\x03\x04":
            archive = stack.enter_context(zipfile.ZipFile(raw))
            require(archive.namelist() == [name], "zip members")
            require(archive.getinfo(name).file_size <= 3_000_000_000, "csv size")
            raw = stack.enter_context(archive.open(name))
        elif prefix.startswith(b"\x1f\x8b"):
            raw = stack.enter_context(gzip.GzipFile(fileobj=raw))
        reader = csv.reader(stack.enter_context(io.TextIOWrapper(raw, "utf-8-sig", newline="")), strict=True)
        header = next(reader)
        keys = ["masters_master_id", "masters_master_year"]
        require(all(header.count(key) == 1 for key in keys), "csv columns")
        i, j = map(header.index, keys)
        for row in reader:
            require(len(row) == len(header), "csv width")
            yield row[i], row[j]


def index(rows, size):
    values = array("h", [-1]) * (size - len(MAGIC))
    codes = bytearray(len(values))
    count = known = 0
    for key, year in rows:
        year = "0" if year is None or year == "" else str(year)
        require(re.fullmatch("[0-9]{1,8}", str(key)) and re.fullmatch("[0-9]{1,4}", year), "invalid fields")
        key, year = int(key), int(year)
        require(0 < key < len(values) and values[key] == -1, "invalid or duplicate id")
        values[key] = year
        valid = 1800 <= year <= 2026
        codes[key] = year - 1798 if valid else 1
        known += valid
        count += 1

    return values, count, known, hashlib.sha256(MAGIC + codes).hexdigest()


def compare(date):
    month, revision, sha, expected, usable, size = MONTHS[date]
    name = f"discogs_{date}_masters.csv"
    urls = {
        "HF": f"https://huggingface.co/datasets/tompipe/discogs/resolve/{revision}/data/masters/masters-00000.parquet",
        "Kaggle": f"https://www.kaggle.com/api/v1/datasets/download/ofurkancoban/discogs-data-dumps-{month}-2026/{name}?datasetVersionNumber=1",
    }
    tables = []
    ok = True
    for source, url in urls.items():
        print(date, source)
        try:
            with tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "download"
                digest = fetch(url, path, 100_000_000 if source == "HF" else 3_000_000_000)
                if source == "HF":
                    require(digest == sha, "parquet checksum")
                rows = parquet(path) if source == "HF" else kaggle(path, name)
                values, count, known, fingerprint = index(rows, size)
                tables.append(values)
                print("masters", count, "known", known, "index", fingerprint)
                print("last id present", values[-1] != -1)
                ok &= values[-1] != -1
                ok &= (count, known) == (expected, usable)
                if date == "20261201":
                    ok &= fingerprint == DECEMBER
        except Exception as error:
            print("failure", type(error).__name__, getattr(error, "code", ""),
                  str(error) if type(error) is ValueError and len(str(error)) < 32 else "")
            ok = False
        finally:
            print(source, "temporary directory removed", not Path(folder).exists())
    if len(tables) == 2:
        missing = changed = hf_only = lost_known = different_known = 0
        for a, b in zip(*tables, strict=True):
            if a != b:
                if -1 in (a, b):
                    missing += 1
                    hf_only += b == -1
                    lost_known += b == -1 and 1800 <= a <= 2026
                else:
                    changed += 1
                    different_known += 1800 <= a <= 2026 or 1800 <= b <= 2026
        print("HF only", hf_only, "Kaggle only", missing - hf_only,
              "usable HF only", lost_known, "usable year differences", different_known)
        print("id differences", missing, "year differences", changed)
        ok &= missing == changed == 0
    require(ok and len(tables) == 2, "comparison failed")


if __name__ == "__main__":
    compare(sys.argv[1])
