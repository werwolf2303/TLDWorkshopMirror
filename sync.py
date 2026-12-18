#!/usr/bin/env python3
"""Mirrors KolbenLP's workshop into a website folder (site/) using our own format.

Usage: sync.py [--out DIR] [--source DIR]
Without --source the upstream branch is cloned, which avoids the per-file rate limit.
"""
import argparse
import datetime
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlsplit

REPO = "https://gitlab.com/KolbenLP/WorkshopTLDMods.git"
BRANCH = "WorkshopDatabase8.6"
RAW_PREFIX = f"/KolbenLP/WorkshopTLDMods/-/raw/{BRANCH}/"
SCHEMA_VERSION = 1
MIB = 1024 * 1024
MAX_FILE = 100 * MIB   # GitHub rejects larger files
WARN_SITE = 700 * MIB
MAX_SITE = 1000 * MIB  # GitHub Pages allows 1 GB
CATEGORY_FIXES = {"moddinglibary": "modding-library", "mods of mods": "mods-of-mods"}


def slug(text):
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "entry"


def category(text):
    text = text.strip().lower()
    return CATEGORY_FIXES.get(text, slug(text))


def iso_date(text):
    """Upstream writes day/month/year or day.month.year."""
    match = re.fullmatch(r"\s*(\d{1,2})[./](\d{1,2})[./](\d{4})\s*", text or "")
    if not match:
        return None
    day, month, year = map(int, match.groups())
    try:
        return datetime.date(year, month, day).isoformat()
    except ValueError:
        return None


def load_json(path, default):
    return json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else default


def dump_json(path, data):
    path.write_text(json.dumps(data, indent=1, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")


class Mirror:
    def __init__(self, source, out):
        self.source = source.resolve()
        self.out = out
        self.problems = []
        old = load_json(out / "index.json", {"mods": [], "modpacks": []})
        self.old = {kind: {e["id"]: e for e in old[kind]} for kind in ("mods", "modpacks")}
        # upstream name -> our id, so that ids never change once assigned
        self.ids = load_json(out / "ids.json", {"mods": {}, "modpacks": {}})

    def local_file(self, url):
        """Maps an upstream raw link to the file in the clone."""
        parts = urlsplit(url)
        path = unquote(parts.path)
        if parts.netloc != "gitlab.com" or not path.startswith(RAW_PREFIX):
            raise ValueError(f"link outside the upstream branch: {url}")
        file = (self.source / path[len(RAW_PREFIX):]).resolve()
        if self.source not in file.parents or not file.is_file():
            raise ValueError(f"file not found upstream: {url}")
        if file.stat().st_size > MAX_FILE:
            raise ValueError(f"file is larger than 100 MiB: {url}")
        return file

    def store(self, file, folder):
        data = file.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        path = f"{folder}/{digest}{file.suffix.lower()}"
        target = self.out / path
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            target.write_bytes(data)
        return {"path": path, "sha256": digest, "size": len(data)}

    def installs(self, file, file_name):
        """Names of the files a download puts into the mods folder."""
        if file.suffix.lower() != ".zip":
            return [file_name]
        with zipfile.ZipFile(file) as archive:
            names = [n for n in archive.namelist() if not n.endswith("/")]
        for name in names:
            if PurePosixPath(name).is_absolute() or ".." in PurePosixPath(name).parts or "\\" in name or ":" in name:
                raise ValueError(f"unsafe path in archive: {name}")
        return names

    def entry_id(self, kind, name):
        known = self.ids[kind]
        if name not in known:
            base = candidate = slug(name)
            number = 2
            while candidate in known.values():
                candidate = f"{base}-{number}"
                number += 1
            known[name] = candidate
        return known[name]

    def convert(self, kind, raw, extra):
        entry_id = self.entry_id(kind, raw["Name"])
        old = self.old[kind].get(entry_id)
        try:
            file = self.local_file(raw["Link"])
            version = {
                "version": raw.get("Version", "").strip(),
                "released": iso_date(raw.get("Date")),
                "changelog": raw.get("Changelog", ""),
                "file": self.store(file, "files"),
                **extra(raw, file),
            }
            if version["released"] is None:
                self.problems.append(f"{raw['Name']}: unreadable date {raw.get('Date')!r}")
        except (KeyError, ValueError, OSError, zipfile.BadZipFile) as error:
            self.problems.append(f"{raw.get('Name')}: {error}" + (" (kept last good version)" if old else " (skipped)"))
            return old

        picture = None
        link = raw.get("PictureLink", "")
        if link and not link.endswith("/"):
            try:
                picture = self.store(self.local_file(link), "pictures")["path"]
            except (ValueError, OSError) as error:
                self.problems.append(f"{raw['Name']}: picture: {error}")

        # Newest first. A changed file is a new version, even if upstream kept the number
        history = [v for v in (old or {}).get("versions", []) if v["file"]["sha256"] != version["file"]["sha256"]]
        return {
            "id": entry_id,
            "name": raw["Name"],
            "author": raw.get("Author", ""),
            "description": raw.get("Description", ""),
            "picture": picture,
            "versions": [version] + history,
        }

    def run(self):
        upstream_mods = load_json(self.source / "modlist_3.json", None)["Mods"]
        upstream_packs = load_json(self.source / "Modpacks" / "modlist_3.json", None)["Mods"]
        if len(upstream_mods) < len(self.old["mods"]) / 2:
            sys.exit("Upstream lost more than half of its mods. Refusing to sync, please check it by hand")

        by_link = {m["Link"]: m["Name"] for m in upstream_mods if m.get("Link")}
        libraries = {}

        def mod_extra(raw, file):
            dependencies = []
            link = raw.get("Dependency", "").strip()
            if link:
                if link in by_link:
                    dependencies.append(self.entry_id("mods", by_link[link]))
                else:  # a library that upstream doesn't list as a mod
                    library = self.local_file(link)
                    library_id = self.entry_id("mods", library.stem.strip("_"))
                    libraries[library_id] = library
                    dependencies.append(library_id)
            return {"dependencies": dependencies, "installs": self.installs(file, raw["FileName"])}

        mods = []
        for raw in upstream_mods:
            entry = self.convert("mods", raw, mod_extra)
            if entry:
                entry["category"] = category(raw.get("Category", "other"))
                mods.append(entry)

        for library_id, library in sorted(libraries.items()):
            stored = self.store(library, "files")
            old = self.old["mods"].get(library_id, {}).get("versions", [])
            version = {"version": "", "released": None, "changelog": "", "file": stored,
                       "dependencies": [], "installs": [library.name]}
            mods.append({"id": library_id, "name": library.stem.strip("_"), "author": "", "description": "",
                         "picture": None, "category": "modding-library", "hidden": True,
                         "versions": [version] + [v for v in old if v["file"]["sha256"] != stored["sha256"]]})

        file_to_id = {}
        for mod in mods:
            for name in mod["versions"][0]["installs"]:
                file_to_id.setdefault(name, mod["id"])
        for raw in upstream_mods:  # modpack lists refer to mods by upstream FileName
            file_to_id[raw.get("FileName")] = self.entry_id("mods", raw["Name"])

        def pack_extra(raw, file):
            ids = []
            for line in file.read_text(encoding="utf-8-sig", errors="replace").splitlines():
                line = line.strip()
                if not line:
                    continue
                if line in file_to_id:
                    ids.append(file_to_id[line])
                else:
                    self.problems.append(f"modpack {raw['Name']}: unknown mod {line!r}")
            return {"mods": ids}

        packs = [e for e in (self.convert("modpacks", raw, pack_extra) for raw in upstream_packs) if e]
        self.write(mods, packs)

    def write(self, mods, packs):
        used = set()
        for entry in mods + packs:
            used.add(entry["picture"])
            used.update(v["file"]["path"] for v in entry["versions"])
        # Entries removed upstream (e.g. on the author's request) disappear from the mirror too
        for folder in ("files", "pictures"):
            for file in (self.out / folder).glob("*"):
                if f"{folder}/{file.name}" not in used:
                    file.unlink()

        self.out.mkdir(parents=True, exist_ok=True)
        dump_json(self.out / "index.json", {"schemaVersion": SCHEMA_VERSION, "mods": mods, "modpacks": packs})
        dump_json(self.out / "ids.json", self.ids)

        size = sum(f.stat().st_size for f in self.out.rglob("*")
                   if f.is_file() and ".git" not in f.relative_to(self.out).parts)
        for problem in self.problems:
            print("PROBLEM:", problem)
        print(f"{len(mods)} mods, {len(packs)} modpacks, {size / MIB:.1f} MiB, {len(self.problems)} problems")
        if size > MAX_SITE:
            sys.exit("Site is too large for GitHub Pages")
        if size > WARN_SITE:
            print("::warning::Site is close to the 1 GB limit of GitHub Pages. Time to move")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=Path(__file__).parent / "site")
    parser.add_argument("--source", type=Path, help="existing upstream checkout")
    args = parser.parse_args()

    with tempfile.TemporaryDirectory() as temp:
        source = args.source
        if source is None:
            source = Path(temp) / "upstream"
            # symlinks=false: upstream can't point us at files outside the clone
            subprocess.run(["git", "-c", "core.symlinks=false", "clone", "--quiet", "--depth", "1",
                            "--branch", BRANCH, REPO, str(source)], check=True)
        Mirror(source, args.out).run()


if __name__ == "__main__":
    main()
