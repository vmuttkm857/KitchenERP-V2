"""Build and verify a Windows Portable package without using a deployed app tree."""

import argparse
import ast
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile


SOURCE_PATHS = (
    "frontend/src", "frontend/tests", "frontend/index.html", "frontend/package.json",
    "frontend/pnpm-lock.yaml", "frontend/tsconfig.app.json", "frontend/tsconfig.json",
    "frontend/tsconfig.node.json", "frontend/vite.config.ts",
    "backend/app", "backend/migrations", "backend/alembic.ini",
    "backend/pyproject.toml", "deployment/portable",
)
TOOLS = tuple(f"portable_{name}.py" for name in (
    "launcher", "common", "db", "setup", "backend", "backup", "archive",
))
COMMANDS = tuple(f"{verb} KitchenERP.cmd" for verb in ("啟動", "停止", "備份", "還原"))
ASSET = re.compile(r'(?:src|href)="(/assets/[^"]+)"')
PRIVATE_NAMES = {
    "backups", "data", "logs", "restores", "node_modules", ".git", ".pgpass",
    "pgpass.conf", "identity.json", "pg_version", "pg_control",
}
PRIVATE_SUFFIXES = {".dump", ".backup", ".pem", ".key", ".pfx", ".p12", ".sqlite", ".sqlite3"}


def private_path(name):
    parts = name.lower().split("/")
    # stdlib and installed dependencies legitimately contain directories named data.
    reserved = PRIVATE_NAMES - {"data"} if parts[0] == "runtime" else PRIVATE_NAMES
    return any(part.startswith(".env") or part in reserved for part in parts) or Path(parts[-1]).suffix in PRIVATE_SUFFIXES


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def safe_files(root):
    require(root.is_dir() and not is_link(root), f"Missing or linked directory: {root.name}")
    for current, dirs, files in os.walk(root):
        for name in dirs + files:
            path = Path(current) / name
            require(not is_link(path), "Links and reparse points are forbidden in package inputs")
        for name in files:
            path = Path(current) / name
            require(path.is_file(), "Package inputs must be regular files")
            yield path.relative_to(root).as_posix(), path


def is_link(path):
    info = path.lstat()
    return path.is_symlink() or bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8")


def inventory(root):
    return {name: digest(path) for name, path in safe_files(root)}


def fingerprint(entries):
    return hashlib.sha256("".join(f"{name}\0{entries[name]}\n" for name in sorted(entries)).encode()).hexdigest()


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args])


def export_source(args, source, archive_path):
    require(re.fullmatch(r"[0-9a-f]{40}", args.commit), "Use the full lowercase Git commit SHA")
    require(git(args.repo, "rev-parse", f"{args.commit}^{{commit}}").decode().strip() == args.commit, "Commit mismatch")
    tracked = set(git(args.repo, "ls-tree", "-r", "-z", "--name-only", args.commit, "--", *SOURCE_PATHS).decode().split("\0"))
    tracked.discard("")
    git(args.repo, "archive", "--format=tar", f"--output={archive_path}", args.commit, "--", *sorted({p for p in SOURCE_PATHS if any(x == p or x.startswith(p + "/") for x in tracked)}))
    source.mkdir()
    with tarfile.open(archive_path) as archive:
        require(all(member.isfile() or member.isdir() for member in archive.getmembers()), "Git archive contains links or special files")
        archive.extractall(source, filter="data")
    baseline = inventory(source)
    require(set(baseline) == tracked, "Git archive file inventory differs from the selected commit")
    require(not any(map(private_path, baseline)), "Source contains private or build-only paths")
    if args.development_source is not None:
        dev = args.development_source.resolve(strict=True)
        require(dev != args.repo.resolve() and not (dev / ".git").exists(), "Use a separate exported development source")
        for name in tracked:
            old = dev / name
            require(old.is_file() and not is_link(old), f"Missing development source file: {name}")
            shutil.copyfile(old, source / name)
        for rel, path in safe_files(dev / "deployment/portable"):
            require(
                not any(part.startswith(".") or part == "__pycache__" for part in Path(rel).parts)
                and path.suffix.lower() in {".py", ".cmd", ".md", ".json", ".txt", ".license", ""}
                and (path.suffix or rel.startswith("metadata/frontend-licenses/")),
                "Unexpected file under development deployment/portable",
            )
            destination = source / "deployment/portable" / rel
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, destination)
    require((source / "deployment/portable/runtime-lock.json").is_file(), "Selected clean commit does not contain the Phase 2 packaging tools")
    if args.development_source is None:
        require(digest(Path(__file__)) == baseline["deployment/portable/build.py"], "Run build.py exported from the selected commit")
    files = inventory(source)
    require(not any(map(private_path, files)), "Source contains private or build-only paths")
    return files, baseline != files


def migration_head(versions):
    graph = {}
    for path in versions.glob("*.py"):
        fields = {}
        for item in ast.parse(path.read_bytes()).body:
            target = item.target if isinstance(item, ast.AnnAssign) else item.targets[0] if isinstance(item, ast.Assign) else None
            if isinstance(target, ast.Name) and target.id in {"revision", "down_revision"}:
                fields[target.id] = ast.literal_eval(item.value)
        if "revision" in fields:
            revision = fields["revision"]
            require(revision not in graph, "Duplicate Alembic revision")
            parents = fields["down_revision"]
            graph[revision] = (parents,) if isinstance(parents, str) else parents or ()
    referenced = {parent for parents in graph.values() for parent in parents}
    heads = graph.keys() - referenced
    require(len(heads) == 1 and referenced <= graph.keys(), "Missing parent or multiple Alembic heads")
    head = heads.pop()
    visited, pending = set(), [head]
    while pending:
        current = pending.pop()
        if current not in visited:
            visited.add(current)
            pending.extend(graph[current])
    require(visited == graph.keys() and sum(not parents for parents in graph.values()) == 1, "Incomplete Alembic history")
    return head


def build_frontend(frontend, args, lock, environment):
    if args.offline_modules is None:
        pnpm = ["node", str(args.pnpm_entry.resolve(strict=True))]
        version = subprocess.check_output([*pnpm, "--version"], env=environment, text=True).strip()
        require(version == lock["frontend_pnpm"], "pnpm version differs from the runtime lock")
        install = [*pnpm, "install", "--frozen-lockfile"]
        if args.store_dir:
            install.extend(["--store-dir", str(args.store_dir.resolve())])
        if not args.online:
            install.append("--offline")
        subprocess.run(install, cwd=frontend, env=environment, check=True)
        subprocess.run([*pnpm, "run", "build"], cwd=frontend, env=environment, check=True)
        return {"mode": "pnpm frozen-lockfile", "pnpm_version": version,
                "pnpm_cli_sha256": digest(args.pnpm_entry)}

    modules = args.offline_modules.resolve(strict=True)
    require((modules / ".pnpm/lock.yaml").read_text(encoding="utf-8") == (frontend / "pnpm-lock.yaml").read_text(encoding="utf-8"), "Installed dependency lock does not match the selected source")
    node_modules = frontend / "node_modules"
    node_modules.mkdir()
    package = json.loads((frontend / "package.json").read_bytes())
    packages = {}
    for directory in (modules / ".pnpm").glob("*/node_modules"):
        for root in directory.iterdir():
            for entry in (root.iterdir() if root.name.startswith("@") else (root,)):
                if not (entry / "package.json").is_file():
                    continue
                actual = entry.resolve(strict=True)
                require(actual.is_relative_to(modules), "Dependency resolves outside the selected node_modules")
                info = json.loads((actual / "package.json").read_bytes())
                name = info["name"]
                require(re.fullmatch(r"(?:@[a-z0-9-]+/)?[a-z0-9-]+", name), "Unexpected dependency name")
                require(packages.setdefault(name, actual) == actual, "Offline snapshot includes multiple resolutions; use frozen pnpm install")
    expected = json.loads((frontend.parent / "deployment/portable/metadata/frontend-dependencies.json").read_bytes())
    require({name: json.loads((path / "package.json").read_bytes())["version"] for name, path in packages.items()}
            == {item["name"]: item["version"] for item in expected}, "Installed dependency versions differ from the reviewed snapshot")
    for name, actual in packages.items():
        for rel, path in safe_files(actual):
            target = node_modules / name / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)
    require(package["scripts"]["build"] == "tsc -b && vite build", "Offline developer command no longer matches package.json")
    for entry, flags in (("typescript/bin/tsc", ["-b"]), ("vite/bin/vite.js", ["build"])):
        subprocess.run(["node", str(node_modules / entry), *flags], cwd=frontend, env=environment, check=True)
    return {"mode": "developer dependency snapshot (matching installed lockfile)"}


def verify(package):
    manifest_path = package / "release-manifest.json"
    manifest = json.loads(manifest_path.read_bytes())
    expected = manifest["artifact_file_sha256"]
    actual = inventory(package)
    actual.pop("SHA256SUMS.txt")
    manifest_hash = actual.pop(manifest_path.name)
    require(expected == actual, "Artifact SHA-256 or file inventory differs")
    checksums = {**expected, manifest_path.name: manifest_hash}
    require((package / "SHA256SUMS.txt").read_text(encoding="utf-8") == checksums_text(checksums), "SHA-256 checklist differs")
    require(not any(map(private_path, actual)), "Package contains private or build-only paths")
    return len(expected)


def checksums_text(checksums):
    return "".join(f"{checksums[name]}  {name}\n" for name in sorted(checksums))


def build(args):
    require(args.development_source is not None or args.offline_modules is None, "Installed dependencies are supported only for development packages")
    require(args.offline_modules is not None or args.pnpm_entry is not None, "Specify the pinned pnpm CLI entry file")
    require(re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:-[A-Za-z0-9.-]+)?", args.version), "Invalid release version")
    out = args.output.resolve()
    require(not out.exists() and not out.is_relative_to(args.runtime.resolve()), "Use a new output directory outside the input Runtime")
    out.parent.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="portable-build-", dir=out.parent))
    print(f"BUILD_WORKSPACE={work}", flush=True)
    source, package = work / "source", work / "package"
    sources, dirty = export_source(args, source, work / "source.tar")
    portable = source / "deployment/portable"
    lock = json.loads((portable / "runtime-lock.json").read_bytes())
    runtime = {"runtime/" + name: value for name, value in inventory(args.runtime).items()}
    require(len(runtime) == lock["files"] and fingerprint(runtime) == lock["tree_sha256"], "Runtime files do not match the pinned tree")
    environment = {k: os.environ[k] for k in (
        "PATH", "SystemRoot", "WINDIR", "ComSpec", "PATHEXT", "USERPROFILE", "LOCALAPPDATA", "APPDATA",
    ) if k in os.environ}
    scratch = work / "temp"
    scratch.mkdir()
    npm_config = work / "empty.npmrc"
    npm_config.touch()
    environment.update(
        VITE_API_BASE_URL="/api/v1", TEMP=str(scratch), TMP=str(scratch),
        NPM_CONFIG_USERCONFIG=str(npm_config), NPM_CONFIG_GLOBALCONFIG=str(npm_config),
        NPM_CONFIG_REGISTRY="https://registry.npmjs.org",
    )
    dependency_mode = build_frontend(source / "frontend", args, lock, environment)
    dist = source / "frontend/dist"
    assets = ASSET.findall((dist / "index.html").read_text(encoding="utf-8"))
    require({Path(asset).suffix for asset in assets} >= {".js", ".css"}, "Built index must reference JS and CSS")
    require(all(".." not in Path(asset).parts and (dist / asset.lstrip("/")).is_file() for asset in assets), "Built index references a missing asset")
    for name in ("app", "migrations"):
        shutil.copytree(source / "backend" / name, package / "app/backend" / name)
    for name in ("alembic.ini", "pyproject.toml"):
        shutil.copyfile(source / "backend" / name, package / "app/backend" / name)
    shutil.copytree(dist, package / "app/frontend")
    for name in TOOLS:
        shutil.copyfile(portable / "app" / name, package / "app" / name)
    for name in COMMANDS:
        shutil.copyfile(portable / name, package / name)
    shutil.copytree(portable / "metadata", package / "config")
    shutil.copyfile(portable / "portable.example.json", package / "config/portable.json")
    shutil.copyfile(portable / "runtime-lock.json", package / "config/runtime-lock.json")
    shutil.copyfile(source / "frontend/pnpm-lock.yaml", package / "config/frontend-pnpm-lock.yaml")
    shutil.copyfile(portable / "README.md", package / "README.md")
    # The upstream CPython suite includes fixture private keys. The app does not use it.
    published_runtime = {name[8:]: value for name, value in runtime.items()
                         if not name.startswith("runtime/python/Lib/test/")}
    for name in published_runtime:
        destination = package / "runtime" / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(args.runtime / name, destination)
    require(inventory(package / "runtime") == published_runtime, "Copied Runtime differs from validated input")
    require(list((package / "app/backend/app/domains/exports/assets").glob("*.ttf")), "Required PDF font missing")
    head = migration_head(package / "app/backend/migrations/versions")
    dev = args.development_source is not None
    version = f"{args.version}-portable-dev" if dev else args.version
    # Keep the existing backup metadata filename and format for the inherited restore tool.
    write_json(package / "config/phase4-version.json", {
        "application_version": version, "source_commit": args.commit,
        "postgres_major": int(lock["postgresql"].split(".")[0]), "backup_format": lock["backup_format"],
    })
    hashes = inventory(package)
    manifest = {
        "release_channel": "development" if dev else "portable", "release_version": version,
        "package_status": "development-test" if dev else "release-candidate", "official_release": False,
        "source_commit": args.commit, "frontend_commit": args.commit,
        "backend_commit": args.commit, "source_dirty": dirty, "source_file_sha256": sources,
        "alembic_head": head, "python_version": lock["python"], "postgresql_version": lock["postgresql"],
        "portable_runtime_version": lock["runtime_version"], "backup_format_version": lock["backup_format"],
        "runtime_input_tree_sha256": lock["tree_sha256"],
        "frontend_dependencies": {**dependency_mode, "lockfile_sha256": digest(source / "frontend/pnpm-lock.yaml")},
        "build_date_utc": datetime.now(timezone.utc).isoformat(),
        "artifact_file_sha256": hashes,
    }
    path = package / "release-manifest.json"
    write_json(path, manifest)
    (package / "SHA256SUMS.txt").write_text(checksums_text({**hashes, path.name: digest(path)}), encoding="utf-8")
    count = verify(package)
    package.rename(out)
    print(f"PORTABLE_PACKAGE_INTEGRITY=PASS; FILES={count}; OUTPUT={out}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(required=True, dest="command")
    package = sub.add_parser("build")
    for name in ("repo", "runtime", "output", "development-source", "pnpm-entry", "offline-modules", "store-dir"):
        package.add_argument(f"--{name}", type=Path, required=name in {"repo", "runtime", "output"})
    package.add_argument("--commit", required=True)
    package.add_argument("--version", required=True)
    package.add_argument("--online", action="store_true")
    check = sub.add_parser("verify")
    check.add_argument("package", type=Path)
    args = parser.parse_args()
    if args.command == "build":
        build(args)
    else:
        print(f"PORTABLE_PACKAGE_INTEGRITY=PASS; FILES={verify(args.package)}")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        raise SystemExit(f"PORTABLE_BUILD_STOP: {exc}") from None
