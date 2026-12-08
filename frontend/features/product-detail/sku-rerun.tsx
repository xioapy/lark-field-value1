'use client'

import { useState } from 'react'
import { useRouter } from 'next/navigation'
import { useMutation } from '@tanstack/react-query'
import { Button } from '@/components/ui/button'
import { productBatchPost } from '@/lib/api'

type Preview = {sku:string;record_id:string;signature:string;attachment_count:number}

export default function SkuRerun({taskId,disabled}:{taskId:string;disabled:boolean}) {
  const router = useRouter()
  const [sku,setSku] = useState(''), [mode,setMode] = useState('extract')
  const [preview,setPreview] = useState<Preview|null>(null), [error,setError] = useState('')
  const fail = (e:any)=>setError(e?.response?.data?.detail||e.message||'重跑失败')
  const check = useMutation({onMutate:()=>{setError('');setPreview(null)},
    mutationFn:()=>productBatchPost<Preview>(`tasks/${taskId}/rerun/preflight`,{sku:sku.trim(),image_source_mode:mode}),
    onSuccess:setPreview,onError:fail})
  const create = useMutation({onMutate:()=>setError(''),
    mutationFn:()=>productBatchPost<{id:string}>(`tasks/${taskId}/rerun`,{sku:preview?.sku,image_source_mode:mode,signature:preview?.signature}),
    onSuccess:r=>router.push(`/product-detail-generator/batch/${r.id}`),
    onError:e=>{setPreview(null);fail(e)}})
  const busy = disabled||check.isPending||create.isPending
  return <details className="mt-2 rounded border p-2 text-sm">
    <summary className="cursor-pointer font-medium">按 SKU 重跑生成参数图</summary>
    <p className="my-2 text-xs text-slate-600">读取当前表或视图的最新参数，创建独立审核任务；通过后点击确认写回，替换该SKU生成图并清理过期分页。重新提取时需重新核对裁图和归属。</p>
    <div className="flex flex-wrap items-center gap-2">
      <label>重跑SKU <input aria-label="重跑SKU" disabled={busy} className="rounded border px-2 py-1" value={sku} onChange={e=>{setSku(e.target.value);setPreview(null)}}/></label>
      <label>图片来源 <select aria-label="重跑图片来源" disabled={busy} className="rounded border p-1" value={mode} onChange={e=>{setMode(e.target.value);setPreview(null)}}><option value="extract">从原拼接图重新提取</option><option value="existing">使用飞书已有附件</option></select></label>
      <Button size="sm" variant="outline" disabled={busy||!sku.trim()} onClick={()=>check.mutate()}>{check.isPending?'校验中…':'校验重跑SKU'}</Button>
      {preview?<><span>SKU {preview.sku} · 已有附件 {preview.attachment_count} 张</span><Button size="sm" disabled={busy} onClick={()=>create.mutate()}>{create.isPending?'创建中…':'确认创建重跑任务'}</Button></>:null}
    </div>
    {error?<p role="alert" className="mt-2 text-red-700">{error}</p>:null}
  </details>
}
