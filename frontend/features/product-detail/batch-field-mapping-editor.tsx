'use client'

import { useState } from 'react'
import { Button } from '@/components/ui/button'
import type { ProductBatchRecord } from '@/lib/api'

type Props = {
  record: ProductBatchRecord
  busy: boolean
  localOnly?: boolean
  onSave: (source: string, target: string) => void
}

export default function BatchFieldMappingEditor({ record, busy, localOnly, onSave }: Props) {
  const [source, setSource] = useState('')
  const [target, setTarget] = useState('')
  const sources = record.field_mapping_sources || []
  const selected = sources.find(item => item.source_path === source)
  const targets = record.field_mapping_targets || []

  return <details className="mb-3 rounded border bg-white p-3 text-sm">
    <summary className="cursor-pointer font-medium">修改小类字段映射</summary>
    <p className="my-2">保存范围 · {localOnly ? '仅本任务内同小类记录 · ' : ''}{record.category.join(' / ')}</p>
    <label className="block">原字段
      <select className="my-1 w-full rounded border p-2" value={source} disabled={busy} onChange={event => {
        setSource(event.target.value)
        setTarget('')
      }}>
        <option value="">选择原字段</option>
        {sources.map(item => <option key={item.source_path} value={item.source_path}>{item.source_path}</option>)}
      </select>
    </label>
    {selected && <div className="my-2 space-y-2">
      <p className="break-words">当前目标 · {selected.target_path}</p>
      <p className="break-words">原序号 {selected.source_position} · 原值 {selected.value || '空'}</p>
      <label className="block">新目标字段
        <select className="my-1 w-full rounded border p-2" value={target} disabled={busy}
          onChange={event => setTarget(event.target.value)}>
          <option value="">选择新目标</option>
          {targets.filter(path => path !== selected.target_path).map(path => <option key={path} value={path}>{path}</option>)}
        </select>
      </label>
      <Button variant="outline" disabled={busy || !target} onClick={() => onSave(source, target)}>
        {localOnly ? '保存到本任务并重新生成' : '保存到当前小类并重新生成'}
      </Button>
    </div>}
  </details>
}
