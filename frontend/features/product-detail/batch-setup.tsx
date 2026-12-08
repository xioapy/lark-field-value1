'use client'

import { useState } from 'react'
import { useMutation } from '@tanstack/react-query'
import { useRouter } from 'next/navigation'
import { Button } from '@/components/ui/button'
import { ProductBatchSource, productBatchPost } from '@/lib/api'
import SkuBatchSetup from './sku-batch-setup'

type Info = { tables: Array<{id:string; name:string}>; table_id: string; views: Array<{id?: string; view_id?: string; name:string}>; fields: Array<{name:string; type:string}> }

export default function BatchSetup() {
  const router = useRouter()
  const [selectionMode, setSelectionMode] = useState<'records'|'skus'>('records')
  const [source, setSource] = useState<ProductBatchSource>({data_source:'main',lark_url:'',table_id:'',view_id:'',record_scope:'table',image_source_mode:'extract',sku_field:'商品编号',name_field:'商品名称',model_field:'型号',record_ids:[],all_records:true})
  const [info,setInfo] = useState<Info|null>(null)
  const [records,setRecords] = useState<Array<{record_id:string;sku:string}>|null>(null)
  const [error,setError] = useState('')
  const inspect = useMutation({mutationFn: async (table?:string) => {
    setError('')
    const next = {...source,table_id:table ?? source.table_id}
    const result = await productBatchPost<Info>('source-info',next)
    setInfo(result);setSource({...next,table_id:result.table_id,view_id:''});setRecords(null)
  },onError:(e:any)=>setError(e?.response?.data?.detail||e.message)})
  const count = useMutation({mutationFn: async () => {
    const result = await productBatchPost<{record_count:number;records:Array<{record_id:string;sku:string}>}>('inspect',source)
    setRecords(result.records);setSource({...source,record_ids:[],all_records:true})
  },onError:(e:any)=>setError(e?.response?.data?.detail||e.message)})
  const create = useMutation({mutationFn:()=>productBatchPost<{id:string}>('tasks',source),onSuccess:result=>router.push(`/product-detail-generator/batch/${result.id}`),onError:(e:any)=>setError(e?.response?.data?.detail||e.message)})
  const set = (patch:Partial<ProductBatchSource>)=>{setSource(current=>({...current,...patch}));setRecords(null);setError('')}
  return <section className="rounded-xl border border-blue-200 bg-white p-4" aria-label="飞书批量参数图">
    <h2 className="font-semibold">批量参数图与附件复用</h2><p className="mb-3 text-xs text-slate-500">先生成原图/结果对照，批量审核通过后才写回飞书。依次写入原参数图、新参数图和分页，另预留7个分页列。</p>
    <label className="mb-3 block text-sm">审核数据来源<select aria-label="审核数据来源" className="ml-2 rounded border p-2" value={source.data_source} onChange={e=>set({data_source:e.target.value as 'main'|'test'})}><option value="main">主分支</option><option value="test">测试分支</option></select></label>
    <label className="mb-3 block text-sm">任务选取方式 <select aria-label="批量任务选取方式" className="rounded border p-2" value={selectionMode} onChange={e=>setSelectionMode(e.target.value as 'records'|'skus')}><option value="records">按数据表 / 视图选取记录</option><option value="skus">粘贴SKU清单（可跨整个多维表）</option></select></label>
    <div className="flex flex-wrap gap-2">
      <input aria-label="批量飞书链接" className="min-w-80 flex-1 rounded border px-3 py-2 text-sm" placeholder="粘贴飞书数据表链接" value={source.lark_url} onChange={e=>{set({...source,lark_url:e.target.value,table_id:''});setInfo(null)}}/>
      <Button variant="outline" disabled={!source.lark_url||inspect.isPending} onClick={()=>inspect.mutate(undefined)}>{inspect.isPending?'解析中…':'解析批量链接'}</Button>
    </div>
    {info?<div className="mt-3 grid gap-3 text-sm md:grid-cols-3">
      <label>数据表<select aria-label="批量数据表" className="mt-1 w-full rounded border p-2" value={source.table_id} onChange={e=>inspect.mutate(e.target.value)}><option value="">选择数据表</option>{info.tables.map(t=><option key={t.id} value={t.id}>{t.name}</option>)}</select></label>
      {selectionMode==='records'?<label>处理范围<select aria-label="批量处理范围" className="mt-1 w-full rounded border p-2" value={source.record_scope} onChange={e=>set({record_scope:e.target.value as 'table'|'view'})}><option value="table">整表全部记录</option><option value="view">指定视图</option></select></label>:null}
      <label>图片来源<select aria-label="批量图片来源" className="mt-1 w-full rounded border p-2" value={source.image_source_mode} onChange={e=>set({image_source_mode:e.target.value as 'extract'|'existing'})}><option value="extract">重新提取图片</option><option value="existing">使用飞书已有附件（不裁图）</option></select></label>
      {selectionMode==='records'&&source.record_scope==='view'?<label>视图<select aria-label="批量视图" className="mt-1 w-full rounded border p-2" value={source.view_id} onChange={e=>set({view_id:e.target.value})}><option value="">请选择</option>{info.views.map(v=><option key={v.id||v.view_id} value={v.id||v.view_id}>{v.name}</option>)}</select></label>:null}
      {(['sku_field','name_field','model_field'] as const).map((key,i)=><label key={key}>{['SKU字段','名称字段','型号字段'][i]}<select aria-label={['批量SKU字段','批量名称字段','批量型号字段'][i]} className="mt-1 w-full rounded border p-2" value={source[key]} onChange={e=>set({[key]:e.target.value})}>{key!=='sku_field'?<option value="">不使用</option>:null}{info.fields.filter(f=>f.type!=='attachment').map(f=><option key={f.name}>{f.name}</option>)}</select></label>)}
      {selectionMode==='records'?<div className="flex items-end"><Button variant="outline" disabled={!source.table_id||count.isPending||(source.record_scope==='view'&&!source.view_id)} onClick={()=>count.mutate()}>{count.isPending?'读取中…':'读取预计记录数'}</Button></div>:null}
    </div>:null}
    {selectionMode==='records'&&records?<div className="mt-3 flex flex-wrap items-center gap-3 rounded border bg-slate-50 p-3 text-sm"><b>范围内 {records.length} 条；本次 {source.all_records?records.length:source.record_ids.length} 条</b><Button size="sm" variant="outline" onClick={()=>setSource({...source,all_records:false,record_ids:records.slice(0,12).map(r=>r.record_id)})}>先选前12条</Button><Button size="sm" variant="outline" onClick={()=>setSource({...source,record_ids:[],all_records:true})}>选择范围内全部</Button><details><summary className="cursor-pointer text-blue-700">自选记录</summary><div className="mt-2 max-h-48 overflow-auto">{records.map(r=><label className="flex gap-2" key={r.record_id}><input type="checkbox" checked={source.all_records||source.record_ids.includes(r.record_id)} onChange={e=>{const selected=new Set(source.all_records?records.map(x=>x.record_id):source.record_ids);e.target.checked?selected.add(r.record_id):selected.delete(r.record_id);setSource({...source,record_ids:Array.from(selected),all_records:false})}}/>{r.sku||'缺少SKU'} · {r.record_id}</label>)}</div></details><Button disabled={create.isPending||!records.length||(!source.all_records&&!source.record_ids.length)} onClick={()=>create.mutate()}>{create.isPending?'创建中…':'生成批量审核任务（暂不写回）'}</Button></div>:null}
    {info&&selectionMode==='skus'?<SkuBatchSetup source={source}/>:null}
    {error?<p role="alert" className="mt-2 text-sm text-red-700">{error}</p>:null}
  </section>
}
