'use client'

import { useEffect, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { getFieldRuleCategories, getRecommendationCategoryGroups } from '@/lib/api'
import { CategoryFieldRulesPanel } from './category-field-rules-panel'
import { RecommendationCategoryGroups } from './recommendation-category-groups'

export function GroupFieldRulesPanel() {
  const categories = useQuery({queryKey: ['field-rule-categories'], queryFn: getFieldRuleCategories})
  const groups = useQuery({queryKey: ['recommendation-category-groups'], queryFn: getRecommendationCategoryGroups})
  const [major, setMajor] = useState('')
  const [groupId, setGroupId] = useState('')
  const [minors, setMinors] = useState<string[]>([])
  const [dirty, setDirty] = useState(false)
  const selectedMajor = major || groups.data?.items[0]?.major || categories.data?.majors[0]?.major || ''
  const selectedGroup = groups.data?.items.find(group => group.id === groupId && group.major === selectedMajor) || null
  useEffect(() => {setMinors(selectedGroup?.minors || []); setDirty(false)}, [selectedGroup?.id, JSON.stringify(selectedGroup?.minors)])
  return <>
    <div className="mx-auto max-w-[1600px] space-y-3 px-4 pt-4 lg:px-6">
      <fieldset disabled={dirty} className="space-y-3">
        <label className="block text-sm">选择大类<select aria-label="小组所属大类" className="ml-3 rounded border bg-white p-2" value={selectedMajor} onChange={event => {setMajor(event.target.value); setGroupId('')}}>{categories.data?.majors.map(item => <option key={item.major} value={item.major}>{item.major}</option>)}</select></label>
        {selectedMajor ? <RecommendationCategoryGroups major={selectedMajor} minor="" value={selectedGroup} managementOnly onChange={group => setGroupId(group?.id || '')} /> : null}
        {selectedGroup ? <div className="flex flex-wrap items-center gap-4 rounded border bg-white p-3 text-sm"><span className="font-semibold">保存到成员小类</span>{selectedGroup.minors.map(minor => <label key={minor} className="flex items-center gap-2"><input type="checkbox" aria-label={`保存到小类 ${minor}`} checked={minors.includes(minor)} onChange={event => setMinors(current => event.target.checked ? [...current, minor] : current.filter(item => item !== minor))}/>{minor}</label>)}</div> : null}
      </fieldset>
      {dirty ? <p className="text-xs text-amber-800">请先保存或重新加载当前修改，再切换小组或保存成员。</p> : null}
      {groups.isError || categories.isError ? <p role="alert" className="text-sm text-red-700">小组或分类加载失败，请刷新重试。</p> : null}
      {!selectedGroup ? <p className="rounded border border-dashed p-6 text-center text-sm text-slate-500">选择或新建一个小组，即可统一编辑成员的小类规则。</p> : null}
    </div>
    {selectedGroup ? <CategoryFieldRulesPanel key={`${selectedGroup.id}:${JSON.stringify(selectedGroup.minors)}`} level="category" initialMajor={selectedMajor} initialMinor="" initialSource="" batch={{id: selectedGroup.id, name: selectedGroup.name, minors}} onDirtyChange={setDirty} /> : null}
  </>
}
