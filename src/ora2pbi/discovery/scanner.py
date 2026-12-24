"""Deterministic, content-safe file scanning for Oracle Reports inputs."""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass
from pathlib import Path

from ora2pbi.discovery.config import DiscoveryConfig

REPORT_EXTENSIONS = {".rdf", ".rex", ".jsp", ".rep"}
EXTRACTED_EXTENSIONS = {".xml", ".pld"}
LIBRARY_EXTENSIONS = {".pll", ".pld"}
_XML_REPORT_ROOT = re.compile(rb"<(?:[A-Za-z_][\w.-]*:)?report(?:\s|>)", re.I)
_SIMILARITY_TOKEN = re.compile(r"[\w$#]+", re.UNICODE)
_TEXT_EXTENSIONS = {".csv", ".sql", ".pls", ".pks", ".pkb", ".pld", ".xml", ".rex", ".jsp"}
_SHINGLE_WIDTH = 5
_SHINGLE_BASE = 1_000_003
_SHINGLE_MASK = (1 << 64) - 1
_EXTENSION_TYPES = {
    ".rdf": "oracle-reports-rdf",
    ".rex": "oracle-reports-rex",
    ".rep": "oracle-reports-rep",
    ".pll": "oracle-library-pll",
    ".pld": "oracle-library-pld",
    ".jsp": "oracle-reports-jsp",
    ".sql": "oracle-sql",
    ".pls": "oracle-plsql",
    ".pks": "oracle-package-specification",
    ".pkb": "oracle-package-body",
    ".pdf": "reference-pdf",
    ".xlsx": "reference-xlsx",
    ".csv": "metadata-csv",
    ".png": "external-image",
    ".jpg": "external-image",
    ".jpeg": "external-image",
    ".gif": "external-image",
    ".bmp": "external-image",
    ".ttf": "external-font",
    ".otf": "external-font",
}


@dataclass(frozen=True)
class ScannedFile:
    relative_path: str
    extension: str
    size_bytes: int
    sha256: str | None
    file_type: str
    status: str
    readable: bool = True
    content: bytes | None = None


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _classify(path: Path, content: bytes | None) -> tuple[str, str]:
    extension = path.suffix.casefold()
    if extension == ".xml":
        if content is None:
            return "oracle-reports-xml", "invalid_xml"
        if _XML_REPORT_ROOT.search(content):
            return "oracle-reports-xml", "discovered"
        return "xml-unclassified", "inventory_only"
    file_type = _EXTENSION_TYPES.get(extension, "unsupported")
    if extension in REPORT_EXTENSIONS:
        return file_type, "needs_extraction" if extension != ".rep" else "inventory_only"
    if extension in LIBRARY_EXTENSIONS:
        return file_type, "needs_extraction" if extension == ".pll" else "available"
    return file_type, "available" if file_type != "unsupported" else "unsupported"


def scan_input(root: Path, config: DiscoveryConfig) -> list[ScannedFile]:
    """Hash files without following symlinks; retain only bounded text for census."""
    if not root.is_dir():
        return []
    records: list[ScannedFile] = []

    def unreadable(path: Path) -> None:
        records.append(
            ScannedFile(
                path.relative_to(root).as_posix(),
                path.suffix.casefold(),
                0,
                None,
                "unsupported",
                "unreadable",
                readable=False,
            )
        )

    for current, directories, filenames in os.walk(
        root, followlinks=False, onerror=lambda error: unreadable(Path(error.filename))
    ):
        directories[:] = sorted(
            name for name in directories if not (Path(current) / name).is_symlink()
        )
        for filename in sorted(filenames):
            path = Path(current) / filename
            relative_path = path.relative_to(root).as_posix()
            if filename == ".gitkeep":
                continue
            if path.is_symlink() or not path.is_file():
                unreadable(path)
                continue
            try:
                size = path.stat().st_size
                digest = _sha256(path)
                extension = path.suffix.casefold()
                content = None
                if size <= max(config.max_similarity_bytes, config.max_xml_bytes):
                    if extension in _TEXT_EXTENSIONS or extension == ".xml":
                        content = path.read_bytes()
                file_type, status = _classify(path, content)
            except OSError:
                unreadable(path)
                continue
            records.append(
                ScannedFile(
                    relative_path, extension, size, digest, file_type, status, content=content
                )
            )
    return sorted(records, key=lambda item: item.relative_path.casefold())


def exact_duplicate_groups(files: list[ScannedFile]) -> list[list[str]]:
    by_hash: dict[str, list[str]] = {}
    for item in files:
        if item.sha256 is not None:
            by_hash.setdefault(item.sha256, []).append(item.relative_path)
    return [sorted(paths, key=str.casefold) for paths in by_hash.values() if len(paths) > 1]


def _similarity_shingles(item: ScannedFile, limit: int) -> dict[int, int] | None:
    if item.content is None or item.size_bytes > limit or item.extension not in _TEXT_EXTENSIONS:
        return None
    try:
        text = item.content.decode("utf-8-sig").casefold()
    except UnicodeDecodeError:
        return None
    tokens = _SIMILARITY_TOKEN.findall(text)
    if not tokens:
        return {}

    token_cache: dict[str, int] = {}
    token_hashes: list[int] = []
    for token in tokens:
        token_hash = token_cache.get(token)
        if token_hash is None:
            token_hash = int.from_bytes(
                hashlib.blake2b(
                    token.encode("utf-8"), digest_size=8, person=b"ora2pbi"
                ).digest(),
                "big",
            )
            token_cache[token] = token_hash
        token_hashes.append(token_hash)

    width = min(_SHINGLE_WIDTH, len(token_hashes))
    highest_place = pow(_SHINGLE_BASE, width - 1, 1 << 64)
    rolling = 0
    for token_hash in token_hashes[:width]:
        rolling = (rolling * _SHINGLE_BASE + token_hash) & _SHINGLE_MASK
    shingles = {rolling: 1}
    for index in range(width, len(token_hashes)):
        outgoing = token_hashes[index - width]
        rolling = (rolling - outgoing * highest_place) & _SHINGLE_MASK
        rolling = (rolling * _SHINGLE_BASE + token_hashes[index]) & _SHINGLE_MASK
        shingles[rolling] = shingles.get(rolling, 0) + 1
    return shingles


def near_duplicate_pairs(
    files: list[ScannedFile], config: DiscoveryConfig
) -> list[tuple[str, str]]:
    candidates = sorted(
        (
            item
            for item in files
            if item.file_type == "oracle-reports-xml" or item.extension in REPORT_EXTENSIONS
        ),
        key=lambda value: (value.relative_path.casefold(), value.relative_path),
    )
    indexed: list[tuple[ScannedFile, int]] = []
    postings: dict[int, list[tuple[int, int]]] = {}
    pairs: list[tuple[str, str]] = []
    for right in candidates:
        shingles = _similarity_shingles(right, config.max_similarity_bytes)
        if not shingles:
            indexed.append((right, 0))
            continue

        right_index = len(indexed)
        eligible_indices = {
            index
            for index, (left, _) in enumerate(indexed)
            if left.sha256 != right.sha256
            and min(left.size_bytes, right.size_bytes)
            / max(left.size_bytes, right.size_bytes, 1)
            >= 0.75
        }
        intersections: dict[int, int] = {}
        for shingle, right_count in shingles.items():
            for left_index, left_count in postings.get(shingle, ()):
                if left_index in eligible_indices:
                    intersections[left_index] = intersections.get(left_index, 0) + min(
                        left_count, right_count
                    )

        right_total = sum(shingles.values())
        for left_index, intersection in intersections.items():
            left, left_total = indexed[left_index]
            union = left_total + right_total - intersection
            ratio = intersection / union if union else 1.0
            if ratio >= config.near_duplicate_threshold:
                pairs.append((left.relative_path, right.relative_path))

        indexed.append((right, right_total))
        for shingle, count in shingles.items():
            postings.setdefault(shingle, []).append((right_index, count))

    return sorted(
        pairs,
        key=lambda pair: (
            pair[0].casefold(),
            pair[0],
            pair[1].casefold(),
            pair[1],
        ),
    )


def classify_report_name(path: str) -> tuple[str | None, str | None]:
    """Return one deterministic built-in decision rule for a report file name."""
    stem = Path(path).stem.casefold()
    if re.search(r"(?:^|_)(?:bak|backup|old|orig|copy|save)(?:_?\d+)?$", stem):
        return "EX-001", "Report name matches a backup or copy suffix"
    if re.search(r"(?:^|_)(?:test|temp)(?:_|$)", stem):
        return "FL-001", "Report name contains a test or temporary marker"
    if re.search(r"(?:19|20)\d{6}(?:$|_)", stem):
        return "FL-002", "Report name contains a date-like suffix"
    return None, None
