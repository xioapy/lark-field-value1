'use client'

import { useEffect, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { getFieldRuleCategories, getRecommendationCategoryGroups, saveRecommendationCategoryGroup, type RecommendationCategoryGroup } from '@/lib/api'

export function RecommendationCategoryGroups({major, minor, value, onChange, managementOnly = false, onSaved}: {
  managementOnly?: boolean; major: string; minor: string; value: RecommendationCategoryGroup | null
  onChange: (group: RecommendationCategoryGroup | null) => void; onSaved?: () => void
}) {
  const client = useQueryClient()
  const groups = useQuery({queryKey: ['recommendation-category-groups'], queryFn: getRecommendationCategoryGroups})
  const categories = useQuery({queryKey: ['field-rule-categories'], queryFn: getFieldRuleCategories})
  const [editing, setEditing] = useState(false)
  const [id, setId] = useState('')
  const [name, setName] = useState('')
  const [minors, setMinors] = useState<string[]>([])
  const [joining, setJoining] = useState(false)
  const [joinId, setJoinId] = useState('')
  const [error, setError] = useState('')
  useEffect(() => { setEditing(false); setJoining(false); setJoinId(''); setError(''); if (!managementOnly) onChange(null) }, [major, minor])
  const save = useMutation({mutationFn: () => saveRecommendationCategoryGroup({id, major, name, minors}),
    onSuccess: (group) => { void client.invalidateQueries({queryKey: ['recommendation-category-groups']}); onChange(group); setEditing(false); setError(''); void client.invalidateQueries({queryKey: ['category-field-rules']}); onSaved?.() },
    onError: (caught: any) => setError(caught.response?.data?.detail || '分组保存失败')})
  const join = useMutation({mutationFn: async () => {
    const latest = await getRecommendationCategoryGroups()
    const group = latest.items.find(item => item.id === joinId && item.major === major)
    if (!group) throw new Error('该分组已变化或不存在，请刷新后重新选择')
    return saveRecommendationCategoryGroup({...group, minors: Array.from(new Set([...group.minors, minor]))})
  }, onSuccess: (group) => {
    void client.invalidateQueries({queryKey: ['recommendation-category-groups']})
    onChange(group); setJoining(false); setJoinId(''); setError(''); void client.invalidateQueries({queryKey: ['category-field-rules']}); onSaved?.()
  }, onError: (caught: any) => setError(caught.response?.data?.detail || caught.message || '加入分组失败')})
  const available = (groups.data?.items || []).filter(group => group.major === major && (managementOnly || group.minors.includes(minor)))
  const joinable = (groups.data?.items || []).filter(group => group.major === major && !group.minors.includes(minor))
  const joiningGroup = joinable.find(group => group.id === joinId)
  return <div className="space-y-3 rounded-lg border bg-slate-50 p-3">
    <p className="text-sm font-semibold">{managementOnly ? '小类分组管理' : '小类分组推荐'}</p>
    <p className="text-xs text-slate-600">{managementOnly ? `管理“${major}”下的命名小组；规则仍保存于各成员小类。` : `将“${major}”下的小类组成命名组，共享组内标准组推荐。采用推荐时仍选择原字段所属大类或小类。`}</p>
    <div className="flex flex-wrap gap-2"><select aria-label="选择小类推荐分组" className="min-w-0 flex-1 rounded border bg-white p-2 text-sm" value={value?.id || ''} onChange={event => onChange(available.find(group => group.id === event.target.value) || null)}><option value="">{managementOnly ? '请选择小组' : '选择包含当前小类的分组'}</option>{available.map(group => <option key={group.id} value={group.id}>{group.name}（{group.minors.length} 个小类）</option>)}</select>{!managementOnly ? <Button type="button" size="sm" variant="outline" disabled={join.isPending} onClick={() => {setEditing(false); setJoining(true); setJoinId(''); setError('')}}>加入已有分组</Button> : null}<Button type="button" size="sm" variant="outline" disabled={join.isPending} onClick={() => {setId(''); setName(''); setMinors(managementOnly ? [] : [minor]); setJoining(false); setEditing(true); setError('')}}>新建分组</Button>{value ? <Button type="button" size="sm" variant="outline" disabled={join.isPending} onClick={() => {setId(value.id); setName(value.name); setMinors(value.minors); setJoining(false); setEditing(true)}}>编辑分组</Button> : null}</div>
    {value ? <p className="text-xs text-slate-600">{value.name}：{value.minors.join('、')}</p> : null}
    {joining ? <div className="space-y-2 rounded border bg-white p-3">
      <p className="text-sm">将“{minor}”加入同一大类的已有分组</p>
      <select aria-label="要加入的已有分组" className="w-full rounded border p-2 text-sm" value={joinId} disabled={join.isPending} onChange={event => {setJoinId(event.target.value); setError('')}}>
        <option value="">请选择分组</option>
        {joinable.map(group => <option key={group.id} value={group.id}>{group.name}（{group.minors.length} 个小类）</option>)}
      </select>
      {joiningGroup ? <p className="text-xs text-slate-600">加入后：{[...joiningGroup.minors, minor].join('、')}</p> : null}
      {!groups.isLoading && !groups.isError && !joinable.length ? <p className="text-xs text-slate-600">同一大类下暂无可加入的其他分组。</p> : null}
      <p className="text-xs text-slate-600">仅加入当前小类，保留原成员；请仅将已完成审核的小类加入。</p>
      <div className="flex gap-2"><Button type="button" size="sm" disabled={!joiningGroup || join.isPending} onClick={() => join.mutate()}>{join.isPending ? '正在加入…' : '确认加入'}</Button><Button type="button" size="sm" variant="ghost" disabled={join.isPending} onClick={() => {setJoining(false); setJoinId(''); setError('')}}>取消加入</Button></div>
    </div> : null}
    {editing ? <div className="space-y-2"><Input aria-label="小类分组名称" placeholder="填写分组名称，例如铜缆跳线" value={name} onChange={event => setName(event.target.value)} maxLength={200}/><div className="max-h-48 overflow-auto rounded border bg-white p-2">{(categories.data?.items || []).filter(item => item.major === major).map(item => <label key={item.minor} className="flex items-center gap-2 p-1 text-sm"><input type="checkbox" aria-label={`分组小类 ${item.minor}`} checked={minors.includes(item.minor)} onChange={event => setMinors(current => event.target.checked ? [...current, item.minor] : current.filter(name => name !== item.minor))}/>{item.minor}</label>)}</div><Button type="button" size="sm" disabled={save.isPending || !name.trim() || minors.length < 2 || (!managementOnly && !minors.includes(minor))} onClick={() => save.mutate()}>保存分组</Button><Button type="button" size="sm" variant="ghost" onClick={() => setEditing(false)}>取消</Button><p className="text-xs text-slate-500">至少选择两个同大类小类{managementOnly ? '' : '，须包含当前小类'}。保存后其他任务也可使用。</p></div> : null}
    {error || groups.isError || categories.isError ? <p role="alert" className="text-sm text-red-700">{error || '分组或小类列表加载失败，请刷新重试'}</p> : null}
  </div>
}
