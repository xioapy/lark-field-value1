'use client'

import { useEffect, useState } from 'react'
import * as Dialog from '@radix-ui/react-dialog'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { DndContext, KeyboardSensor, PointerSensor, closestCenter, useSensor, useSensors } from '@dnd-kit/core'
import { SortableContext, arrayMove, sortableKeyboardCoordinates, verticalListSortingStrategy } from '@dnd-kit/sortable'
import { History, Merge, Plus, Save, Search, Sparkles, Unlink } from 'lucide-react'
import { cn } from '@/lib/utils'
import { SortableMember, SortableFieldPath } from '@/features/field-review/field-rule-sortable-items'
import { SearchCombobox } from '@/components/search-combobox'
import { FieldRuleGroupActions } from '@/features/field-review/field-rule-group-actions'
import { isCompleteParameterPath, normalizeParameterPath, parseParameterPath } from '@/lib/parameter-path'
import { Card, CardHeader, CardTitle, CardContent, CardDescription } from '@/components/ui/card'
import { getMappingVersions, getSimilaritySuggestions, commitSimilarityChanges, getFieldRuleCategories, getCategoryFieldRules, saveCategoryFieldOrder, getGroupFieldRules, saveGroupFieldRules, type GroupRulesBody, type GroupRulesPreview, type CategoryFieldRulesData, type CategoryRuleRow } from '@/lib/api'

export function CategoryFieldRulesPanel({level, initialMajor, initialMinor, initialSource, batch, onDirtyChange}: {
  level: 'major' | 'category'; initialMajor: string; initialMinor: string; initialSource: string
  batch?: {id: string; name: string; minors: string[]}; onDirtyChange?: (dirty: boolean) => void
}) {
  const client = useQueryClient()
  const categories = useQuery({queryKey: ['field-rule-categories'], queryFn: getFieldRuleCategories})
  const scopes = batch ? [{major: initialMajor, minor: ''}] : level === 'major'
    ? (categories.data?.majors || []).map((item) => ({major: item.major, minor: ''}))
    : categories.data?.items || []
  const [scopeKey, setScopeKey] = useState(`${initialMajor}\u001f${level === 'major' ? '' : initialMinor}`)
  const scope = scopes.find((item) => `${item.major}\u001f${item.minor}` === scopeKey) || scopes[0]
  const [categorySearch, setCategorySearch] = useState('')
  const scopeLabel = batch ? batch.name : scope ? level === 'major' ? scope.major : `${scope.major} / ${scope.minor}` : ''
  useEffect(() => { setScopeKey(`${initialMajor}\u001f${level === 'major' ? '' : initialMinor}`); setSelectedGroup('') }, [level, initialMajor, initialMinor])
  useEffect(() => { if (scope) setCategorySearch(scopeLabel) }, [scope?.major, scope?.minor, level])
  const categoryOptions = scopes.map((item) => level === 'major' ? item.major : `${item.major} / ${item.minor}`)
  const [selectedGroup, setSelectedGroup] = useState('')
  const [search, setSearch] = useState(initialSource)
  const [rows, setRows] = useState<CategoryRuleRow[]>([])
  const [paths, setPaths] = useState<string[]>([])
  const [newSource, setNewSource] = useState('')
  const [newTarget, setNewTarget] = useState('')
  const [editedTarget, setEditedTarget] = useState('')
  const [lookupPath, setLookupPath] = useState(initialSource)
  const [newAction, setNewAction] = useState<'map' | 'delete'>('map')
  const [secondarySortOpen, setSecondarySortOpen] = useState(false)
  const sensors = useSensors(useSensor(PointerSensor, {activationConstraint: {distance: 6}}), useSensor(KeyboardSensor, {coordinateGetter: sortableKeyboardCoordinates}))
  const versions = useQuery({queryKey: ['mapping-versions'], queryFn: getMappingVersions})
  const suggestions = useQuery({queryKey: ['mapping-suggestions', lookupPath], queryFn: () => getSimilaritySuggestions(lookupPath), enabled: isCompleteParameterPath(lookupPath)})
  const [message, setMessage] = useState('')
  const rules = useQuery<CategoryFieldRulesData>({queryKey: ['category-field-rules', level, scope?.major, scope?.minor, batch?.id], queryFn: () => batch ? getGroupFieldRules(batch.id) : getCategoryFieldRules(scope!.major, scope!.minor, level === 'major' ? 'major' : 'minor'), enabled: !!scope, refetchOnWindowFocus: false})
  const [batchPreview, setBatchPreview] = useState<{body: GroupRulesBody; result: GroupRulesPreview} | null>(null)
  const batchBody = (changes: GroupRulesBody['changes'], extra: Partial<GroupRulesBody> = {}): GroupRulesBody => ({
    expected_version: rules.data!.version, group_baseline: rules.data!.group_baseline!,
    minors: batch!.minors, changes, order_versions: rules.data!.order_versions!,
    expected_global_order_version: rules.data!.global_order_version, ...extra,
  })
  const previewBatch = async (body: GroupRulesBody) => ({body, result: await saveGroupFieldRules(batch!.id, body, 'preview')})
  useEffect(() => { if (rules.data) { setRows(rules.data.items); setMessage('') } }, [rules.data])
  useEffect(() => { if (rules.data?.order) setPaths(rules.data.order.paths); else setPaths([]) }, [rules.data?.order?.version, JSON.stringify(rules.data?.order?.paths), scopeKey])
  const refresh = async () => {
    await Promise.all([client.invalidateQueries({queryKey: ['category-field-rules']}), client.invalidateQueries({queryKey: ['similarity-groups']}), client.invalidateQueries({queryKey: ['mapping-versions']})])
    setMessage(batch ? '已保存所选成员的小类规则或排序' : `已保存当前${level === 'major' ? '大类' : '小类'}规则`)
  }
  const save = useMutation({mutationFn: async () => {
    if (!scope || !rules.data) throw new Error('请先选择小类')
    const original = new Map(rules.data.items.map((row) => [row.source_path, row]))
    const changed = rows.filter((row) => JSON.stringify(row) !== JSON.stringify(original.get(row.source_path)))
    if (changed.some((row) => row.mode === 'override' && row.action === 'map' && !row.target_path.trim())) throw new Error('小类映射目标不能为空')
    if (changed.some((row) => row.priority !== null && (!Number.isInteger(row.priority) || row.priority <= 0))) throw new Error('优先级必须为正整数')
    if (batch) return previewBatch(batchBody(changed))
    await commitSimilarityChanges(rules.data.version, changed.map((row) => ({operation: 'set_category_rule', ...scope, scope_level: level === 'major' ? 'major' : 'minor', origin: 'manual', source_path: row.source_path, target_path: row.target_path, action: row.action, mode: row.mode, priority: row.priority, first_sku: row.first_sku, hit_count: row.hit_count, source_file: row.source_file, first_parameter_value: row.first_parameter_value})))
    return null
  }, onSuccess: (result) => result ? setBatchPreview(result) : refresh()})
  const saveOrder = useMutation({mutationFn: async (reset: boolean) => {
    if (batch) return previewBatch(batchBody([], reset ? {reset_order: true} : {paths}))
    await saveCategoryFieldOrder({...scope!, paths, reset, expected_version: rules.data!.order!.version, expected_global_order_version: rules.data!.global_order_version})
    return null
  }, onSuccess: (result) => result ? setBatchPreview(result) : refresh()})
  const batchCommit = useMutation({mutationFn: () => saveGroupFieldRules(batch!.id, batchPreview!.body, 'commit'),
    onSuccess: async () => {setBatchPreview(null); await refresh()},
  })
  const edit = (source: string, patch: Partial<CategoryRuleRow>) => setRows((current) => current.map((row) => row.source_path === source ? {...row, mixed: false, mode: 'override', ...patch} : row))
  const pathGroup = (path: string) => JSON.stringify(parseParameterPath(path).slice(0, 2))
  const localTargets = new Set(rows.filter((row) => row.mode === 'override' && row.action === 'map').map((row) => row.target_path))
  const moveGroup = (index: number, direction: number) => setPaths((current) => {
    let end = index + 1
    while (end < current.length && pathGroup(current[end]) === pathGroup(current[index])) end++
    if (direction < 0) {
      if (!index) return current
      let start = index - 1
      while (start > 0 && pathGroup(current[start - 1]) === pathGroup(current[index - 1])) start--
      if (parseParameterPath(current[start])[0] !== parseParameterPath(current[index])[0]) return current
      return [...current.slice(0, start), ...current.slice(index, end), ...current.slice(start, index), ...current.slice(end)]
    }
    if (end === current.length || parseParameterPath(current[end])[0] !== parseParameterPath(current[index])[0]) return current
    let nextEnd = end + 1
    while (nextEnd < current.length && pathGroup(current[nextEnd]) === pathGroup(current[end])) nextEnd++
    return [...current.slice(0, index), ...current.slice(end, nextEnd), ...current.slice(index, end), ...current.slice(nextEnd)]
  })
  const rulesDirty = !!rules.data && JSON.stringify(rows) !== JSON.stringify(rules.data.items)
  const hasUnsavedChanges = rulesDirty || (!!rules.data?.order && JSON.stringify(paths) !== JSON.stringify(rules.data.order.paths))
  useEffect(() => {onDirtyChange?.(hasUnsavedChanges || !!batchPreview)}, [hasUnsavedChanges, !!batchPreview, onDirtyChange])
  const busy = save.isPending || saveOrder.isPending || batchCommit.isPending || rules.isFetching
  const error = (save.error || saveOrder.error || batchCommit.error || rules.error || categories.error) as any
  const visible = rows
  const groups = new Map<string, CategoryRuleRow[]>()
  const groupKey = (action: string, target: string) => `${action}:${target ? normalizeParameterPath(target).toLocaleLowerCase() : ''}`
  for (const row of visible) { const key = row.mixed ? `mixed:${row.source_path}` : groupKey(row.mode === 'disabled' ? `disabled:${row.action}` : row.action, row.target_path); if (!groups.has(key)) groups.set(key, []); groups.get(key)!.push(row) }
  for (const [key, items] of Array.from(groups)) if (!items.some((row) => `${row.source_path} ${row.target_path} ${row.global_target_path}`.includes(search.trim()))) groups.delete(key)
  const activeGroup = groups.has(selectedGroup) ? selectedGroup : groups.keys().next().value
  const members = activeGroup ? groups.get(activeGroup) || [] : []
  const group = members[0]
  const archived = group?.mode === 'disabled'
  const ranked = members.filter((row) => row.mode !== 'disabled' && row.source_path !== row.target_path && row.action === 'map' && row.priority !== null).sort((a, b) => a.priority! - b.priority!)
  const unranked = members.filter((row) => row.mode === 'disabled' || (row.source_path !== row.target_path && (row.action === 'delete' || row.priority === null)))
  useEffect(() => { setEditedTarget(group?.target_path || '') }, [activeGroup, group?.target_path, rules.data])
  const rank = (ordered: CategoryRuleRow[]) => ordered.forEach((row, index) => edit(row.source_path, {priority: index + 1}))
  const moveRanked = (from: number, to: number) => { if (to >= 0 && to < ranked.length) rank(arrayMove(ranked, from, to)) }
  const describe = (row: CategoryRuleRow) => row.mixed ? '成员规则存在差异' : row.mode === 'disabled' ? `当前${level === 'major' ? '大类' : '小类'}已归档，保留原字段` : row.mode === 'override' ? row.origin === 'migrated' ? '旧自动大类规则拆入小类' : `${level === 'major' ? '大类' : '小类'}专属` : row.inherited_scope ? `继承${row.inherited_scope === 'major' ? '大类' : row.inherited_scope === 'persistent' ? '持久' : '全局'}` : '未配置规则'
  const inherit = (row: CategoryRuleRow) => edit(row.source_path, {mode: 'inherit', target_path: row.inherited_target_path || row.source_path, action: row.inherited_action === 'delete' ? 'delete' : 'map', priority: row.inherited_priority ?? null})
  const archive = () => {
    if (!window.confirm(`归档后，当前组成员在此${level === 'major' ? '大类' : '小类'}中停止映射和自动删除，保留原字段；其他范围不受影响。保存规则后生效，是否继续？`)) return
    members.forEach((row) => edit(row.source_path, {mode: 'disabled', priority: null}))
    setSelectedGroup(groupKey(`disabled:${group.action}`, group.target_path))
    setMessage(`已归档当前${level === 'major' ? '大类' : '小类'}相似组草稿；请保存规则。`)
  }
  const changeGroupAction = (action: 'map' | 'delete') => {
    members.forEach((row) => edit(row.source_path, {action, ...(action === 'delete' ? {priority: null} : {})}))
    setSelectedGroup(groupKey(action, group.target_path))
  }
  const changeTarget = () => {
    const target = normalizeParameterPath(editedTarget)
    const key = groupKey(group.action, target)
    const sourceSet = new Set(members.map((row) => row.source_path))
    const collision = rows.some((row) => !sourceSet.has(row.source_path) && groupKey(row.action, row.target_path) === key)
    if (collision && !window.confirm(`目标已属于“${target}”。继续将合并两个组的全部原路径，并清空普通成员优先级。保存规则后生效，是否确认？`)) return
    setRows((current) => current.map((row) => sourceSet.has(row.source_path)
      ? { ...row, mixed: false, mode: 'override', target_path: target, priority: collision ? null : row.priority }
      : collision && groupKey(row.action, row.target_path) === key ? { ...row, mode: 'override', priority: null } : row))
    setSearch(''); setSelectedGroup(key)
    setMessage(collision ? '已合并原路径至目标组草稿，优先级已清空；请保存规则' : '已更改目标草稿；请保存规则')
  }
  const addRule = () => {
    const source = newSource.trim(), target = newAction === 'delete' ? source : newTarget.trim()
    if (!isCompleteParameterPath(source) || !isCompleteParameterPath(target)) { setMessage('请填写完整路径：一级.二级.参数名'); return }
    if (rows.some((row) => row.source_path === source)) edit(source, {target_path: target, action: newAction, priority: null})
    else setRows((current) => [...current, {source_path: source, target_path: target, global_target_path: '', global_action: '', action: newAction, mode: 'override', priority: null}])
    setSearch(''); setSelectedGroup(groupKey(newAction, target))
    setMessage('已创建或加入规则草稿；请保存规则')
    setNewSource(''); setNewTarget('')
  }
  return <div className="mx-auto max-w-[1600px] p-4 lg:p-6">
    <fieldset disabled={busy} className="space-y-4">
      {batch && batchCommit.isPending ? <p role="status" className="text-sm text-blue-700">正在保存并刷新所选小类…</p> : null}
      {batch && (save.isPending || saveOrder.isPending) ? <p role="status" className="text-sm text-blue-700">正在校验所选成员并生成保存预览…</p> : null}
      {batch && rules.data?.order_mixed ? <details className="rounded border border-amber-200 bg-amber-50 p-3 text-xs text-amber-900"><summary>成员字段顺序存在差异；右侧为字段并集，保存前请逐小类核对</summary>{rules.data.member_orders?.map(item => <p className="mt-2 break-all" key={item.minor}>{item.minor}：{item.paths.join(' → ')}</p>)}</details> : null}
      <div className="flex flex-wrap items-center gap-3">
        <div className="w-full sm:w-80" title={hasUnsavedChanges ? '请先保存或重新加载当前修改' : undefined}>{batch ? <span className="text-sm font-semibold">小组：{batch.name} · 已选 {batch.minors.length} 个小类</span> : <SearchCombobox label={`选择管理${level === 'major' ? '大类' : '小类'}`} value={scopeLabel} query={categorySearch} options={categoryOptions.filter((option) => categorySearch === scopeLabel || option.toLocaleLowerCase().includes(categorySearch.trim().toLocaleLowerCase()))} placeholder={`输入${level === 'major' ? '大类' : '大类或小类'}搜索`} disabled={busy || hasUnsavedChanges} loading={categories.isLoading} error={categories.isError} onQueryChange={setCategorySearch} onSelect={(option) => {const item = scopes.find((item) => (level === 'major' ? item.major : `${item.major} / ${item.minor}`) === option); if (item) {setScopeKey(`${item.major}\u001f${item.minor}`); setCategorySearch(option); save.reset(); saveOrder.reset()}}} />}</div>
        <Button onClick={() => save.mutate()} disabled={!scope || !rulesDirty || (batch && !batch.minors.length)}><Save className="mr-2 h-4 w-4" />保存规则</Button>
        <Button variant="outline" onClick={() => {save.reset(); saveOrder.reset(); if (rules.data) {setRows(rules.data.items); setPaths(rules.data.order?.paths || [])} refresh()}}>重新加载</Button>
        <span className="text-xs text-slate-500">{batch ? '修改仅写入所选成员；保存前逐小类预览差异。' : level === 'major' ? '只显示人工明确保存的大类规则。' : '仅显示当前小类 SKU 实际出现的字段；修改仅影响当前小类。'}</span>
      </div>
      <div className="grid items-start gap-4 lg:grid-cols-[320px_minmax(0,1fr)_360px]">
        <Card className="h-fit lg:sticky lg:top-4">
          <CardHeader className="p-4"><CardTitle className="text-base">相似组</CardTitle><CardDescription>按目标或任意当前成员路径搜索</CardDescription></CardHeader>
          <CardContent className="space-y-3 p-4 pt-0">
            <div className="relative"><Search className="pointer-events-none absolute left-3 top-3 h-4 w-4 text-slate-400" /><Input aria-label={`搜索${level === 'major' ? '大类' : '小类'}规则`} className="pl-9" placeholder="搜索完整路径" value={search} onChange={(event) => setSearch(event.target.value)} /></div>
            <div className="max-h-[62vh] space-y-1 overflow-y-auto pr-1">
              {rules.isLoading ? <p className="p-3 text-sm text-slate-500">正在加载…</p> : null}
              {Array.from(groups).map(([key, items]) => <button key={key} type="button" onClick={() => setSelectedGroup(key)} className={cn('w-full rounded-lg border p-3 text-left transition-colors', activeGroup === key ? 'border-blue-300 bg-blue-50' : 'bg-white hover:bg-slate-50')}>
                <div className="flex items-start gap-2"><span className={cn('shrink-0 rounded px-2 py-0.5 text-xs font-semibold', items[0].mode === 'disabled' ? 'bg-slate-100 text-slate-700' : items[0].action === 'delete' ? 'bg-red-50 text-red-700' : 'bg-blue-50 text-blue-700')}>{items[0].mode === 'disabled' ? '已归档' : items[0].action === 'delete' ? '删除' : '映射'}</span><p className="break-all text-sm font-medium">{items[0].mixed ? '存在差异 · ' + items[0].source_path : items[0].target_path || '未配置目标'}</p></div>
                <p className="mt-1 text-xs text-slate-500">{items.length} 种原路径 {batch ? `· ${Array.from(new Set(items.flatMap(row => row.member_rules?.map(member => member.minor) || []))).length} 个小类` : ''} · {items[0].origin === 'migrated' ? '旧规则拆入' : items[0].origin === 'manual' ? '人工规则' : '继承规则'}</p>
              </button>)}
              {!groups.size && !rules.isLoading ? <p className="rounded-lg border border-dashed p-4 text-center text-sm text-slate-500">没有匹配的相似组</p> : null}
            </div>
          </CardContent>
        </Card>
        <section className="space-y-4" aria-live="polite">
          {group ? <>
            <Card>
              <CardHeader className="p-4"><CardTitle className="flex items-start gap-2 break-all text-lg"><span className={cn('shrink-0 rounded px-2 py-1 text-xs', archived ? 'bg-slate-100 text-slate-700' : group.action === 'delete' ? 'bg-red-50 text-red-700' : 'bg-blue-50 text-blue-700')}>{archived ? '已归档' : group.action === 'delete' ? '删除' : '映射'}</span>{group.mixed ? '存在差异' : group.target_path}</CardTitle><CardDescription>{batch ? '仅修改所选成员的小类规则。' : '只修改当前'}{batch ? '' : level === 'major' ? '大类' : '小类'}；保存后进入共享规则版本。</CardDescription></CardHeader>
              <CardContent className="space-y-3 p-4 pt-0">
                {batch ? <div className="max-h-64 overflow-auto rounded border p-3 text-xs"><p className="mb-2 font-semibold">各小类当前内容{members.some(row => row.mixed) ? ' · 存在差异，请明确选择动作和统一目标' : ''}</p>{members.flatMap(row => (row.member_rules || []).map(member => <p className="break-all border-t py-1" key={`${row.source_path}/${member.minor}`}>{member.minor} · {row.source_path} → {member.mode === 'disabled' ? '停用，保留原字段' : member.action === 'delete' ? '删除' : member.target_path} · {member.mode === 'inherit' ? '继承' : '小类明确规则'} · 优先级 {member.priority ?? '未设置'}</p>))}</div> : null}
                <FieldRuleGroupActions action={group.action} archived={archived} onAction={changeGroupAction} onArchive={archive} />
                <div className={cn('rounded-lg border p-3', group.action === 'delete' ? 'border-red-200 bg-red-50' : 'border-emerald-200 bg-emerald-50')}><p className={cn('text-xs font-semibold', group.action === 'delete' ? 'text-red-800' : 'text-emerald-800')}>{group.action === 'delete' ? '规则代表成员' : '标准成员'}</p><p className="mt-1 break-all text-sm">{group.target_path}</p><p className="mt-2 text-xs text-slate-700">品类：{scopeLabel} · {group.origin === 'migrated' ? '旧规则拆入' : group.origin === 'manual' ? '人工' : '继承'}</p></div>
                <div className="flex flex-col gap-2 sm:flex-row"><Input aria-label="统一目标完整路径" disabled={archived} value={editedTarget} onChange={(event) => setEditedTarget(event.target.value)} /><Button variant="outline" disabled={archived || !isCompleteParameterPath(editedTarget) || members.every((row) => row.target_path === editedTarget.trim())} onClick={changeTarget}><Merge className="mr-2 h-4 w-4" />更改目标</Button><Button variant="outline" onClick={() => members.forEach(inherit)}><Unlink className="mr-2 h-4 w-4" />恢复继承</Button></div>
              </CardContent>
            </Card>
            {!archived && group.action === 'map' ? <Card>
              <CardHeader className="flex-row items-center justify-between space-y-0 p-4"><div><CardTitle className="text-base">已排序区</CardTitle><CardDescription>数字越小优先级越高</CardDescription></div><Button onClick={() => save.mutate()} disabled={!rulesDirty}>保存排序</Button></CardHeader>
              <CardContent className="p-4 pt-0">
                <DndContext sensors={sensors} collisionDetection={closestCenter} onDragEnd={({active, over}) => {if (over && active.id !== over.id) moveRanked(ranked.findIndex((row) => row.source_path === active.id), ranked.findIndex((row) => row.source_path === over.id))}}><SortableContext items={ranked.map((row) => row.source_path)} strategy={verticalListSortingStrategy}><ul className="space-y-2">{ranked.map((row, index) => <SortableMember key={row.source_path} member={{id: row.source_path, source_path: row.source_path, note: describe(row), hit_count: row.hit_count, first_sku: row.first_sku, source_file: row.source_file, first_parameter_value: row.first_parameter_value}} index={index} total={ranked.length} onMove={moveRanked} onUnrank={() => {edit(row.source_path, {priority: null}); rank(ranked.filter((item) => item.source_path !== row.source_path))}} />)}</ul></SortableContext></DndContext>
                {!ranked.length ? <p className="rounded-lg border border-dashed p-5 text-center text-sm text-slate-500">当前没有人工优先级；发生真实碰撞时系统会要求排序</p> : null}
              </CardContent>
            </Card> : null}
            <Card><CardHeader className="p-4"><CardTitle className="text-base">{archived ? '已归档成员' : group.action === 'delete' ? '删除规则成员' : '未排序区'}</CardTitle><CardDescription>{archived ? `当前${level === 'major' ? '大类' : '小类'}保留这些原字段；恢复继承或选择组动作可重新启用` : group.action === 'delete' ? '以下路径精确命中后会自动删除' : '可将成员加入排序区后保存'}</CardDescription></CardHeader><CardContent className="space-y-2 p-4 pt-0">
              {unranked.map((row) => <div key={row.source_path} className="flex flex-wrap items-center gap-2 rounded-lg border bg-white p-3"><div className="min-w-0 flex-1"><p className="break-all text-sm font-medium">{row.source_path}</p><p className="text-xs text-slate-500">{describe(row)}{row.hit_count !== undefined ? ` · 命中 ${row.hit_count} 次` : ''}{row.first_sku ? ` · 首次 SKU ${row.first_sku}` : ''}</p>{row.first_parameter_value ? <p className="mt-1 break-all text-xs text-slate-700">首次参数值：{row.first_parameter_value}</p> : null}{row.source_file ? <p className="mt-1 break-all text-xs text-slate-500" title={row.source_file}>首次电脑路径：{row.source_file}</p> : null}<p className="break-all text-xs text-slate-500">全局：{row.global_action === 'delete' ? '删除 / ' : ''}{row.global_target_path || '未配置'}</p></div>{!archived && group.action === 'map' ? <Button variant="outline" size="sm" onClick={() => rank([...ranked, row])}>加入排序</Button> : null}<Button variant="outline" size="sm" onClick={() => {setLookupPath(row.source_path); setNewSource(row.source_path); setNewTarget(row.target_path); setNewAction('map')}}>更换目标</Button><Button variant="ghost" size="sm" onClick={() => inherit(row)}>恢复继承</Button></div>)}
              {!unranked.length ? <p className="text-sm text-slate-500">没有未排序成员</p> : null}
            </CardContent></Card></> : <Card><CardContent className="p-8 text-center text-sm text-slate-500">请选择一个相似组</CardContent></Card>}
          {message ? <p role="status" className="rounded-lg border border-emerald-200 bg-emerald-50 p-3 text-sm text-emerald-800">{message}</p> : null}
          {error ? <p role="alert" className="rounded-lg border border-red-200 bg-red-50 p-3 text-sm text-red-800">{String(error.response?.data?.detail || error.message)}</p> : null}
        </section>
        <aside className="space-y-4 lg:sticky lg:top-4 lg:h-fit">
          {level === 'category' ? <Card>
            <CardHeader className="flex-row items-start justify-between gap-2 space-y-0 p-4"><div><CardTitle className="text-base">{batch ? '小组字段排序' : '小类字段排序'}</CardTitle><CardDescription>{batch ? '成员有效字段并集；保存时仅写入各小类自己的有效字段。' : '当前小类有效字段；全局字段继承全局排序。'}</CardDescription></div><Button size="sm" variant="outline" onClick={() => setSecondarySortOpen(true)} disabled={!paths.length}>调整二级顺序</Button></CardHeader>
            <CardContent className="space-y-3 p-4 pt-0">
              <DndContext sensors={sensors} collisionDetection={closestCenter} onDragEnd={({active, over}) => {if (!over || !localTargets.has(String(active.id))) return; const from = paths.indexOf(String(active.id)), to = paths.indexOf(String(over.id)); if (from >= 0 && to >= 0 && pathGroup(paths[from]) === pathGroup(paths[to])) setPaths(arrayMove(paths, from, to))}}><SortableContext items={paths} strategy={verticalListSortingStrategy}><ol className="max-h-80 space-y-1 overflow-y-auto">{paths.map((path, index) => <SortableFieldPath key={path} path={path} index={index} disabled={!localTargets.has(path)} />)}</ol></SortableContext></DndContext>
              {!paths.length ? <p className="text-xs text-slate-500">当前小类没有启用的标准字段。</p> : null}
              <Button className="w-full" size="sm" onClick={() => saveOrder.mutate(false)} disabled={!rules.data || rulesDirty || (batch && !batch.minors.length)}><Save className="mr-2 h-4 w-4" />{batch ? '预览并保存所选小类排序' : `保存小类排序 · V${rules.data?.order?.version || 0}`}</Button>
              {rulesDirty ? <p className="text-xs text-slate-500">请先保存规则，再保存字段排序。</p> : null}
              <Button className="w-full" size="sm" variant="outline" onClick={() => {if (window.confirm('恢复继承最新全局顺序？')) saveOrder.mutate(true)}} disabled={!rules.data || rulesDirty || (batch && !batch.minors.length)}>恢复继承全局顺序</Button>
            </CardContent>
          </Card> : null}
          <Card><CardHeader className="p-4"><CardTitle className="flex items-center gap-2 text-base"><Sparkles className="h-4 w-4" />文本相似候选</CardTitle><CardDescription>固定 Top 5，仅供人工判断</CardDescription></CardHeader><CardContent className="space-y-3 p-4 pt-0"><Input aria-label="候选查询原路径" value={lookupPath} onChange={(event) => setLookupPath(event.target.value)} placeholder="一级.二级.参数名" />{suggestions.data?.items.map((item) => <button key={item.group_id} type="button" className="w-full rounded-lg border bg-white p-3 text-left hover:border-blue-300" onClick={() => {setNewSource(lookupPath); setNewTarget(item.target_path); setNewAction(item.action)}}><div className="flex items-start justify-between gap-2"><div><span className={cn('rounded px-2 py-0.5 text-xs font-semibold', item.action === 'delete' ? 'bg-red-50 text-red-700' : 'bg-blue-50 text-blue-700')}>{item.action === 'delete' ? '建议删除' : '建议映射'}</span><p className="mt-1 break-all text-sm font-medium">{item.target_path}</p></div><span className="rounded bg-slate-100 px-2 py-0.5 font-mono text-xs text-slate-800">{item.score}</span></div><p className="mt-1 break-all text-xs text-slate-500">最佳成员：{item.matched_member_path}</p><p className="mt-1 text-xs text-slate-500">一级 {item.levels[0]?.score} · 二级 {item.levels[1]?.score} · 参数名 {item.levels[2]?.score}</p></button>)}</CardContent></Card>
          <Card><CardHeader className="p-4"><CardTitle className="flex items-center gap-2 text-base"><Plus className="h-4 w-4" />自建相似组</CardTitle><CardDescription>先选择组动作，再填写完整三级路径</CardDescription></CardHeader><CardContent className="space-y-3 p-4 pt-0">
            <div className="grid grid-cols-2 gap-2" role="group" aria-label="相似组动作"><Button variant={newAction === 'map' ? 'default' : 'outline'} onClick={() => setNewAction('map')}>映射</Button><Button variant={newAction === 'delete' ? 'destructive' : 'outline'} onClick={() => setNewAction('delete')}>删除</Button></div>
            <div className="space-y-1.5"><label htmlFor="category-new-source" className="text-sm font-medium text-slate-700">原路径</label><Input id="category-new-source" value={newSource} onChange={(event) => {setNewSource(event.target.value); if (!newTarget) setNewTarget(event.target.value)}} placeholder="一级.二级.参数名" /></div>
            {newAction === 'map' ? <div className="space-y-1.5"><label htmlFor="category-new-target" className="text-sm font-medium text-slate-700">统一目标</label><Input id="category-new-target" value={newTarget} onChange={(event) => setNewTarget(event.target.value)} placeholder="一级.二级.参数名" /></div> : null}
            <Button className="w-full" variant={newAction === 'delete' ? 'destructive' : 'default'} disabled={!scope || !newSource.trim() || (newAction === 'map' && !newTarget.trim())} onClick={addRule}><Plus className="mr-2 h-4 w-4" />创建或加入{newAction === 'delete' ? '删除' : '映射'}组</Button><p className="text-xs text-slate-500">加入待保存规则后，点击“保存规则”生效。</p>
          </CardContent></Card>
          <Card><CardHeader className="p-4"><CardTitle className="flex items-center gap-2 text-base"><History className="h-4 w-4" />最近版本</CardTitle><CardDescription>全局与小类规则共用版本记录</CardDescription></CardHeader><CardContent className="max-h-64 space-y-2 overflow-y-auto p-4 pt-0">{versions.data?.items.slice(0, 10).map((version) => <div key={version.version} className="flex items-center justify-between gap-2 border-b py-2 text-sm"><div className="min-w-0"><span className="font-mono">V{version.version}</span><p className="max-w-40 truncate text-xs text-slate-500">{version.action}</p></div><span className="text-xs text-slate-500">{version.version === versions.data.current_version ? '当前版本' : ''}</span></div>)}</CardContent></Card>
        </aside>
      </div>
      {!scope && !categories.isLoading ? <p>当前没有可用的{level === 'major' ? '大类' : '小类'}，请先在任务中确认品类。</p> : null}
    </fieldset>
    <Dialog.Root open={!!batchPreview} onOpenChange={(open) => {if (!open && !batchCommit.isPending) setBatchPreview(null)}}><Dialog.Portal><Dialog.Overlay className="fixed inset-0 z-50 bg-black/40" /><Dialog.Content className="fixed left-1/2 top-1/2 z-50 max-h-[85vh] w-[calc(100%-2rem)] max-w-4xl -translate-x-1/2 -translate-y-1/2 overflow-y-auto rounded-lg border bg-white p-5 shadow-lg"><Dialog.Title className="text-lg font-semibold">小组规则保存预览</Dialog.Title><Dialog.Description className="my-2 text-sm text-slate-600">核对以下各小类变化。确认后一次保存全部所选成员，其他规则保持原样。</Dialog.Description>
      <div className="space-y-3 text-sm">{batchPreview?.result.differences.map((row, index) => <div key={index} className="rounded border p-3"><p className="font-semibold">{row.minor} · {row.source_path}</p><p className="break-all text-slate-600">原：{row.before ? `${row.before.mode === 'disabled' ? '停用' : row.before.mode === 'inherit' ? '继承' : '小类规则'} · ${row.before.action === 'delete' ? '删除' : row.before.target_path} · 优先级 ${row.before.priority ?? '未设置'}` : '未配置'}</p><p className="break-all">新：{row.after.mode === 'disabled' ? '停用，保留原字段' : row.after.mode === 'inherit' ? '恢复继承' : row.after.action === 'delete' ? '删除' : row.after.target_path} · 优先级 {row.after.priority ?? '未设置'}</p></div>)}{batchPreview?.result.order_differences.map(row => <div key={row.minor} className="rounded border p-3"><p className="font-semibold">{row.minor} · 字段顺序</p><p className="break-all text-slate-600">原：{row.before.join(' → ')}</p><p className="break-all">新：{row.after.join(' → ')}</p></div>)}</div>
      {batchCommit.error ? <p role="alert" className="my-2 text-sm text-red-700">{(batchCommit.error as any)?.response?.data?.detail || String(batchCommit.error)}</p> : null}
      <div className="mt-4 flex gap-2"><Button disabled={batchCommit.isPending} onClick={() => batchCommit.mutate()}>{batchCommit.isPending ? '正在保存…' : '确认保存所选小类'}</Button><Button variant="outline" disabled={batchCommit.isPending} onClick={() => setBatchPreview(null)}>取消</Button></div>
    </Dialog.Content></Dialog.Portal></Dialog.Root>
    {level === 'category' ? <Dialog.Root open={secondarySortOpen} onOpenChange={setSecondarySortOpen}><Dialog.Portal><Dialog.Overlay className="fixed inset-0 z-50 bg-black/40" /><Dialog.Content className="fixed left-1/2 top-1/2 z-50 max-h-[85vh] w-[calc(100%-2rem)] max-w-xl -translate-x-1/2 -translate-y-1/2 overflow-y-auto rounded-lg border bg-white shadow-lg"><CardHeader><Dialog.Title className="text-lg font-semibold">调整二级顺序</Dialog.Title><Dialog.Description className="text-sm text-slate-500">整体移动二级区块；保存小类排序后生效。</Dialog.Description></CardHeader><CardContent className="space-y-2">{paths.map((path, index) => (!index || pathGroup(paths[index - 1]) !== pathGroup(path)) ? <div key={pathGroup(path)} className="flex items-center gap-2 rounded-lg border bg-white p-3"><span className="flex-1 text-sm font-medium">{parseParameterPath(path).slice(0, 2).join(' / ')}</span><Button size="sm" variant="ghost" disabled={busy || !index || parseParameterPath(paths[index - 1])[0] !== parseParameterPath(path)[0]} onClick={() => moveGroup(index, -1)}>上移</Button><Button size="sm" variant="ghost" disabled={busy} onClick={() => moveGroup(index, 1)}>下移</Button></div> : null)}<Dialog.Close asChild><Button className="w-full">完成</Button></Dialog.Close></CardContent></Dialog.Content></Dialog.Portal></Dialog.Root> : null}
  </div>
}
