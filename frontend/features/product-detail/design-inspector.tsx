'use client'

import { ImagePlus, RotateCcw, Type } from 'lucide-react'
import { Input } from '@/components/ui/input'
import type { DesignContent, DesignPosition, DesignRole, DesignRule, DesignSelector, DesignTemplateContext, ProductDetailAsset } from '@/lib/api'
import { parseParameterPath, serializeParameterPath } from '@/lib/parameter-path'
import type { DesignHit } from './design-canvas'

type Property = { key: string; label: string; kind: 'color' | 'text' } | {
  key: string; label: string; kind: 'number'; min: number; max: number; step?: number; unit?: string
} | { key: string; label: string; kind: 'select'; options: [string, string][] }

const number = (key: string, label: string, min = 0, max = 200, step = 1, unit = 'px'): Property =>
  ({ key, label, kind: 'number', min, max, step, unit })
const color = (key: string, label: string): Property => ({ key, label, kind: 'color' })
const select = (key: string, label: string, options: [string, string][]): Property => ({ key, label, kind: 'select', options })
const prefix: Property[] = [
  select('prefix_mode', '固定前缀', [['none', '无'], ['dot', '圆点'], ['square', '方块'], ['dash', '短线'], ['text', '自定义文字']]),
  { key: 'prefix_text', label: '前缀文字', kind: 'text' },
  number('prefix_gap', '前缀间距', 0, 100),
]
const textStyle = [select('font_family', '字体', []), number('font_size', '字号', 8, 100, .1),
  number('font_weight', '字重', 100, 900, 100, ''), number('letter_spacing', '字距', -5, 30, .1),
  number('line_height', '行距', 8, 240), color('color', '文字颜色'),
  select('text_align', '对齐方式', [['left', '左对齐'], ['center', '居中'], ['right', '右对齐']])]
const textBox = [number('box_width', '文本框宽度', 0, 800), number('x_offset', '横向缩进', 0, 360),
  number('space_before', '上间距'), number('space_after', '下间距')]
const fontNames: [string, string][] = [['Source Han Sans CN', '思源黑体'], ['Microsoft YaHei UI', '微软雅黑']]

const properties: Record<DesignRole, Property[]> = {
  canvas: [number('page_height', '分页参考高度', 0, 10000), number('margin_top', '上边距', 0, 300),
    number('margin_bottom', '下边距', 0, 300), number('margin_left', '左边距', 0, 300), number('margin_right', '右边距', 0, 300),
    select('background_mode', '背景方式', [['auto', '沿用图片取色'], ['fixed', '固定颜色']]), color('background', '画布颜色')],
  title: [...textStyle, ...prefix, ...textBox],
  section: [...textStyle, ...prefix, color('background', '标题背景色'), number('min_height', '标题最小高度'),
    number('inset', '标题距画布左右边缘', 0, 360), number('text_inset', '标题文字内边距', 0, 100),
    number('space_before', '二级标题上间距'), number('space_after', '二级标题下间距'), number('group_after', '二级区块下间距'),
    number('first_image_gap', '一级标题到首个图片二级的间距')],
  row: [select('flow', '字段排列', [['compact', '紧凑流式'], ['full', '每项独占一行']]),
    number('gap', '名称与参数值间距'), number('vertical_gap', '字段纵向间距'), number('horizontal_gap', '字段横向间距'),
    number('max_per_row', '每行最多字段数', 1, 6, 1, ''),
    select('snap', '字段吸附', [['start', '左'], ['center', '居中'], ['end', '右']]),
    select('align', '参数字段垂直对齐', [['top', '顶部'], ['baseline', '文字基线'], ['center', '居中'], ['bottom', '底部']]),
    ...textBox, number('min_height', '字段最小高度', 0, 300)],
  label: [...textStyle, ...prefix, ...textBox],
  content: [select('value_mode', '内容类型', [['text', '飞书参数值'], ['image', '固定图片']]),
    select('asset_id', '图片素材', []), number('image_width', '图片宽度', 20, 800),
    ...textStyle, ...prefix, ...textBox, select('wrap', '自动换行', [['auto', '自动换行'], ['single', '单行省略']])],
  image: [number('space_before', '图片组上间距'), number('space_after', '图片组下间距'),
    number('device_space_before', '技术参数图上间距'), number('device_space_after', '技术参数下间距')],
  caption: [...textStyle, number('vertical_gap', '图注行间距'), number('space_before', '图注上间距'), number('space_after', '图注下间距')],
  divider: [select('placement', '分隔线位置', [['hidden', '隐藏'], ['after', '区块末尾'], ['around', '图片与图注上下']]),
    number('width', '线宽', 1, 20), color('color', '线条颜色'),
    select('style', '线型', [['solid', '实线'], ['dashed', '虚线'], ['dotted', '点线']]),
    number('space_before', '线上间距', 0, 100), number('space_after', '线下间距', 0, 100)],
}

export const roleNames: Record<DesignRole, string> = {
  canvas: '画布', title: '一级标题', section: '二级标题', row: '参数排版', label: '参数名称',
  content: '参数值', image: '图片', caption: '图注', divider: '分隔线',
}
const contents: Record<DesignContent, string> = { all: '所有内容', image: '仅图片', mixed: '图文混排', text: '仅文字' }
const positions: Record<DesignPosition, string> = { any: '所有位置', before: '首个正文二级之前', after: '从首个正文二级起' }
const conditionalRoles: DesignRole[] = ['section', 'image', 'caption', 'divider']
const selectClass = 'h-9 w-full min-w-0 rounded-md border border-slate-200 bg-white px-2 text-sm'

export const sameRule = (a: DesignSelector, b: DesignSelector) =>
  a.role === b.role && a.path === b.path && a.content === b.content && a.position === b.position

export function pathLabel(path: string) {
  return path ? parseParameterPath(path).join(' / ') : '所有同类元素'
}

function matches(rule: DesignSelector, target: DesignSelector) {
  return rule.role === target.role && (!rule.path || rule.path === target.path || target.path.startsWith(rule.path + '.')) &&
    (rule.content === 'all' || rule.content === target.content) && (rule.position === 'any' || rule.position === target.position)
}

function isProductOrDrawing(path: string) {
  return Boolean(path && parseParameterPath(path).some(part => /^(商品图|线稿图)(?: *\([^()]*\))?$/.test(part)))
}

function specificity(rule: DesignSelector) {
  return (rule.path ? parseParameterPath(rule.path).length : 0) * 10
    + (Number(rule.content !== 'all') + Number(rule.position !== 'any')) * 2 + Number(rule.content !== 'all')
}

function resolved(rules: DesignRule[], target: DesignSelector, key: string) {
  return rules.filter(rule => matches(rule, target) && key in rule.values)
    .reduce<DesignRule | undefined>((winner, rule) => !winner || specificity(rule) >= specificity(winner) ? rule : winner, undefined)
}

function hex(value: string) {
  if (/^#[0-9a-f]{6}$/i.test(value)) return value
  const rgb = value.match(/^rgb\((\d+),\s*(\d+),\s*(\d+)\)$/)
  return rgb ? '#' + rgb.slice(1).map(part => Number(part).toString(16).padStart(2, '0')).join('') : ''
}

export default function DesignInspector({ selector, setSelector, hits, activeHit, draft, context, canvas, update, disabled, assets, upload }: {
  selector: DesignSelector; setSelector: (selector: DesignSelector) => void
  hits: DesignHit[]; activeHit?: DesignHit; draft: DesignRule[]; context: DesignTemplateContext | null; canvas: Record<string, string>
  update: (values: Record<string, string | number | undefined>) => void; disabled: boolean
  assets: ProductDetailAsset[]; upload: (kind: ProductDetailAsset['kind'], file: File | undefined) => Promise<ProductDetailAsset | undefined>
}) {
  const direct = draft.find(rule => sameRule(rule, selector))
  const examples = hits.filter(hit => matches(selector, hit))
  const rolePaths = hits.filter(hit => hit.role === selector.role || selector.role === 'divider' && hit.role === 'section')
    .map(hit => hit.path)
  const exactPaths = Array.from(new Set([
    ...rolePaths.flatMap(path => {
      const parts = parseParameterPath(path)
      return parts.map((_, index) => serializeParameterPath(parts.slice(0, index + 1)))
    }),
    ...(selector.path ? [selector.path] : []),
  ]))
  const selectedImage = activeHit?.role === 'image' && matches(selector, activeHit) ? activeHit : undefined
  const sample = selectedImage ?? examples[0]
  const role = selector.role
  const productOrDrawing = role === 'image' && isProductOrDrawing(selector.path)
  const globalRules = context?.global_rules ?? []
  const conditional = conditionalRoles.includes(role)
  const baseValues: Record<string, string | number> = role === 'canvas' ? {
    ...canvas, page_height: context?.page_height ?? 1300, background: context?.background ?? '#ffffff', background_mode: 'auto',
  } : (sample?.values ?? {})
  const inheritedValue = (key: string) => resolved(globalRules, sample || selector, key)?.values[key]
  const effective = (key: string) => direct?.values[key] ?? inheritedValue(key) ?? baseValues[key]
  const placement = direct?.values.placement ?? inheritedValue('placement') ?? baseValues.placement ?? 'hidden'
  const backgroundMode = direct?.values.background_mode ?? inheritedValue('background_mode') ?? 'auto'
  const fieldPath = selector.path ? parseParameterPath(selector.path).length === 3 : false
  const valueMode = effective('value_mode')
  const imageValue = role === 'content' && valueMode === 'image'
  const prefixMode = effective('prefix_mode') || 'none'
  const hasDevice = Boolean(selectedImage?.values.device_space_before && !isProductOrDrawing(selectedImage.path))
  const hasFirstImage = examples.some(hit => hit.values.first_image_gap !== '')
  const usesFirstImageGap = Boolean(sample?.values.first_image_gap && effective('first_image_gap') !== undefined &&
    (direct?.values.first_image_gap !== undefined || inheritedValue('first_image_gap') !== undefined))
  const imageAssets = assets.filter(asset => asset.kind === 'image').map(asset => [asset.id, asset.name] as [string, string])
  const fonts = new Map([...fontNames, ...assets.filter(asset => asset.kind === 'font' && asset.metadata.family)
    .map(asset => [String(asset.metadata.family), asset.name] as [string, string])])
  if (baseValues.font_family && !fonts.has(String(baseValues.font_family))) {
    fonts.set(String(baseValues.font_family), String(baseValues.font_family))
  }
  const imageKeys = ['asset_id', 'image_width']
  const flowKeys = ['horizontal_gap', 'max_per_row', 'snap']
  const controls = properties[role].filter(field =>
    (role !== 'canvas' || field.key !== 'background' || backgroundMode === 'fixed') &&
    (role !== 'divider' || field.key === 'placement' || placement !== 'hidden') &&
    (role !== 'row' || !flowKeys.includes(field.key) || !fieldPath && effective('flow') !== 'full') &&
    (!field.key.startsWith('prefix_') || valueMode !== 'table' &&
      (field.key === 'prefix_mode' || (field.key === 'prefix_text' ? prefixMode === 'text' : prefixMode !== 'none'))) &&
    (!field.key.startsWith('device_space_') || hasDevice) &&
    (field.key !== 'first_image_gap' || hasFirstImage || field.key in (direct?.values ?? {})) &&
    (role !== 'section' || field.key !== 'space_before' || !usesFirstImageGap) &&
    (role !== 'content' ||
      (field.key === 'value_mode' ? fieldPath :
        imageKeys.includes(field.key) ? imageValue : field.key === 'wrap' ? !imageValue && valueMode !== 'table' : !imageValue)))
  const characterKeys = new Set([...textStyle, ...prefix].map(field => field.key))
  const contentKeys = new Set(['value_mode', ...imageKeys])
  const groups = [
    { name: '内容', controls: controls.filter(field => contentKeys.has(field.key)) },
    { name: '字符与段落', controls: controls.filter(field => characterKeys.has(field.key)) },
    { name: role === 'row' ? '字段排列与间距' : '布局', controls: controls.filter(field => !contentKeys.has(field.key) && !characterKeys.has(field.key)) },
  ].filter(group => group.controls.length > 0)

  return <aside aria-label="样式设置" className="min-h-0 overflow-y-auto border-l bg-white">
    <div className="sticky top-0 z-10 border-b bg-white px-4 pb-3 pt-4">
      <h2 className="text-sm font-semibold text-slate-900">属性</h2>
      {role !== 'canvas' && <p className="mt-1 truncate text-xs text-slate-600" title={pathLabel(selector.path)}>
        {roleNames[role]} · {pathLabel(selector.path)}
      </p>}
      <div className="mt-3 flex flex-wrap gap-1.5">
        {(Object.entries(roleNames) as [DesignRole, string][]).map(([value, name]) => <button type="button" key={value}
          aria-pressed={role === value} onClick={() => setSelector({ role: value, path: '', content: 'all', position: 'any' })}
          className={`rounded-md border px-2 py-1 text-xs ${role === value ? 'border-cyan-700 bg-cyan-50 font-medium text-cyan-800' : 'border-slate-200 text-slate-600 hover:border-slate-400'}`}>
          {name}
        </button>)}
      </div>
    </div>
    <fieldset disabled={disabled} className="space-y-4 px-4 py-4 disabled:opacity-60">
      <legend className="sr-only">{roleNames[role]}属性</legend>
      {role !== 'canvas' && <div className="space-y-2 rounded-md bg-slate-50 p-3">
        <label className="block space-y-1 text-xs font-medium">适用路径
          <select value={selector.path} onChange={event => setSelector({ ...selector, path: event.target.value })} className={selectClass}>
            <option value="">所有{roleNames[role]}</option>
            {exactPaths.map(path => <option key={path} value={path}>{pathLabel(path)}</option>)}
          </select>
        </label>
        {conditional && <details open={selector.content !== 'all' || selector.position !== 'any'}>
          <summary className="cursor-pointer text-xs font-medium text-slate-700">适用条件</summary>
          <div className="mt-1 grid grid-cols-2 gap-2">
          <label className="block space-y-1 text-xs font-medium">区块内容
            <select value={selector.content} onChange={event => setSelector({ ...selector, content: event.target.value as DesignContent })} className={selectClass}>
              {Object.entries(contents).map(([value, name]) => <option key={value} value={value}>{name}</option>)}
            </select>
          </label>
          <label className="block space-y-1 text-xs font-medium">区块位置
            <select value={selector.position} onChange={event => setSelector({ ...selector, position: event.target.value as DesignPosition })} className={selectClass}>
              {Object.entries(positions).map(([value, name]) => <option key={value} value={value}>{name}</option>)}
            </select>
          </label>
          </div>
        </details>}
        <p className="text-xs text-slate-600">{examples.length ? `当前预览命中 ${examples.length} 处` : '当前商品没有符合条件的元素'}</p>
      </div>}
      {role === 'canvas' && <p className="text-xs text-slate-500">成图规格 800 px · 1 倍 · JPG。分页参考高度设为 0 时生成一张长图。</p>}
      {groups.map(group => <section key={group.name} aria-label={group.name} className="border-t border-slate-200 pt-3">
        <h3 className="mb-2 text-xs font-semibold text-slate-800">{group.name}</h3>
        {group.name === '内容' && fieldPath && <label className="mb-2 inline-flex cursor-pointer items-center gap-1.5 rounded-md border px-2 py-1.5 text-xs text-cyan-800 hover:bg-cyan-50">
          <ImagePlus className="h-4 w-4" />置入图片…
          <input aria-label="置入图片" type="file" accept="image/png,image/jpeg,image/webp" className="sr-only" onChange={async event => {
            const asset = await upload('image', event.target.files?.[0])
            if (asset) update({ value_mode: 'image', asset_id: asset.id })
          }} />
        </label>}
        {group.name === '字符与段落' && <label className="mb-2 inline-flex cursor-pointer items-center gap-1.5 rounded-md border px-2 py-1.5 text-xs text-cyan-800 hover:bg-cyan-50">
          <Type className="h-4 w-4" />上传并应用字体…
          <input aria-label="上传并应用字体" type="file" accept=".ttf,.otf" className="sr-only" onChange={async event => {
            const asset = await upload('font', event.target.files?.[0])
            if (asset?.metadata.family) update({ font_family: String(asset.metadata.family) })
          }} />
        </label>}
        <div className="grid grid-cols-2 gap-x-3 gap-y-4">
        {group.controls.map(field => {
          const key = field.key
          const explicit = direct?.values[key]
          const inherited = inheritedValue(key)
          const effectiveRule = sample && (context?.sku_override
            ? resolved(draft, sample, key)
            : resolved([...globalRules, ...draft], sample, key))
          const moreSpecific = effectiveRule && specificity(effectiveRule) > specificity(selector) ? effectiveRule : undefined
          const fallbackRule = resolved(draft.filter(rule => !sameRule(rule, selector)), sample || selector, key)
          const baseline = moreSpecific?.values[key] ?? fallbackRule?.values[key] ?? inherited ?? baseValues[key]
          const value = explicit ?? baseline ?? ''
          const name = productOrDrawing && key === 'space_before' ? '商品/线稿图上间距'
            : productOrDrawing && key === 'space_after' ? '商品/线稿图下间距' : field.label
          const label = field.kind === 'number' && field.unit ? `${name}（${field.unit}）` : name
          const options = field.kind !== 'select' ? [] : key === 'font_family' ? Array.from(fonts) : key === 'asset_id' ? imageAssets : field.options
          return <div key={key} className={field.kind === 'select' ? 'col-span-2 min-w-0' : 'min-w-0'}>
            <label className="block space-y-1 text-xs font-medium text-slate-700">
              <span>{label}</span>
              {field.kind === 'number' ? <Input type="number" aria-label={label} min={field.min} max={field.max} step={field.step}
                value={explicit ?? ''} placeholder={baseline !== undefined ? String(baseline).replace(/px$/, '') : '输入数值'}
                onChange={event => {
                  const next = event.target.valueAsNumber
                  if (!event.target.value) update({ [key]: undefined })
                  else if (Number.isFinite(next) && next >= field.min && next <= field.max) update({ [key]: next })
                }} /> : field.kind === 'color' ? <div className="flex h-9 items-center gap-2 rounded-md border px-2">
                <input aria-label={label} type="color" className="h-6 w-8 cursor-pointer border-0 bg-transparent p-0"
                  value={hex(String(value)) || '#ffffff'} onChange={event => update({ [key]: event.target.value })} />
                <span className="truncate font-mono">{hex(String(value)) || '自动'}</span>
              </div> : field.kind === 'text'
                ? <Input type="text" maxLength={40} value={explicit ?? ''} placeholder={String(baseline || '·')}
                  onChange={event => update({ [key]: event.target.value || undefined })} />
                : <select className={selectClass} value={explicit ?? ''} onChange={event => {
                const next = event.target.value
                if (key === 'value_mode') {
                  update(next === 'image' ? { value_mode: next, asset_id: String(effective('asset_id') || imageAssets[0]?.[0] || '') } :
                    { value_mode: next || undefined, asset_id: undefined, image_width: undefined })
                  return
                }
                if (key === 'prefix_mode') {
                  update(next === 'text' ? { prefix_mode: next, prefix_text: String(effective('prefix_text') || '·') }
                    : { prefix_mode: next || undefined, prefix_text: undefined })
                  return
                }
                update(key === 'background_mode' && next === 'fixed' && !direct?.values.background
                  ? { [key]: next, background: hex(String(inheritedValue('background') ?? baseValues.background)) || '#ffffff' }
                  : { [key]: next || undefined })
              }}>
                <option value="">沿用当前值{value ? ` · ${options.find(([option]) => option === value)?.[1] ?? ''}` : ''}</option>
                {options.filter(([option]) => (option !== 'around' || selector.content !== 'text') &&
                  (key !== 'value_mode' || option !== 'image' || imageAssets.length > 0))
                  .map(([option, name]) => <option key={option} value={option}>{name}</option>)}
              </select>}
            </label>
            <div className="mt-1 flex min-h-5 items-center justify-between gap-1 text-[11px] text-slate-500">
              {moreSpecific ? <button className="text-cyan-800 underline" type="button" onClick={() => setSelector(moreSpecific)}>查看生效规则</button>
                : <span>{explicit !== undefined ? '已单独设置' : inherited !== undefined ? (context?.sku_override ? '继承生效模板' : '继承全局') : '沿用当前样式'}</span>}
              {explicit !== undefined && <button type="button" title="恢复继承" aria-label={`恢复${name}继承`}
                className="rounded p-0.5 hover:bg-slate-100" onClick={() => update(key === 'value_mode' || key === 'asset_id'
                  ? { value_mode: undefined, asset_id: undefined, image_width: undefined } : { [key]: undefined })}><RotateCcw className="h-3 w-3" /></button>}
            </div>
          </div>
        })}
        </div>
      </section>)}
    </fieldset>
    {draft.length > 0 && <details className="border-t px-4 py-3 text-sm">
      <summary className="cursor-pointer font-medium text-slate-700">当前模板的规则（{draft.length}）</summary>
      <div className="mt-2 space-y-1">
        {draft.map(rule => <button type="button" key={JSON.stringify([rule.role, rule.path, rule.content, rule.position])}
          className="block w-full rounded border border-slate-200 px-2 py-1.5 text-left text-xs hover:bg-slate-50"
          onClick={() => setSelector(rule)}>
          {roleNames[rule.role]} · {pathLabel(rule.path)}
          {rule.content !== 'all' ? ` · ${contents[rule.content]}` : ''}
          {rule.position !== 'any' ? ` · ${positions[rule.position]}` : ''}
        </button>)}
      </div>
    </details>}
  </aside>
}
