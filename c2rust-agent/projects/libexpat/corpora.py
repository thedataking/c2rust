import shutil
import urllib.request
from pathlib import Path
from zipfile import ZipFile

BASE = "https://storage.googleapis.com/expat-backup.clusterfuzz-external.appspot.com"
TARGETS = ("parse", "parsebuffer")


def inputs(archives: list[Path], work: Path, full: bool, offline: bool):
    cases = {}
    for target, archive in zip(TARGETS, archives, strict=True):
        if not archive.exists():
            if offline:
                raise SystemExit(f"missing corpus {archive}")
            archive.parent.mkdir(parents=True, exist_ok=True)
            url = f"{BASE}/corpus/libFuzzer/expat_xml_{target}_fuzzer_UTF-8/public.zip"
            with (
                urllib.request.urlopen(url, timeout=60) as src,
                archive.with_suffix(".part").open("wb") as out,
            ):
                shutil.copyfileobj(src, out)
            archive.with_suffix(".part").rename(archive)

        dest = work / target
        dest.mkdir()
        with ZipFile(archive) as z:
            names = sorted(n for n in z.namelist() if not n.endswith("/"))
            if not names:
                raise SystemExit(f"empty corpus {archive}")
            for i, name in enumerate(names):
                if full or i < 512 or name.startswith("regressions/"):
                    # Use the path sanitized by zipfile, never the raw member name.
                    cases[f"{target}/{name}"] = Path(z.extract(name, dest))
    return cases
