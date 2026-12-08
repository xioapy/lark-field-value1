'use client'

import {useEffect, useState} from 'react'
import {Button} from '@/components/ui/button'
import {SearchCombobox} from '@/components/search-combobox'
import {isCompleteParameterPath} from '@/lib/parameter-path'

export default function MappingPathPicker({label,value,options,onChange,disabled=false,allowCreate=false,existing=[]}: {
  label:string; value:string|undefined; options:string[]; onChange:(path:string)=>void;
  disabled?:boolean; allowCreate?:boolean; existing?:string[]
}) {
  const [search,setSearch]=useState(value||'')
  useEffect(()=>setSearch(value||''),[value])
  const words=search.trim().toLowerCase().split(/\s+/).filter(Boolean)
  const matches=options.filter(path=>words.every(word=>path.toLowerCase().includes(word)))
  const choose=(path:string)=>{onChange(path);setSearch(path)}
  return <div className="min-w-0 flex-1 space-y-2">
    <p className="break-all text-[11px] text-slate-500">{value===undefined?'尚未选择':value?`已选：${value}${allowCreate&&!existing.includes(value)?'（写回时新建文字字段）':''}`:'不再使用'}</p>
    {allowCreate?<div className="space-y-1"><p className="text-[11px] text-slate-500">新建需填写完整三级路径，保存后加入当前小类映射。</p><div className="flex flex-wrap gap-2">
      <Button size="sm" variant="outline" disabled={disabled||!isCompleteParameterPath(search)||options.includes(search.trim())} onClick={()=>choose(search.trim())}>新建并选择{isCompleteParameterPath(search)?`：${search.trim()}`:''}</Button>
      <Button size="sm" variant="outline" disabled={disabled} onClick={()=>choose('')}>不再使用此原字段</Button>
    </div></div>:null}
    <SearchCombobox label={label} value={value||''} query={search} options={matches} disabled={disabled}
      optionDescriptions={Object.fromEntries(matches.filter(path=>!existing.includes(path)).map(path=>[path,'待建列：确认写回时新建文字字段']))}
      placeholder="搜索路径，或填写 一级.二级.参数名称" onQueryChange={setSearch} onSelect={choose}/>
  </div>
}
