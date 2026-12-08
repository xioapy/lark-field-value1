'use client'

import { useEffect, useState } from 'react'
import { useMutation } from '@tanstack/react-query'
import { Button } from '@/components/ui/button'
import { ManualSkuRerunDialog } from '@/features/workflow/manual-sku-rerun-dialog'
import { createManualBatchRerun, getTask, runTask } from '@/lib/api'
import { useManualPreviews } from './use-manual-previews'

type Item = {sku:string;record_id:string;product_model:string;image_ids:string[]}
type Draft = {items:Item[];childId?:string}

export default function ManualFillSelection({taskId,source,skus,records,disabled,beforeRun,onChange}:{
  taskId:string;source:string;skus:string[];records:Array<{sku:string;record_id:string;product_model:string}>
  disabled:boolean;beforeRun:(id:string)=>Promise<void>;onChange:()=>Promise<void>
}) {
  const key=`batch-manual-fill:${taskId}:${source}`
  const [draft,setDraft]=useState<Draft>({items:[]}),[loadedKey,setLoadedKey]=useState('')
  const [index,setIndex]=useState(0),[open,setOpen]=useState(false),[error,setError]=useState('')
  const thumbnails=useManualPreviews(source)
  useEffect(()=>{try{setDraft(JSON.parse(localStorage.getItem(key)||'{"items":[]}'))}catch{setDraft({items:[]})}setLoadedKey(key)},[key])
  useEffect(()=>{if(loadedKey===key)localStorage.setItem(key,JSON.stringify(draft))},[draft,key,loadedKey])
  const identity=(item:{sku:string;record_id:string})=>item.record_id||`sku:${item.sku}`
  const useRecords=(rows:Array<{sku:string;record_id:string;product_model:string}>)=>{
    const saved=new Map(draft.items.map(item=>[identity(item),item]))
    const items=rows.map(row=>{
      const matches=draft.items.filter(item=>item.sku===row.sku)
      const previous=saved.get(identity(row))||(!row.record_id&&matches.length===1?matches[0]:undefined)
      return {...row,record_id:row.record_id||previous?.record_id||'',image_ids:previous?.image_ids||[]}
    })
    setDraft({items});setIndex(Math.max(0,items.findIndex(item=>!item.image_ids.length)));setError('')
  }
  const start=useMutation({mutationFn:async()=>{
    let childId=draft.childId
    if(!childId){
      const child=await createManualBatchRerun(source,draft.items)
      await beforeRun(child.id)
      childId=child.id
      setDraft(current=>({...current,childId}))
    }
    const child=await getTask(childId)
    if(child.status==='pending')await runTask(childId)
    else if(['failed','cancelled'].includes(child.status))throw Error('该重填任务已失败或取消，请从下方任务链接处理')
    await onChange()
  },onMutate:()=>setError(''),onError:(e:any)=>setError(e?.response?.data?.detail||e.message||'启动失败')})
  const busy=disabled||start.isPending||thumbnails.busy,locked=busy||Boolean(draft.childId)
  const ready=draft.items.filter(item=>item.image_ids.length&&item.record_id).length
  const item=draft.items[index]
  return <section className="my-3 rounded border border-blue-200 bg-blue-50/40 p-3" aria-label="批量手动选图重填">
    <p className="font-medium">批量手动选图：先逐条选齐，再统一启动</p>
    <div className="my-2 flex flex-wrap gap-2">
      <Button size="sm" variant="outline" disabled={locked||!records.length} onClick={()=>useRecords(records)}>使用勾选的 {records.length} 条记录</Button>
      <Button size="sm" variant="outline" disabled={locked||!skus.length} onClick={()=>useRecords(skus.map(sku=>({sku,record_id:'',product_model:''})))}>使用输入的 {skus.length} 个SKU</Button>
      <Button size="sm" variant="outline" disabled={locked||!draft.items.length} onClick={()=>void thumbnails.prepare(draft.items)}>{thumbnails.busy?'正在提前下载缩略图…':'提前下载全部详情缩略图 / 重试失败项'}</Button>
      <Button size="sm" disabled={locked||!draft.items.length} onClick={()=>setOpen(true)}>继续逐条选图（已选齐 {ready}/{draft.items.length}）</Button>
      <Button size="sm" disabled={busy||!draft.items.length||ready!==draft.items.length} onClick={()=>start.mutate()}>{draft.childId?'查看/继续已创建重填任务':`全部选齐，统一启动重填 ${draft.items.length} 条`}</Button>
    </div>
    {thumbnails.message?<p role="status" className="my-2 text-sm text-blue-800">{thumbnails.message}</p>:null}
    <p className="text-xs text-slate-600">勾选按记录ID区分同编号的不同型号。选图草稿保存在当前浏览器；启动前重新核对飞书路径和图片。重填参数值需审核后写入，生成图附件仍需另行确认写回。</p>
    {draft.items.length?<details className="mt-2 text-xs"><summary>查看/修改 {draft.items.length} 条选图记录</summary><ol className="mt-2 max-h-64 overflow-auto">{draft.items.map((row,i)=>{const cached=thumbnails.get(row);return <li key={identity(row)} className="flex items-center justify-between gap-2 border-t py-1"><span>{i+1}. {row.sku} {row.product_model} · {row.image_ids.length?`${row.image_ids.length}张已选`:'尚未选图'}{cached?` · ${cached.error||'缩略图就绪'}`:''}</span><Button size="sm" variant="outline" disabled={locked} onClick={()=>{setIndex(i);setOpen(true)}}>选图</Button></li>})}</ol></details>:null}
    {draft.childId?<a className="mt-2 block text-xs text-blue-700 underline" target="_blank" rel="noreferrer" href={`/run/${draft.childId}`}>打开批量重填任务审核/进度</a>:null}
    {error?<p role="alert" className="mt-2 text-red-700">{error}</p>:null}
    {item&&open?<ManualSkuRerunDialog key={`${index}:${identity(item)}`} taskId={source} open={open} onOpenChange={setOpen} initialSku={item.sku}
      recordId={item.record_id} recordLabel={`手动选图 ${index+1}/${draft.items.length} · ${item.sku} ${item.product_model}`} initialImageIds={item.image_ids}
      preparedPreview={thumbnails.get(item)?.preview} thumbnailUrls={thumbnails.get(item)?.urls}
      onCreated={()=>{}} onImagesSelected={(preview,imageIds)=>{
        const items=draft.items.map((row,i)=>i===index?{...row,sku:preview.sku,record_id:preview.record_id,image_ids:imageIds}:row)
        setDraft({items})
        const next=items.findIndex((row,i)=>i>index&&!row.image_ids.length)
        const first=items.findIndex(row=>!row.image_ids.length)
        if(next>=0)setIndex(next);else if(first>=0)setIndex(first);else setOpen(false)
      }}/>:null}
  </section>
}
