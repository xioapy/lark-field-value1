"""Portable, allowlisted query snapshots. Uploaded SQL/database files are never executed."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import stat
import tempfile
import threading
import time
import zipfile
from collections import Counter
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import DateTime, create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from schemas.task import (
    Task, DetailSkuParameter, DetailSkuCategory, DetailSkuCategoryDecision,
    DetailCategoryImportState, SimilarityGroup, SimilarityGroupMember,
    CategoryMappingRule,
    DetailCatalogPathIndexState, DetailCatalogCategoryIndex, DetailCatalogPathIndex,
)
from features.detail_catalog.detail_catalog_service import _task_sku_directories, list_categories, sku_detail
from features.detail_catalog.detail_path_index_service import rebuild_path_index
from features.shared.parameter_path import parse_parameter_path

MAX_UPLOAD = 200 * 1024 * 1024
MAX_EXPANDED = 500 * 1024 * 1024
FORMAT_VERSION = 3
LEGACY_FORMAT_VERSION = 1
# Explicit projection: no credentials, task configuration, notes or raw review payloads.
PROJECTION = {
    Task: 'id name status',
    DetailSkuParameter: 'id sku position source_path parameter_value source_task_id source_table_name source_file standard_path_override source_completed_at',
    DetailSkuCategory: 'sku major_category minor_category source_row import_version',
    DetailSkuCategoryDecision: 'sku major_category minor_category origin root_task_id source_task_id',
    DetailCategoryImportState: 'id version row_count',
    SimilarityGroup: 'id target_path target_key action is_persistent status',
    SimilarityGroupMember: 'id group_id source_path source_key priority is_canonical status source_task_id first_sku source_file',
    CategoryMappingRule: 'id major_category minor_category scope_level origin source_path source_key mode target_path target_key action priority status source_task_id first_sku hit_count source_file first_parameter_value',
}
LEGACY_PROJECTION = {model: fields for model, fields in PROJECTION.items() if model is not CategoryMappingRule}
INDEX_MODELS = (DetailCatalogPathIndexState, DetailCatalogCategoryIndex, DetailCatalogPathIndex)


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def json_bytes(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')


def atomic_json(path: Path, value):
    temporary = path.with_suffix('.tmp')
    with temporary.open('wb') as stream:
        stream.write(json_bytes(value))
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def export_payload(database: Path, format_version: int = FORMAT_VERSION):
    """Take a live SQLite backup locally, then export only the query projection."""
    from config import settings

    if format_version not in (LEGACY_FORMAT_VERSION, FORMAT_VERSION):
        raise ValueError('不支持的数据版本')
    projection = LEGACY_PROJECTION if format_version == LEGACY_FORMAT_VERSION else PROJECTION

    with tempfile.TemporaryDirectory(prefix='design-export-') as temporary:
        snapshot = Path(temporary) / 'source.db'
        with closing(sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True)) as source:
            with closing(sqlite3.connect(snapshot)) as target:
                source.backup(target)
        with closing(sqlite3.connect(snapshot)) as db:
            db.row_factory = sqlite3.Row
            tables = {}
            for model, fields in projection.items():
                table = model.__tablename__
                where = " WHERE status = 'active'" if model in (SimilarityGroup, SimilarityGroupMember, CategoryMappingRule) else ''
                rows = [dict(row) for row in db.execute(f'SELECT {", ".join(fields.split())} FROM {table}{where}')]
                tables[table] = sorted(rows, key=lambda row: json_bytes(row))
            groups = {row['id'] for row in tables[SimilarityGroup.__tablename__]}
            members = tables[SimilarityGroupMember.__tablename__]
            members[:] = [row for row in members if row['group_id'] in groups]
            if format_version == LEGACY_FORMAT_VERSION:
                categories = {
                    row['sku']: (row['major_category'], row['minor_category'])
                    for row in tables[DetailSkuCategory.__tablename__]
                }
                categories.update({
                    row['sku']: (row['major_category'], row['minor_category'])
                    for row in tables[DetailSkuCategoryDecision.__tablename__]
                })
                rules = {
                    (row['major_category'], row['minor_category'], row['source_key']): row
                    for item in db.execute(
                        'SELECT major_category, minor_category, source_key, mode, target_path, action '
                        "FROM category_mapping_rules WHERE status = 'active'"
                    )
                    for row in (dict(item),)
                    if row['mode'] == 'override'
                }
                legacy_parameters = []
                for row in tables[DetailSkuParameter.__tablename__]:
                    rule = rules.get((*categories.get(row['sku'], ('', '')), row['source_path'].casefold()))
                    if not rule or row['standard_path_override']:
                        legacy_parameters.append(row)
                    elif (rule['action'] or 'map') == 'map' and rule['target_path']:
                        legacy_parameters.append({**row, 'standard_path_override': rule['target_path']})
                tables[DetailSkuParameter.__tablename__] = legacy_parameters
            tasks = {row['source_task_id'] for row in tables[DetailSkuParameter.__tablename__] + members if row['source_task_id']}
            tables[Task.__tablename__] = [row for row in tables[Task.__tablename__] if row['id'] in tasks]
            # Task status can later change during a rerun. Catalog rows themselves are the
            # last committed, reviewed version; never replace them with task draft files.
            directories = {}
            for task_id in sorted(tasks):
                paths = [settings.TASKS_DIR / f'{task_id}_{suffix}.json' for suffix in ('sku_contexts', 'mapping_review_v5')]
                def stamps():
                    return [(p.stat().st_mtime_ns, p.stat().st_size) if p.exists() else None for p in paths]
                before = stamps()
                found = _task_sku_directories(task_id)
                if before != stamps():
                    raise ValueError('目录出处正在更新，请稍后重试')
                skus = {row.get('sku') or row.get('first_sku') for row in tables[DetailSkuParameter.__tablename__] + members if row['source_task_id'] == task_id}
                directories[task_id] = {sku: sorted(values) for sku, values in found.items() if sku in skus}
    return json_bytes({'tables': tables, 'directories': directories})


def write_package(payload: bytes, destination: Path, format_version: int = FORMAT_VERSION):
    if len(payload) > MAX_EXPANDED - 65536:
        raise ValueError('查询数据超过 500 MiB 解包限制')
    if format_version not in (LEGACY_FORMAT_VERSION, FORMAT_VERSION):
        raise ValueError('不支持的数据版本')
    manifest = {'format': format_version, 'version': time.time_ns(), 'data_time': utc_now(),
                'sha256': hashlib.sha256(payload).hexdigest()}
    with zipfile.ZipFile(destination, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('manifest.json', json_bytes(manifest))
        archive.writestr('catalog.json', payload)
    if destination.stat().st_size > MAX_UPLOAD:
        raise ValueError('上传包超过 200 MiB 限制')
    return manifest


def read_package(path: Path):
    if path.stat().st_size > MAX_UPLOAD:
        raise ValueError('上传包超过 200 MiB 限制')
    with zipfile.ZipFile(path) as archive:
        infos = archive.infolist()
        if len(infos) != 2 or {i.filename for i in infos} != {'manifest.json', 'catalog.json'}:
            raise ValueError('上传包只能包含 manifest.json 和 catalog.json')
        if sum(i.file_size for i in infos) > MAX_EXPANDED:
            raise ValueError('解包大小超过 500 MiB 限制')
        for info in infos:
            mode = stat.S_IFMT(info.external_attr >> 16)
            if mode not in (0, stat.S_IFREG) or info.flag_bits & 1:
                raise ValueError('不接受链接、目录或加密文件')
        if archive.getinfo('manifest.json').file_size > 65536:
            raise ValueError('版本信息过大')
        manifest = json.loads(archive.read('manifest.json'))
        payload = archive.read('catalog.json')
    if not isinstance(manifest, dict) or set(manifest) != {'format', 'version', 'data_time', 'sha256'}:
        raise ValueError('版本信息格式不正确')
    if type(manifest['format']) is not int or manifest['format'] != FORMAT_VERSION or type(manifest['version']) is not int or not 0 < manifest['version'] < 10**20:
        raise ValueError('不支持的数据版本')
    stamp = datetime.fromisoformat(manifest['data_time'])
    if stamp.tzinfo is None:
        raise ValueError('数据时间必须包含时区')
    if hashlib.sha256(payload).hexdigest() != manifest['sha256']:
        raise ValueError('数据校验失败')
    return manifest, json.loads(payload)


def build_database(directory: Path, payload):
    if not isinstance(payload, dict) or set(payload) != {'tables', 'directories'}:
        raise ValueError('查询数据格式不正确')
    tables, directories = payload['tables'], payload['directories']
    if not isinstance(tables, dict) or set(tables) != {m.__tablename__ for m in PROJECTION}:
        raise ValueError('查询表不符合白名单')
    if not isinstance(directories, dict):
        raise ValueError('目录出处格式不正确')
    for task, skus in directories.items():
        if not isinstance(task, str) or not isinstance(skus, dict):
            raise ValueError('目录出处格式不正确')
        for sku, values in skus.items():
            if not isinstance(sku, str) or not isinstance(values, list) or any(not isinstance(v, str) or len(v) > 4096 for v in values):
                raise ValueError('目录出处格式不正确')
    directory.mkdir(parents=True, exist_ok=True)
    engine = create_engine(f'sqlite:///{(directory / "catalog.db").as_posix()}', poolclass=NullPool)
    try:
        for model in (*PROJECTION, *INDEX_MODELS):
            model.__table__.create(engine)
        with engine.begin() as connection:
            for model, fields in PROJECTION.items():
                rows = tables[model.__tablename__]
                if not isinstance(rows, list):
                    raise ValueError('查询表数据必须是列表')
                for row in rows:
                    if not isinstance(row, dict) or set(row) != set(fields.split()):
                        if model is SimilarityGroup and set(row) == set(fields.split()) - {'is_persistent'}:
                            row['is_persistent'] = False
                        elif model is CategoryMappingRule and set(row) == set(fields.split()) - {'scope_level', 'origin'}:
                            row.update(scope_level='minor', origin='manual')
                        else:
                            raise ValueError(f'{model.__tablename__} 包含未允许的字段')
                    for name, value in row.items():
                        column = model.__table__.c[name]
                        if value is None:
                            if not column.nullable:
                                raise ValueError(f'{name} 不可为空')
                        elif isinstance(column.type, DateTime):
                            row[name] = datetime.fromisoformat(value)
                        elif column.type.python_type is str:
                            if not isinstance(value, str) or (column.type.length and len(value) > column.type.length):
                                raise ValueError(f'{name} 字段格式不正确')
                        elif column.type.python_type in (int, bool):
                            if type(value) not in (int, bool):
                                raise ValueError(f'{name} 字段格式不正确')
                    if model in (DetailSkuParameter, SimilarityGroupMember, CategoryMappingRule):
                        if len(parse_parameter_path(row['source_path'])) != 3:
                            raise ValueError('原路径必须有三级')
                if rows:
                    connection.execute(model.__table__.insert(), rows)
        with Session(engine) as db:
            report = rebuild_path_index(db)
            if report.get('status') == 'failed':
                raise ValueError('无法生成查询索引')
            db.info.update(detail_catalog_read_only=True, source_directories=directories)
            list_categories(db)
            first = db.query(DetailSkuParameter.sku).first()
            if first:
                sku_detail(db, first[0])
        atomic_json(directory / 'directories.json', directories)
    finally:
        engine.dispose()


class SnapshotStore:
    """One worker, serialized publishers, request-pinned immutable data generations."""
    def __init__(self, root: Path):
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.publisher = threading.Lock()
        self.references = Counter()
        self.current_file = root / 'current.json'
        self.current = json.loads(self.current_file.read_text('utf-8')) if self.current_file.exists() else None
        empty = root / 'empty'
        if not (empty / 'catalog.db').exists():
            build_database(empty, {'tables': {m.__tablename__: [] for m in PROJECTION}, 'directories': {}})

    def status(self):
        with self.lock:
            current = self.current or {}
            checked = current.get('checked_at')
            return {'ready': bool(self.current), 'format': FORMAT_VERSION, 'version': current.get('version'), 'sha256': current.get('sha256'),
                    'data_time': current.get('data_time'), 'synced_at': current.get('synced_at'), 'checked_at': checked,
                    'delayed': not checked or (datetime.now(timezone.utc) - datetime.fromisoformat(checked)).total_seconds() > 600}

    def check(self, digest: str):
        with self.lock:
            needed = not self.current or self.current['sha256'] != digest
            if not needed:
                updated = {**self.current, 'checked_at': utc_now()}
                atomic_json(self.current_file, updated)
                self.current = updated
            return {'needs_upload': needed, **self.status()}

    @contextmanager
    def session(self):
        with self.lock:
            version = str(self.current['version']) if self.current else 'empty'
            folder = self.root / version
            self.references[version] += 1
        engine = None
        try:
            engine = create_engine(f'sqlite:///file:{(folder / "catalog.db").as_posix()}?mode=ro&uri=true', poolclass=NullPool)
            with Session(engine) as db:
                db.connection().exec_driver_sql('PRAGMA query_only = ON')
                db.info.update(detail_catalog_read_only=True, source_directories=json.loads((folder / 'directories.json').read_text('utf-8')))
                yield db
        finally:
            if engine:
                engine.dispose()
            with self.lock:
                self.references[version] -= 1

    def publish(self, path: Path):
        if not self.publisher.acquire(blocking=False):
            raise ValueError('已有同步任务，请稍后重试')
        try:
            manifest, payload = read_package(path)
            with self.lock:
                if self.current and manifest['sha256'] == self.current['sha256']:
                    return self.check(manifest['sha256'])
                highwater = self.current.get('highwater', self.current['version']) if self.current else 0
                if manifest['version'] <= highwater:
                    raise ValueError('拒绝过期数据版本，请重新导出')
            with tempfile.TemporaryDirectory(dir=self.root, prefix='incoming-') as temporary:
                staging = Path(temporary) / 'version'
                build_database(staging, payload)
                atomic_json(staging / 'manifest.json', manifest)
                with self.lock:
                    destination = self.root / str(manifest['version'])
                    if destination.exists():
                        raise ValueError('数据版本已存在')
                    staging.rename(destination)
                    current = {**manifest, 'highwater': manifest['version'], 'synced_at': utc_now(), 'checked_at': utc_now()}
                    atomic_json(self.current_file, current)
                    self.current = current
                    self._prune()
            return self.status()
        finally:
            self.publisher.release()

    def _prune(self):
        versions = sorted((p for p in self.root.iterdir() if p.is_dir() and p.name.isdigit()), key=lambda p: int(p.name), reverse=True)
        keep = {p.name for p in versions[:3]} | {str(self.current['version'])}
        for folder in versions:
            if folder.name not in keep and not self.references[folder.name]:
                shutil.rmtree(folder)

    def rollback(self, version: str):
        # Run with the backend stopped; live rollback is intentionally not a public API.
        if not version.isdigit():
            raise ValueError('版本号只能包含数字')
        manifest = json.loads((self.root / version / 'manifest.json').read_text('utf-8'))
        if manifest['format'] != FORMAT_VERSION or not (self.root / version / 'catalog.db').is_file():
            raise ValueError('版本不兼容或不完整')
        current = {**manifest, 'highwater': max((self.current or {}).get('highwater', 0), manifest['version']),
                   'synced_at': utc_now(), 'checked_at': None}
        atomic_json(self.current_file, current)
        self.current = current
