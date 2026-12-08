'use client'

import { useEffect, useState } from 'react'
import { Button } from '@/components/ui/button'
import {
  activateDesignTemplate, listDesignTemplateCategories, previewDesignTemplateActivation,
  type DesignActivationPreview, type DesignTemplateBinding, type DesignTemplateCatalog,
  type DesignTemplateTarget, type NamedDesignTemplate,
} from '@/lib/api'

function targetKey({ scope, major, minor }: DesignTemplateTarget) {
  return JSON.stringify([scope, major, minor])
}

function targetName({ scope, major, minor }: DesignTemplateTarget) {
  return scope === 'major' ? `${major}（全部小类）` : `${major} / ${minor}`
}

export default function DesignTemplateActivation({ token, major, template, bindings, onClose, onPublished, errorText }: {
  token: string
  major: string
  template: NamedDesignTemplate
  bindings: DesignTemplateBinding[]
  onClose: () => void
  onPublished: (catalog: DesignTemplateCatalog, count: number) => void
  errorText: (error: unknown) => string
}) {
  const [minors, setMinors] = useState<string[]>([])
  const [selected, setSelected] = useState<Set<string>>(new Set())
  const [wholeMajor, setWholeMajor] = useState(false)
  const [expanded, setExpanded] = useState(false)
  const [preview, setPreview] = useState<DesignActivationPreview | null>(null)
  const [busy, setBusy] = useState(false)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')

  useEffect(() => {
    let cancelled = false
    listDesignTemplateCategories(token).then(result => {
      if (cancelled) return
      const children = result.categories.find(category => category.major === major)?.minors ?? []
      const active = bindings.filter(binding => binding.major === major)
      const parent = active.find(binding => binding.scope === 'major')
      const childOwners = new Map(active.filter(binding => binding.scope === 'category')
        .map(binding => [binding.minor, binding.template_id]))
      const current = children.filter(minor => (childOwners.get(minor) ?? parent?.template_id) === template.id)
      setMinors(children)
      setSelected(new Set(current))
      setWholeMajor(parent?.template_id === template.id && current.length === children.length)
    }).catch(cause => { if (!cancelled) setError(errorText(cause)) })
      .finally(() => { if (!cancelled) setLoading(false) })
    return () => { cancelled = true }
  }, [bindings, errorText, major, template.id, token])

  const allSelected = minors.length > 0 && selected.size === minors.length
  const targets: DesignTemplateTarget[] = wholeMajor && allSelected
    ? [{ scope: 'major', major, minor: '' }]
    : minors.filter(minor => selected.has(minor)).map(minor => ({ scope: 'category', major, minor }))

  function toggleMinor(minor: string, checked: boolean) {
    if (!checked) setWholeMajor(false)
    setSelected(current => {
      const next = new Set(current)
      if (checked) next.add(minor)
      else next.delete(minor)
      return next
    })
  }

  async function prepare() {
    setBusy(true)
    setError('')
    try {
      setPreview(await previewDesignTemplateActivation(token, template.id, template.version, targets))
    } catch (cause) { setError(errorText(cause)) }
    finally { setBusy(false) }
  }

  async function publish() {
    if (!preview) return
    setBusy(true)
    setError('')
    try {
      const catalog = await activateDesignTemplate(token, template.id, template.version, targets, preview.signature)
      onPublished(catalog, preview.changes.filter(change => change.scope === 'category').length)
    } catch (cause) { setPreview(null); setError(errorText(cause)) }
    finally { setBusy(false) }
  }

  return <section aria-label="设置模板生效范围" className="border-b border-cyan-200 bg-cyan-50 px-4 py-3 text-sm">
    <h2 className="font-semibold">设为生效模板 · {template.name} V{template.version}</h2>
    {preview
      ? <ul className="my-2 max-h-52 space-y-1 overflow-y-auto rounded-md bg-white p-3" aria-label="待变更的模板范围">
          {preview.changes.map(change => <li key={targetKey(change)}>
            <span className="font-medium">{targetName(change)}</span>
            {change.current ? ` · 当前 ${change.current.name} V${change.current.version}` : ' · 当前继承上级模板'}
          </li>)}
        </ul>
      : <fieldset disabled={loading || busy || minors.length === 0} className="my-2 max-h-52 overflow-y-auto rounded-md bg-white px-3 py-2">
          <legend className="px-1 text-xs text-slate-600">{loading ? '正在读取小类' : '当前产品所属大类'}</legend>
          <div className="flex flex-wrap items-center gap-x-4 gap-y-1">
            <label className="flex items-center gap-2 py-1 font-medium">
              <input type="checkbox" checked={allSelected}
                ref={node => { if (node) node.indeterminate = selected.size > 0 && !allSelected }}
                onChange={event => {
                  setWholeMajor(event.target.checked)
                  setSelected(new Set(event.target.checked ? minors : []))
                }} />
              {major}（全部小类）
            </label>
            <Button type="button" variant="ghost" size="sm" aria-expanded={expanded}
              onClick={() => setExpanded(value => !value)}>{expanded ? '收起小类' : '展开小类'}（{minors.length}）</Button>
          </div>
          {expanded && <div className="border-t pt-1 pl-5">
            {minors.map(minor => <label key={minor} className="flex items-center gap-2 py-1">
              <input type="checkbox" checked={selected.has(minor)} onChange={event => toggleMinor(minor, event.target.checked)} />
              {minor}
            </label>)}
          </div>}
        </fieldset>}
    {error && <p role="alert" className="my-2 text-red-800">{error}</p>}
    <div className="flex flex-wrap items-center gap-2">
      <Button variant="outline" size="sm" disabled={busy} onClick={onClose}>取消</Button>
      {preview
        ? <><Button variant="outline" size="sm" disabled={busy} onClick={() => setPreview(null)}>返回调整</Button>
          <Button size="sm" disabled={busy} onClick={publish}>确认生效</Button></>
        : <Button size="sm" disabled={busy || loading || !selected.size} onClick={prepare}>查看变更（{selected.size} 个小类）</Button>}
    </div>
  </section>
}
