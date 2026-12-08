'use client'

import { useState } from 'react'
import { useMutation } from '@tanstack/react-query'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { productBatchPost } from '@/lib/api'
import type { ProductCaptionReplacements } from '@/lib/api'

const scopes = [['caption', '图注'], ['secondary', '二级标题']] as const
const toRuleDrafts = (rules: ProductCaptionReplacements['rules']) => rules.map(rule => ({
  ...rule, applies_to: rule.applies_to ?? ['caption'], replaceWithEmpty: rule.target === '',
}))

export default function CaptionReplacementsEditor({ initial, disabled, onSaved }: {
  initial: ProductCaptionReplacements; disabled: boolean; onSaved: () => Promise<void>
}) {
  const [version, setVersion] = useState(initial.version)
  const [rules, setRules] = useState(() => toRuleDrafts(initial.rules))
  const [message, setMessage] = useState('')
  const [error, setError] = useState('')
  const save = useMutation({
    mutationFn: () => productBatchPost<ProductCaptionReplacements>('caption-replacements', {
      version,
      rules: rules.map(({replaceWithEmpty, ...rule}) => ({...rule, target: replaceWithEmpty ? '' : rule.target})),
    }),
    onSuccess: async saved => {
      setVersion(saved.version)
      setRules(toRuleDrafts(saved.rules))
      setError('')
      setMessage('规则已保存，当前图注已更新。重新生成参数图后，成图会应用最新规则。')
      await onSaved()
    },
    onError: (failure: any) => setError(failure?.response?.data?.detail || failure.message || '保存失败'),
  })
  return <section aria-label="敏感词替换配置" className="my-3 space-y-3 rounded border p-3 text-sm">
    <h4 className="font-semibold">敏感词替换 · 全局</h4>
    <p>所有小类和批次共用。同一原词可为可编辑图注和二级标题分别设置替换。按原词精确替换，长词优先。</p>
    <fieldset disabled={disabled || save.isPending} className="space-y-2">
      {rules.map((rule, index) => <div className="flex flex-wrap items-center gap-2" key={index}>
        <Input className="w-40" aria-label={`替换规则${index+1}原词`} maxLength={200} placeholder="原词" value={rule.source}
          onChange={e=>{setRules(current=>current.map((row,i)=>i===index?{...row,source:e.target.value}:row));setMessage('')}}/>
        <span>→</span>
        <Input className="w-40" aria-label={`替换规则${index+1}替换词`} maxLength={200} placeholder="替换为"
          disabled={rule.replaceWithEmpty} value={rule.replaceWithEmpty ? '' : rule.target}
          onChange={e=>{setRules(current=>current.map((row,i)=>i===index?{...row,target:e.target.value}:row));setMessage('')}}/>
        <label className="flex items-center gap-1.5">
          <input type="checkbox" aria-label={`替换规则${index+1}替换为空`} checked={rule.replaceWithEmpty}
            onChange={e=>{
              const replaceWithEmpty = e.target.checked
              setRules(current=>current.map((row,i)=>i===index?{...row,replaceWithEmpty}:row))
              setMessage('')
            }}/>替换为空
        </label>
        {scopes.map(([scope, label]) => <label className="flex items-center gap-1.5" key={scope}>
          <input type="checkbox" aria-label={`替换规则${index+1}应用于${label}`} checked={rule.applies_to.includes(scope)}
            onChange={e=>{
              const checked = e.target.checked
              setRules(current=>current.map((row,i)=>i===index?{...row,applies_to:checked?[...row.applies_to,scope]:row.applies_to.filter(value=>value!==scope)}:row))
              setMessage('')
            }}/>{label}
        </label>)}
        <Button type="button" size="sm" variant="outline" aria-label={`删除替换规则${index+1}`} onClick={()=>{setRules(current=>current.filter((_,i)=>i!==index));setMessage('')}}>删除规则</Button>
      </div>)}
      <div className="flex gap-2">
        <Button type="button" variant="outline" disabled={rules.length>=100} onClick={()=>{setRules([...rules,{source:'',target:'',replaceWithEmpty:false,applies_to:['caption']}]);setMessage('')}}>添加替换规则</Button>
        <Button type="button" disabled={rules.some(rule=>!rule.source.trim()||(!rule.replaceWithEmpty&&!rule.target.trim())||!rule.applies_to.length)} onClick={()=>save.mutate()}>保存敏感词规则</Button>
      </div>
    </fieldset>
    <p className="text-slate-600">删除全部规则并保存可关闭替换。保存规则不会重跑其他 SKU。</p>
    {message && <p role="status" className="text-emerald-700">{message}</p>}
    {error && <p role="alert" className="text-red-700">{error}</p>}
  </section>
}
