"""解释未归属裁图并预览人工归位；决定只作用于本批图片，不改文字映射。"""
import hashlib
import json
from pathlib import Path

from PIL import Image

from components.pipeline_models import OcrLine
from features.shared.parameter_path import parse_parameter_path
from .visual_attachment_service import _normalized, _is_blue_heading, _is_primary_heading, _primary_title_bindings, resolve_visual_anchor


GENERATION_OPERATIONS = frozenset({'prepare', 'reextract', 'render'})


def editable(record):
    return record.get('status') == 'published' or record.get('status') not in {'publishing', 'excluded'} and not any(
        record.get(key) for key in ('journal', 'text_journal', 'attachment_write'))


def can_edit_images(state, record):
    operation = state.get('operation')
    return (record['status'] != 'preparing' and editable(record) and
            (not operation or operation in GENERATION_OPERATIONS and not record.get('excluded_after_publish')))


def unbound(asset, *, explicit=False):
    return (asset.get('origin') == 'extracted' and not asset.get('anchor')
            and asset.get('decision') in ({'keep', 'pending'} if explicit else {'keep'})
            and not asset.get('image_error') and (explicit or not asset.get('manual')))


def _context(record):
    original = Path(record.get('original') or '')
    path = Path((record.get('manifest') or {}).get('ocr_path') or '')
    try:
        if not path.resolve().is_relative_to(original.resolve().parent) or path.stat().st_size > 16_000_000:
            return None
        lines = [OcrLine(text=str(row['text']), bbox=tuple(row['bbox']), confidence=float(row['confidence']))
                 for row in json.loads(path.read_text('utf-8'))]
        with Image.open(original) as image:
            return image.convert('RGB'), lines
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _primary(record, image, line):
    return _is_primary_heading(image, line, (record.get('manifest') or {}).get('detections', []))


def describe(record, asset, columns, mappings=(), context=None):
    mappings = tuple(mappings)
    result = {'reason': '图片已裁出，但原标题未能唯一对应标准一级或二级。未确定归属时不会嵌入生成图。',
              'title': asset.get('title') or '未识别标题', 'level': '', 'source_parent': '',
              'case_key': '', 'recommended_anchor': '', 'evidence': ''}
    if candidates := asset.get('parameter_candidates'):
        return {**result, 'reason': '图片上方参数的名称和完整值命中多个字段，图片暂未归属。',
                'evidence': '请核对候选参数：' + '、'.join(candidates), 'parameter_candidates': candidates}
    context = context or _context(record)
    if not context or not asset.get('source_box'):
        result['evidence'] = '缺少可靠的标题位置证据，请对照原图手动选择。'
        return result
    image, lines = context
    top, bottom = asset['source_box'][1], asset['source_box'][3]
    titles = [line for line in lines if _normalized(line.text) == _normalized(asset.get('title'))
              and line.confidence >= .95 and line.bbox[3] <= top+8]
    title = max(titles, key=lambda line: line.bbox[3]) if titles else None
    if not title or top-title.bbox[3] > max(32, title.bbox[3]-title.bbox[1]):
        result['evidence'] = '原标题位置不明确，请对照原图手动选择。'
        return result
    if _primary(record, image, title):
        result['level'] = '一级'
    elif _is_blue_heading(image, title):
        parents = [line for line in lines if line.confidence >= .95 and line.bbox[3] < title.bbox[1]
                   and _primary(record, image, line)]
        if parents:
            result.update(level='二级', source_parent=max(parents, key=lambda line: line.bbox[3]).text)
    if not result['level']:
        result['evidence'] = '尚不能可靠确认原标题是一层还是二层，请对照原图选择。'
        return result
    result['case_key'] = json.dumps([result['level'], _normalized(result['source_parent']), _normalized(result['title'])], ensure_ascii=False)
    source_path = (result['source_parent'], title.text) if result['level'] == '二级' else (title.text,)
    direct = resolve_visual_anchor(title.text, columns, mappings, title_path=source_path)
    if direct:
        result.update(recommended_anchor=direct, evidence='原标题的完整层级可以对应到当前字段映射。')
        return result
    bound = resolve_visual_anchor(title.text, columns, mappings, title_path=source_path,
                                  primary_bindings=_primary_title_bindings(columns))
    if bound:
        evidence = ('原标题已确认为一级，使用配置的一级标题归属。' if result['level'] == '一级'
                    else '原图的一、二级标题同名，按配置保留两层并统一标题。')
        result.update(recommended_anchor=bound, evidence=evidence)
        return result
    if result['level'] == '一级':
        evidence = []
        for line in sorted(lines, key=lambda line: (line.bbox[1], line.bbox[0])):
            if line.bbox[1] < bottom or line.confidence < .95:
                continue
            if _primary(record, image, line):
                break
            if not _is_blue_heading(image, line):
                continue
            child_parents = {parse_parameter_path(rule['target_path'])[0] for rule in mappings
                             if rule['target_path'] in columns
                             and len(parse_parameter_path(rule['source_path'])) == 3
                             and _normalized(parse_parameter_path(rule['source_path'])[1]) == _normalized(line.text)}
            if len(child_parents) > 1:
                result['evidence'] = '该原标题下的二级对应多个标准一级，无法推荐唯一归属，请人工选择。'
                return result
            target = resolve_visual_anchor(line.text, columns, mappings)
            if target and len(parse_parameter_path(target)) == 2:
                evidence.append((line.text, target))
        parents = {parse_parameter_path(target)[0] for _, target in evidence}
        if len(parents) == 1:
            child, target = evidence[0]
            result.update(recommended_anchor=next(iter(parents)),
                evidence=f'原图下方“{child}”已对应“{target}”，本段可确认的二级均属于同一标准一级。')
        elif parents:
            result['evidence'] = '该原标题下的二级对应多个标准一级，无法推荐唯一归属，请人工选择。'
    if not result['evidence']:
        result['evidence'] = '没有足够的已确认标题映射证据，请对照原图手动选择。'
    return result


def descriptions(record, columns, mappings):
    assets = [asset for asset in record.get('assets', []) if unbound(asset, explicit=True)]
    context = _context(record) if assets else None
    return {asset['id']: describe(record, asset, columns, mappings, context) for asset in assets}


def preview(state, record_id, request, *, options, mappings, mapping_version):
    record = next((row for row in state['records'] if row['record_id'] == record_id), None)
    if not record or record['revision'] != request['revision'] or not can_edit_images(state, record):
        raise ValueError('任务正在处理、已写回或审核版本已变化，请刷新')
    asset = next((row for row in record['assets'] if row['id'] == request['asset_id']), None)
    if not asset or not unbound(asset, explicit=True):
        raise ValueError('此图片已归属、已人工处理或不属于未归属裁图，请刷新')
    anchor = request['anchor']
    parameter_candidate = anchor in asset.get('parameter_candidates', ())
    if (not parameter_candidate and len(parse_parameter_path(anchor)) not in (1, 2)
            or anchor not in options(state['columns'], record)):
        raise ValueError('请选择标准一级或二级标题，不能选择参数名称')
    info = describe(record, asset, state['columns'], mappings(record))
    scope = request.get('scope', 'current')
    if scope not in {'current', 'batch'}:
        raise ValueError('图片归属仅支持当前图片或本批同类图片')
    if scope == 'batch' and (len(record.get('category', [])) != 2 or not info['case_key']):
        raise ValueError('缺少明确小类或原图标题层级，暂不能批量应用')
    matches = []
    for row in state['records']:
        if not can_edit_images(state, row) or (row['record_id'] != record_id and (scope == 'current' or row['status'] == 'published')):
            continue
        if scope == 'batch' and row.get('category') != record.get('category'):
            continue
        if anchor not in options(state['columns'], row):
            continue
        context = None
        for other in row['assets']:
            if not unbound(other, explicit=row['record_id'] == record_id and other['id'] == asset['id']):
                continue
            if scope == 'current' and other['id'] != asset['id']:
                continue
            if scope == 'batch':
                if _normalized(other.get('title')) != _normalized(asset.get('title')):
                    continue
                context = context or _context(row)
                if describe(row, other, state['columns'], context=context)['case_key'] != info['case_key']:
                    continue
            matches.append({'record_id': row['record_id'], 'sku': row['sku'], 'asset_id': other['id'],
                            'revision': row['revision']})
    try:
        sources = [(row['record_id'], hashlib.sha256(Path(row['original']).read_bytes()).hexdigest())
                   for row in state['records'] if any(match['record_id'] == row['record_id'] for match in matches)]
    except OSError as error:
        raise ValueError('原图缺失或已失效，请补齐后重新预览') from error
    fingerprint = {'record_id': record_id, 'asset_id': asset['id'], 'anchor': anchor, 'scope': scope,
                   'case_key': info['case_key'], 'mapping_version': mapping_version, 'matches': matches,
                   'sources': sources}
    signature = hashlib.sha256(json.dumps(fingerprint, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    return {'signature': signature, 'matches': matches, 'image_count': len(matches),
            'record_count': len({row['record_id'] for row in matches}), **info}
