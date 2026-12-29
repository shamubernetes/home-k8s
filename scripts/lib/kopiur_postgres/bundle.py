"""Bundle integrity and paired filetree archive member validation."""
from __future__ import annotations

import hashlib
from pathlib import Path
import tarfile

from .validators import WHISPARR_CONSISTENCY


def verify_bundle(root):
    root = Path(root)
    if root.is_symlink() or any(
        (root / name).is_symlink() for name in ("current", "COMPLETE", "current/SHA256SUMS")
    ):
        raise ValueError("unsafe bundle path")
    if (root / "COMPLETE").read_text() != "complete\n":
        raise ValueError("bundle is incomplete")
    current = root / "current"
    expected = set()
    for line in (current / "SHA256SUMS").read_text().splitlines():
        digest, name = line.split("  ", 1)
        name = name.removeprefix("./")
        if Path(name).name != name or name in expected:
            raise ValueError("unsafe or duplicate artifact")
        path = current / name
        if path.is_symlink() or not path.is_file():
            raise ValueError("missing or unsafe artifact")
        with path.open("rb") as handle:
            actual = hashlib.file_digest(handle, "sha256").hexdigest()
        if actual != digest:
            raise ValueError("artifact checksum mismatch")
        expected.add(name)
    metadata = (current / "metadata").read_text().splitlines()
    databases = [
        line.split()[0].split("=", 1)[1] for line in metadata if line.startswith("database=")
    ]
    if not databases or len(set(databases)) != len(databases):
        raise ValueError("missing or duplicate database inventory")
    required = {"application-config", "metadata"}
    consistency = [line for line in metadata if line.startswith("consistency=")]
    if len(consistency) != 1:
        raise ValueError("missing or ambiguous consistency contract")
    whisparr = consistency[0] in WHISPARR_CONSISTENCY
    coherent = "format=2" in metadata and (
        "consistency=single-db-stable-filetree" in metadata or whisparr
    )
    if coherent:
        if whisparr and databases != ["whisparrv3_main", "whisparrv3_logs"]:
            raise ValueError("Whisparr bundle has an unexpected database inventory")
        if not whisparr and len(databases) != 1:
            raise ValueError("coherent bundle contains multiple databases")
        required.update(("application-state.tar", "filetree.sha256"))
    for database in databases:
        if not database or any(c not in "abcdefghijklmnopqrstuvwxyz0123456789_" for c in database):
            raise ValueError("unsafe database name")
        required.update((database + ".dump", database + ".toc"))
    if expected != required:
        raise ValueError("bundle inventory differs from metadata")
    if not coherent and (
        "format=1" not in metadata or "consistency=per-database-snapshot-before-pvc" not in metadata
    ):
        raise ValueError("unsupported recovery contract")
    if coherent:
        fingerprint = (current / "filetree.sha256").read_text()
        if (
            len(fingerprint) != 65
            or fingerprint[-1] != "\n"
            or any(c not in "0123456789abcdef" for c in fingerprint[:-1])
        ):
            raise ValueError("invalid filetree fingerprint")
        with tarfile.open(current / "application-state.tar", mode="r:") as archive:
            validate_tree_members(archive)
    return databases


def validate_tree_members(archive, capacity=None):
    names = set()
    total = 0
    for member in archive:
        path = Path(member.name)
        name = str(path)
        if (
            path.is_absolute()
            or ".." in path.parts
            or name in names
            or (path.parts and path.parts[0] == ".kopiur-postgres")
            or not (member.isfile() or member.isdir())
            or member.size < 0
        ):
            raise ValueError("unsafe filetree archive member")
        names.add(name)
        total += member.size
        if capacity is not None and total > capacity:
            raise ValueError("filetree exceeds isolated restore capacity")
    if not names:
        raise ValueError("empty filetree archive")
