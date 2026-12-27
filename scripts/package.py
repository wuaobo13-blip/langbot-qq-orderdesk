"""Build a LangBot package from reviewed paths only. No git or external libraries needed."""

from argparse import ArgumentParser
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
FILENAME = "community-OrderDesk-1.0.0.lbpkg"
RUNTIME = (
    "manifest.yaml",
    "main.py",
    "order_config.py",
    "order_desk.py",
    "order_chat.py",
    "market.py",
    "support_alert.py",
    "assets/icon.svg",
    "components/__init__.py",
    "components/event_listener/__init__.py",
    "components/event_listener/default.py",
    "components/event_listener/default.yaml",
    "LICENSE",
)


def package(directory):
    files = {}
    for name in RUNTIME:
        path = ROOT / name
        if not path.is_file() or path.is_symlink() or path.resolve() != path:
            raise ValueError(f"Missing file or unexpected link: {name}")
        files[name] = path.read_bytes()
    if b"version: 1.0.0" not in files["manifest.yaml"]:
        raise ValueError("Update the package filename and version check for the new release.")
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / FILENAME
    if target.is_symlink():
        raise ValueError("Refusing to overwrite a symbolic link.")
    with ZipFile(target, "w", compression=ZIP_DEFLATED) as archive:
        for name, body in files.items():
            entry = ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            entry.create_system = 3
            entry.external_attr = 0o100644 << 16
            archive.writestr(entry, body, compress_type=ZIP_DEFLATED, compresslevel=9)
    return target


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=ROOT / "dist")
    print(package(parser.parse_args().output_dir))
