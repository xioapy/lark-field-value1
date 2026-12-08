'use client'

import { useEffect, useState } from 'react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'

type Template = any
const clone = <T,>(value: T): T => JSON.parse(JSON.stringify(value))

const EMPTY_OVERRIDE = () => ({ style: {}, prefix: null, box: {}, content_layout: {} })
const EMPTY_SCOPE = () => ({ title: EMPTY_OVERRIDE(), section: EMPTY_OVERRIDE(), row: EMPTY_OVERRIDE(), label: EMPTY_OVERRIDE(), content: EMPTY_OVERRIDE(), caption: EMPTY_OVERRIDE(), divider: {} })

export function scopeContext(template: Template, selectedPath: string) {
  const section = (template.sections || []).find((item: any) => item.key === selectedPath || (item.fields || []).some((field: any) => field.key === selectedPath))
  const field = section?.fields?.find((item: any) => item.key === selectedPath)
  if (field) return { level: 'field', primary: section.primary, secondary: section.key, field, section }
  if (section?.key === selectedPath) return { level: 'secondary', primary: section.primary, secondary: section.key, section }
  const primary = (template.sections || []).find((item: any) => item.primary === selectedPath)?.primary
  if (primary) return { level: 'primary', primary }
  return { level: 'global', primary: '' }
}

function mergePlain(base: any, ...overrides: any[]) {
  const result = clone(base || {})
  for (const override of overrides.filter(Boolean)) {
    for (const group of ['style', 'box', 'content_layout']) Object.assign(result[group] ||= {}, override[group] || {})
    if (override.prefix !== null && override.prefix !== undefined) result.prefix = clone(override.prefix)
    for (const [key, value] of Object.entries(override)) if (!['style', 'box', 'content_layout', 'prefix'].includes(key) && value !== null && value !== undefined) result[key] = value
  }
  return result
}

export function ScopedStyleEditor({ template, selectedPath, mutate, fonts, baseLabel = '全局默认' }: { template: Template; selectedPath: string; mutate: (change: (draft: Template) => void) => void; fonts: string[]; baseLabel?: string }) {
  const context = scopeContext(template, selectedPath)
  const roleOptions = context.level === 'field'
    ? [['row', '参数字段'], ['label', '参数名称'], ['content', '参数值']]
    : context.level === 'secondary'
      ? [['section', '二级标题'], ['row', '参数字段'], ['label', '参数名称'], ['content', '参数值'], ['caption', '图注'], ['divider', '分割线']]
      : [['title', '一级标题'], ['section', '二级标题'], ['row', '参数字段'], ['label', '参数名称'], ['content', '参数值'], ['caption', '图注'], ['divider', '分割线']]
  const defaultRole = context.level === 'field' ? 'row' : context.level === 'secondary' ? 'section' : 'title'
  const [role, setRole] = useState(defaultRole)
  useEffect(() => { if (!roleOptions.some(item => item[0] === role)) setRole(defaultRole) }, [selectedPath]) // eslint-disable-line react-hooks/exhaustive-deps
  const activeRole = roleOptions.some(item => item[0] === role) ? role : defaultRole
  const primaryScope = context.primary ? template.scope_overrides?.[context.primary] : null
  const secondaryScope = context.secondary ? template.scope_overrides?.[context.secondary] : null
  const fieldDirect = context.field
  const globalDirect = activeRole === 'divider' ? template.divider_defaults : template.text_defaults[activeRole]
  const direct = context.level === 'global'
    ? globalDirect
    : context.level === 'field'
      ? fieldDirect?.[`${activeRole}_override`]
      : template.scope_overrides?.[context.level === 'primary' ? context.primary : context.secondary]?.[activeRole]
  const effective = activeRole === 'divider'
    ? mergePlain(template.divider_defaults, primaryScope?.divider, secondaryScope?.divider)
    : mergePlain(
      template.text_defaults[activeRole],
      primaryScope?.[activeRole],
      secondaryScope?.[activeRole],
      context.level === 'field' ? fieldDirect?.[`${activeRole}_override`] : null,
    )
  const scopeLabel = context.level === 'global' ? baseLabel
    : context.level === 'primary' ? context.primary
      : context.level === 'secondary' ? context.secondary.replace('.', ' / ')
        : selectedPath.replaceAll('.', ' / ')

  const update = (group: string, key: string, raw: string | boolean, kind: 'number' | 'text' | 'boolean' = 'text') => mutate(draft => {
    const draftContext = scopeContext(draft, selectedPath)
    let owner: any
    if (draftContext.level === 'global') owner = activeRole === 'divider' ? draft.divider_defaults : draft.text_defaults[activeRole]
    else if (draftContext.level === 'field') {
      const property = `${activeRole}_override`
      owner = draftContext.field[property] ||= EMPTY_OVERRIDE()
    } else {
      const path = draftContext.level === 'primary' ? draftContext.primary : draftContext.secondary
      const scoped = (draft.scope_overrides ||= {})[path] ||= EMPTY_SCOPE()
      owner = scoped[activeRole] ||= activeRole === 'divider' ? {} : EMPTY_OVERRIDE()
    }
    const target = group ? (owner[group] ||= {}) : owner
    if (raw === '' && draftContext.level !== 'global') delete target[key]
    else target[key] = kind === 'number' ? Math.max(0, Number(raw)) : kind === 'boolean' ? Boolean(raw) : raw
  })
  const inputValue = (group: string, key: string) => (group ? direct?.[group]?.[key] : direct?.[key]) ?? (context.level === 'global' ? (group ? effective?.[group]?.[key] : effective?.[key]) ?? '' : '')
  const inherited = (group: string, key: string) => (group ? effective?.[group]?.[key] : effective?.[key])
  const numberField = (label: string, group: string, key: string, step = '1') => <label className="space-y-1"><span>{label}</span><Input type="number" min={0} step={step} value={inputValue(group, key)} placeholder={context.level === 'global' ? '' : `继承：${inherited(group, key) ?? 0}`} onChange={event => update(group, key, event.target.value, 'number')} /></label>
  const clearRole = () => mutate(draft => {
    const draftContext = scopeContext(draft, selectedPath)
    if (draftContext.level === 'field') draftContext.field[`${activeRole}_override`] = EMPTY_OVERRIDE()
    else if (draftContext.level !== 'global') {
      const path = draftContext.level === 'primary' ? draftContext.primary : draftContext.secondary
      const scoped = (draft.scope_overrides ||= {})[path]
      if (scoped) scoped[activeRole] = activeRole === 'divider' ? {} : EMPTY_OVERRIDE()
    }
  })
  const updatePrefixMode = (mode: string) => mutate(draft => {
    const draftContext = scopeContext(draft, selectedPath)
    let owner: any
    if (draftContext.level === 'global') owner = draft.text_defaults[activeRole]
    else if (draftContext.level === 'field') owner = draftContext.field[`${activeRole}_override`] ||= EMPTY_OVERRIDE()
    else {
      const path = draftContext.level === 'primary' ? draftContext.primary : draftContext.secondary
      owner = ((draft.scope_overrides ||= {})[path] ||= EMPTY_SCOPE())[activeRole] ||= EMPTY_OVERRIDE()
    }
    if (mode === '__inherit__' && draftContext.level !== 'global') owner.prefix = null
    else owner.prefix = { ...(effective.prefix || {}), mode }
  })

  return <div className="space-y-3 rounded-lg border bg-white p-3 text-xs sm:col-span-2 xl:col-span-1">
    <div><p className="font-semibold">当前范围：{scopeLabel}</p><p className="mt-1 text-slate-500">{context.level === 'global' ? '这里设置所有路径的基础值。' : '留空即继承上层；当前路径的值会覆盖上层。'}</p></div>
    <div className="flex flex-wrap gap-1">{roleOptions.map(([value, label]) => <Button key={value} type="button" size="sm" variant={activeRole === value ? 'default' : 'outline'} className="h-8" onClick={() => setRole(value)}>{label}</Button>)}</div>
    {context.level !== 'global' ? <Button type="button" size="sm" variant="ghost" className="h-7 px-2 text-xs" onClick={clearRole}>清除当前角色覆盖，恢复继承</Button> : null}
    {activeRole === 'divider' ? <div className="grid grid-cols-2 gap-2">
      <label className="col-span-2 flex items-center gap-2"><input type="checkbox" checked={Boolean(inherited('', 'visible'))} onChange={event => update('', 'visible', event.target.checked, 'boolean')} />显示分割线</label>
      <label className="col-span-2 flex items-center gap-2"><input type="checkbox" checked={Boolean(inherited('', 'around_images'))} onChange={event => update('', 'around_images', event.target.checked, 'boolean')} />包围图片及图注（技术参数正文前的纯图片二级）</label>
      <label className="space-y-1"><span>颜色</span><Input type="color" value={inputValue('', 'color') || inherited('', 'color') || '#000000'} onChange={event => update('', 'color', event.target.value)} /></label>
      {numberField('线条粗细', '', 'width')}
      <label className="col-span-2 space-y-1"><span>线型</span><Select value={inputValue('', 'style') || inherited('', 'style') || 'solid'} onValueChange={value => update('', 'style', value)}><SelectTrigger><SelectValue /></SelectTrigger><SelectContent><SelectItem value="solid">实线</SelectItem><SelectItem value="dashed">虚线</SelectItem><SelectItem value="dotted">点线</SelectItem></SelectContent></Select></label>
      {numberField(inherited('', 'around_images') ? '图片/图注到下分隔线' : '线上间距', '', 'space_before')}{numberField(inherited('', 'around_images') ? '上分隔线到图片' : '线下间距', '', 'space_after')}
      {inherited('', 'around_images') ? <p className="col-span-2 text-slate-500">上下线共用当前颜色、粗细和线型。标题到上线沿用二级标题下间距；图注下间距也计入备注到下线的距离。</p> : null}
    </div> : activeRole === 'row' ? <div className="grid grid-cols-2 gap-2">
      {numberField('横向缩进', 'box', 'x_offset')}{numberField('文本框宽度', 'box', 'width')}
      {numberField('最小字段高度（长内容自动撑高）', 'box', 'min_height')}{numberField('上间距', 'box', 'space_before')}{numberField('下间距', 'box', 'space_after')}
      {numberField('名称与参数值间距', 'content_layout', 'gap')}
      <div className="col-span-2 space-y-3 rounded-md border bg-slate-50 p-3">
        <div><label className="flex items-center gap-2 font-medium"><input type="checkbox" checked={Boolean(inherited('content_layout', 'compact'))} onChange={event => update('content_layout', 'compact', event.target.checked, 'boolean')} />紧凑流式排列</label><p className="mt-1 text-slate-500">以下设置仅在开启紧凑流式排列后生效。</p></div>
        <div className="grid grid-cols-2 gap-2">{numberField('每行最多参数字段数', 'content_layout', 'max_per_row')}{numberField('字段横向间距', 'content_layout', 'horizontal_gap')}{numberField('字段纵向间距', 'content_layout', 'vertical_gap')}
          {context.level !== 'field' ? <label className="space-y-1"><span>字段吸附</span><Select value={inputValue('content_layout', 'snap') || inherited('content_layout', 'snap') || 'start'} onValueChange={value => update('content_layout', 'snap', value)}><SelectTrigger><SelectValue /></SelectTrigger><SelectContent><SelectItem value="start">左吸附</SelectItem><SelectItem value="center">居中吸附</SelectItem><SelectItem value="end">右吸附</SelectItem></SelectContent></Select></label> : null}
          <label className="col-span-2 space-y-1"><span>参数字段垂直对齐</span><Select value={inputValue('content_layout', 'align') || inherited('content_layout', 'align') || 'baseline'} onValueChange={value => update('content_layout', 'align', value)}><SelectTrigger><SelectValue /></SelectTrigger><SelectContent><SelectItem value="top">顶部</SelectItem><SelectItem value="baseline">文字基线</SelectItem><SelectItem value="center">居中</SelectItem><SelectItem value="bottom">底部</SelectItem></SelectContent></Select></label>
        </div>
      </div>
    </div> : <div className="grid grid-cols-2 gap-2">
      {numberField('字号', 'style', 'font_size', '0.5')}{activeRole === 'caption'
        ? <label className="flex items-center gap-2"><input type="checkbox" checked={Number(inherited('style', 'font_weight')) >= 700} onChange={event => update('style', 'font_weight', event.target.checked ? '700' : '400', 'number')} />粗体</label>
        : numberField('字重', 'style', 'font_weight', '100')}
      {numberField('行距', 'style', 'line_height', '0.05')}{numberField('字间距', 'style', 'letter_spacing', '0.1')}
      {activeRole !== 'caption' ? <label className="space-y-1"><span>颜色</span><Input type="color" value={inputValue('style', 'color') || inherited('style', 'color') || '#1D1D1F'} onChange={event => update('style', 'color', event.target.value)} /></label> : null}
      <label className="space-y-1"><span>对齐方式</span><Select value={inputValue('style', 'text_align') || inherited('style', 'text_align') || 'left'} onValueChange={value => update('style', 'text_align', value)}><SelectTrigger><SelectValue /></SelectTrigger><SelectContent><SelectItem value="left">左对齐</SelectItem><SelectItem value="center">居中</SelectItem><SelectItem value="right">右对齐</SelectItem></SelectContent></Select></label>
      <label className="col-span-2 space-y-1"><span>字体</span><Select value={inputValue('style', 'font_family') || inherited('style', 'font_family') || template.text_base.style.font_family || 'Noto Sans SC'} onValueChange={value => update('style', 'font_family', value)}><SelectTrigger aria-label="字体"><SelectValue /></SelectTrigger><SelectContent>{Array.from(new Set(['Noto Sans SC', 'Microsoft YaHei UI', ...fonts, inputValue('style', 'font_family'), inherited('style', 'font_family'), template.text_base.style.font_family].filter(Boolean))).map(font => <SelectItem key={font} value={font}>{font === 'Microsoft YaHei UI' ? '微软雅黑' : font}</SelectItem>)}</SelectContent></Select></label>
      {activeRole === 'caption' ? <>
        {numberField('图注字段间距', 'content_layout', 'vertical_gap')}
        {numberField('与上方图片间距', 'box', 'space_before')}{numberField('与下方标题间距', 'box', 'space_after')}
      </> : <>
      <label className="space-y-1"><span>固定前缀</span><Select value={context.level !== 'global' && direct?.prefix == null ? '__inherit__' : effective.prefix?.mode || 'none'} onValueChange={updatePrefixMode}><SelectTrigger><SelectValue /></SelectTrigger><SelectContent>{context.level !== 'global' ? <SelectItem value="__inherit__">继承上层</SelectItem> : null}<SelectItem value="none">无</SelectItem><SelectItem value="shape">圆点/图案</SelectItem><SelectItem value="text">文字</SelectItem></SelectContent></Select></label>
      {numberField('前缀间距', 'prefix', 'gap')}
      {numberField('文本框宽度', 'box', 'width')}{numberField('横向缩进', 'box', 'x_offset')}
      {numberField('上间距', 'box', 'space_before')}{numberField('下间距', 'box', 'space_after')}
      </>}
    </div>}
  </div>
}
