'use client'

import Link from 'next/link'
import { useState } from 'react'
import { useMutation } from '@tanstack/react-query'
import { Button } from '@/components/ui/button'
import { ProductBatchSource, productBatchPost } from '@/lib/api'
import { parseSkuInput } from '@/lib/sku-input'

type Preview = {
  skus: string[]; signature: string; can_create: boolean; scanned_table_count: number
  items: {sku: string; status: 'matched'|'missing'|'ambiguous'; matches: {table_name: string; record_id: string}[]}[]
  tables: {table_id: string; table_name: string; record_count: number; views: {id: string; name: string}[]; color_view_id: string|null}[]
  skipped_tables: {table_id: string; table_name: string; reason: string}[]
}
type Created = {id: string; name: string; table_name: string; record_count: number}

export default function SkuBatchSetup({source}: {source: ProductBatchSource}) {
  const [input, setInput] = useState('')
  const [scope, setScope] = useState<'base'|'table'>('base')
  const [checked, setChecked] = useState<{key: string; lookupKey: string; data: Preview}|null>(null)
  const [tableViews, setTableViews] = useState<Record<string, string>>({})
  const [created, setCreated] = useState<Created[]>([])
  const [error, setError] = useState('')
  const request = {...source, lookup_scope: scope, sku_text: input, record_scope: 'table', view_id: '', record_ids: [], all_records: false}
  const lookupKey = JSON.stringify(request)
  const payload = {...request, table_views: tableViews}
  const key = JSON.stringify(payload)
  const preview = checked?.lookupKey === lookupKey ? checked.data : null
  const fresh = checked?.key === key
  const skus = parseSkuInput(input)
  const fail = (e: any) => {setError(e?.response?.data?.detail || e.message); setChecked(null)}
  const check = useMutation({
    mutationFn: async () => ({key, lookupKey, data: await productBatchPost<Preview>('sku-inspect', payload)}),
    onMutate: () => {setChecked(null); setError('')}, onSuccess: setChecked, onError: fail,
  })
  const create = useMutation({
    mutationFn: () => productBatchPost<{tasks: Created[]}>('sku-tasks', {...payload, signature: preview?.signature}),
    onMutate: () => setError(''),
    onSuccess: result => {setCreated(result.tasks); setChecked(null)}, onError: fail,
  })
  const busy = check.isPending || create.isPending
  return <div className="mt-3 space-y-3 rounded border bg-slate-50 p-3 text-sm">
    <p>粘贴各大类抽取的 SKU，只处理清单中的记录。跨表命中后按数据表创建审核任务，生成结果仍需逐条审核。</p>
    <label className="block">SKU 查找范围 <select aria-label="SKU查找范围" className="rounded border p-2" value={scope} disabled={busy} onChange={e => {setScope(e.target.value as 'base'|'table'); setError('')}}>
      <option value="base">整个多维表（所有数据表，不受视图筛选限制）</option>
      <option value="table">仅当前选择的数据表（整表）</option>
    </select></label>
    <textarea aria-label="抽样SKU清单" className="block min-h-28 w-full rounded border p-2" placeholder="粘贴 SKU，支持换行、空格、顿号、中英文逗号和分号，自动去重" value={input} disabled={busy} onChange={e => {setInput(e.target.value); setError('')}}/>
    <div className="flex flex-wrap items-center gap-3">
      <span>已识别 {skus.length} 个 SKU（已去重）</span>
      <Button variant="outline" disabled={busy || !skus.length || (scope === 'table' && !source.table_id)} onClick={() => check.mutate()}>{check.isPending ? '正在逐表查找…' : '校验粘贴的SKU'}</Button>
      {fresh && preview?.can_create ? <Button disabled={busy} onClick={() => create.mutate()}>{create.isPending ? '创建中…' : `仅生成这 ${preview.skus.length} 个SKU的审核任务（暂不写回）`}</Button> : null}
    </div>
    {preview ? <div className="space-y-2">
      <p>已检查 {preview.scanned_table_count} 张数据表；命中 {preview.tables.length} 张表。</p>
      {preview.tables.map(table => <div key={table.table_id}><span>{table.table_name}：{table.record_count} 条</span>
        {table.views.length > 1 ? <label className="ml-3">排序/填色参考视图 <select aria-label={`${table.table_name}参考视图`} disabled={busy} className="rounded border p-1" value={tableViews[table.table_id] || table.color_view_id || ''} onChange={e => setTableViews(current => ({...current, [table.table_id]: e.target.value}))}>
          <option value="">请选择（不筛选记录）</option>{table.views.map(view => <option key={view.id} value={view.id}>{view.name}</option>)}
        </select></label> : null}</div>)}
      <div className="max-h-60 overflow-auto rounded border bg-white p-2">{preview.items.map(item => <p key={item.sku} className={item.status === 'matched' ? '' : 'text-red-700'}>
        {item.sku}：{item.status === 'matched' ? '已匹配' : item.status === 'missing' ? '未找到' : '重复命中，请先消除歧义'}
        {item.matches.map(match => ` · ${match.table_name} / ${match.record_id}`).join('')}
      </p>)}</div>
      {!fresh || !preview.can_create ? <p className="text-red-700">请处理未找到、重复命中的 SKU，选齐各表参考视图后重新校验。</p> : null}
      {preview.skipped_tables.length ? <details><summary>跳过 {preview.skipped_tables.length} 张缺少 SKU 字段的数据表</summary>{preview.skipped_tables.map(table => <p key={table.table_id}>{table.table_name}：{table.reason}</p>)}</details> : null}
    </div> : null}
    {error ? <p role="alert" className="text-red-700">{error}</p> : null}
    {created.length ? <div className="space-y-2 rounded border border-green-200 bg-green-50 p-3">
      <p role="status">已创建 {created.length} 个审核任务，共 {created.reduce((sum, task) => sum + task.record_count, 0)} 条记录。</p>
      {created.map(task => <p key={task.id}><Link className="text-blue-700 underline" href={`/product-detail-generator/batch/${task.id}`} target="_blank" rel="noreferrer">打开审核：{task.name}</Link> · {task.record_count} 条</p>)}
    </div> : null}
  </div>
}
