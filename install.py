"""Copy a verified template without copying its state or changing project work."""

import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import uuid


CODE = ("run.py", "runner.py", "state.py", "protocol.py", "agents.py", "install.py", "lifecycle.py",
        "workspace.py", "stdio_adapter.py", "README.md", "DESIGN.md", "AGENTS.md", "prompts.md", ".gitignore", "VERSION")
EDITABLE = ("config.json", "goal.md", "problems.md", "ideas.md", "changelog.md", "ledger.md")
MARKER = ".steadyloop-install.json"
SEAL = ".template-lock.json"


def file_hash(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_version(source):
    version = (Path(source) / "VERSION").read_text(encoding="ascii").strip()
    if not re.fullmatch(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)", version):
        raise ValueError("invalid VERSION; expected MAJOR.MINOR.PATCH")
    return version


def release_info(source):
    source = Path(source).resolve()
    record = None
    info = {"version": read_version(source), "path": str(source), "installed_version": None,
            "installation_state": "unmanaged", "modified_files": None}
    if (source / MARKER).exists():
        record = json.loads((source / MARKER).read_text(encoding="utf-8"))
        if not isinstance(record, dict):
            raise ValueError("invalid installation record")
        info.update(installed_version=record.get("version"), installation_state=record.get("state", "ready"))
    elif (source / SEAL).exists():
        record = json.loads((source / SEAL).read_text(encoding="utf-8"))
        info["installation_state"] = "master"
    if record is not None:
        if not isinstance(record, dict) or not isinstance(record.get("files"), dict):
            raise ValueError("invalid integrity record")
        info["modified_files"] = sorted(name for name in CODE if (source / name).is_symlink()
            or not (source / name).is_file() or file_hash(source / name) != record["files"].get(name))
    return info


def write_file(path, data):
    path = Path(path)
    if path.is_symlink():
        raise ValueError(f"refusing to replace symlink: {path}")
    temporary = path.with_name(f".{path.name}-{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("xb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        if temporary.exists():
            temporary.unlink()


def verify_template(source):
    marker = source / SEAL
    if not marker.exists():
        return "development template (not sealed)"
    sealed = json.loads(marker.read_text(encoding="utf-8"))
    if not isinstance(sealed, dict) or sealed.get("format") != 1 or not isinstance(sealed.get("files"), dict) or \
            not set((*CODE, *EDITABLE)).issubset(sealed["files"]):
        raise ValueError("invalid or incomplete template integrity record")
    for name, expected in sealed["files"].items():
        path = Path(name)
        if path.is_absolute() or ".." in path.parts:
            raise ValueError("invalid path in template integrity record")
        candidate = source / path
        if candidate.is_symlink() or not candidate.is_file() or file_hash(candidate) != expected:
            raise ValueError(f"template integrity check failed: {name}; repair the master explicitly, do not bypass this check")
    return f"sealed template: {len(sealed['files'])} files verified"


def install(source, project, directory="loop", upgrade=False):
    source = Path(source).resolve()
    if (source / MARKER).exists():
        raise ValueError("install from the shared master, not a configured project copy")
    project = Path(project).expanduser().resolve()
    if not directory or Path(directory).name != directory or directory in {".", "..", ".git"}:
        raise ValueError("installation directory must be one plain directory name")
    destination = project / directory
    if destination == source or source in destination.parents or destination.is_symlink():
        raise ValueError("cannot install over/inside the master template or through a symlink")
    verify_template(source)
    for name in (*CODE, *EDITABLE):
        if not (source / name).is_file() or (source / name).is_symlink():
            raise ValueError(f"template file is missing or a symlink: {name}")
    hashes = {name: file_hash(source / name) for name in CODE}
    release = read_version(source)
    previous_hashes = {}
    project.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        if not upgrade or not (destination / MARKER).is_file():
            raise ValueError(f"{destination} already exists; use --upgrade only for a managed copy, or choose --directory")
        previous = json.loads((destination / MARKER).read_text(encoding="utf-8"))
        for name, expected in previous["files"].items():
            if name not in CODE:
                raise ValueError(f"unexpected managed path: {name}")
            path = destination / name
            allowed = {expected}
            if previous.get("state") == "installing":
                allowed.add(previous.get("previous", {}).get(name))
            if path.is_symlink() or (path.exists() and file_hash(path) not in allowed):
                raise ValueError(f"local controller edit would be overwritten: {path}; reconcile it before upgrading")
            if path.exists():
                previous_hashes[name] = file_hash(path)
        for name in set(CODE) - previous["files"].keys():
            path = destination / name
            if path.is_symlink() or (path.exists() and file_hash(path) != hashes[name]):
                raise ValueError(f"local controller edit would be overwritten: {path}; reconcile it before upgrading")
    else:
        destination.mkdir(mode=0o700)
    runtime = destination / ".runtime"
    if runtime.is_symlink():
        raise ValueError("runtime directory cannot be a symlink")
    runtime.mkdir(mode=0o700, exist_ok=True)
    lock_fd = os.open(runtime / "controller.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(lock_fd, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError("stop the project controller before upgrading") from error
        marker = destination / MARKER
        if marker.is_symlink():
            raise ValueError("installation record cannot be a symlink")
        record = {"source": str(source), "version": release, "files": hashes}
        write_file(marker, (json.dumps({**record, "previous": previous_hashes, "state": "installing"}, indent=2) + "\n").encode())
        for name in CODE:
            path = destination / name
            if path.is_symlink():
                raise ValueError(f"refusing destination symlink: {path}")
            write_file(path, (source / name).read_bytes())
            path.chmod(0o600)
        for name in EDITABLE:
            path = destination / name
            if path.is_symlink():
                raise ValueError(f"refusing destination symlink: {path}")
            if not path.exists():
                write_file(path, (source / name).read_bytes())
                path.chmod(0o600)
        write_file(marker, (json.dumps({**record, "state": "ready"}, indent=2) + "\n").encode())
    return destination


def seal(source, files):
    source = Path(source).resolve()
    record = {"format": 1, "files": {name: file_hash(source / name) for name in sorted(files)}}
    (source / SEAL).write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    for name in [*files, SEAL]:
        (source / name).chmod(0o444)
    directories = {source}
    for name in files:
        path = (source / name).parent
        while path != source:
            directories.add(path)
            path = path.parent
    for path in directories:
        path.chmod(0o555)
