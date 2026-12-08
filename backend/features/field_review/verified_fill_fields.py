"""从实际写入且回读通过的参数登记小类标准字段，不覆盖已有规则。"""

from collections import defaultdict

from schemas.task import CategoryMappingRule, SimilarityGroup, SimilarityGroupMember
from features.shared.parameter_matcher import cell_text, normalize_sku
from features.shared.parameter_path import parse_parameter_path
from .mapping_review_v5_service import mapping_category_scope, _field_name, _field_compatible
from .similarity_group_service import commit_changes, current_mapping_version, normalize_full_path, MappingVersionConflict


def register_verified_fill_fields(db, task_id, contexts, audit_rows, *, dry_run=False):
    by_record = defaultdict(list)
    for context in contexts:
        if context.get('record_id'):
            by_record[str(context['record_id'])].append(context)
    candidates = {}
    ignored = 0
    for row in audit_rows:
        if row.get('status') != 'verified' or row.get('kind') not in (None, '', 'extracted'):
            ignored += 1
            continue
        value = cell_text(row.get('approved_value') if row.get('approved_value') is not None else row.get('parameter_value'))
        if not value or value in {'-', '—', '–'} or row.get('error_code'):
            ignored += 1
            continue
        if row.get('final_readback_value') is not None and cell_text(row['final_readback_value']) != value:
            ignored += 1
            continue
        matches = [context for context in by_record.get(str(row.get('record_id') or ''), [])
                   if (not row.get('table_id') or row['table_id'] == context.get('table_id'))
                   and (not row.get('table_name') or row['table_name'] == context.get('table_name'))]
        if len(matches) != 1:
            ignored += 1
            continue
        context = matches[0]
        scope = mapping_category_scope(db, context)
        try:
            target = normalize_full_path(row.get('target_field'))
            if len(parse_parameter_path(target)) != 3:
                raise ValueError('不是三级参数字段')
        except (ValueError, TypeError):
            ignored += 1
            continue
        fields = [field for field in context.get('field_metadata') or []
                  if _field_name(field).casefold() == target.casefold()]
        if not scope or len(fields) != 1 or not _field_compatible(fields[0]):
            ignored += 1
            continue
        key = (*scope, target.casefold())
        if key not in candidates:
            image = context.get('image_result') or {}
            candidates[key] = {'major': scope[0], 'minor': scope[1], 'target_path': target,
                'first_sku': normalize_sku(context.get('sku')),
                'source_file': image.get('long_image_path') or image.get('image_path') or context.get('path') or '',
                'first_parameter_value': value, 'records': set()}
        candidates[key]['records'].add(str(context['record_id']))

    for attempt in range(3):
        version = current_mapping_version(db)
        if not candidates:
            return {'status': 'completed', 'eligible_fields': 0, 'added': [], 'preserved_fields': 0,
                    'protected_fields': 0, 'ignored_rows': ignored, 'version': version}
        existing = {(rule.major_category, rule.minor_category, rule.source_key)
                    for rule in db.query(CategoryMappingRule).filter(
                        CategoryMappingRule.major_category.in_({key[0] for key in candidates}))}
        locked = {member.source_key for member in db.query(SimilarityGroupMember).join(SimilarityGroup).filter(
            SimilarityGroupMember.status == 'active', SimilarityGroup.is_locked.is_(True),
            SimilarityGroupMember.source_key.in_({key[2] for key in candidates}))}
        added, changes = [], []
        preserved = protected = 0
        for key, candidate in candidates.items():
            if key in existing:
                preserved += 1
                continue
            if key[2] in locked:
                protected += 1
                continue
            path = candidate['target_path']
            added.append({'major': key[0], 'minor': key[1], 'target_path': path})
            changes.append({'operation': 'set_category_rule', 'major': key[0], 'minor': key[1],
                'source_path': path, 'target_path': path, 'scope_level': 'minor', 'mode': 'override', 'action': 'map',
                **{name: candidate[name] for name in ('first_sku', 'source_file', 'first_parameter_value')},
                'hit_count': len(candidate['records'])})
        try:
            outcome = commit_changes(db, expected_version=version, changes=changes,
                source_task_id=task_id, action='verified_fill_category_fields', dry_run=dry_run)
            return {'status': 'completed', 'eligible_fields': len(candidates), 'added': added,
                'preserved_fields': preserved, 'protected_fields': protected, 'ignored_rows': ignored,
                'version': outcome['version']}
        except MappingVersionConflict:
            db.rollback()
            if attempt == 2:
                raise
