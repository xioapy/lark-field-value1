'use client'

import { useEffect, useRef, useState, type FormEvent } from 'react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Textarea } from '@/components/ui/textarea'
import type { DesignContentEdit, DesignPreviewEdit, DesignSampleContent } from '@/lib/api'
import { pathLabel } from './design-inspector'

export type ContentTarget =
  | { kind: 'value' | 'name'; path: string; value: string }
  | { kind: 'image'; field: string; index: number }

export function ContentEditor({ target, onClose, onSave, onDraft, errorText }: {
  target: ContentTarget; onClose: () => void; onSave: (change: DesignContentEdit) => Promise<void>
  onDraft: (edit: DesignPreviewEdit) => void
  errorText: (error: unknown) => string
}) {
  const dialog = useRef<HTMLDialogElement>(null)
  const [value, setValue] = useState(target.kind === 'image' ? '' : target.value)
  const [file, setFile] = useState<File>()
  const [preview, setPreview] = useState('')
  const [width, setWidth] = useState('800')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const pixelWidth = Number(width)
  const validWidth = Number.isInteger(pixelWidth) && pixelWidth >= 1 && pixelWidth <= 8000

  function editText(next: string) {
    setValue(next)
    if (target.kind !== 'image') onDraft({ ...target, value: next })
  }

  useEffect(() => { dialog.current?.showModal() }, [])
  useEffect(() => {
    if (!file) { setPreview(''); return }
    const url = URL.createObjectURL(file)
    setPreview(url)
    return () => URL.revokeObjectURL(url)
  }, [file])

  async function save(event: FormEvent) {
    event.preventDefault()
    setError('')
    setBusy(true)
    try {
      if (target.kind === 'image') {
        if (!file || !validWidth) return
        await onSave({ ...target, file, width: pixelWidth })
      } else {
        await onSave({ ...target, value })
      }
      onClose()
    } catch (cause) { setError(errorText(cause)) }
    finally { setBusy(false) }
  }

  return <dialog ref={dialog} aria-labelledby="content-editor-heading" className="m-auto w-[min(92vw,520px)] rounded-lg border p-0 shadow-xl backdrop:bg-black/40"
    onCancel={event => { event.preventDefault(); if (!busy) onClose() }}>
    <form onSubmit={event => void save(event)} className="space-y-3 p-5">
      <h2 id="content-editor-heading" className="font-semibold">{target.kind === 'image' ? '编辑图片附件' : target.kind === 'name' ? '修改名称' : '修改参数值'}</h2>
      <p className="break-words text-sm text-slate-600">{target.kind === 'image' ? `${target.field} · 第 ${target.index + 1} 张` : pathLabel(target.path)}</p>
      {target.kind === 'image' ? <>
        <label className="block space-y-1 text-sm">上传图片
          <Input type="file" accept="image/png,image/jpeg,image/webp" required onChange={event => setFile(event.target.files?.[0])} />
        </label>
        <label className="block space-y-1 text-sm">图片宽度（像素）
          <Input type="number" min={1} max={8000} required value={width} onChange={event => setWidth(event.target.value)} />
        </label>
        <input type="range" aria-label="拖动缩放图片" className="w-full accent-cyan-700" min={1} max={Math.max(800, pixelWidth || 800)}
          value={validWidth ? pixelWidth : 1} onChange={event => setWidth(event.target.value)} />
        {preview && <div className="max-h-52 overflow-auto bg-slate-100 p-2">
          <img src={preview} alt="待保存图片" className="mx-auto h-auto max-w-none" style={{ width: validWidth ? pixelWidth / 2 : 1 }} />
        </div>}
      </> : <label className="block space-y-1 text-sm">{target.kind === 'name' ? '成图显示名称（仅当前 SKU）' : '参数值（仅当前 SKU）'}
        {target.kind === 'name' ? <Input value={value} onChange={event => editText(event.target.value)} autoFocus maxLength={100} required /> :
          <Textarea value={value} onChange={event => editText(event.target.value)} autoFocus rows={4} />}
      </label>}
      {error && <p role="alert" className="text-sm text-rose-700">{error}</p>}
      <div className="flex justify-end gap-2">
        <Button type="button" variant="outline" size="sm" disabled={busy} onClick={onClose}>取消</Button>
        <Button size="sm" disabled={busy || (target.kind === 'image' && (!file || !validWidth))}>{busy ? '保存中…' : '保存内容草稿'}</Button>
      </div>
    </form>
  </dialog>
}

export function ContentPublishDialog({ scope, content, table, sku, onClose, onPublish, errorText }: {
  scope: 'names' | 'sku'; content: DesignSampleContent; table: string; sku: string
  onClose: () => void; onPublish: () => Promise<void>; errorText: (error: unknown) => string
}) {
  const dialog = useRef<HTMLDialogElement>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  useEffect(() => { dialog.current?.showModal() }, [])
  const changes = scope === 'names' ? content.name_changes : content.cell_changes

  return <dialog ref={dialog} aria-labelledby="content-publish-heading" className="m-auto w-[min(92vw,650px)] rounded-lg border p-5 shadow-xl backdrop:bg-black/40"
    onCancel={event => { event.preventDefault(); if (!busy) onClose() }}>
    <h2 id="content-publish-heading" className="font-semibold">{scope === 'names' ? '写回表内字段名称' : '写回当前 SKU 数据'}</h2>
    <p className="my-2 text-sm text-slate-700">{table} · {scope === 'names' ? '整张数据表' : sku}</p>
    <ul className="max-h-64 space-y-2 overflow-auto text-sm">
      {changes.map((change, index) => <li key={index} className="break-words rounded border p-2">
        {'field' in change && <p className="font-medium">{String(change.field)}</p>}
        <p>{change.before || '空'} → {change.after || '空'}</p>
      </li>)}
    </ul>
    {error && <p role="alert" className="mt-2 text-sm text-rose-700">{error}</p>}
    <div className="mt-4 flex justify-end gap-2">
      <Button variant="outline" size="sm" disabled={busy} onClick={onClose}>取消</Button>
      <Button size="sm" disabled={busy} onClick={async () => {
        setError('')
        setBusy(true)
        try { await onPublish(); onClose() }
        catch (cause) { setError(errorText(cause)) }
        finally { setBusy(false) }
      }}>{busy ? '正在写回并回读…' : '确认写回飞书'}</Button>
    </div>
  </dialog>
}
