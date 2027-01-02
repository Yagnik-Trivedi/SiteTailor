"""Single-file project backup and restore: one site's files, assets and LangGraph undo history."""
from __future__ import annotations

import hashlib
import json
import math
import re
import shutil
import sqlite3
import stat
import sys
import tempfile
import time
import zipfile
from collections.abc import Callable
from contextlib import closing
from pathlib import Path, PurePosixPath

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Interrupt

from sitetailor.graph.nodes.assembler import TEMPLATE
from sitetailor.tools import scanners

BACKUP_FORMAT = "sitetailor-project"
BACKUP_VERSION = 1
BACKUP_EXT = ".sitetailor"

MAX_ENTRIES = 5000
MAX_FILE_BYTES = 32 * 2**20
MAX_TOTAL_BYTES = 256 * 2**20
CHUNK_BYTES = 64 * 1024

RUN_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}")
SHA256_RE = re.compile(r"[0-9a-f]{64}")

TEMPLATE_LOCKED_FILES = ("package.json", "package-lock.json", "astro.config.mjs")
TEMPLATE_LOCKED_DIR = "scripts"
SITE_ALLOWED_TOP = {"package.json", "package-lock.json", "astro.config.mjs", ".gitignore", "scripts", "src", "public"}

WARNING_TEXT = (
    "WARNING: Backup verification only checks that this file is not damaged -- it does not prove it is safe.\n"
    "A restored project contains HTML, CSS and build files that run on your computer when built or opened.\n"
    "Only restore a backup you made yourself or received from someone you trust."
)


class BackupError(ValueError):
    """Raised when a backup cannot be created or a backup file is refused on restore."""


def _reject_nan(token: str) -> None:
    raise ValueError(f"unsupported JSON number {token!r} in backup")


def _strict_json_loads(raw: bytes | str) -> object:
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    return json.loads(raw, parse_constant=_reject_nan)


def _validate_run_id(run_id: str) -> str:
    if not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id):
        raise ValueError(f"invalid project id {run_id!r}: use letters, digits, '-' or '_'")
    return run_id


def _require_plain_data(value: object, *, path: str = "root", depth: int = 0) -> object:
    """Accept only plain JSON-compatible data (str, int/float, bool, None, list, dict with str keys)."""
    if depth > 64:
        raise ValueError(f"{path}: nesting too deep")
    if value is None or isinstance(value, (bool, str, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{path}: non-finite float is not allowed")
        return value
    if isinstance(value, list):
        return [_require_plain_data(item, path=f"{path}[{idx}]", depth=depth + 1) for idx, item in enumerate(value)]
    if isinstance(value, dict):
        out: dict[str, object] = {}
        for k, v in value.items():
            if not isinstance(k, str):
                raise BackupError(f"{path}: object keys must be text, got {type(k).__name__}")
            out[k] = _require_plain_data(v, path=f"{path}.{k}", depth=depth + 1)
        return out
    raise ValueError(f"{path}: unsupported data type {type(value).__name__}; only plain data is allowed")


def _rel_if_inside(raw_path: str, base_dir: Path) -> str | None:
    """If raw_path resolves strictly inside base_dir, return its POSIX path relative to base_dir."""
    p = Path(raw_path)
    if not p.is_absolute():
        p = (Path.cwd() / p)
    try:
        rel = p.resolve().relative_to(base_dir.resolve())
    except ValueError:
        return None
    if not rel.parts:
        return "."
    return rel.as_posix()


def _safe_rel_inside_run(rel: str) -> str:
    """Validate a POSIX relative path stored in an archive so it can never escape the run folder."""
    if not isinstance(rel, str) or not rel or "\x00" in rel or "\\" in rel or rel.startswith("/"):
        raise ValueError(f"invalid path in backup: {rel!r}")
    if ":" in rel.split("/")[0]:
        raise ValueError(f"invalid path in backup: {rel!r}")
    parts = PurePosixPath(rel).parts
    if not parts or any(p in ("", ".", "..") for p in parts):
        raise ValueError(f"unsafe relative path in backup: {rel!r}")
    return "/".join(parts)


class _AssetCollector:
    """Bundle local brief images/logos into archive 'assets/...' while keeping filenames intact."""

    def __init__(self, run_dir: Path):
        self.run_dir = run_dir.resolve()
        self.bundled: dict[Path, str] = {}
        self.archive_files: list[tuple[str, bytes]] = []
        assets_dir = self.run_dir / "_assets"
        self.used_names: set[str] = (
            {p.name.lower() for p in assets_dir.rglob("*") if p.is_file()} if assets_dir.is_dir() else set()
        )
        self._next_idx = 0

    def _next_asset_index(self) -> int:
        idx = self._next_idx
        while (self.run_dir / "_assets" / str(idx)).exists():
            idx += 1
        self._next_idx = idx + 1
        return idx

    def _unique_safe_name(self, resolved: Path, idx: int) -> str:
        safe_stem = re.sub(r"[^A-Za-z0-9._-]+", "-", resolved.stem).strip(".-") or f"asset-{idx}"
        raw_ext = resolved.suffix.lower()
        clean_ext = "." + re.sub(r"[^a-z0-9]+", "", raw_ext.lstrip(".")) if raw_ext.lstrip(".") else ""
        candidate = f"{safe_stem}{clean_ext}"
        n = 2
        while candidate.lower() in self.used_names:
            candidate = f"{safe_stem}-{n}{clean_ext}"
            n += 1
        self.used_names.add(candidate.lower())
        return candidate

    def export_asset(self, raw_path: str | None) -> str | None:
        if raw_path is None:
            return None
        if not isinstance(raw_path, str):
            raise BackupError(f"unexpected brief media path type: {type(raw_path).__name__}")
        if not raw_path.strip():
            return None
        src = Path(raw_path)
        if not src.is_absolute():
            src = Path.cwd() / src
        if src.is_symlink():
            raise BackupError(f"refusing symbolic link in brief media: {raw_path}")
        if rel := _rel_if_inside(raw_path, self.run_dir):
            target = self.run_dir / rel
            if not target.is_file() or target.is_symlink():
                raise BackupError(f"missing brief media file: {raw_path}")
            return rel
        try:
            resolved = src.resolve(strict=True)
        except OSError as e:
            raise BackupError(f"missing brief media file: {raw_path}") from e
        if not resolved.is_file() or resolved.is_symlink():
            raise BackupError(f"missing brief media file: {raw_path}")
        if resolved in self.bundled:
            return self.bundled[resolved]
        data = resolved.read_bytes()
        if len(data) > MAX_FILE_BYTES:
            raise BackupError(f"brief media file {raw_path!r} exceeds maximum allowed file size")
        idx = self._next_asset_index()
        safe_name = self._unique_safe_name(resolved, idx)
        rel_dest = f"_assets/{idx}/{safe_name}"
        arcname = f"assets/{idx}/{safe_name}"
        self.bundled[resolved] = rel_dest
        self.archive_files.append((arcname, data))
        return rel_dest

    def export_brief(self, brief: dict) -> dict:
        out = dict(brief)
        if "logo_path" in out:
            out["logo_path"] = self.export_asset(out.get("logo_path"))
        if isinstance(out.get("media_paths"), list):
            out["media_paths"] = [p for m in out["media_paths"] if (p := self.export_asset(m))]
        if isinstance(out.get("projects"), list):
            out["projects"] = [
                {**proj, "photos": [p for m in proj.get("photos", []) if (p := self.export_asset(m))]}
                if isinstance(proj, dict) else proj
                for proj in out["projects"]
            ]
        if isinstance(out.get("catalogue"), list):
            out["catalogue"] = [
                {
                    **grp,
                    "items": [
                        {**item, "photo": self.export_asset(item.get("photo"))}
                        if isinstance(item, dict) else item
                        for item in grp.get("items", [])
                    ],
                }
                if isinstance(grp, dict) else grp
                for grp in out["catalogue"]
            ]
        return out


def _export_path_value(raw: object, run_dir: Path, field: str) -> object:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise BackupError(f"unexpected type for {field}: {type(raw).__name__}")
    rel = _rel_if_inside(raw, run_dir)
    if rel is None or rel == ".":
        raise ValueError(f"{field} ({raw!r}) points outside {run_dir}")
    return rel


def _export_state_dict(mapping: dict, run_dir: Path, assets: _AssetCollector) -> dict:
    out = dict(mapping)
    if "site_dir" in out and out["site_dir"] is not None:
        out["site_dir"] = _export_path_value(out["site_dir"], run_dir, "site_dir")
    if "preview_path" in out and out["preview_path"] is not None:
        out["preview_path"] = _export_path_value(out["preview_path"], run_dir, "preview_path")
    if isinstance(out.get("options"), list):
        new_opts = []
        for opt in out["options"]:
            if isinstance(opt, dict):
                copy = dict(opt)
                if copy.get("preview_path") is not None:
                    copy["preview_path"] = _export_path_value(copy["preview_path"], run_dir, "options.preview_path")
                if copy.get("draft") is not None:
                    copy["draft"] = _export_path_value(copy["draft"], run_dir, "options.draft")
                new_opts.append(copy)
            else:
                new_opts.append(opt)
        out["options"] = new_opts
    if isinstance(out.get("brief"), dict):
        out["brief"] = assets.export_brief(out["brief"])
    return out


def _restore_path_value(rel: object, target_run_dir: Path, *, expected_assets_exist: bool = False) -> object:
    if rel is None:
        return None
    clean = _safe_rel_inside_run(rel if isinstance(rel, str) else "")
    resolved = (target_run_dir / clean).resolve()
    if not resolved.is_relative_to(target_run_dir.resolve()):
        raise ValueError(f"path {rel!r} escapes target folder")
    if expected_assets_exist and clean.startswith("_assets/") and not resolved.is_file():
        raise ValueError(f"missing bundled asset {clean!r}")
    return str(resolved)


def _restore_brief(brief: dict, target_run_dir: Path, *, check_assets: bool = True) -> dict:
    out = dict(brief)
    if out.get("logo_path") is not None:
        out["logo_path"] = _restore_path_value(out["logo_path"], target_run_dir, expected_assets_exist=check_assets)
    if isinstance(out.get("media_paths"), list):
        out["media_paths"] = [
            _restore_path_value(m, target_run_dir, expected_assets_exist=check_assets)
            for m in out["media_paths"]
        ]
    if isinstance(out.get("projects"), list):
        out["projects"] = [
            {
                **proj,
                "photos": [
                    _restore_path_value(m, target_run_dir, expected_assets_exist=check_assets)
                    for m in proj.get("photos", [])
                ],
            }
            if isinstance(proj, dict) else proj
            for proj in out["projects"]
        ]
    if isinstance(out.get("catalogue"), list):
        out["catalogue"] = [
            {
                **grp,
                "items": [
                    {
                        **item,
                        "photo": _restore_path_value(
                            item["photo"], target_run_dir, expected_assets_exist=check_assets
                        )
                        if item.get("photo") is not None else None,
                    }
                    if isinstance(item, dict) else item
                    for item in grp.get("items", [])
                ],
            }
            if isinstance(grp, dict) else grp
            for grp in out["catalogue"]
        ]
    return out


def _validate_undo(
    raw_undo: object,
    *,
    num_edits: int | None = None,
    path: str = "undo",
) -> list[dict]:
    """Validate undo history entries so undo can never touch files outside src/ or public/ or abuse edit indexes."""
    if not isinstance(raw_undo, list):
        raise BackupError(f"{path} must be a list")
    validated: list[dict] = []
    for idx, item in enumerate(raw_undo):
        entry_path = f"{path}[{idx}]"
        if not isinstance(item, dict) or set(item) != {"edit", "old", "new"}:
            raise BackupError(f"{entry_path}: undo entry must be an object with keys edit, old, and new")
        edit = item["edit"]
        if type(edit) is not int or edit < 0:
            raise BackupError(f"{entry_path}.edit must be a nonnegative integer")
        if num_edits is not None and edit >= num_edits:
            raise BackupError(f"{entry_path}.edit ({edit}) is out of range for site_edits ({num_edits})")
        old, new = item["old"], item["new"]
        if not isinstance(old, dict) or not isinstance(new, dict):
            raise BackupError(f"{entry_path}: old and new must be objects")
        clean_old: dict[str, str] = {}
        for k, v in old.items():
            if not isinstance(k, str) or not isinstance(v, str):
                raise BackupError(f"{entry_path}.old keys and values must be text")
            try:
                clean = _safe_rel_inside_run(k)
            except ValueError as e:
                raise BackupError(str(e)) from e
            parts = PurePosixPath(clean).parts
            if len(parts) < 2 or parts[0] not in ("src", "public"):
                raise BackupError(f"{entry_path}.old path {k!r} must be under src/ or public/")
            clean_old[clean] = v
        clean_new: dict[str, str] = {}
        for k, v in new.items():
            if not isinstance(k, str) or not isinstance(v, str):
                raise BackupError(f"{entry_path}.new keys and values must be text")
            try:
                clean = _safe_rel_inside_run(k)
            except ValueError as e:
                raise BackupError(str(e)) from e
            parts = PurePosixPath(clean).parts
            if len(parts) < 2 or parts[0] not in ("src", "public"):
                raise BackupError(f"{entry_path}.new path {k!r} must be under src/ or public/")
            clean_new[clean] = v
        if set(clean_old) != set(clean_new):
            raise BackupError(f"{entry_path}: old and new must have identical file keys")
        if findings := scanners.scan_source_texts(sorted(clean_old.items())):
            raise BackupError(f"{entry_path}.old contains unsafe code ({findings[0]})")
        validated.append({"edit": edit, "old": clean_old, "new": clean_new})
    return validated


def _restore_state_dict(
    mapping: dict,
    target_run_dir: Path,
    *,
    check_assets: bool = True,
    require_site_edits_for_undo: bool = False,
) -> dict:
    out = dict(mapping)
    if out.get("site_dir") is not None:
        site_rel = _safe_rel_inside_run(out["site_dir"] if isinstance(out["site_dir"], str) else "")
        if site_rel != "site":
            raise ValueError(f"invalid site_dir in backup: {out['site_dir']!r}")
        out["site_dir"] = _restore_path_value(site_rel, target_run_dir)
    if out.get("preview_path") is not None:
        out["preview_path"] = _restore_path_value(out["preview_path"], target_run_dir)
    if isinstance(out.get("options"), list):
        restored_opts = []
        for opt in out["options"]:
            if not isinstance(opt, dict):
                raise BackupError("options entries must be objects")
            copy = dict(opt)
            if copy.get("preview_path") is not None:
                copy["preview_path"] = _restore_path_value(copy["preview_path"], target_run_dir)
            if copy.get("draft") is not None:
                copy["draft"] = _restore_path_value(copy["draft"], target_run_dir)
            restored_opts.append(copy)
        out["options"] = restored_opts
    if isinstance(out.get("brief"), dict):
        out["brief"] = _restore_brief(out["brief"], target_run_dir, check_assets=check_assets)
    if "undo" in out and out["undo"] is not None:
        edits = out.get("site_edits")
        num_edits: int | None = None
        if isinstance(edits, list):
            num_edits = len(edits)
        elif require_site_edits_for_undo:
            raise BackupError("undo requires a site_edits list in checkpoint state")
        out["undo"] = _validate_undo(out["undo"], num_edits=num_edits)
    return out


def _encode_interrupt(item: object, run_dir: Path, assets: _AssetCollector) -> dict:
    if not isinstance(item, Interrupt):
        raise BackupError(f"unsupported interrupt payload type {type(item).__name__}")
    val = item.value
    if isinstance(val, dict):
        val = _export_state_dict(val, run_dir, assets)
    return {
        "__type__": "langgraph_interrupt",
        "id": _require_plain_data(item.id, path="interrupt.id"),
        "value": _require_plain_data(val, path="interrupt.value"),
        "response_schema": _require_plain_data(item.response_schema, path="interrupt.response_schema"),
    }


def _decode_interrupt(raw: object, target_run_dir: Path, *, check_assets: bool = True) -> Interrupt:
    if not isinstance(raw, dict) or set(raw) != {"__type__", "id", "value", "response_schema"}:
        raise ValueError("invalid interrupt payload in backup")
    if raw["__type__"] != "langgraph_interrupt" or not isinstance(raw["id"], str):
        raise ValueError("invalid interrupt marker in backup")
    val = _require_plain_data(raw["value"], path="interrupt.value")
    schema = _require_plain_data(raw["response_schema"], path="interrupt.response_schema")
    if schema is not None and not isinstance(schema, dict):
        raise ValueError("interrupt response_schema must be an object or null")
    if isinstance(val, dict):
        val = _restore_state_dict(val, target_run_dir, check_assets=check_assets)
    return Interrupt(value=val, id=raw["id"], response_schema=schema)


def _read_checkpoints(db_path: Path, run_id: str, run_dir: Path, assets: _AssetCollector) -> dict:
    if not db_path.is_file():
        raise ValueError(f"checkpoint database not found at {db_path}")
    with closing(sqlite3.connect(db_path, check_same_thread=False)) as conn:
        saver = SqliteSaver(conn)
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "checkpoints" not in tables:
            raise ValueError(f"no saved progress found for {run_id}")
        cp_rows = conn.execute(
            "SELECT checkpoint_ns, checkpoint_id, parent_checkpoint_id, type, checkpoint, metadata "
            "FROM checkpoints WHERE thread_id = ? ORDER BY checkpoint_ns, checkpoint_id",
            (run_id,),
        ).fetchall()
        if not cp_rows:
            raise ValueError(f"no saved progress found for {run_id}")
        checkpoints = []
        for cp_ns, cp_id, parent_id, typ, blob, md_blob in cp_rows:
            decoded = saver.serde.loads_typed((typ, blob))
            if not isinstance(decoded, dict):
                raise BackupError(f"unexpected checkpoint payload type {type(decoded).__name__}")
            cp_out = dict(decoded)
            if isinstance(cp_out.get("channel_values"), dict):
                cv = _export_state_dict(cp_out["channel_values"], run_dir, assets)
                if isinstance(cv.get("__start__"), dict):
                    cv["__start__"] = _export_state_dict(cv["__start__"], run_dir, assets)
                cp_out["channel_values"] = cv
            md_decoded = _strict_json_loads(md_blob) if md_blob is not None else {}
            checkpoints.append({
                "checkpoint_ns": cp_ns,
                "checkpoint_id": cp_id,
                "parent_checkpoint_id": parent_id,
                "checkpoint": _require_plain_data(cp_out, path=f"checkpoint[{cp_id}]"),
                "metadata": _require_plain_data(md_decoded, path=f"metadata[{cp_id}]"),
            })
        writes = []
        if "writes" in tables:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(writes)").fetchall()}
            task_path_expr = "task_path" if "task_path" in cols else "''"
            w_rows = conn.execute(
                f"SELECT checkpoint_ns, checkpoint_id, task_id, {task_path_expr}, idx, channel, type, value "
                "FROM writes WHERE thread_id = ? ORDER BY checkpoint_ns, checkpoint_id, task_id, idx",
                (run_id,),
            ).fetchall()
            for cp_ns, cp_id, task_id, task_path, idx, channel, typ, blob in w_rows:
                val = saver.serde.loads_typed((typ, blob))
                if channel == "__interrupt__" and val is not None:
                    if not isinstance(val, list):
                        raise ValueError("unexpected __interrupt__ write shape")
                    plain_val = [_encode_interrupt(item, run_dir, assets) for item in val]
                elif isinstance(val, dict):
                    plain_val = _export_state_dict(
                        {channel: val} if channel in ("brief", "options") else val,
                        run_dir,
                        assets,
                    )
                    if channel in ("brief", "options"):
                        plain_val = plain_val[channel]
                elif channel in ("site_dir", "preview_path") and val is not None:
                    plain_val = _export_path_value(val, run_dir, f"writes.{channel}")
                elif channel == "options" and isinstance(val, list):
                    plain_val = _export_state_dict({"options": val}, run_dir, assets)["options"]
                else:
                    plain_val = val
                writes.append({
                    "checkpoint_ns": cp_ns,
                    "checkpoint_id": cp_id,
                    "task_id": task_id,
                    "task_path": task_path,
                    "idx": idx,
                    "channel": channel,
                    "value": _require_plain_data(plain_val, path=f"writes[{cp_id}].{channel}"),
                })
    return {
        "version": BACKUP_VERSION,
        "source_run_id": run_id,
        "checkpoints": checkpoints,
        "writes": writes,
    }


def _collect_run_files(run_dir: Path, assets: _AssetCollector) -> list[tuple[str, bytes]]:
    run_dir = run_dir.resolve()
    files: list[tuple[str, bytes]] = []
    for item in sorted(run_dir.rglob("*")):
        rel = item.relative_to(run_dir)
        parts = rel.parts
        if any(p in ("node_modules", ".astro", "__pycache__") for p in parts):
            continue
        if parts[:2] in (("site", "dist"), ("drafts", "work")):
            continue
        if item.is_symlink():
            raise ValueError(f"refusing to pack symbolic link: {rel.as_posix()}")
        if not item.is_file():
            continue
        if parts == (".needs_build",):
            continue
        if parts == ("brief.json",):
            brief_data = _require_plain_data(_strict_json_loads(item.read_bytes()), path="brief.json")
            if not isinstance(brief_data, dict):
                raise ValueError("brief.json must be a JSON object")
            data = json.dumps(assets.export_brief(brief_data), indent=2, ensure_ascii=False).encode("utf-8")
        else:
            data = item.read_bytes()
        files.append((f"run/{rel.as_posix()}", data))
    return files


def _resolve_backup_dest(run_id: str, to: str | Path) -> Path:
    dest = Path(to)
    if dest.suffix.lower() in (BACKUP_EXT, ".zip") or (not dest.is_dir() and dest.suffix):
        if dest.exists():
            raise ValueError(f"{dest} already exists")
        dest.parent.mkdir(parents=True, exist_ok=True)
        return dest
    dest.mkdir(parents=True, exist_ok=True)
    candidate, n = dest / f"{run_id}{BACKUP_EXT}", 1
    while candidate.exists():
        n += 1
        candidate = dest / f"{run_id}-{n}{BACKUP_EXT}"
    return candidate


def _validate_archive_contents(
    entries: list[tuple[str, bytes]],
    manifest_bytes: bytes,
    template: Path,
) -> None:
    """Apply restore-side entry limits and site/snapshot safety checks before writing a backup archive."""
    if 1 + len(entries) > MAX_ENTRIES:
        raise BackupError(f"backup exceeds maximum entry count ({1 + len(entries)} > {MAX_ENTRIES})")
    all_entries = [("manifest.json", manifest_bytes), *entries]
    names = [name for name, _ in all_entries]
    if len(names) != len(set(names)):
        raise BackupError("duplicate archive entry paths generated during backup")
    total_bytes = 0
    for arcname, data in all_entries:
        if len(data) > MAX_FILE_BYTES:
            raise BackupError(f"{arcname} exceeds maximum allowed file size ({len(data)} > {MAX_FILE_BYTES})")
        total_bytes += len(data)
        if total_bytes > MAX_TOTAL_BYTES:
            raise BackupError(f"backup archive exceeds maximum total size ({total_bytes} > {MAX_TOTAL_BYTES})")

    has_site = any(name.startswith("run/site/") for name, _ in entries)
    has_unfinished = any(name.startswith("run/unfinished/") for name, _ in entries)
    if not has_site and not has_unfinished:
        return

    with tempfile.TemporaryDirectory() as tmp:
        stage_run = Path(tmp) / "run"
        stage_run.mkdir()
        for arcname, data in entries:
            if not arcname.startswith(("run/site/", "run/unfinished/")):
                continue
            rel = arcname.split("/", 1)[1]
            dest = (stage_run / rel).resolve()
            if not dest.is_relative_to(stage_run.resolve()):
                raise BackupError(f"unsafe destination path for {arcname}")
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
        try:
            if (staged_site := stage_run / "site").exists():
                if not staged_site.is_dir():
                    raise ValueError("refused: site must be a directory")
                _verify_site_against_template(staged_site, template)
            _verify_unfinished_snapshots(stage_run)
        except ValueError as e:
            if isinstance(e, BackupError):
                raise
            raise BackupError(str(e)) from e


def backup_project(
    run_id: str,
    workspaces: Path,
    to: str | Path,
    db_path: Path | None = None,
    *,
    template: Path = TEMPLATE,
) -> Path:
    """Save one project's files, referenced brief media, and checkpoint/undo history to one zip file."""
    _validate_run_id(run_id)
    workspaces = Path(workspaces)
    run_dir = (workspaces / run_id).resolve()
    if not run_dir.is_dir():
        raise ValueError(f"there is no run called {run_id}")
    db = Path(db_path) if db_path else workspaces / "checkpoints.sqlite"

    assets = _AssetCollector(run_dir)
    cp_payload = _read_checkpoints(db, run_id, run_dir, assets)
    entries = _collect_run_files(run_dir, assets)
    entries.extend(assets.archive_files)
    cp_bytes = json.dumps(cp_payload, indent=2, ensure_ascii=False).encode("utf-8")
    entries.append(("checkpoints.json", cp_bytes))

    manifest = {
        "format": BACKUP_FORMAT,
        "version": BACKUP_VERSION,
        "run_id": run_id,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "files": {
            arcname: {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
            for arcname, data in sorted(entries)
        },
    }
    manifest_bytes = json.dumps(manifest, indent=2, ensure_ascii=False).encode("utf-8")
    _validate_archive_contents(entries, manifest_bytes, template)

    out_path = _resolve_backup_dest(run_id, to)
    tmp_path = out_path.with_name(f".{out_path.name}.tmp")
    try:
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("manifest.json", manifest_bytes)
            for arcname, data in entries:
                zf.writestr(arcname, data)
        tmp_path.replace(out_path)
    finally:
        tmp_path.unlink(missing_ok=True)
    return out_path


def _validate_zip_member(info: zipfile.ZipInfo) -> str:
    name = info.filename
    if not name or "\x00" in name or "\\" in name or name.startswith("/"):
        raise ValueError(f"unsafe path in backup archive: {name!r}")
    mode = info.external_attr >> 16
    file_type = stat.S_IFMT(mode)
    if stat.S_ISLNK(mode):
        raise ValueError(f"symbolic link is not allowed in backup: {name!r}")
    if file_type and file_type != (stat.S_IFDIR if info.is_dir() else stat.S_IFREG):
        raise ValueError(f"unsupported file type in backup: {name!r}")
    if info.is_dir():
        clean = name.rstrip("/")
        dir_parts = PurePosixPath(clean).parts if clean else ()
        if any(p in ("", ".", "..") or ":" in p for p in dir_parts):
            raise ValueError(f"unsafe directory in backup archive: {name!r}")
        if dir_parts and dir_parts[0] == "run" and any(p.rstrip(" .").casefold() == "node_modules" for p in dir_parts):
            raise ValueError(f"dependency folder is not allowed in backup: {name!r}")
        return ""
    if ":" in name.split("/")[0]:
        raise ValueError(f"unsafe path in backup archive: {name!r}")
    parts = PurePosixPath(name).parts
    if not parts or any(p in ("", ".", "..") for p in parts):
        raise ValueError(f"unsafe path in backup archive: {name!r}")
    if parts[0] not in ("manifest.json", "checkpoints.json", "run", "assets"):
        raise ValueError(f"unexpected file location in backup: {name!r}")
    if parts[0] == "run" and any(p.rstrip(" .").casefold() == "node_modules" for p in parts):
        raise ValueError(f"dependency folder is not allowed in backup: {name!r}")
    if parts[0] in ("manifest.json", "checkpoints.json") and len(parts) != 1:
        raise ValueError(f"unexpected nested file in backup: {name!r}")
    if parts[0] in ("run", "assets") and len(parts) < 2:
        raise ValueError(f"incomplete path in backup: {name!r}")
    return name


def _read_bounded_entry(zf: zipfile.ZipFile, info: zipfile.ZipInfo, remaining_budget: int) -> bytes:
    """Decompress a zip member in bounded chunks (protects against lying size headers / zip bombs)."""
    out = bytearray()
    with zf.open(info, "r") as src:
        while chunk := src.read(CHUNK_BYTES):
            out.extend(chunk)
            if len(out) > MAX_FILE_BYTES:
                raise ValueError(f"{info.filename} exceeds maximum allowed file size")
            if len(out) > remaining_budget:
                raise ValueError("backup archive exceeds maximum total extracted size")
    return bytes(out)


def _verify_site_against_template(site_dir: Path, template: Path) -> None:
    """Refuse unconditionally if build config, lockfile, or scripts differ from templates/astro-onepage."""
    template = Path(template)
    for child in site_dir.iterdir():
        if child.name not in SITE_ALLOWED_TOP:
            raise ValueError(f"refused: unexpected entry site/{child.name} in backup")
    for nested_nm in site_dir.rglob("node_modules"):
        if nested_nm.is_dir():
            raise ValueError("backup site must not contain node_modules")

    for name in TEMPLATE_LOCKED_FILES:
        tpl_file, got_file = template / name, site_dir / name
        if not got_file.is_file() or got_file.read_bytes() != tpl_file.read_bytes():
            raise ValueError(f"refused: site/{name} differs from our template")

    tpl_scripts = template / TEMPLATE_LOCKED_DIR
    got_scripts = site_dir / TEMPLATE_LOCKED_DIR
    if not got_scripts.is_dir():
        raise ValueError("refused: site/scripts differs from our template")
    expected = {
        p.relative_to(tpl_scripts).as_posix(): p.read_bytes()
        for p in sorted(tpl_scripts.rglob("*")) if p.is_file()
    }
    actual = {}
    for p in sorted(got_scripts.rglob("*")):
        if p.is_symlink():
            raise ValueError("refused: symlink inside site/scripts")
        if p.is_file():
            actual[p.relative_to(got_scripts).as_posix()] = p.read_bytes()
    if actual != expected:
        raise ValueError("refused: site/scripts differs from our template")

    if findings := scanners.unsafe_code(site_dir):
        raise ValueError(f"refused: unsafe code found in restored site ({findings[0]})")


def _verify_unfinished_snapshots(run_root: Path) -> None:
    """Scan every unfinished/<n> src snapshot with the same unsafe-code rules before accepting a project."""
    unfinished = run_root / "unfinished"
    if not unfinished.exists():
        return
    if not unfinished.is_dir():
        raise ValueError("refused: unfinished must be a directory")
    for snap in sorted(unfinished.iterdir()):
        if snap.is_symlink() or not snap.is_dir():
            raise ValueError(f"refused: unexpected entry unfinished/{snap.name} in backup")
        with tempfile.TemporaryDirectory() as scan_tmp:
            scan_root = Path(scan_tmp)
            shutil.copytree(snap, scan_root / "src")
            if findings := scanners.unsafe_code(scan_root):
                raise ValueError(f"refused: unsafe code found in unfinished/{snap.name} ({findings[0]})")


def _parse_and_validate_checkpoints(raw_bytes: bytes, has_site_dir: bool) -> dict:
    doc = _strict_json_loads(raw_bytes)
    _require_plain_data(doc, path="checkpoints.json")
    if not isinstance(doc, dict) or doc.get("version") != BACKUP_VERSION:
        raise ValueError("unsupported or invalid checkpoints.json in backup")
    checkpoints = doc.get("checkpoints")
    writes = doc.get("writes")
    if not isinstance(checkpoints, list) or not checkpoints:
        raise ValueError("backup contains no saved checkpoints")
    if not isinstance(writes, list):
        raise BackupError("backup writes must be a list")

    saw_site_dir = False
    for row in checkpoints:
        if not isinstance(row, dict):
            raise BackupError("checkpoint entry must be an object")
        for key in ("checkpoint_ns", "checkpoint_id"):
            if not isinstance(row.get(key), str):
                raise BackupError(f"checkpoint {key} must be text")
        if row.get("parent_checkpoint_id") is not None and not isinstance(row["parent_checkpoint_id"], str):
            raise BackupError("checkpoint parent_checkpoint_id must be text or null")
        if not isinstance(row.get("checkpoint"), dict) or not isinstance(row.get("metadata"), dict):
            raise BackupError("checkpoint and metadata must be objects")
        cv = row["checkpoint"].get("channel_values")
        if isinstance(cv, dict):
            if cv.get("site_dir") is not None:
                saw_site_dir = True
            if "site_edits" in cv and cv["site_edits"] is not None and not isinstance(cv["site_edits"], list):
                raise BackupError("checkpoint site_edits must be a list")
            if "undo" in cv and cv["undo"] is not None:
                edits = cv.get("site_edits")
                if not isinstance(edits, list):
                    raise BackupError("checkpoint undo requires a site_edits list")
                _validate_undo(cv["undo"], num_edits=len(edits), path=f"checkpoint[{row['checkpoint_id']}].undo")
            start = cv.get("__start__")
            if isinstance(start, dict) and "undo" in start and start["undo"] is not None:
                _validate_undo(start["undo"], path=f"checkpoint[{row['checkpoint_id']}].__start__.undo")

    for row in writes:
        if not isinstance(row, dict):
            raise BackupError("write entry must be an object")
        for key in ("checkpoint_ns", "checkpoint_id", "task_id", "task_path", "channel"):
            if not isinstance(row.get(key), str):
                raise BackupError(f"write {key} must be text")
        if type(row.get("idx")) is not int:
            raise BackupError("write idx must be an integer")
        if row["channel"] == "__interrupt__" and row.get("value") is not None and not isinstance(row["value"], list):
            raise BackupError("write __interrupt__ value must be a list")
        if row["channel"] == "undo" and row.get("value") is not None:
            _validate_undo(row["value"], path=f"writes[{row['checkpoint_id']}].undo")

    if saw_site_dir and not has_site_dir:
        raise ValueError("backup progress references a built site, but site/ is missing")
    return doc


def _allocate_run_id(base_id: str, workspaces: Path, db_path: Path) -> str:
    used_ids: set[str] = set()
    if db_path.is_file():
        with closing(sqlite3.connect(db_path, check_same_thread=False)) as conn:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "checkpoints" in tables:
                used_ids.update(r[0] for r in conn.execute("SELECT DISTINCT thread_id FROM checkpoints").fetchall())
    candidate, n = base_id, 1
    while (workspaces / candidate).exists() or candidate in used_ids:
        n += 1
        suffix = f"-{n}"
        candidate = f"{base_id[: 80 - len(suffix)]}{suffix}"
    return candidate


def _default_confirm(target_run_id: str) -> bool:
    try:
        answer = input(f"Restore project as {target_run_id}? [y/N] > ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        return False
    return answer in ("y", "yes")


def restore_project(
    archive_path: str | Path,
    workspaces: Path,
    *,
    name: str | None = None,
    template: Path = TEMPLATE,
    db_path: Path | None = None,
    yes: bool = False,
    confirm: Callable[[str], bool] | None = None,
    out=None,
) -> str | None:
    """Validate and restore one project archive after printing the safety warning."""
    out = out or sys.stdout
    archive = Path(archive_path)
    if not archive.is_file():
        raise ValueError(f"backup file not found: {archive}")
    workspaces = Path(workspaces)
    db = Path(db_path) if db_path else workspaces / "checkpoints.sqlite"

    with tempfile.TemporaryDirectory() as tmp:
        stage = Path(tmp)
        stage_run = stage / "run"
        stage_assets = stage / "assets"
        stage_run.mkdir()
        stage_assets.mkdir()

        try:
            zf_cm = zipfile.ZipFile(archive, "r")
        except (zipfile.BadZipFile, OSError) as e:
            raise ValueError(f"damaged or invalid backup file: {e}") from e

        with zf_cm as zf:
            infos = zf.infolist()
            if len(infos) > MAX_ENTRIES:
                raise ValueError("backup archive contains too many entries")
            names = [i.filename for i in infos]
            if len(names) != len(set(names)):
                raise ValueError("damaged backup archive: duplicate file entries")

            file_infos: dict[str, zipfile.ZipInfo] = {}
            for info in infos:
                clean = _validate_zip_member(info)
                if clean:
                    file_infos[clean] = info

            if "manifest.json" not in file_infos or "checkpoints.json" not in file_infos:
                raise ValueError("damaged backup archive: missing manifest.json or checkpoints.json")

            remaining = MAX_TOTAL_BYTES
            try:
                manifest_raw = _read_bounded_entry(zf, file_infos["manifest.json"], remaining)
                remaining -= len(manifest_raw)
                manifest = _strict_json_loads(manifest_raw)
            except (zipfile.BadZipFile, RuntimeError, OSError, EOFError, UnicodeDecodeError, json.JSONDecodeError) as e:
                raise ValueError(f"damaged backup archive: {e}") from e

            _require_plain_data(manifest, path="manifest.json")
            if not isinstance(manifest, dict) or manifest.get("format") != BACKUP_FORMAT or manifest.get("version") != BACKUP_VERSION:
                raise ValueError("unsupported or damaged backup manifest")
            manifest_run_id = _validate_run_id(manifest.get("run_id", ""))
            expected_files = manifest.get("files")
            if not isinstance(expected_files, dict):
                raise BackupError("damaged backup manifest: files must be an object")

            actual_non_manifest = set(file_infos) - {"manifest.json"}
            if set(expected_files) != actual_non_manifest:
                raise ValueError("damaged or tampered backup archive: file list does not match manifest")

            cp_raw: bytes | None = None
            for arcname, meta in sorted(expected_files.items()):
                if not isinstance(meta, dict) or not isinstance(meta.get("sha256"), str) or not SHA256_RE.fullmatch(meta["sha256"]) or type(meta.get("size")) is not int or meta["size"] < 0:
                    raise ValueError(f"damaged manifest entry for {arcname}")
                try:
                    data = _read_bounded_entry(zf, file_infos[arcname], remaining)
                except (zipfile.BadZipFile, RuntimeError, OSError, EOFError, ValueError) as e:
                    raise ValueError(f"damaged backup archive ({arcname}): {e}") from e
                remaining -= len(data)
                if len(data) != meta["size"] or hashlib.sha256(data).hexdigest() != meta["sha256"]:
                    raise ValueError(f"damaged backup archive: checksum mismatch for {arcname}")

                if arcname == "checkpoints.json":
                    cp_raw = data
                else:
                    root = stage_run if arcname.startswith("run/") else stage_assets
                    rel = arcname.split("/", 1)[1]
                    dest = (root / rel).resolve()
                    if not dest.is_relative_to(root.resolve()):
                        raise ValueError(f"unsafe destination path for {arcname}")
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(data)

        staged_site = stage_run / "site"
        has_site = staged_site.exists()
        if has_site:
            if not staged_site.is_dir():
                raise ValueError("refused: site must be a directory")
            _verify_site_against_template(staged_site, template)
        _verify_unfinished_snapshots(stage_run)

        assert cp_raw is not None
        cp_doc = _parse_and_validate_checkpoints(cp_raw, has_site)

        requested_id = _validate_run_id(name) if name is not None else manifest_run_id
        if requested_id.startswith("demo_") != manifest_run_id.startswith("demo_"):
            raise BackupError("a demo project's name must start with 'demo_', and other names must not")
        target_id = _allocate_run_id(requested_id, workspaces, db)
        target_run_dir = (workspaces / target_id).resolve()

        # Pre-validate all checkpoint & brief path remappings before prompting or touching target files.
        # Map staged asset files to their staged location so existence checks validate against extracted assets.
        staged_target_for_check = stage_run
        # Copy assets temporarily under stage_run/_assets for exact path check compatibility
        if any(stage_assets.iterdir()):
            stage_run_assets = stage_run / "_assets"
            if stage_run_assets.exists() and not stage_run_assets.is_dir():
                raise BackupError("conflicting bundled asset path: _assets must be a directory")
            if stage_run_assets.is_dir():
                for asset_file in stage_assets.rglob("*"):
                    rel_asset = asset_file.relative_to(stage_assets)
                    dest_asset = stage_run_assets / rel_asset
                    if asset_file.is_file() and dest_asset.exists():
                        raise BackupError(f"conflicting bundled asset path: _assets/{rel_asset.as_posix()}")
                    if asset_file.is_dir() and dest_asset.exists() and not dest_asset.is_dir():
                        raise BackupError(f"conflicting bundled asset path: _assets/{rel_asset.as_posix()}")
            shutil.copytree(stage_assets, stage_run_assets, dirs_exist_ok=True)

        remapped_checkpoints = []
        for row in cp_doc["checkpoints"]:
            cp = dict(row["checkpoint"])
            if isinstance(cp.get("channel_values"), dict):
                _restore_state_dict(
                    cp["channel_values"],
                    staged_target_for_check,
                    check_assets=True,
                    require_site_edits_for_undo=True,
                )
                cv = _restore_state_dict(
                    cp["channel_values"],
                    target_run_dir,
                    check_assets=False,
                    require_site_edits_for_undo=True,
                )
                if isinstance(cv.get("__start__"), dict):
                    _restore_state_dict(cv["__start__"], staged_target_for_check, check_assets=True)
                    cv["__start__"] = _restore_state_dict(cv["__start__"], target_run_dir, check_assets=False)
                cp["channel_values"] = cv
            remapped_checkpoints.append((
                row["checkpoint_ns"],
                row["checkpoint_id"],
                row["parent_checkpoint_id"],
                cp,
                row["metadata"],
            ))

        remapped_writes = []
        for row in cp_doc["writes"]:
            ch, val = row["channel"], row["value"]
            if ch == "__interrupt__" and val is not None:
                for item in val:
                    _decode_interrupt(item, staged_target_for_check, check_assets=True)
                val_obj: object = [_decode_interrupt(item, target_run_dir, check_assets=False) for item in val]
            elif ch in ("site_dir", "preview_path") and val is not None:
                if ch == "site_dir":
                    _restore_state_dict({"site_dir": val}, staged_target_for_check, check_assets=True)
                    val_obj = _restore_path_value("site", target_run_dir)
                else:
                    val_obj = _restore_path_value(val, target_run_dir)
            elif ch == "options" and isinstance(val, list):
                _restore_state_dict({"options": val}, staged_target_for_check, check_assets=True)
                val_obj = _restore_state_dict({"options": val}, target_run_dir, check_assets=False)["options"]
            elif ch == "undo" and val is not None:
                val_obj = _validate_undo(val)
            elif ch == "brief" and isinstance(val, dict):
                _restore_brief(val, staged_target_for_check, check_assets=True)
                val_obj = _restore_brief(val, target_run_dir, check_assets=False)
            elif isinstance(val, dict):
                _restore_state_dict(val, staged_target_for_check, check_assets=True)
                val_obj = _restore_state_dict(val, target_run_dir, check_assets=False)
            else:
                val_obj = val
            remapped_writes.append((
                row["checkpoint_ns"],
                row["checkpoint_id"],
                row["task_id"],
                row["task_path"],
                row["idx"],
                ch,
                val_obj,
            ))

        staged_brief = stage_run / "brief.json"
        if staged_brief.is_file():
            brief_obj = _require_plain_data(_strict_json_loads(staged_brief.read_bytes()), path="brief.json")
            if not isinstance(brief_obj, dict):
                raise ValueError("brief.json must be an object")
            _restore_brief(brief_obj, staged_target_for_check, check_assets=True)
            staged_brief.write_text(
                json.dumps(_restore_brief(brief_obj, target_run_dir, check_assets=False), indent=2, ensure_ascii=False),
                encoding="utf-8",
                newline="\n",
            )

        root_cps = [
            row for row in cp_doc["checkpoints"]
            if row["checkpoint_ns"] == "" and isinstance(row["checkpoint"].get("channel_values"), dict)
        ]
        latest_cv = root_cps[-1]["checkpoint"]["channel_values"] if root_cps else {}
        needs_build_marker = stage_run / ".needs_build"
        if has_site and latest_cv.get("build_ok") is True and not (staged_site / "dist" / "index.html").is_file():
            needs_build_marker.write_text("1", encoding="utf-8", newline="\n")
        else:
            needs_build_marker.unlink(missing_ok=True)

        print(WARNING_TEXT, file=out)
        if not yes:
            ask = confirm or _default_confirm
            if not ask(target_id):
                return None

        workspaces.mkdir(parents=True, exist_ok=True)
        temp_run_dir: Path | None = None
        created_target_dir: Path | None = None
        try:
            temp_run_dir = Path(tempfile.mkdtemp(prefix=f".restore-{target_id}-", dir=workspaces))
            shutil.copytree(stage_run, temp_run_dir, dirs_exist_ok=True)
            if target_run_dir.exists():
                raise FileExistsError(f"target project folder already exists: {target_run_dir}")
            temp_run_dir.rename(target_run_dir)
            created_target_dir = target_run_dir
            temp_run_dir = None

            with closing(sqlite3.connect(db, check_same_thread=False)) as conn:
                saver = SqliteSaver(conn)
                saver.setup()
                with conn:
                    for cp_ns, cp_id, parent_id, cp, md in remapped_checkpoints:
                        typ, blob = saver.serde.dumps_typed(cp)
                        md_blob = json.dumps(md, ensure_ascii=False).encode("utf-8")
                        conn.execute(
                            "INSERT INTO checkpoints (thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id, type, checkpoint, metadata) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?)",
                            (target_id, cp_ns, cp_id, parent_id, typ, blob, md_blob),
                        )
                    for cp_ns, cp_id, task_id, task_path, idx, ch, val_obj in remapped_writes:
                        typ, blob = saver.serde.dumps_typed(val_obj)
                        conn.execute(
                            "INSERT INTO writes (thread_id, checkpoint_ns, checkpoint_id, task_id, task_path, idx, channel, type, value) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (target_id, cp_ns, cp_id, task_id, task_path, idx, ch, typ, blob),
                        )
        except BaseException:
            if temp_run_dir is not None:
                shutil.rmtree(temp_run_dir, ignore_errors=True)
            if created_target_dir is not None:
                shutil.rmtree(created_target_dir, ignore_errors=True)
            raise

    return target_id
