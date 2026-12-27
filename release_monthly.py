"""Chemin récurrent du dépôt dédié. Conservation du socle et des trois dernières éditions."""
import argparse
import datetime as dt
import gzip
import io
import json
import os
import re
import subprocess
import urllib.request
from pathlib import Path
from tempfile import TemporaryDirectory

import huggingface as hub
from monthly import trial
from reference import GitHubRedirects, LIMITS, REPO, download_reference, receive, release_files
from release_first import BASE, gh
from remote_trial import BASE_DATE, BASE_INDEX, import_signed
from simulate import Simulation, compare, read_checked, unique_fields
from years import ASSET, MAGIC, describe, parse_date, require

MANIFEST = "manifest.json"
SIGNATURE = "manifest.sig"
WORKFLOW = REPO + "/.github/workflows/monthly.yml@refs/heads/main"


def gate(event, publishing):
    require(event.get("GITHUB_REF") == "refs/heads/main" and
            event.get("GITHUB_WORKFLOW_REF") == WORKFLOW and
            event.get("GITHUB_EVENT_NAME") in ("schedule", "workflow_dispatch", "push"),
            "Contexte mensuel invalide")
    if publishing:
        require(event["GITHUB_EVENT_NAME"] == "schedule" and
                event.get("CATALOG_MODE") == "publish", "Diffusion non autorisée")


def read_public_header(folder):
    """Les mêmes deux petites ressources que l’iPhone, avant installation de PyArrow."""
    opener = urllib.request.build_opener(GitHubRedirects())
    for name in (MANIFEST, SIGNATURE):
        url = f"https://github.com/{REPO}/releases/latest/download/{name}"
        with (folder / name).open("xb") as output:
            receive(opener, url, LIMITS[name], output, exact=name == SIGNATURE)
    subprocess.run(["node", str(Path(__file__).with_name("signature.mjs")),
                    "verify-manifest", str(folder)], check=True, timeout=15, capture_output=True)
    info = json.loads((folder / MANIFEST).read_text(), object_pairs_hook=unique_fields)
    date = info["date"]
    parse_date(date)
    require(info["format"] == 1 and info["asset"] == ASSET and
            (date > BASE_DATE or (date == BASE_DATE and info["index"]["sha256"] == BASE_INDEX)),
            "Publication incompatible")
    return date


def availability(today):
    with TemporaryDirectory() as work:
        previous = read_public_header(Path(work))
    require(parse_date(previous) <= today, "Édition future")
    if previous[:6] == today.strftime("%Y%m"):
        return "current"
    if hub.latest_after(previous, today) is not None:
        return "ready"
    # Deux passages par semaine. Signaler un mois absent au dernier passage
    # prévu, ou dès la reprise si le calendrier a lui-même manqué un mois.
    prior = today.replace(day=1) - dt.timedelta(days=1)
    if previous[:6] < prior.strftime("%Y%m") or (today + dt.timedelta(days=4)).month != today.month:
        return "late"
    return "waiting"


def missing_months(previous, target):
    first, last = parse_date(previous), parse_date(target)
    count = (last.year - first.year) * 12 + last.month - first.month
    require(1 <= count <= 12, "Rattrapage hors limite")
    return [f"{i // 12:04d}{i % 12 + 1:02d}"
            for i in range(first.year * 12 + first.month, first.year * 12 + first.month + count - 1)]


def intermediates(previous, target):
    months = missing_months(previous, target)
    if not months:
        return
    tags = hub.read_tags(hub.metadata)
    for month in months:
        date = hub.unique(t["name"] for t in tags if re.fullmatch(month + "[0-9]{2}", t["name"]))
        parse_date(date)
        yield hub.resolve_tag(date, tags, hub.metadata)


def prepare(dest, today):
    with TemporaryDirectory(dir=dest.parent) as work:
        root = Path(work)
        session = Simulation(root)
        reference = download_reference(root / "previous")
        compare_public(reference, reference)
        import_signed(session, reference)
        previous = max(session.valid)
        require(previous[:6] <= today.strftime("%Y%m"), "Référence future")
        if previous[:6] == today.strftime("%Y%m"):
            return "current"
        snapshot = hub.latest_after(previous, today)
        if snapshot is None:
            return "late"
        history = []

        def bridge():
            # Rejouer uniquement sur alerte. Conserver les preuves pour les contrôles sans PyArrow.
            for source in intermediates(previous, snapshot.date):
                step = trial(session, source.date, lambda _: source, hub.fetch)
                require(step["status"] == "installed", "Étape intermédiaire refusée")
                session.protected.add(source.date)
                history.append(source.date)

        result = trial(session, snapshot.date, lambda _: snapshot, hub.fetch, bridge=bridge)
        require(not history or result["status"] == "installed", "Dernier mois non validé")
        if result["status"] == "unchanged":
            return "late" if snapshot.date[:6] < today.strftime("%Y%m") else "unchanged"
        if result["status"] != "installed":
            print(json.dumps(result, sort_keys=True))
            raise ValueError("Édition refusée, dernière version conservée")
        require(not dest.exists() and not dest.is_symlink(), "Destination occupée")
        if history:
            proofs = root / snapshot.date / "history"
            proofs.mkdir()
            for date in history:
                (root / date).rename(proofs / date)
        (root / snapshot.date).rename(dest)
        print(json.dumps(result, sort_keys=True))
        if snapshot.date[:6] < today.strftime("%Y%m"):
            print("::warning::Rattrapage partiel, mois courant indisponible")
        return "ready"


def validate(folder, previous, signed=False):
    """Revalidation indépendante sur le runner sans PyArrow, avant toute signature."""
    history = folder / "history"
    require(not folder.is_symlink() and not history.is_symlink(), "Lien inattendu")
    old, _ = read_checked(previous)
    if history.exists():
        require(history.is_dir(), "Historique invalide")
        source = hub.latest_after(old["date"], dt.datetime.now(dt.timezone.utc).date())
        require(source is not None, "Édition retirée")
        dates = set()
        for step in intermediates(old["date"], source.date):
            candidate = history / step.date
            validate_step(candidate, previous, False, source=step)
            dates.add(step.date)
            previous = candidate
        require(dates and {p.name for p in history.iterdir()} == dates, "Historique incomplet")
        return validate_step(folder, previous, signed, source=source, history=True)
    return validate_step(folder, previous, signed)


def validate_step(folder, previous, signed, source=None, history=False):
    names = {MANIFEST, ASSET} | ({SIGNATURE} if signed else set())
    if history:
        names.add("history")
    require(not folder.is_symlink() and {p.name for p in folder.iterdir()} == names,
            "Lot inattendu")
    for p in folder.iterdir():
        if history and p.name == "history":
            continue
        require(not p.is_symlink() and p.is_file() and 0 < p.stat().st_size <= LIMITS[p.name],
                "Ressource invalide")
    old, _ = read_checked(previous)
    require(old["date"] > BASE_DATE or
            (old["date"] == BASE_DATE and old["index"]["sha256"] == BASE_INDEX),
            "Référence antérieure ou incompatible")
    info, codes = read_checked(folder)
    require(set(info) == {"format", "date", "asset", "sourceSHA256", "origin", "masters",
                          "known", "unknown", "future", "compressed", "index"}, "Champs inattendus")
    require((folder / MANIFEST).read_bytes() ==
            json.dumps(info, sort_keys=True, separators=(",", ":")).encode("ascii"),
            "Manifeste non canonique")
    require(gzip.compress(MAGIC + codes, compresslevel=6, mtime=0) == (folder / ASSET).read_bytes(),
            "Archive non canonique")
    report = compare(previous, folder)
    require(not report["alerts"] and not report["unchanged"], "Revue nécessaire ou doublon")
    if source is None:
        source = hub.latest_after(old["date"], dt.datetime.now(dt.timezone.utc).date())
    require(source is not None and source.date == info["date"], "Édition dépassée ou retirée")
    require(info["masters"] == source.records and info["sourceSHA256"] == source.sha256 and
            info["origin"] == dict(provider="huggingface", license="cc0-1.0",
                                   revision=source.revision, declaredDumpSHA256=source.dump_sha256),
            "Provenance différente")
    subprocess.run(["node", str(Path(__file__).with_name("signature.mjs")),
                    "verify" if signed else "check-payload", str(folder)],
                   check=True, timeout=30, capture_output=True)
    return info


def releases():
    pages = json.loads(gh("api", "--paginate", "--slurp", BASE + "?per_page=100"))
    return [entry for page in pages for entry in page]


def notes(info):
    return (f"Années originales Discogs, {info['known']} années renseignées. "
                 f"[Source](https://huggingface.co/datasets/tompipe/discogs/tree/{info['origin']['revision']}/data/masters). "
                 "[CC0 1.0](https://creativecommons.org/publicdomain/zero/1.0/).")


def inspect(entries, info, previous_tag, commit):
    tag = "years-v1-" + info["date"]
    published = []
    drafts = []
    for row in entries:
        name = row["tag_name"]
        if row["draft"]:
            if name == tag:
                drafts.append(row)
        elif not row["prerelease"] and re.fullmatch(r"years-v1-[0-9]{8}", name):
            published.append(name)
        else:
            require(name != tag, "Tag réservé")
    require(published and max(published) == previous_tag and previous_tag < tag and
            len(drafts) <= 1, "Concurrence ou historique inattendu")
    if not drafts:
        return None
    draft = drafts[0]
    require(draft["prerelease"] is False and draft["target_commitish"] == commit and
            draft.get("author", {}).get("login") == "github-actions[bot]" and
            draft.get("name") == "Vinzy " + info["date"] and
            (draft.get("body") or "").rstrip() == notes(info) and
            type(draft["id"]) is int and draft["id"] > 0, "Autre brouillon")
    return draft


def check_assets(entry, folder):
    missing = set(LIMITS)
    for asset in entry["assets"]:
        name = asset["name"]
        require(name in missing and type(asset["id"]) is int and asset["id"] > 0
                and asset["state"] == "uploaded" and asset["size"] == (folder / name).stat().st_size,
                "Fichier distant ambigu ou incomplet")
        data = gh("api", f"{BASE}/assets/{asset['id']}", "-H", "Accept: application/octet-stream")
        require(data == (folder / name).read_bytes(), "Brouillon différent")
        missing.remove(name)
    return missing


def publish(folder, info, previous_tag, commit):
    tag = "years-v1-" + info["date"]

    def current():
        latest = json.loads(gh("api", BASE + "/latest"))
        require(release_files(latest)[0] == previous_tag, "Dernière édition modifiée")
        return inspect(releases(), info, previous_tag, commit)

    entry = current()
    if entry is None:
        gh("release", "create", tag, "--repo", REPO, "--draft", "--target", commit,
           "--title", "Vinzy " + info["date"], "--notes", notes(info))
        entry = current()
    require(entry is not None, "Brouillon introuvable")
    missing = check_assets(entry, folder)
    if missing:
        gh("release", "upload", tag, *(str(folder / n) for n in sorted(missing)), "--repo", REPO)
    final = current()
    require(final is not None and final["id"] == entry["id"] and not check_assets(final, folder),
            "Brouillon remplacé ou incomplet")
    result = json.loads(gh("api", "--method", "PATCH", f"{BASE}/{entry['id']}",
                           "-F", "draft=false", "-f", "make_latest=true"))
    require(release_files(result)[0] == tag, "Diffusion à vérifier")


def already_published(previous, folder):
    # Le changement de visibilité peut réussir avant une interruption de la réponse.
    if read_checked(previous)[0]["date"] != read_checked(folder)[0]["date"]:
        return False
    names = set(LIMITS)
    require({p.name for p in previous.iterdir()} == names, "Lot public différent")
    history = folder / "history"
    if history.is_dir() and not history.is_symlink():
        names.add("history")
    require({p.name for p in folder.iterdir()} == names, "Lot différent")
    for name, limit in LIMITS.items():
        path = folder / name
        require(not path.is_symlink() and path.is_file() and path.stat().st_size <= limit
                and (previous / name).read_bytes() == path.read_bytes(), "La copie publique diffère")
    return True


def compare_public(previous, folder):
    require(already_published(previous, folder), "La référence publique diffère")
    opener = urllib.request.build_opener(GitHubRedirects())
    for name in (MANIFEST, SIGNATURE):
        expected = (folder / name).read_bytes()
        output = io.BytesIO()
        url = f"https://github.com/{REPO}/releases/latest/download/{name}"
        receive(opener, url, len(expected), output, exact=True)
        require(output.getvalue() == expected, "Réponse différente sur la route iOS")


def retention_plan(entries, current, protected, verify):
    """Inventaire en lecture seule. La moindre ambiguïté suspend la proposition."""
    stable = set()
    for entry in entries:
        name = entry["tag_name"]
        if not name.startswith("years-v1-") or entry["draft"] or entry["prerelease"]:
            continue
        tag, _, _ = release_files(entry)
        require(tag not in stable and len(entry["assets"]) == len(LIMITS), "Historique ambigu")
        stable.add(tag)
    require(stable and current == max(stable) and set(protected) <= stable,
            "Édition courante ou protégée introuvable")
    keep = set(sorted(stable)[-3:]) | set(protected)
    for tag in sorted(keep):
        verify(tag)
    return dict(keep=sorted(keep), review=sorted(stable - keep))


def prune_one(entries, current, report, verify):
    """Une seule ancienne édition automatisée, contrôlée à nouveau juste avant retrait."""
    gate(os.environ, True)
    require(os.getenv("CATALOG_CLEANUP") == "enabled", "Retrait désactivé")
    if not report["review"]:
        return
    tag = report["review"][0]
    matches = [e for e in entries if e["tag_name"] == tag]
    require(len(matches) == 1 and tag > "years-v1-" + BASE_DATE and
            tag < sorted(report["keep"])[-3], "Retrait ambigu")
    candidate = matches[0]
    ident = candidate["id"]
    require(type(ident) is int and ident > 0 and
            candidate["author"]["login"] == "github-actions[bot]" and
            candidate["name"] == "Vinzy " + tag[-8:] and not candidate.get("immutable"),
            "Édition non gérée")
    path = verify(tag)
    require(not check_assets(candidate, path), "Fichiers incomplets")
    def fingerprint(rows):
        return sorted((e["id"], e["tag_name"], e["draft"], e["prerelease"], e["updated_at"],
                       sorted((a["id"], a["name"], a["size"], a["state"]) for a in e["assets"]))
                      for e in rows)
    require(fingerprint(releases()) == fingerprint(entries), "Historique modifié")
    require(release_files(json.loads(gh("api", BASE + "/latest")))[0] == current,
            "Dernière édition modifiée")
    endpoint = f"{BASE}/{ident}"
    fresh = json.loads(gh("api", endpoint))
    require(release_files(fresh)[0] == tag and fingerprint([fresh]) == fingerprint([candidate])
            and fresh["author"] == candidate["author"] and fresh["name"] == candidate["name"],
            "Édition modifiée")
    gh("api", "--method", "DELETE", endpoint)
    require(fingerprint(releases()) == fingerprint([e for e in entries if e["id"] != ident]),
            "Retrait à vérifier")
    print("Ancienne édition retirée", tag)


def audit_retention(folder, cleanup=False):
    with TemporaryDirectory() as work:
        root = Path(work)
        def verify(tag):
            path = download_reference(root / tag, expected_tag=tag)
            if tag == "years-v1-" + BASE_DATE:
                require(read_checked(path)[0]["index"]["sha256"] == BASE_INDEX, "Socle différent")
            return path
        tag = "years-v1-" + read_checked(folder)[0]["date"]
        entries = releases()
        report = retention_plan(entries, tag, {"years-v1-" + BASE_DATE}, verify)
        print(json.dumps(report, sort_keys=True))
        if cleanup:
            prune_one(entries, tag, report, verify)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("step", choices=("probe", "prepare", "check", "publish", "confirm", "inventory", "cleanup"))
    parser.add_argument("folder", type=Path)
    args = parser.parse_args()
    hub.remote_only()
    gate(os.environ, args.step in ("publish", "confirm", "cleanup"))
    folder = args.folder
    if args.step in ("inventory", "cleanup"):
        download_reference(folder)
        compare_public(folder, folder)
        audit_retention(folder, args.step == "cleanup")
        return
    if args.step in ("probe", "prepare"):
        today = dt.datetime.now(dt.timezone.utc).date()
        state = availability(today) if args.step == "probe" else prepare(folder, today)
        print("État", state)
        if state == "late":
            raise SystemExit("::error::Édition en retard. Dernière version conservée.")
        with open(os.environ["GITHUB_OUTPUT"], "a") as out:
            print("status=" + state, file=out)
        return
    with TemporaryDirectory() as work:
        previous = download_reference(Path(work) / "reference")
        if args.step == "confirm":
            compare_public(previous, folder)
            return
        if args.step == "publish" and already_published(previous, folder):
            print("Édition identique déjà publique, reprise des vérifications")
            return
        info = validate(folder, previous, signed=args.step == "publish")
        if args.step == "check":
            with open(os.environ["GITHUB_OUTPUT"], "a") as out:
                print("manifest=" + describe((folder / MANIFEST).read_bytes())["sha256"], file=out)
        else:
            previous_tag = "years-v1-" + read_checked(previous)[0]["date"]
            publish(folder, info, previous_tag, os.environ["GITHUB_SHA"])


if __name__ == "__main__":
    main()
