'use client'

import { useEffect, useRef, useState } from 'react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { createDesignGalleryField, getDesignGalleryFields, previewDesignFieldRename, publishDesignFieldRename,
  type DesignGalleryFieldPlan, type DesignGalleryStatus } from '@/lib/api'
import { parseParameterPath, serializeParameterPath } from '@/lib/parameter-path'

type Mode = 'rename' | 'create'

export default function GalleryFields({ taskId, tables, mode, onClose, onComplete }: {
  taskId: string; tables: DesignGalleryStatus['tables']; mode: Mode; onClose: () => void
  onComplete: (message: string) => void
}) {
  const dialog = useRef<HTMLDialogElement>(null)
  const [source, setSource] = useState(tables[0]?.id || '')
  const [plan, setPlan] = useState<DesignGalleryFieldPlan>()
  const [path, setPath] = useState('')
  const [name, setName] = useState('')
  const [kind, setKind] = useState<'text' | 'number' | 'attachment'>('text')
  const [confirmedStep, setConfirmedStep] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  useEffect(() => { dialog.current?.showModal() }, [])
  useEffect(() => {
    if (!source || mode === 'create') return
    const request = new AbortController()
    setPlan(undefined)
    setConfirmedStep(false)
    setPath('')
    setName('')
    setError('')
    getDesignGalleryFields(taskId, source, request.signal).then(result => {
      if (!request.signal.aborted) { setPlan(result); setConfirmedStep(result.partial) }
    }).catch(cause => {
      if (!request.signal.aborted) setError(errorMessage(cause))
    })
    return () => request.abort()
  }, [taskId, source, mode])

  function errorMessage(cause: unknown) {
    const detail = (cause as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail
    return typeof detail === 'string' ? detail : '暂时无法完成，请重试'
  }

  let fieldName = ''
  if (mode === 'create' && path.trim()) {
    try {
      const parts = parseParameterPath(path)
      if ((kind === 'attachment' && parts.length <= 3) || parts.length === 3)
        fieldName = `${kind === 'attachment' ? '图片｜' : ''}${serializeParameterPath(parts)}`
    } catch { /* Wait until the path is complete. */ }
  }
  const tableName = tables.find(table => table.id === source)?.name

  async function submit() {
    setError('')
    setBusy(true)
    try {
      if (mode === 'create') {
        const result = await createDesignGalleryField(taskId, source, path, kind)
        onComplete(`已在「${tableName}」创建「${result.name}」`)
      } else if (confirmedStep && plan) {
        await publishDesignFieldRename(taskId, source, plan.signature)
        onComplete(`已写回「${tableName}」字段名称`)
      } else {
        const next = await previewDesignFieldRename(taskId, source, path, name)
        setPlan(next)
        setConfirmedStep(true)
      }
    } catch (cause) { setError(errorMessage(cause)) }
    finally { setBusy(false) }
  }

  return <dialog ref={dialog} className="m-auto w-[min(92vw,580px)] rounded-lg border p-0 shadow-xl backdrop:bg-black/40"
    aria-labelledby="gallery-fields-title" onCancel={event => { event.preventDefault(); if (!busy) onClose() }}>
    <form className="space-y-3 p-5" onSubmit={event => { event.preventDefault(); void submit() }}>
      <h2 id="gallery-fields-title" className="font-semibold">{mode === 'rename' ? '修改整表字段名称' : '新建飞书字段'}</h2>
      <label className="grid gap-1 text-sm">目标数据表
        <select value={source} disabled={busy || confirmedStep} onChange={event => setSource(event.target.value)}
          className="h-9 rounded border bg-white px-2">
          {tables.map(table => <option key={table.id} value={table.id}>{table.name}</option>)}
        </select>
      </label>
      {mode === 'rename' ? confirmedStep ? <>
        <p className="text-sm text-slate-700">将修改整张数据表中的 {plan?.changes.length ?? 0} 个字段。</p>
        <ul className="max-h-56 space-y-1 overflow-auto text-sm">
          {plan?.changes.map(change => <li className="break-words rounded border p-2" key={change.before}>
            {change.before} → {change.after}
          </li>)}
        </ul>
      </> : <>
        <label className="grid gap-1 text-sm">要修改的标题或参数名称
          <select value={path} disabled={!plan || busy} onChange={event => {
            const key = event.target.value
            setPath(key)
            setName(plan?.names[key] || plan?.paths[key]?.at(-1) || '')
          }} className="h-9 rounded border bg-white px-2">
            <option value="">{plan ? '请选择参数路径' : '正在读取飞书字段…'}</option>
            {Object.entries(plan?.paths ?? {}).map(([key, parts]) => <option key={key} value={key}>{parts.join(' / ')}</option>)}
          </select>
        </label>
        <label className="grid gap-1 text-sm">新名称<Input value={name} maxLength={100} onChange={event => setName(event.target.value)} disabled={!path || busy} /></label>
        {plan && plan.changes.length > 0 && <Button type="button" size="sm" variant="outline" onClick={() => setConfirmedStep(true)}>
          查看已保存的改名清单（{plan.changes.length}）
        </Button>}
      </> : <>
        <label className="grid gap-1 text-sm">字段类型
          <select value={kind} onChange={event => setKind(event.target.value as typeof kind)} className="h-9 rounded border bg-white px-2">
            <option value="text">文本</option><option value="number">数字</option><option value="attachment">图片附件</option>
          </select>
        </label>
        <label className="grid gap-1 text-sm">参数路径
          <Input value={path} onChange={event => setPath(event.target.value)} placeholder="例如：技术参数.基本信息.品牌" />
        </label>
        {fieldName && <p className="break-words text-sm text-slate-700">将创建字段「{fieldName}」</p>}
      </>}
      {error && <p role="alert" className="text-sm text-rose-700">{error}</p>}
      <div className="flex justify-end gap-2">
        <Button size="sm" variant="outline" type="button" disabled={busy} onClick={onClose}>关闭</Button>
        {mode === 'rename' && confirmedStep && !plan?.partial && <Button size="sm" variant="outline" type="button" disabled={busy}
          onClick={() => setConfirmedStep(false)}>返回修改</Button>}
        <Button size="sm" type="submit" disabled={busy || !source || (mode === 'create' ? !fieldName : confirmedStep ? !plan?.changes.length : !path || !name.trim())}>
          {busy ? '处理中…' : mode === 'create' ? '确认创建' : confirmedStep ? '确认写回字段名称' : '查看涉及字段'}
        </Button>
      </div>
    </form>
  </dialog>
}
