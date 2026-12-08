'use client'

import { useState } from 'react'
import { useMutation } from '@tanstack/react-query'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { productBatchPost } from '@/lib/api'
import type { ProductBatchRecord, ProductImagePathRule } from '@/lib/api'
import { parseParameterPath, serializeParameterPath } from '@/lib/parameter-path'

const sourceKinds = {
  primary: { label: '仅一级', fields: ['原标题一级'] },
  secondary: { label: '仅二级', fields: ['原标题二级'] },
  section: { label: '一级到二级', fields: ['原标题一级', '原标题二级'] },
  parameter: { label: '一级到参数名称', fields: ['原标题一级', '原标题二级', '原参数名称'] },
}

export default function ImagePathRulesEditor({ taskId, record, onSaved }: {
  taskId: string; record: ProductBatchRecord; onSaved: () => Promise<void>
}) {
  const [scope, setScope] = useState<'minor' | 'global'>(record.image_path_rules ? 'minor' : 'global')
  return <section className="my-3 space-y-3 rounded border p-3 text-sm" aria-label="图片路径配置">
    <label>图片路径范围
      <select className="ml-2 rounded border p-2" value={scope}
        onChange={event => setScope(event.target.value as typeof scope)}>
        <option value="global">全局</option>
        {record.image_path_rules && <option value="minor">本小类 · {record.category?.join(' / ')}</option>}
      </select>
    </label>
    <p className="text-xs text-slate-600">全局规则可跨小类使用。本小类命中自己的规则时优先使用。</p>
    <ImagePathScopeEditor key={scope} taskId={taskId} record={record} scope={scope} onSaved={onSaved}/>
  </section>
}

function ImagePathScopeEditor({ taskId, record, scope, onSaved }: {
  taskId: string; record: ProductBatchRecord; scope: 'minor' | 'global'; onSaved: () => Promise<void>
}) {
  const initial = (scope === 'global' ? record.global_image_path_rules : record.image_path_rules)!
  const scopeLabel = scope === 'global' ? '全局' : '小类'
  const [version, setVersion] = useState(initial.version)
  const [rules, setRules] = useState(initial.rules)
  const [kind, setKind] = useState<ProductImagePathRule['kind']>('secondary')
  const [source, setSource] = useState(['', '', ''])
  const [target, setTarget] = useState(['', '', ''])
  const [editingSource, setEditingSource] = useState('')
  const [message, setMessage] = useState('')
  const [error, setError] = useState('')
  const primaries = Array.from(new Set(record.field_options.map(path => parseParameterPath(path)[0])))
  const save = useMutation({
    mutationFn: () => productBatchPost<typeof initial>(`tasks/${taskId}/records/${record.record_id}/image-path-rules`, { version, rules, scope }),
    onSuccess: async saved => {
      setRules(saved.rules)
      setVersion(saved.version)
      setError('')
      setMessage('已保存。勾选要应用的 SKU，点击「重新提取图片并生成」。')
      await onSaved()
    },
    onError: (failure: any) => setError(failure?.response?.data?.detail || failure.message || '保存失败'),
  })

  const sourceFields = sourceKinds[kind].fields
  const canAdd = sourceFields.every((_, index) => source[index].trim()) && target[0].trim() &&
    ((kind !== 'secondary' && !target[2].trim()) || target[1].trim())
  function addRule() {
    const original = serializeParameterPath(source.slice(0, sourceFields.length))
    const anchor = serializeParameterPath(target.filter(part => part.trim()))
    setRules(current => [...current.filter(rule => rule.source !== original && rule.source !== editingSource),
      { kind, source: original, target: anchor }])
    setEditingSource('')
    setSource(['', '', ''])
    setError('')
    setMessage('')
  }

  return <div className="space-y-3">
    <ul className="divide-y">
      {rules.map((rule, index) => <li className="flex flex-wrap items-center gap-2 py-1" key={rule.source}>
        <span className="mr-auto">{sourceKinds[rule.kind].label} · {rule.source} → {rule.target}</span>
        <Button size="sm" type="button" variant="outline" aria-label={`编辑 ${rule.source}`} onClick={() => {
          setEditingSource(rule.source)
          setKind(rule.kind)
          setSource([...parseParameterPath(rule.source), '', ''].slice(0, 3))
          setTarget([...parseParameterPath(rule.target), '', ''].slice(0, 3))
        }}>编辑</Button>
        <Button size="sm" type="button" variant="outline" aria-label={`删除 ${rule.source}`} onClick={() => {
          setRules(current => current.filter((_, position) => position !== index))
          if (editingSource === rule.source) {
            setEditingSource('')
            setSource(['', '', ''])
          }
          setMessage('')
        }}>删除</Button>
      </li>)}
    </ul>
    <fieldset className="space-y-2" disabled={save.isPending}>
      <label className="block w-fit">原标题匹配方式
        <select className="ml-2 rounded border p-2" value={kind} onChange={event => {
          setKind(event.target.value as ProductImagePathRule['kind'])
          setSource(['', '', ''])
        }}>
          {Object.entries(sourceKinds).map(([value, option]) => <option key={value} value={value}>{option.label}</option>)}
        </select>
      </label>
      <div className="grid gap-2 md:grid-cols-3">
        {sourceFields.map((label, index) => <label key={label}>{label}
          <Input value={source[index]} onChange={event => setSource(current => current.map((part, position) => position === index ? event.target.value : part))}/>
        </label>)}
      </div>
      <div className="grid gap-2 md:grid-cols-3">
        {['目标一级', '目标二级', '目标参数名称'].map((label, index) => <label key={label}>{label}
          <Input value={target[index]} list={index === 0 ? 'image-rule-primaries' : undefined}
            onChange={event => setTarget(current => current.map((part, position) => position === index ? event.target.value : part))}/>
        </label>)}
        <datalist id="image-rule-primaries">{primaries.map(title => <option value={title} key={title}/>)}</datalist>
      </div>
      <div className="flex gap-2">
        <Button type="button" variant="outline" disabled={!canAdd} onClick={addRule}>{editingSource ? '更新规则' : '加入规则'}</Button>
        <Button type="button" onClick={() => save.mutate()}>保存{scopeLabel}图片路径</Button>
      </div>
    </fieldset>
    {message && <p role="status" className="text-emerald-700">{message}</p>}
    {error && <p role="alert" className="text-red-700">{error}</p>}
  </div>
}
