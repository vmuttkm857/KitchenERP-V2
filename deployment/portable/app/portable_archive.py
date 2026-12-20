
"""Versioned, checksummed data archives for KitchenERP Portable."""

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import shutil
import stat
import tempfile
import zipfile

FORMAT = "kitchenerp-portable-backup-v1"
DUMP = "database.dump"
MANIFEST = "manifest.json"
MEDIA = "media/"
SHA = re.compile(r"[0-9a-f]{64}")
RESERVED = stat.FILE_ATTRIBUTE_REPARSE_POINT
MAX_MANIFEST = 8 * 1024 * 1024


class ArchiveError(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise ArchiveError(message)


def direct(path):
    return path.exists() and not getattr(path.lstat(), "st_file_attributes", 0) & RESERVED


def walk_files(root):
    """Refuse external attachment pointers, including NTFS junctions."""
    require(direct(root) and root.is_dir(), "Invalid data or attachment directory")
    for folder, dirs, names in os.walk(root, onerror=raise_error, followlinks=False):
        for name in dirs + names:
            require(direct(Path(folder) / name), "A directory or file is redirected")
        for name in names:
            path = Path(folder) / name
            require(path.is_file(), "Unexpected entry in backup source")
            yield path


def raise_error(error):
    raise error


def file_info(path):
    with path.open("rb") as handle:
        return {"size": os.fstat(handle.fileno()).st_size, "sha256": hashlib.file_digest(handle, "sha256").hexdigest()}


def media_info(root):
    result = {}
    for path in walk_files(root):
        relative = path.relative_to(root)
        # Production writes .<uuid>.<extension>.tmp before committing a dish image.
        if relative.parent == Path("dish-images") and re.fullmatch(r"\.[a-f0-9-]{36}\.[a-z]+\.tmp", path.name):
            continue
        result[MEDIA + relative.as_posix()] = file_info(path)
    validate_names(result)
    return result


def validate_names(names):
    folded = set()
    for name in names:
        rel = PurePosixPath(name)
        require(isinstance(name, str) and name == rel.as_posix() and not rel.is_absolute()
                and not any(part in {"", ".", ".."} or part.endswith((" ", "."))
                            or any(ord(char) < 32 or char in '<>:"\\|?*' for char in part)
                            or PureWindowsPath(part).is_reserved() for part in rel.parts),
                "Unsafe archive path")
        require(name.casefold() not in folded, "Duplicate archive path")
        folded.add(name.casefold())


def write_archive(path, dump, media_root, manifest):
    with path.open("xb") as handle:
        with zipfile.ZipFile(handle, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as archive:
            archive.write(dump, DUMP)
            for name in sorted(manifest["files"]):
                if name.startswith(MEDIA):
                    archive.write(media_root / name[len(MEDIA):], name)
            archive.writestr(MANIFEST, json.dumps(manifest, indent=2, ensure_ascii=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def write_checksum(path):
    checksum = file_info(path)["sha256"]
    with sidecar(path).open("x", encoding="ascii") as handle:
        handle.write(f"{checksum}  {path.name}\n")
        handle.flush()
        os.fsync(handle.fileno())
    return checksum


def sidecar(path):
    return path.with_name(path.name + ".sha256")


def verify_checksum(path):
    receipt = sidecar(path)
    require(direct(path) and path.is_file() and direct(receipt) and receipt.is_file()
            and receipt.stat().st_size <= 2048, "The backup archive and its .sha256 file are required")
    line = receipt.read_text("ascii").strip()
    expected, separator, filename = line.partition("  ")
    require(separator and filename == path.name and SHA.fullmatch(expected)
            and file_info(path)["sha256"] == expected, "Whole backup SHA-256 does not match")
    return expected


def read_manifest(archive):
    actual = archive.infolist()
    names = [entry.filename for entry in actual]
    validate_names(names)
    require(MANIFEST in names and archive.getinfo(MANIFEST).file_size <= MAX_MANIFEST,
            "Backup manifest is missing or oversized")
    manifest = json.loads(archive.read(MANIFEST))
    require(isinstance(manifest, dict) and manifest.get("format") == FORMAT, "Unknown backup format")
    files = manifest.get("files")
    require(isinstance(files, dict) and DUMP in files and set(names) == {MANIFEST, *files},
            "Unexpected or missing backup member")
    validate_names(files)
    for name, evidence in files.items():
        require(name == DUMP or name.startswith(MEDIA), "Backup contains a prohibited member")
        require(isinstance(evidence, dict) and type(evidence.get("size")) is int
                and evidence["size"] == archive.getinfo(name).file_size
                and SHA.fullmatch(str(evidence.get("sha256", ""))), "Invalid member checksum metadata")
    return manifest


def verify_archive(path, staging=None, *, checksum=True):
    """Read every member to EOF, checking SHA-256 and ZIP CRC, optionally extract."""
    if checksum:
        verify_checksum(path)
    if staging is not None:
        require(direct(staging) and staging.is_dir() and not any(staging.iterdir()),
                "Extraction requires a new empty directory")
    with zipfile.ZipFile(path, "r") as archive:
        manifest = read_manifest(archive)
        if staging is not None:
            required = sum(item["size"] for item in manifest["files"].values())
            require_space(staging, required)
        for name, evidence in manifest["files"].items():
            target = None if staging is None else staging.joinpath(*PurePosixPath(name).parts)
            if target is not None:
                require(target.resolve().is_relative_to(staging.resolve()), "Unsafe extraction destination")
                target.parent.mkdir(parents=True, exist_ok=True)
            digest = hashlib.sha256()
            with archive.open(name) as incoming:
                if name == DUMP:
                    header = incoming.read(5)
                    require(header == b"PGDMP", "Payload is not a PostgreSQL custom archive")
                else:
                    header = b""
                digest.update(header)
                size = len(header)
                output = None if target is None else target.open("xb")
                try:
                    if output is not None:
                        output.write(header)
                    for block in iter(lambda: incoming.read(1024 * 1024), b""):
                        digest.update(block)
                        size += len(block)
                        if output is not None:
                            output.write(block)
                    if output is not None:
                        output.flush()
                        os.fsync(output.fileno())
                finally:
                    if output is not None:
                        output.close()
            require(size == evidence["size"] and digest.hexdigest() == evidence["sha256"],
                    f"Member SHA-256 does not match: {name}")
    return manifest


def require_space(path, required):
    minimum = required + 64 * 1024 * 1024
    require(shutil.disk_usage(path).free >= minimum, f"Insufficient space ({minimum:,} bytes required with reserve)")


@contextmanager
def scratch(parent):
    require(direct(parent) and parent.is_dir(), "Temporary parent is redirected")
    parent = parent.resolve()
    directory = Path(tempfile.mkdtemp(prefix=".phase4-", dir=parent))
    require(directory.resolve() == directory and directory.parent == parent, "Unexpected temporary path")
    try:
        yield directory
    finally:
        require(direct(directory) and directory.resolve() == directory and directory.parent == parent,
                "Temporary directory changed identity; retained for inspection")
        shutil.rmtree(directory)
