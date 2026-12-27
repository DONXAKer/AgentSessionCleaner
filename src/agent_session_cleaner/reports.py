import time
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from .system import canonical, temp_roots, unsafe_path


def select_sessions(
    db,
    scan_id,
    agent=None,
    project=None,
    status=None,
    q=None,
    older=0,
    minimum=0,
    sort="updated",
    desc=True,
    keep=0,
    rows=None,
):
    if rows is None:
        rows = db.list_sessions(scan_id)
    counts = {}
    cutoff = time.time() * 1000 - older * 86400000
    result = []
    for s in rows:
        key = Path(s["cwd"]) if s["cwd"] else s["id"]
        counts[key] = counts.get(key, 0) + 1
        if counts[key] <= keep or (agent and agent != s["agent"]) or (project and project != s["cwd"]):
            continue
        if status and not (not s["active"] if status == "inactive" else s[status]):
            continue
        if q and q.casefold() not in " ".join((s["title"], s["cwd"], s["id"])).casefold():
            continue
        updated = s["updated_at"] or s["created_at"]
        if (older and (not updated or updated >= cutoff)) or s["storage_size"] < minimum:
            continue
        result.append(s)
    if sort == "size":
        ready = [r for r in result if r.get("analysis") != "pending"]
        pending = [r for r in result if r.get("analysis") == "pending"]
        return sorted(ready, key=lambda s: s["storage_size"], reverse=desc) + pending
    if sort in ("title", "agent"):
        return sorted(result, key=lambda s: s[sort].casefold(), reverse=desc)
    return sorted(result, key=lambda s: s["updated_at"] or s["created_at"] or 0, reverse=desc)


def protected_recent(rows, keep):
    if not keep:
        return set()
    counts = {}
    protected = set()
    for row in sorted(
        rows, key=lambda r: (r["updated_at"] or r["created_at"] or 0, r["id"]), reverse=True
    ):
        if not row["cwd"]:
            continue
        key = Path(row["cwd"])
        counts[key] = counts.get(key, 0) + 1
        if counts[key] <= keep:
            protected.add(row["id"])
    return protected


def project_paths(rows):
    paths = {p for row in rows for p in (row["cwd"], *row["workspace_roots"]) if p}
    return {canonical(p) for p in paths if Path(p).is_absolute() and Path(p) != Path(Path(p).anchor)}


def folder_kind(path, projects, temps):
    for parent in (path, *path.parents):
        if parent in temps:
            return "temporary" if parent != path else "project"
        if parent in projects:
            return "project"
    return "external"


def folder_summary(candidates, projects, temps):
    groups = {key: {} for key in ("temporary", "project", "external")}
    for c in candidates:
        if c["exists"] and c["is_dir"]:
            path = canonical(c["path"])
            groups[folder_kind(path, projects, temps)][path] = c["size"]
    return {
        key: {"count": len(paths), "bytes": unique_size(paths.items())} for key, paths in groups.items()
    }


def annotate(c, session, temps):
    path = canonical(c["path"])
    c["temporary"] = any(path != r and path.is_relative_to(r) for r in temps)
    c["project"] = bool(session["cwd"] and path.is_relative_to(Path(session["cwd"]).resolve()))
    return c


def folders(db, scan_id, rows):
    sessions = {s["id"]: s for s in rows}
    groups = {}
    temps = temp_roots()
    for c in db.folder_rows(scan_id):
        if c["session_id"] not in sessions:
            continue
        key = canonical(c["path"]) if c["exists"] else Path(c["path"])
        if key not in groups:
            c["exists"] = bool(c["exists"])
            c["is_dir"] = bool(c["is_dir"])
            groups[key] = dict(annotate(c, sessions[c["session_id"]], temps), sessions=[])
        groups[key]["sessions"].append(c["session_id"])
    return list(groups.values())


def unique_size(items):
    paths = {Path(p).resolve(): size for p, size in items}
    return sum(size for p, size in paths.items() if not any(a in paths for a in p.parents))


def stats(rows, by="agent"):
    groups = {}
    for row in rows:
        groups.setdefault(row["agent" if by == "agent" else "cwd"], []).append(row)
    result = []
    for key, group in groups.items():
        seen = set()
        size = 0
        for row in group:
            paths = set(row["storage_paths"])
            if not paths.intersection(seen):
                size += row["storage_size"]
            seen.update(paths)
        result.append(
            {by: key, "sessions": len(group), "bytes": size, "active": sum(r["active"] for r in group)}
        )
    return result


def export_zip(sessions, adapters, destination):
    writable = {a.name: a for a in adapters if not a.read_only}
    files = []
    for n, s in enumerate(sessions):
        adapter = writable.get(s["agent"])
        for i, raw in enumerate(s["storage_paths"]):
            path = Path(raw)
            if (
                not adapter
                or unsafe_path(path)
                or not path.resolve().is_relative_to(adapter.root.resolve())
                or not adapter.owns(s, path.resolve())
            ):
                raise ValueError(f"Экспорт недоступен: {raw}")
            for f in path.rglob("*") if path.is_dir() else [path]:
                if unsafe_path(f):
                    raise ValueError(f"Ссылка: {f}")
                if f.is_file():
                    files.append((f, f"{s['agent']}/{n}/{i}/{f.relative_to(path.parent).as_posix()}"))
    with ZipFile(destination, "x", ZIP_DEFLATED, strict_timestamps=False) as archive:
        for path, name in files:
            archive.write(path, name)
    return {"archive": str(destination), "files": len(files)}
