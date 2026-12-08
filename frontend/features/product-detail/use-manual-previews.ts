'use client'

import { useEffect, useRef, useState } from 'react'
import { getCachedManualPreviewUrl, ManualSkuRerunPreflight, prepareManualPreviews } from '@/lib/api'

type Row = {sku:string;record_id:string;image_ids:string[]}
export const previewKey = (row:{sku:string;record_id:string}) => row.record_id || `sku:${row.sku}`
type Prepared = {preview:ManualSkuRerunPreflight;urls:Record<string,string>;error?:string}

export function useManualPreviews(source:string) {
  const [entries,setEntries]=useState<Record<string,Prepared>>({})
  const [busy,setBusy]=useState(false),[message,setMessage]=useState('')
  const alive=useRef(0),urls=useRef<string[]>([]),controller=useRef<AbortController|null>(null)
  const get=(row:{sku:string;record_id:string})=>entries[previewKey(row)]||
    (row.record_id?Object.values(entries).find(entry=>entry.preview.record_id===row.record_id):undefined)
  useEffect(()=>{
    setEntries({});setBusy(false);setMessage('')
    return ()=>{alive.current++;controller.current?.abort();urls.current.forEach(URL.revokeObjectURL);urls.current=[]}
  },[source])

  const prepare=async(rows:Row[])=>{
    if(busy||!rows.length)return
    const generation=++alive.current
    const active=()=>generation===alive.current
    controller.current=new AbortController()
    const signal=controller.current.signal
    setBusy(true);setMessage('正在一次校验所选记录，并读取详情目录…')
    try {
      const needed=rows.filter(row=>!get(row)||get(row)?.error)
      if(!needed.length){setMessage('全部缩略图已就绪，可以逐条选图');return}
      const response=await prepareManualPreviews(source,needed)
      if(!active())return
      const next={...entries},tasks:Array<{entry:Prepared;id:string;url:string}>=[]
      let failed=0,done=0
      for(const row of needed){
        const key=previewKey(row),result=response.items[key]
        if(!result?.preview){delete next[key];failed++;continue}
        const entry:Prepared={preview:result.preview,urls:{}}
        next[key]=entry
        for(const image of result.preview.images)tasks.push({entry,id:image.id,url:getCachedManualPreviewUrl(source,result.preview.preview_token!,image.id)})
      }
      const update=()=>{if(active())setMessage(`缩略图下载 ${done}/${tasks.length} 张${failed?`；${failed}条目录读取失败`:''}`)}
      update()
      let cursor=0
      // 小规模并行下载，避免一次发出所有请求挤占选图页面。
      await Promise.all(Array.from({length:4},async()=>{
        while(cursor<tasks.length&&active()){
          const task=tasks[cursor++]
          try {
            const result=await fetch(task.url,{signal})
            if(!result.ok)throw Error('缩略图不可读取')
            const blob=await result.blob()
            if(!blob.type.startsWith('image/'))throw Error('缩略图格式无效')
            if(!active())return
            const url=URL.createObjectURL(blob)
            urls.current.push(url);task.entry.urls[task.id]=url
          }catch{task.entry.error='部分图片下载失败，请重新准备'}
          done++;update()
        }
      }))
      if(!active())return
      setEntries(next)
      const errors=needed.filter(row=>!next[previewKey(row)]||next[previewKey(row)].error).length
      setMessage(errors?`准备结束：${rows.length-errors}/${rows.length}条就绪，${errors}条失败；可重试失败项或先选已就绪记录。`:`全部 ${rows.length} 条详情目录、${tasks.length} 张缩略图已就绪，可以逐条选图`)
      const errorsByRow=needed.filter(row=>!response.items[previewKey(row)]?.preview)
        .map(row=>`${row.sku}：${response.items[previewKey(row)]?.error||'未返回目录'}`)
      if(errorsByRow.length)setMessage(current=>current+' '+errorsByRow.join('；'))
    }catch(error:any){if(active())setMessage(error?.response?.data?.detail||error.message||'准备失败，请重试')}
    finally{if(active())setBusy(false)}
  }
  return {get,busy,message,prepare}
}
