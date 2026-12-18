# TLDWorkshopMirror

Mirror of the mod database for The Long Drive, used by
[TLDWorkshopRework](https://github.com/werwolf2303/TLDWorkshopRework).

The content comes from [KolbenLP's workshop](https://gitlab.com/KolbenLP/WorkshopTLDMods).
All mods belong to their authors. **If you want your mod removed, open an issue.**

`sync.py` converts the upstream lists into `index.json` every six hours. The content is stored
on the `gh-pages` branch; `main` only holds the code.
Files are named by their SHA-256 checksum. All paths in the index are relative to the index.

Run it locally with `python3 sync.py --out site`.
