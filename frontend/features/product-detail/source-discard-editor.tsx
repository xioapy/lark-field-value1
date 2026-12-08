'use client'

import { useState } from 'react'
import type { ProductBatchRecord, ProductSourceExclusion } from '@/lib/api'
import CropEditor from './crop-editor'

export default function SourceDiscardEditor({record, source, busy, onStage, onCancel}: {
  record: ProductBatchRecord
  source: string
  busy: boolean
  onStage: (area: ProductSourceExclusion) => void
  onCancel: () => void
}) {
  const [box, setBox] = useState<number[]>([])
  const [paths, setPaths] = useState<string[]>([])
  const toggle = (fields: string[], checked: boolean) => {
    setPaths(current => checked ? Array.from(new Set([...current, ...fields])) : current.filter(path => !fields.includes(path)))
  }
  const affected = record.assets.flatMap((asset, index) => {
    const b = asset.source_box
    if (asset.origin !== 'extracted' || !b || !(b[0] < box[2] && b[2] > box[0] && b[1] < box[3] && b[3] > box[1])) return []
    const contained = box[0] <= b[0] && box[1] <= b[1] && box[2] >= b[2] && box[3] >= b[3]
    return [`图片${index + 1}（${contained ? '将舍弃' : '部分重叠，需调整或排除这张裁图'}）`]
  })
  return <CropEditor source={source} initialAnchor="" paths={[]} busy={busy} discard controls={null}
    onDraftChange={draft => setBox(draft.valid ? draft.box : [])}
    onSave={area => onStage({box:area,source_paths:paths})} onCancel={onCancel}
    details={<div className="space-y-2 text-xs">
      <p>受影响裁图{affected.length ? `：${affected.join('、')}` : '：无'}</p>
      <p>已选 {paths.length} 个历史字段，仅用于本任务的此 SKU。</p>
      <div className="max-h-56 space-y-1 overflow-auto rounded border bg-white p-2">
        {Object.entries(record.source_groups || {}).map(([group, fields]) => <details key={group}>
          <summary>{group}（{fields.filter(path => paths.includes(path)).length}/{fields.length}）</summary>
          <label className="block"><input type="checkbox" checked={fields.every(path => paths.includes(path))}
            onChange={e => toggle(fields, e.target.checked)}/> 选中 {group} 整组</label>
          {fields.map(path => <label className="block break-all" key={path}><input type="checkbox"
            checked={paths.includes(path)} onChange={e => toggle([path], e.target.checked)}/> {path}</label>)}
        </details>)}
      </div>
    </div>}/>
}
