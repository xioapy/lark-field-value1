'use client'

import { useState } from 'react'
import { useMutation } from '@tanstack/react-query'
import { Button } from '@/components/ui/button'
import { parseParameterPath } from '@/lib/parameter-path'
import { productBatchPost, ProductImagePlacementInfo, ProductImagePlacementPlan } from '@/lib/api'

export default function ImagePlacementReview({taskId, recordId, revision, assetId, info, paths, busy, staged, onStage}: {
  taskId:string; recordId:string; revision:number; assetId:string; info:ProductImagePlacementInfo
  paths:string[]; busy:boolean; staged?:ProductImagePlacementPlan; onStage:(plan:ProductImagePlacementPlan)=>void
}) {
  const candidates = info.parameter_candidates ?? []
  const targets = paths.filter(path => candidates.includes(path) || parseParameterPath(path).length <= 2)
  const [anchor, setAnchor] = useState(targets.includes(info.recommended_anchor) ? info.recommended_anchor : '')
  const [scope, setScope] = useState<'current'|'batch'>('current')
  const preview = useMutation({mutationFn:()=>productBatchPost(`tasks/${taskId}/records/${recordId}/image-placement-preview`, {
    revision, asset_id:assetId, anchor, scope,
  }) as Promise<{signature:string;record_count:number;image_count:number;matches:ProductImagePlacementPlan['matches']}>})
  return <section aria-label={`图片归属处理 ${assetId}`} className="mt-3 space-y-2 rounded border border-amber-300 bg-amber-50 p-2 text-xs">
    <p className="font-bold text-amber-950">图片已裁出，归属待确认</p>
    <p>{info.reason}</p>
    <p>原图{info.level ? `${info.level}标题` : '标题'}：{info.source_parent ? `${info.source_parent} / ` : ''}{info.title}</p>
    {info.recommended_anchor ? <p className="font-semibold text-blue-800">推荐：{info.title} → {info.recommended_anchor}</p> : null}
    <p className="text-slate-700">依据：{info.evidence}</p>
    <label className="block">放置标题
      <select aria-label={`${assetId}放置标题`} disabled={busy || preview.isPending} className="mt-1 w-full rounded border bg-white p-1" value={anchor} onChange={event=>{setAnchor(event.target.value);preview.reset()}}>
        <option value="">{candidates.length ? '请选择候选参数或标准标题' : '请选择标准一级或二级'}</option>{targets.map(path=><option key={path}>{path}</option>)}
      </select>
    </label>
    <label className="block">应用范围
      <select aria-label={`${assetId}应用范围`} disabled={busy || preview.isPending} className="mt-1 w-full rounded border bg-white p-1" value={scope} onChange={event=>{setScope(event.target.value as typeof scope);preview.reset()}}>
        <option value="current">仅当前图片</option><option value="batch" disabled={!info.case_key}>本批同小类、同原标题的未归属图片</option>
      </select>
    </label>
    <p className="text-slate-600">批量仅匹配相同原图层级及父标题；保留已有归属、人工处理、排除及写回进度。已有附件冲突仍需取舍，不保存为今后规则。</p>
    <Button size="sm" variant="outline" disabled={busy || preview.isPending || !anchor} onClick={()=>preview.mutate()}>{preview.isPending ? '正在预览…' : '预览应用范围'}</Button>
    {preview.isError ? <p role="alert" className="text-red-700">{(preview.error as any)?.response?.data?.detail || preview.error.message}</p> : null}
    {preview.data ? <div className="space-y-2 border-t border-amber-200 pt-2">
      <p className="font-semibold">将处理{preview.data.record_count}个SKU，共{preview.data.image_count}张图片。</p>
      <details><summary className="cursor-pointer">查看影响清单</summary><ul className="max-h-36 overflow-auto">{preview.data.matches.map(row=><li key={`${row.record_id}/${row.asset_id}`}>{row.sku || '无编号'} · {row.asset_id}</li>)}</ul></details>
      <Button size="sm" disabled={busy || staged?.signature===preview.data.signature || !preview.data.image_count} onClick={()=>onStage({asset_id:assetId,anchor,scope,signature:preview.data!.signature,matches:preview.data!.matches})}>{staged?.signature===preview.data.signature ? '已暂存方案' : '采用此方案（待保存）'}</Button>
    </div> : null}
  </section>
}
