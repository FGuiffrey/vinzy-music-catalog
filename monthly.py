"""Années des masters, sans publication. Une table Hugging Face par édition."""
import hashlib
import re
from dataclasses import dataclass
from http.client import HTTPException
from pathlib import Path
from tempfile import TemporaryDirectory

from simulate import compare, read_checked
from years import BLOCK, MAX_INDEX, YearIndex, parse_date, require, write_candidate

MAX_TABLE = 256_000_000


@dataclass(frozen=True)
class Snapshot:
    date: str
    revision: str
    size: int
    sha256: str
    records: int
    dump_sha256: str

    def validate(self, date):
        require(self.date == date, "Édition incorrecte")
        require(re.fullmatch("[a-f0-9]{40}", self.revision), "Révision invalide")
        require(0 < self.size <= MAX_TABLE and 0 < self.records < MAX_INDEX,
                "Volume source invalide")
        for digest in (self.sha256, self.dump_sha256):
            require(re.fullmatch("[a-f0-9]{64}", digest), "Empreinte invalide")


def parquet_rows(path):
    import pyarrow.parquet as pq

    with pq.ParquetFile(path) as table:
        yield from read_batches(table)


def read_batches(table):
    schema = table.schema_arrow
    for field in ("id", "year"):
        require(schema.names.count(field) == 1 and str(schema.field(field).type) in
                ("int32", "int64"), "Colonne Parquet inattendue")
    for batch in table.iter_batches(columns=["id", "year"], batch_size=32768):
        yield from zip(batch.column("id").to_pylist(), batch.column("year").to_pylist())


def extract_table(path, snapshot, reader):
    require(path.stat().st_size == snapshot.size, "Taille source incorrecte")
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(BLOCK), b""):
            digest.update(chunk)
    require(digest.hexdigest() == snapshot.sha256, "Empreinte source incorrecte")
    index = YearIndex(parse_date(snapshot.date).year)
    for key, year in reader(path):
        require(type(key) is int and (year is None or type(year) is int), "Ligne incorrecte")
        index.add(key, "" if year is None else str(year))
    raw, stats = index.close()
    require(stats["masters"] == snapshot.records, "Effectif différent de la fiche")
    return raw, stats


def trial(session, date, resolve, fetch, read_parquet=None, expected_index=None, bridge=None):
    """Première installation uniquement avec une empreinte de confiance indépendante."""
    target = parse_date(date)
    previous = None
    if session.valid:
        latest = max(session.valid)
        previous = session.root / latest
        require(read_checked(previous)[0] == session.valid[latest], "Référence altérée")
        old = parse_date(latest)
        require((target.year, target.month) > (old.year, old.month), "Mois déjà traité ou antérieur")
    else:
        require(expected_index, "Socle validé requis")

    with TemporaryDirectory(dir=session.root) as work:
        table = Path(work) / "table"
        candidate = Path(work) / "candidate"
        phase = "metadata"
        try:
            source = resolve(date)
            source.validate(date)
            phase = "download"
            fetch(source, table)
            phase = "table"
            raw, stats = extract_table(table, source, read_parquet or parquet_rows)
        except (OSError, HTTPException, ValueError, ImportError) as error:
            # Aucun corps de réponse, lien temporaire ou contenu musical dans le bilan.
            return dict(status="retained", phase=phase, reason=type(error).__name__)

        info = write_candidate(date, candidate, source.sha256, raw, stats,
                               origin={"provider": "huggingface", "revision": source.revision,
                                       "license": "cc0-1.0", "declaredDumpSHA256": source.dump_sha256})
        if expected_index and info["index"]["sha256"] != expected_index:
            return dict(status="retained", phase="reference")
        changes = {}
        if previous:
            report = compare(previous, candidate)
            if report["alerts"] and bridge:
                bridge()
                latest = max(session.valid)
                report = compare(session.root / latest, candidate)
            if report["alerts"]:
                return dict(status="retained", phase="quality", alerts=report["alerts"])
            if report["unchanged"]:
                return dict(status="unchanged", date=latest)
            changes = report["changes"]
        session.install(candidate)
        return dict(status="installed", date=date, revision=source.revision,
                    index=info["index"], changes=changes)
