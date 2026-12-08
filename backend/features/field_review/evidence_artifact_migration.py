"""Move verified historical evidence into the field task layout.

Run ``python -m features.field_review.evidence_artifact_migration --help``.
The default is a read-only preview. Original files are never removed.
"""

from __future__ import annotations

import argparse
from collections import Counter
from functools import lru_cache
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
from types import SimpleNamespace
from uuid import uuid4

from features.review_data.field_task_artifacts import field_task_directory
from features.field_review.ai_evidence_service import _contains_link


IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}


def _inside(path: Path, roots: list[Path]) -> bool:
    resolved = path.resolve()
    return any(resolved.is_relative_to(root.resolve()) for root in roots)


@lru_cache(maxsize=8192)
def _digest(path: Path) -> tuple[int, str]:
    digest = sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return path.stat().st_size, digest.hexdigest()


def _safe_file(path: Path, roots: list[Path], suffixes: set[str]) -> bool:
    if path.suffix.lower() not in suffixes or not path.is_file():
        return False
    # A junction or symlink must not silently escape an approved source tree.
    return not _contains_link(path) and _inside(path, roots)


def _manifest(path: Path) -> dict | None:
    if _contains_link(path) or not path.is_file():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None
    if not isinstance(value, dict) or not isinstance(value.get("images"), list):
        return None
    return value if all(isinstance(entry, dict) for entry in value["images"]) else None


def _entry(manifest: dict, image_name: str) -> dict | None:
    matches = [row for row in manifest["images"] if isinstance(row, dict)
               and row.get("image_name") == image_name]
    return matches[0] if len(matches) == 1 else None


def _task_directories(root: Path, task_id: str) -> list[Path]:
    return [item for item in root.iterdir() if item.is_dir() and not _contains_link(item)
            and item.name.endswith(f"_{task_id}")]


def _source_image(raw: str, roots: list[Path], task_id: str) -> tuple[Path | None, str]:
    source = Path(raw)
    if not raw or source.suffix.lower() not in IMAGE_SUFFIXES:
        return None, "no_image_path"
    # A still-existing DB path is stronger evidence than any historical copy.
    if source.is_file() and not _safe_file(source, roots, IMAGE_SUFFIXES):
        return None, "image_outside_source_roots"
    candidates = [source] if source.is_file() else []
    # Historical DB paths may contain an obsolete checkout prefix. Rebase only
    # the exact data/tasks-relative suffix, then require manifest ownership.
    normalized = raw.replace("\\", "/")
    marker = "/data/tasks/"
    if not candidates and marker in normalized:
        suffix = Path(*normalized.rsplit(marker, 1)[1].split("/"))
        candidates.extend(root / suffix for root in roots)
    valid = [path for path in candidates if _safe_file(path, roots, IMAGE_SUFFIXES)]
    if not valid:
        return None, "image_missing"
    for path in valid:
        parent_names = [part.name for part in path.parents]
        if any(re.search(r"_[0-9a-f]{8}-[0-9a-f-]{27}$", name, re.I)
               and not name.endswith(f"_{task_id}") for name in parent_names):
            return None, "other_task_directory"
    unique = {_digest(path) for path in valid}
    if len(unique) != 1:
        return None, "ambiguous_image_contents"
    return valid[0], ""


def _manifest_sources(task_id: str, target: Path, roots: list[Path]) -> list[tuple[Path, dict]]:
    candidates = [target / "json" / "manifest.json"]
    for root in [target.parent, *roots]:
        for directory in _task_directories(root, task_id):
            candidates.append(directory / "json" / "manifest.json")
        candidates.append(root / f"{task_id}_extraction_markdown" / "manifest.json")
    result = []
    for path in dict.fromkeys(candidates):
        if not _contains_link(path) and _inside(path, [target.parent, *roots]):
            content = _manifest(path)
            if content:
                result.append((path, content))
    return result


def _markdown_source(manifests: list[tuple[Path, dict]], image_name: str,
                     roots: list[Path], target: Path) -> tuple[Path | None, dict | None, str]:
    matches = []
    for manifest_path, manifest in manifests:
        item = _entry(manifest, image_name)
        if not item:
            continue
        filename = item.get("markdown_file")
        if not isinstance(filename, str) or Path(filename).name != filename:
            continue
        folder = manifest_path.parent.parent / "markdown" if manifest_path.parent.name == "json" else manifest_path.parent
        source = folder / filename
        if _safe_file(source, [target, *roots], {".md"}):
            matches.append((source, item))
    if not matches:
        return None, None, "markdown_unmatched"
    if len({_digest(source) for source, _ in matches}) != 1:
        return None, None, "ambiguous_markdown_contents"
    return matches[0][0], matches[0][1], ""


def _copy_verified(source: Path, destination: Path) -> None:
    expected = _digest(source)
    if _contains_link(destination):
        raise ValueError("target_link_conflict")
    if destination.exists():
        if _digest(destination) != expected:
            raise ValueError("target_content_conflict")
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.name}.{uuid4().hex}.tmp")
    try:
        shutil.copyfile(source, temporary)
        if _digest(temporary) != expected:
            raise OSError("copy_verification_failed")
        try:
            os.link(temporary, destination)
        except FileExistsError:
            if _contains_link(destination):
                raise ValueError("target_link_conflict")
            if _digest(destination) != expected:
                raise ValueError("target_content_conflict")
        if _digest(destination) != expected:
            raise OSError("target_verification_failed")
    finally:
        temporary.unlink(missing_ok=True)


def _save_manifest(path: Path, value: dict) -> None:
    if _contains_link(path):
        raise ValueError("target_link_conflict")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _context_map(task_id: str, roots: list[Path]) -> dict[str, set[str]]:
    matches: dict[str, set[str]] = {}
    for root in roots:
        path = root / f"{task_id}_sku_contexts.json"
        if not _safe_file(path, [root], {".json"}):
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            contexts = payload.get("all_contexts") or payload.get("extracted_contexts") or []
            for context in contexts:
                if not isinstance(context, dict):
                    continue
                source = str(context.get("source_file") or "").replace("\\", "/").casefold()
                image = str((context.get("image_result") or {}).get("long_image_path") or "").replace("\\", "/").casefold()
                markdown = (context.get("extraction_result") or {}).get("markdown")
                if isinstance(markdown, str) and markdown.strip():
                    for key in {source, image} - {""}:
                        matches.setdefault(key, set()).add(markdown)
        except (OSError, UnicodeError, ValueError, TypeError, AttributeError):
            continue
    return matches


def _contexts_markdown(contexts: dict[str, set[str]], raw_image: str) -> tuple[str | None, str]:
    matches = contexts.get(raw_image.replace("\\", "/").casefold(), set())
    if len(matches) > 1:
        return None, "ambiguous_context_markdown_conflict"
    return (next(iter(matches)), "") if matches else (None, "context_markdown_unmatched")


@lru_cache(maxsize=512)
def _source_json(path: Path) -> dict | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _task_json(task_id: str, suffix: str, roots: list[Path]) -> dict | None:
    candidates = [root / f"{task_id}_{suffix}.json" for root in roots]
    candidates += [directory / "json" / f"{task_id}_{suffix}.json"
                   for root in roots for directory in _task_directories(root, task_id)]
    files = [path for path in candidates if _safe_file(path, roots, {".json"})]
    if len({_digest(path) for path in files}) > 1:
        raise ValueError("ambiguous_task_json_conflict")
    return _source_json(files[0]) if files else None


def _unique_file(candidates: list[Path], roots: list[Path], suffixes: set[str]) -> Path | None:
    files = [path for path in candidates if _safe_file(path, roots, suffixes)]
    if len({_digest(path) for path in files}) > 1:
        raise ValueError("ambiguous_source_contents_conflict")
    return files[0] if files else None


def _recover_missing_source(
    task_id: str, sku: str, roots: list[Path],
) -> tuple[Path, Path | None, str | None, dict | None, str]:
    """Use a unique task/SKU context or a verified resume manifest, never SKU alone."""
    found: set[tuple[str, str]] = set()
    for suffix, key in (("sku_contexts", "all_contexts"), ("mapping_review_v5", "contexts")):
        document = _task_json(task_id, suffix, roots)
        for context in (document or {}).get(key, []):
            if not isinstance(context, dict) or str(context.get("sku") or "") != sku:
                continue
            image = str((context.get("image_result") or {}).get("long_image_path") or context.get("source_file") or "")
            markdown = (context.get("extraction_result") or {}).get("markdown")
            if image and isinstance(markdown, str) and markdown.strip():
                found.add((image, markdown))
    if found:
        if len(found) != 1:
            raise ValueError("ambiguous_sku_context_conflict")
        raw_image, markdown = next(iter(found))
        image, reason = _source_image(raw_image, roots, task_id)
        if image is None:
            raise ValueError(reason)
        return image, None, markdown, None, "task_context"

    result = _task_json(task_id, "result", roots) or {}
    upstream_id = str((result.get("fill_summary") or {}).get("resume_source_task_id") or "")
    if not upstream_id or Path(upstream_id).name != upstream_id:
        raise ValueError("no_image_path")
    resume_dirs = [root / f"{task_id}_resume_markdown" for root in roots]
    matches: set[tuple[str, str]] = set()
    for directory in resume_dirs:
        manifest = _manifest(directory / "manifest.json") if not _contains_link(directory) else None
        if manifest:
            matches.update((str(entry.get("image_name") or ""), str(entry.get("markdown_file") or ""))
                           for entry in manifest["images"] if isinstance(entry, dict)
                           and str(entry.get("sku") or "") == sku)
    recorded_markdowns = set()
    review = _task_json(task_id, "mapping_review_v5", roots) or {}
    for context in review.get("contexts", []):
        if isinstance(context, dict) and str(context.get("sku") or "") == sku:
            filename = (context.get("extraction_result") or {}).get("resume_markdown_file")
            if isinstance(filename, str) and filename:
                recorded_markdowns.add(filename)
    if len(recorded_markdowns) > 1:
        raise ValueError("ambiguous_resume_sku_conflict")
    for root in roots:
        upstream = _manifest(root / f"{upstream_id}_extraction_markdown" / "manifest.json")
        if upstream:
            matches.update((str(entry.get("image_name") or ""), str(entry.get("markdown_file") or ""))
                           for entry in upstream["images"] if isinstance(entry, dict)
                           and entry.get("markdown_file") in recorded_markdowns)
    if len(matches) != 1:
        raise ValueError("resume_sku_unmatched" if not matches else "ambiguous_resume_sku_conflict")
    image_name, markdown_name = next(iter(matches))
    if (not image_name or Path(image_name).name != image_name
            or Path(image_name).suffix.lower() not in IMAGE_SUFFIXES
            or not markdown_name or Path(markdown_name).name != markdown_name):
        raise ValueError("resume_manifest_invalid")
    upstream_entries = []
    for root in roots:
        upstream = _manifest(root / f"{upstream_id}_extraction_markdown" / "manifest.json")
        if upstream and (entry := _entry(upstream, image_name)):
            upstream_entries.append(entry)
    if not upstream_entries or any(entry.get("markdown_file") != markdown_name for entry in upstream_entries):
        raise ValueError("upstream_manifest_unmatched")
    markdown = _unique_file([directory / markdown_name for directory in resume_dirs], roots, {".md"})
    if markdown is None:
        raise ValueError("resume_markdown_missing")
    images = [root / "temp" / image_name for root in roots]
    images += [root / image_name for root in roots]
    images += [directory / "image" / image_name for root in roots
               for directory in _task_directories(root, upstream_id)]
    image = _unique_file(images, roots, IMAGE_SUFFIXES)
    if image is None:
        raise ValueError("resume_image_missing")
    return image, markdown, None, {"image_name": image_name, "markdown_file": markdown_name, "sku": sku}, "resume_manifest"


def _recover_result_image(
    task_id: str, sku: str, roots: list[Path], manifests: list[tuple[Path, dict]],
) -> tuple[Path, Path, dict, str]:
    result = _task_json(task_id, "result", roots) or {}
    matches = [entry for entry in result.get("images", []) if isinstance(entry, dict)
               and str(entry.get("sku") or "") == sku]
    if len(matches) != 1:
        raise ValueError("result_sku_unmatched" if not matches else "ambiguous_result_sku_conflict")
    entry = matches[0]
    image_name = str(entry.get("filename") or "")
    image_path = Path(str(entry.get("source_path") or ""))
    if not image_name or image_path.name != image_name or not image_path.is_file():
        raise ValueError("result_image_missing")
    verified_image, reason = _source_image(str(image_path), roots, task_id)
    if verified_image is None or verified_image.resolve() != image_path.resolve():
        raise ValueError(reason or "result_image_mismatch")
    matching = [(path, manifest) for path, manifest in manifests if _entry(manifest, image_name)]
    markdown, manifest_entry, reason = _markdown_source(matching, image_name, roots, roots[0])
    if markdown is None or manifest_entry is None:
        raise ValueError(reason)
    return verified_image, markdown, manifest_entry, "result_manifest"


def _legacy_markdown_image(raw: str, task_id: str, manifests: list[tuple[Path, dict]],
                           roots: list[Path]) -> tuple[Path | None, Path | None, dict | None, str]:
    source = Path(raw)
    if source.suffix.lower() != ".md":
        return None, None, None, "not_markdown"
    normalized = raw.replace("\\", "/")
    marker = "/data/tasks/"
    candidates = [source]
    if marker in normalized:
        suffix = Path(*normalized.rsplit(marker, 1)[1].split("/"))
        candidates.extend(root / suffix for root in roots)
    markdown_files = [path for path in candidates if _safe_file(path, roots, {".md"})]
    if len({_digest(path) for path in markdown_files}) > 1:
        return None, None, None, "ambiguous_markdown_contents"
    if not markdown_files:
        return None, None, None, "markdown_missing"
    markdown = markdown_files[0]
    matches = []
    for manifest_path, manifest in manifests:
        folder = manifest_path.parent.parent / "markdown" if manifest_path.parent.name == "json" else manifest_path.parent
        if folder.resolve() != markdown.parent.resolve():
            continue
        entries = [entry for entry in manifest["images"] if isinstance(entry, dict)
                   and entry.get("markdown_file") == markdown.name]
        if len(entries) == 1 and isinstance(entries[0].get("image_name"), str):
            matches.append(entries[0])
    if len(matches) != 1:
        return None, None, None, "manifest_markdown_unmatched"
    entry = matches[0]
    image_name = entry["image_name"]
    if Path(image_name).name != image_name or Path(image_name).suffix.lower() not in IMAGE_SUFFIXES:
        return None, None, None, "manifest_image_invalid"
    images = []
    for root in roots:
        images.append(root / image_name)
        images.append(root / "temp" / image_name)
        for directory in _task_directories(root, task_id):
            images.append(directory / "image" / image_name)
    images = [path for path in images if _safe_file(path, roots, IMAGE_SUFFIXES)]
    if not images:
        return None, None, None, "image_missing"
    if len({_digest(path) for path in images}) != 1:
        return None, None, None, "ambiguous_image_contents"
    return images[0], markdown, entry, ""


def _copy_text_verified(value: str, destination: Path) -> None:
    encoded = value.encode("utf-8")
    if _contains_link(destination):
        raise ValueError("target_link_conflict")
    if destination.exists():
        if destination.read_bytes() != encoded:
            raise ValueError("target_content_conflict")
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.name}.{uuid4().hex}.tmp")
    try:
        temporary.write_bytes(encoded)
        if temporary.read_bytes() != encoded:
            raise OSError("copy_verification_failed")
        try:
            os.link(temporary, destination)
        except FileExistsError:
            if _contains_link(destination):
                raise ValueError("target_link_conflict")
            if destination.read_bytes() != encoded:
                raise ValueError("target_content_conflict")
    finally:
        temporary.unlink(missing_ok=True)


def migrate_artifacts(db_path: Path, tasks_root: Path, source_roots: list[Path],
                      *, apply: bool = False, backup_path: Path | None = None) -> dict:
    """Preview or copy exact task/manifest matches; update each DB row last."""
    db_path = Path(db_path).resolve(strict=True)
    tasks_root = Path(tasks_root).resolve(strict=True)
    roots = [Path(root).resolve(strict=True) for root in source_roots]
    if not roots or any(not root.is_dir() for root in [tasks_root, *roots]):
        raise ValueError("必须提供已存在的任务目录和来源目录")
    output: dict = {"mode": "apply" if apply else "preview", "rows": [], "summary": {}}
    connection = sqlite3.connect(db_path)
    connection.row_factory = sqlite3.Row
    try:
        if apply:
            if backup_path is None:
                raise ValueError("执行迁移必须指定新的数据库备份路径")
            backup = Path(backup_path).absolute()
            if backup.exists() or backup == db_path:
                raise ValueError("备份文件已存在或与源数据库相同")
            backup.parent.mkdir(parents=True, exist_ok=True)
            backup_db = sqlite3.connect(backup)
            try:
                connection.backup(backup_db)
            finally:
                backup_db.close()
            if not backup.is_file() or backup.stat().st_size == 0:
                raise OSError("数据库备份失败")
            output["backup_path"] = str(backup)
        tasks = {row["id"]: (row["name"], row["status"])
                 for row in connection.execute("SELECT id, name, status FROM tasks")}
        path_owners: dict[str, set[str]] = {}
        for task_id, raw in connection.execute(
            "SELECT DISTINCT source_task_id, source_file FROM detail_sku_parameters WHERE source_file IS NOT NULL AND source_file != ''"
        ):
            path_owners.setdefault(raw.casefold(), set()).add(task_id)
        cache: dict[str, tuple[Path, list[tuple[Path, dict]], dict[str, set[str]]]] = {}
        plan_cache: dict[tuple[str, str], dict] = {}
        rows = connection.execute(
            "SELECT id, sku, source_task_id, source_file FROM detail_sku_parameters ORDER BY source_task_id, id"
        ).fetchall()
        def plan_key_for(row: sqlite3.Row) -> tuple[str, str, str]:
            raw = row["source_file"] or ""
            return row["source_task_id"], raw, row["sku"] if not raw or Path(raw).suffix.lower() == ".json" else ""
        group_counts = Counter(plan_key_for(row) for row in rows)
        for row in rows:
            item = {"evidence_id": row["id"], "sku": row["sku"], "task_id": row["source_task_id"],
                    "old_source_file": row["source_file"] or ""}
            output["rows"].append(item)
            plan_key = plan_key_for(row)
            if plan_key in plan_cache:
                item.update(plan_cache[plan_key])
                continue
            try:
                task_id = row["source_task_id"]
                if task_id not in tasks:
                    raise ValueError("task_missing")
                if tasks[task_id][1] != "completed":
                    raise ValueError("task_not_completed")
                if task_id not in cache:
                    expected = field_task_directory(SimpleNamespace(id=task_id, name=tasks[task_id][0])).name
                    directories = _task_directories(tasks_root, task_id)
                    if len(directories) > 1:
                        raise ValueError("ambiguous_task_directory")
                    target = directories[0] if directories else tasks_root / expected
                    cache[task_id] = (target, _manifest_sources(task_id, target, roots),
                                      _context_map(task_id, [tasks_root, *roots]))
                target, manifests, contexts = cache[task_id]
                markdown_text = None
                markdown = None
                manifest_entry = None
                if not item["old_source_file"]:
                    image, markdown, markdown_text, manifest_entry, recovered_from = _recover_missing_source(
                        task_id, row["sku"], [tasks_root, *roots])
                    item["recovered_from"] = recovered_from
                elif Path(item["old_source_file"]).suffix.lower() == ".json":
                    image, markdown, manifest_entry, recovered_from = _recover_result_image(
                        task_id, row["sku"], [tasks_root, *roots], manifests)
                    item["recovered_from"] = recovered_from
                elif len(path_owners.get(item["old_source_file"].casefold(), set())) != 1:
                    raise ValueError("cross_task_source_conflict")
                elif Path(item["old_source_file"]).suffix.lower() == ".md":
                    image, markdown, manifest_entry, markdown_reason = _legacy_markdown_image(
                        item["old_source_file"], task_id, manifests, [tasks_root, *roots])
                    if not image:
                        raise ValueError(markdown_reason)
                else:
                    image, reason = _source_image(item["old_source_file"], [tasks_root, *roots], task_id)
                    if not image:
                        raise ValueError(reason)
                    markdown_text, markdown_reason = _contexts_markdown(contexts, item["old_source_file"])
                    if "conflict" in markdown_reason:
                        raise ValueError(markdown_reason)
                    matching = [(path, manifest) for path, manifest in manifests
                                if _entry(manifest, image.name)]
                    markdown, manifest_entry, manifest_reason = _markdown_source(
                        matching, image.name, [tasks_root, *roots], target)
                    if markdown_text:
                        markdown = None
                        markdown_reason = ""
                    elif markdown:
                        markdown_reason = ""
                    else:
                        markdown_reason = manifest_reason
                image_target = target / "image" / image.name
                identity = item["old_source_file"] or f"{task_id}:{row['sku']}:{image.name}"
                markdown_name = (f"legacy_{sha256(identity.casefold().encode('utf-8')).hexdigest()[:16]}.md"
                                 if markdown_text else markdown.name if markdown else "")
                markdown_target = target / "markdown" / markdown_name if markdown_name else None
                manifest_target = target / "json" / "manifest.json"
                item.update(image_source=str(image), image_target=str(image_target),
                            markdown_source=str(markdown) if markdown else "sku_contexts.json" if markdown_text else "",
                            markdown_target=str(markdown_target) if markdown_target else "",
                            markdown_status="ready" if markdown_target else "unmatched")
                pairs = [(image, image_target)] + ([(markdown, markdown_target)] if markdown else [])
                for source, destination in pairs:
                    if _contains_link(destination):
                        raise ValueError("target_link_conflict")
                    if destination.exists() and _digest(source) != _digest(destination):
                        raise ValueError("target_content_conflict")
                if markdown_target and _contains_link(markdown_target):
                    raise ValueError("target_link_conflict")
                if markdown_text and markdown_target.exists() and markdown_target.read_bytes() != markdown_text.encode("utf-8"):
                    raise ValueError("target_content_conflict")
                existing = _manifest(manifest_target)
                if manifest_target.exists() and existing is None:
                    raise ValueError("target_manifest_invalid_conflict")
                updated = dict(existing) if existing else {"images": []}
                updated["images"] = list(updated["images"])
                current_matches = [entry for entry in updated["images"] if isinstance(entry, dict)
                                   and entry.get("image_name") == image.name]
                if len(current_matches) > 1:
                    raise ValueError("target_manifest_conflict")
                current = current_matches[0] if current_matches else None
                if current and markdown_target and current.get("markdown_file") not in (None, markdown_name):
                    raise ValueError("target_manifest_conflict")
                if not current and markdown_target:
                    updated["images"].append({**(manifest_entry or {}), "image_name": image.name,
                                              "markdown_file": markdown_name})
                elif current and markdown_target and not current.get("markdown_file"):
                    current = {**current, "markdown_file": markdown_name}
                    updated["images"] = [current if entry.get("image_name") == image.name else entry
                                         for entry in updated["images"]]
                if apply:
                    _copy_verified(image, image_target)
                    if markdown:
                        _copy_verified(markdown, markdown_target)
                    if markdown_text:
                        _copy_text_verified(markdown_text, markdown_target)
                    if markdown_target and updated != existing:
                        _save_manifest(manifest_target, updated)
                    if item["old_source_file"] != str(image_target):
                        if not item["old_source_file"]:
                            cursor = connection.execute(
                                "UPDATE detail_sku_parameters SET source_file = ? WHERE source_task_id = ? AND sku = ? AND (source_file IS NULL OR source_file = '')",
                                (str(image_target), task_id, row["sku"]),
                            )
                        elif Path(item["old_source_file"]).suffix.lower() == ".json":
                            cursor = connection.execute(
                                "UPDATE detail_sku_parameters SET source_file = ? WHERE source_task_id = ? AND sku = ? AND source_file = ?",
                                (str(image_target), task_id, row["sku"], row["source_file"]),
                            )
                        else:
                            cursor = connection.execute(
                                "UPDATE detail_sku_parameters SET source_file = ? WHERE source_task_id = ? AND source_file = ?",
                                (str(image_target), task_id, row["source_file"]),
                            )
                        if cursor.rowcount != group_counts[plan_key]:
                            raise ValueError("database_changed_conflict")
                        connection.commit()
                item["status"] = "already_normalized" if (image == image_target and
                                  (not markdown_target or markdown == markdown_target) and updated == existing) else (
                                  "migrated" if apply else "ready")
            except (OSError, ValueError, AttributeError, TypeError, sqlite3.Error) as error:
                connection.rollback()
                item.update(status="conflict" if "conflict" in str(error) or "ambiguous" in str(error)
                            else "skipped", reason=str(error))
            plan_cache[plan_key] = {key: value for key, value in item.items()
                                    if key not in {"evidence_id", "sku", "task_id", "old_source_file"}}
        output["summary"] = dict(Counter(item["status"] for item in output["rows"]))
    finally:
        connection.close()
    return output


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True, help="SQLite database path")
    parser.add_argument("--tasks-root", type=Path, required=True, help="destination data/tasks directory")
    parser.add_argument("--source-root", type=Path, action="append", required=True,
                        help="approved source data/tasks directory; repeat if needed")
    parser.add_argument("--apply", action="store_true", help="copy files and update DB (default: preview)")
    parser.add_argument("--backup", type=Path, help="new SQLite backup path, required with --apply")
    parser.add_argument("--report", type=Path, help="write JSON report here instead of stdout")
    arguments = parser.parse_args()
    report = migrate_artifacts(arguments.db, arguments.tasks_root, arguments.source_root,
                               apply=arguments.apply, backup_path=arguments.backup)
    payload = json.dumps(report, ensure_ascii=False, indent=2)
    if arguments.report:
        arguments.report.parent.mkdir(parents=True, exist_ok=True)
        arguments.report.write_text(payload + "\n", encoding="utf-8")
    else:
        print(payload)


if __name__ == "__main__":
    main()
