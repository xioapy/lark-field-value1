'use client'

import Link from 'next/link'
import { useEffect, useState } from 'react'
import { useMutation, useQuery } from '@tanstack/react-query'
import { Button } from '@/components/ui/button'
import ManualFillSelection from './manual-fill-selection'
import { parseSkuInput } from '@/lib/sku-input'
import { getProductBatchFillTasks, preflightRerunBySkus, rerunBySkus, runTask, productBatchPost, getTask, cancelTask,
  ProductBatchReview, SkuRerunPreflight } from '@/lib/api'

export default function FillRerun({taskId,data,selectedRecords,disabled,onChange}:{taskId:string;data?:ProductBatchReview;selectedRecords:Array<{sku:string;record_id:string;product_model:string}>;disabled:boolean;onChange:()=>Promise<void>}) {
  const [open,setOpen] = useState(false)
  const [source,setSource] = useState(''), [input,setInput] = useState(''), [error,setError] = useState('')
  const [preview,setPreview] = useState<SkuRerunPreflight|null>(null)
  const sources = useQuery({queryKey:['batch-fill-tasks',taskId],queryFn:()=>getProductBatchFillTasks(taskId),enabled:open})
  useEffect(()=>{if(data?.fill_source_task_id&&!source)setSource(data.fill_source_task_id)},[data?.fill_source_task_id,source])
  const skus = parseSkuInput(input)
  const selected = sources.data?.tasks.find(task=>task.id===source)
  const fail = (e:any)=>setError(e?.response?.data?.detail||e.message||'选图重填失败')
  const link = async(childId:string)=>{
    try {await productBatchPost(`tasks/${taskId}/fill-reruns`,{source_task_id:source,child_task_id:childId})}
    catch(error){
      // 新建后关联失败时清理尚未启动的任务，避免占住同SKU的重跑名额。
      const child=await getTask(childId)
      if(child.status==='pending')await cancelTask(childId)
      throw error
    }
  }
  const check = useMutation({mutationFn:()=>preflightRerunBySkus(source,skus),onMutate:()=>{setError('');setPreview(null)},onSuccess:setPreview,onError:fail})
  const create = useMutation({mutationFn:async()=>{const child=await rerunBySkus(source,skus);await link(child.id);await runTask(child.id)},onMutate:()=>setError(''),onSuccess:async()=>{setPreview(null);await onChange()},onError:fail})
  const busy = disabled||check.isPending||create.isPending||['running','awaiting_review'].includes(selected?.status||'')
  return <details open={open} onToggle={e=>setOpen(e.currentTarget.open)} className="mt-2 rounded border p-2 text-sm">
    <summary className="cursor-pointer font-medium">选图重填，再生成参数图</summary>
    <p className="my-2 text-xs text-slate-600">先选择同表的填写任务。手动选图或批量自动找图均沿用原重填流程；请前往重填任务完成审核。成功后更新该任务链的原图和Markdown并自动生成，已写回SKU另建生成批次。</p>
    <label>来源填写任务 <select aria-label="选图重填来源任务" disabled={disabled||sources.isFetching} value={source} onChange={e=>{setSource(e.target.value);setPreview(null)}} className="max-w-full rounded border p-1">
      <option value="">请明确选择填写任务</option>{sources.data?.tasks.map(task=><option key={task.id} value={task.id}>{task.name} · {task.status} · {task.id.slice(0,8)}</option>)}
    </select></label>
    {open&&sources.isFetching?<p className="text-xs">正在查找绑定此表的填写任务…</p>:null}
    {open&&sources.data&&!sources.data.tasks.length?<p className="text-xs text-amber-800">当前工作区未找到绑定此表的填写任务。</p>:null}
    {sources.error?<p role="alert" className="text-red-700">{String((sources.error as any)?.response?.data?.detail||sources.error.message)}</p>:null}
    <textarea aria-label="选图重填SKU" value={input} onChange={e=>{setInput(e.target.value);setPreview(null)}} placeholder="可输入多个SKU，按换行、逗号或空格分隔；也可直接使用审核页勾选记录，无需输入SKU" className="my-2 block min-h-20 w-full rounded border p-2" disabled={disabled}/>
    <div className="flex flex-wrap items-center gap-2"><span>已识别{skus.length}个SKU</span>
      <Button size="sm" variant="outline" disabled={busy||!selected||!skus.length} onClick={()=>check.mutate()}>校验自动选图重填</Button>
      {preview?.can_create?<Button size="sm" disabled={busy} onClick={()=>create.mutate()}>启动自动选图重填 {preview.normalized_skus.length} 条</Button>:null}
    </div>
    {preview?<div className="mt-2 text-xs">{preview.items.map(item=><p key={item.sku}>{item.sku}：{item.can_create?'可重填':item.reason}</p>)}</div>:null}
    {error?<p role="alert" className="mt-2 text-red-700">{error}</p>:null}
    {(data?.fill_reruns||[]).map(run=><div key={run.id} className="mt-2 rounded border p-2 text-xs"><Link target="_blank" href={`/run/${run.id}`} className="text-blue-700 underline">打开重填任务审核/进度：{run.name}</Link><p>填写：{run.task_status} · 参数图：{run.status==='completed'?'已生成，需重新审核':run.status==='generating'?'正在生成':run.status==='error'?'待处理':'等待重填完成'}</p>
      {run.error?<p className="text-red-700">{run.error}</p>:null}{Object.entries(run.artifact_errors||{}).map(([id,message])=><p key={id} className="text-red-700">产物更新：{message}</p>)}
      {(run.generated_task_ids||[]).filter(id=>id!==taskId).map(id=><Link key={id} className="mr-3 text-blue-700 underline" href={`/product-detail-generator/batch/${id}`}>打开新生成批次</Link>)}
    </div>)}
    {source?<ManualFillSelection taskId={taskId} source={source} skus={skus} records={selectedRecords} disabled={busy||!selected} beforeRun={link} onChange={onChange}/>:null}
  </details>
}
