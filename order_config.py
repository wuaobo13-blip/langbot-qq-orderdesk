"""Load the operator's private catalog. All monetary values are integer cents."""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit


def cents(value):
    raw = str(value)
    if not re.fullmatch(r"[0-9]{1,6}(?:\.[0-9]{1,2})?", raw):
        raise ValueError("Invalid price")
    result = int(Decimal(raw) * 100)
    if result <= 0:
        raise ValueError("Expected a positive price")
    return result


def yuan(fen):
    return str(fen // 100) if fen % 100 == 0 else f"{fen // 100}.{fen % 100:02d}"


@dataclass(frozen=True)
class Product:
    key: str
    title: str
    aliases: tuple[str, ...]
    sale: int
    cost: int
    terms: str
    warranty: str
    delivery: str
    url: str


def private_dir(cfg):
    path = Path(cfg["store_dir"])
    if not path.is_absolute() or not path.is_dir():
        raise ValueError("Create an absolute private directory first")
    path = path.resolve()
    source = Path(__file__).resolve().parent
    if path.is_relative_to(source) or source.is_relative_to(path):
        raise ValueError("Keep private data outside the plugin directory")
    return path


def private_file(root, name):
    if not re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,95}", name):
        raise ValueError("Expected a plain file name")
    path = root / name
    if path.is_symlink() or path.resolve().parent != root:
        raise ValueError("Private file may not point outside the data directory")
    return path


def field(value, length, required=False):
    if (
        not isinstance(value, str)
        or len(value) > length
        or any(unicodedata.category(c).startswith("C") or c in "<>[]" for c in value)
    ):
        raise ValueError("Invalid catalog field")
    if required and not value.strip():
        raise ValueError("Missing catalog field")
    return value.strip()


def link(value):
    text = field(value, 1024, required=True)
    url = urlsplit(text)
    if (
        url.scheme != "https"
        or not url.hostname
        or url.username is not None
        or re.search(r"[\s\\]", text)
    ):
        raise ValueError("Expected an HTTPS link without credentials")
    return text


def _aliases(row):
    names = row.get("aliases", [])
    if not isinstance(names, list) or len(names) > 12:
        raise ValueError("Invalid aliases")
    return tuple(field(n, 36, True) for n in names)


def token(name):
    return re.sub(r"\s", "", unicodedata.normalize("NFKC", name).casefold())


def _unique(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise ValueError("Duplicate configuration key")
        out[k] = v
    return out


def catalog(cfg):
    root = private_dir(cfg)
    file = private_file(root, "catalog.json")
    if file.stat().st_size > 256 * 1024:
        raise ValueError("Oversize catalog")
    doc = json.loads(file.read_text("utf-8-sig"), parse_float=Decimal, object_pairs_hook=_unique)
    items, methods, images = [], {}, {}
    ids, names, product_words, payment_words = set(), set(), set(), set()
    if not 1 <= len(doc["products"]) <= 40 or not 1 <= len(doc["methods"]) <= 8:
        raise ValueError("Expected 1 to 40 products and 1 to 8 methods")
    for row in doc["products"]:
        key = row["key"]
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,35}", key) or key.casefold() in ids:
            raise ValueError("Invalid or duplicate SKU")
        ids.add(key.casefold())
        title = field(row["title"], 36, True)
        if token(title) in names or token(title).isdigit():
            raise ValueError("Expected unique, non-numeric product names")
        names.add(token(title))
        aliases = _aliases(row)
        product_words.update(token(n) for n in (title, *aliases))
        cost = row.get("cost", "0")
        cost = 0 if re.fullmatch(r"0(?:\.0{1,2})?", str(cost)) else cents(cost)
        url = link(row["url"]) if row.get("url") else ""
        items.append(
            Product(
                key,
                title,
                aliases,
                cents(row["sale"]),
                cost,
                field(row.get("terms", ""), 350),
                field(row.get("warranty", ""), 350),
                field(row.get("delivery", ""), 350),
                url,
            )
        )
    for row in doc["methods"]:
        name = field(row["name"], 24, True)
        aliases = _aliases(row)
        for word in (name, *aliases):
            normalized = token(word)
            if normalized.isdigit() or normalized in payment_words | product_words:
                raise ValueError("Ambiguous payment method")
            payment_words.add(normalized)
        image = private_file(root, row["image"])
        if image.suffix.lower() != ".png" or image in images.values():
            raise ValueError("Use a distinct PNG filename per method")
        methods[name] = aliases
        images[name] = image
    return items, methods, images


def products(cfg):
    return catalog(cfg)[0]


def image_bytes(path):
    if path.is_symlink() or path.stat().st_size > 4_000_000:
        raise ValueError("Invalid image path or size")
    data = path.read_bytes()
    if not data.startswith(b"\x89PNG\r\n\x1a\n") or not data.endswith(b"IEND\xaeB\x60\x82"):
        raise ValueError("Expected PNG image")
    return data
