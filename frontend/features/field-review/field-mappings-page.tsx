'use client'

import { Suspense, useEffect, useMemo, useState } from 'react'
import Link from 'next/link'
import { useSearchParams } from 'next/navigation'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  DndContext,
  KeyboardSensor,
  PointerSensor,
  closestCenter,
  useSensor,
  useSensors,
  type DragEndEvent,
} from '@dnd-kit/core'
import {
  SortableContext,
  arrayMove,
  sortableKeyboardCoordinates,
  useSortable,
  verticalListSortingStrategy,
} from '@dnd-kit/sortable'
import { CSS } from '@dnd-kit/utilities'
import {
  ArrowDown, ArrowLeft, ArrowUp, Download, GripVertical, History,
  Loader2, Merge, Plus, Save, Search, Sparkles, Unlink,
} from 'lucide-react'

import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { isCompleteParameterPath, parseParameterPath } from '@/lib/parameter-path'
import {
  commitSimilarityChanges,
  downloadGlobalMappings,
  getGlobalFieldOrder,
  getGlobalFieldOrderDraft,
  suggestGlobalFieldOrder,
  type GlobalFieldOrderDraft,
  getMappingVersions,
  getMappingVersionDiff,
  restoreMappingVersion,
  getSimilarityGroup,
  getSimilarityGroups,
  getSimilaritySuggestions,
  saveGlobalFieldOrder,
  type SimilarityMember,
} from '@/lib/api'
import { cn } from '@/lib/utils'
import { SortableMember, SortableFieldPath as SortableGlobalPath } from '@/features/field-review/field-rule-sortable-items'
import { GroupFieldRulesPanel } from '@/features/field-review/group-field-rules-panel'
import { CategoryFieldRulesPanel } from '@/features/field-review/category-field-rules-panel'
import { FieldRuleGroupActions } from '@/features/field-review/field-rule-group-actions'
import { FieldEvidencePanel } from '@/features/field-review/field-evidence-panel'
import { GlobalAiReviewPanel } from '@/features/field-review/global-ai-review-panel'


function FieldMappingsPageContent() {
  const queryClient = useQueryClient()
  const searchParams = useSearchParams()
  const requestedScope = searchParams.get('scope')
  const [workbenchScope, setWorkbenchScope] = useState<'global' | 'persistent' | 'major' | 'category' | 'group' | 'ai'>(requestedScope === 'group' ? 'group' : requestedScope === 'persistent' ? 'persistent' : requestedScope === 'major' ? 'major' : requestedScope === 'category' ? 'category' : requestedScope === 'ai' ? 'ai' : 'global')
  const [query, setQuery] = useState('')
  const [selectedId, setSelectedId] = useState('')
  const [requestedGroupId, setRequestedGroupId] = useState<string | null>(null)
  const [reviewSourcePath, setReviewSourcePath] = useState('')
  const [rankedIds, setRankedIds] = useState<string[]>([])
  const [lookupPath, setLookupPath] = useState('')
  const [evidencePath, setEvidencePath] = useState('')
  const [evidenceMajor, setEvidenceMajor] = useState(searchParams.get('major') || '')
  const [evidenceMinor, setEvidenceMinor] = useState(searchParams.get('minor') || '')
  const [newTarget, setNewTarget] = useState('')
  const [newSource, setNewSource] = useState('')
  const [newAction, setNewAction] = useState<'map' | 'delete'>('map')
  const [newDeleteReason, setNewDeleteReason] = useState('')
  const [editedTarget, setEditedTarget] = useState('')
  const [removedSourcePath, setRemovedSourcePath] = useState('')
  const [reassigningMember, setReassigningMember] = useState<SimilarityMember | null>(null)
  const [message, setMessage] = useState('')
  const [error, setError] = useState('')
  const requestedReturnPath = searchParams.get('returnTo') || ''
  const returnPath = /^\/run\/[^/]+\/mapping-review$/.test(requestedReturnPath)
    || /^\/product-detail-generator(?:\?taskId=[0-9a-f-]{36})?$/.test(requestedReturnPath)
    ? requestedReturnPath : '/'

  const groupsQuery = useQuery({
    queryKey: ['similarity-groups', query, workbenchScope],
    enabled: workbenchScope === 'global' || workbenchScope === 'persistent',
    queryFn: () => getSimilarityGroups({ query, page_size: 100, ...(workbenchScope === 'global' || workbenchScope === 'persistent' ? { is_persistent: workbenchScope === 'persistent' } : {}) }),
  })
  const detailQuery = useQuery({
    queryKey: ['similarity-group', selectedId],
    queryFn: () => getSimilarityGroup(selectedId),
    enabled: Boolean(selectedId) && (workbenchScope === 'global' || workbenchScope === 'persistent'),
  })
  const versionsQuery = useQuery({ queryKey: ['mapping-versions'], queryFn: getMappingVersions })
  const suggestionsQuery = useQuery({
    queryKey: ['mapping-suggestions', lookupPath, selectedId],
    queryFn: () => getSimilaritySuggestions(lookupPath, selectedId),
    enabled: isCompleteParameterPath(lookupPath),
  })

  useEffect(() => {
    const groupId = searchParams.get('group') || ''
    const sourcePath = searchParams.get('source') || ''
    setEvidenceMajor(searchParams.get('major') || '')
    setEvidenceMinor(searchParams.get('minor') || '')
    setRequestedGroupId(groupId)
    if (groupId) setSelectedId(groupId)
    if (sourcePath) {
      setQuery(sourcePath)
      setLookupPath(sourcePath)
      setReviewSourcePath(searchParams.get('returnTo') ? sourcePath : '')
      setNewSource(sourcePath)
      setEvidencePath(sourcePath)
    }
  }, [searchParams])

  useEffect(() => {
    if ((workbenchScope === 'global' || workbenchScope === 'persistent') && requestedGroupId !== null && !selectedId && groupsQuery.data?.items.length) {
      setSelectedId(groupsQuery.data.items[0].id)
    }
  }, [groupsQuery.data, requestedGroupId, selectedId, workbenchScope])
  useEffect(() => {
    if (selectedId && detailQuery.data?.id === selectedId && (workbenchScope === 'global' || workbenchScope === 'persistent')) {
      const groupScope = detailQuery.data.is_persistent ? 'persistent' : 'global'
      if (groupScope !== workbenchScope) setWorkbenchScope(groupScope)
    }
  }, [detailQuery.data, selectedId, workbenchScope])
  useEffect(() => {
    const ranked = (detailQuery.data?.members || [])
      .filter((member) => !member.is_canonical && member.priority !== null)
      .sort((a, b) => (a.priority || 0) - (b.priority || 0))
      .map((member) => member.id)
    setRankedIds(ranked)
    setEditedTarget(detailQuery.data?.target_path || '')
  }, [detailQuery.data])

  const membersById = useMemo(() => new Map((detailQuery.data?.members || []).map((member) => [member.id, member])), [detailQuery.data])
  const ranked = rankedIds.map((id) => membersById.get(id)).filter(Boolean) as SimilarityMember[]
  const unranked = (detailQuery.data?.members || []).filter((member) => !member.is_canonical && !rankedIds.includes(member.id))
  const canonical = detailQuery.data?.members.find((member) => member.is_canonical)
  const sensors = useSensors(
    useSensor(PointerSensor, { activationConstraint: { distance: 6 } }),
    useSensor(KeyboardSensor, { coordinateGetter: sortableKeyboardCoordinates }),
  )

  const refresh = async () => {
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: ['similarity-groups'] }),
      queryClient.invalidateQueries({ queryKey: ['similarity-group'] }),
      queryClient.invalidateQueries({ queryKey: ['mapping-versions'] }),
      queryClient.invalidateQueries({ queryKey: ['field-inspection-inventory'] }),
      queryClient.invalidateQueries({ queryKey: ['field-inspection-detail'] }),
      queryClient.invalidateQueries({ queryKey: ['field-inspection-suggestions'] }),
    ])
  }
  const commitMutation = useMutation({
    mutationFn: (changes: Array<Record<string, unknown>>) => commitSimilarityChanges(
      detailQuery.data?.version || versionsQuery.data?.current_version || groupsQuery.data?.version || 0,
      changes,
    ),
    onSuccess: async () => { setError(''); setMessage('全局映射已保存为新版本'); await refresh() },
    onError: (caught: any) => { setMessage(''); setError(caught.response?.data?.detail || String(caught)) },
  })
  const archiveMemberMutation = useMutation({
    mutationFn: (member: SimilarityMember) => {
      if (!detailQuery.data) throw new Error('当前相似组已失效，请刷新后重试')
      return commitSimilarityChanges(detailQuery.data.version, [{ operation: 'archive_member', member_id: member.id }])
    },
    onSuccess: async (result, member) => {
      setError('')
      setRemovedSourcePath(member.source_path)
      setReassigningMember(null)
      setLookupPath(member.source_path)
      setNewSource(member.source_path)
      setNewTarget((current) => current || member.source_path)
      setMessage(`已移出“${member.source_path}”（V${result.version}），现在可创建自己的相似组或查看推荐。`)
      await refresh()
    },
    onError: (caught: any) => {
      setMessage('')
      setError(caught.response?.data?.detail || String(caught))
    },
  })
  const createGroupMutation = useMutation({
    mutationFn: async ({
      source,
      target,
      action,
      deleteReason,
      memberId,
    }: {
      source: string
      target: string
      action: 'map' | 'delete'
      deleteReason: string
      memberId?: string
    }) => {
      if (memberId) {
        if (!detailQuery.data) throw new Error('当前相似组已失效，请刷新后重试')
        const result = await commitSimilarityChanges(detailQuery.data.version, [{
          operation: 'reassign_member',
          member_id: memberId,
          target_path: target,
          action,
          is_persistent: workbenchScope === 'persistent',
          delete_reason: action === 'delete' ? deleteReason : '',
        }])
        const activeResult = await getSimilarityGroups({ query: target, status: 'active', page_size: 200 })
        const targetGroup = activeResult.items.find((item) =>
          item.target_path.toLocaleLowerCase() === target.toLocaleLowerCase(),
        )
        return { groupId: targetGroup?.id || '', version: result.version, outcome: 'reassigned' as const }
      }
      const [activeResult, archivedResult] = await Promise.all([
        getSimilarityGroups({ query: target, status: 'active', page_size: 200 }),
        getSimilarityGroups({ query: target, status: 'archived', page_size: 200 }),
      ])
      const sameTarget = (candidate: string) => candidate.toLocaleLowerCase() === target.toLocaleLowerCase()
      const activeGroup = activeResult.items.find((item) => sameTarget(item.target_path))
      if (activeGroup) {
        if (activeGroup.is_persistent !== (workbenchScope === 'persistent')) throw new Error('统一目标属于另一规则范围，请切换对应页签操作')
        if (activeGroup.action !== action) {
          throw new Error(`统一目标当前是${activeGroup.action === 'delete' ? '删除' : '映射'}组，请先在组详情中切换动作后再添加成员`)
        }
        if (sameTarget(source)) {
          return { groupId: activeGroup.id, version: activeResult.version, outcome: 'exists' as const }
        }
        const result = await commitSimilarityChanges(activeResult.version, [{
          operation: 'add_member', group_id: activeGroup.id, source_path: source,
        }])
        return { groupId: activeGroup.id, version: result.version, outcome: 'added' as const }
      }

      const archivedGroup = archivedResult.items.find((item) => sameTarget(item.target_path))
      if (archivedGroup) {
        if (archivedGroup.is_persistent !== (workbenchScope === 'persistent')) throw new Error('已归档的统一目标属于另一规则范围，请切换对应页签恢复')
        const actionChange = archivedGroup.action !== action
          ? `，并从“${archivedGroup.action === 'delete' ? '删除' : '映射'}”切换为“${action === 'delete' ? '删除' : '映射'}”`
          : ''
        const confirmed = window.confirm(
          `统一目标“${target}”已归档。恢复后，原有成员会重新参与运行时规则${actionChange}。是否恢复并继续？`,
        )
        if (!confirmed) return null
        const changes: Array<Record<string, unknown>> = [
          { operation: 'restore_group', group_id: archivedGroup.id },
        ]
        if (archivedGroup.action !== action) {
          changes.push({
            operation: 'set_group_action',
            group_id: archivedGroup.id,
            action,
            delete_reason: action === 'delete' ? deleteReason : '',
          })
        }
        if (!sameTarget(source)) {
          changes.push({ operation: 'add_member', group_id: archivedGroup.id, source_path: source })
        }
        const result = await commitSimilarityChanges(archivedResult.version, changes)
        return { groupId: archivedGroup.id, version: result.version, outcome: 'restored' as const }
      }

      const result = await commitSimilarityChanges(activeResult.version, [{
        operation: 'create_group',
        target_path: target,
        action,
        is_persistent: workbenchScope === 'persistent',
        delete_reason: action === 'delete' ? deleteReason : '',
        members: sameTarget(source) ? [] : [{ source_path: source }],
      }])
      return { groupId: '', version: result.version, outcome: 'created' as const }
    },
    onSuccess: async (result) => {
      if (!result) return
      setError('')
      if (result.groupId) setSelectedId(result.groupId)
      setNewSource('')
      setNewTarget('')
      setNewDeleteReason('')
      setReassigningMember(null)
      const messages = {
        exists: `统一目标已存在，无需重复添加（V${result.version}）`,
        added: `已加入现有相似组（V${result.version}）`,
        restored: `已恢复归档相似组并保存（V${result.version}）`,
        created: `已创建相似组（V${result.version}）`,
        reassigned: `已原子更换成员目标（V${result.version}）`,
      }
      setMessage(messages[result.outcome])
      await refresh()
    },
    onError: (caught: any) => {
      setMessage('')
      setError(caught.response?.data?.detail || caught.message || String(caught))
    },
  })
  const restoreMutation = useMutation({
    mutationFn: async (version: number) => {
      const diff = await getMappingVersionDiff(version)
      const count = Object.values(diff.group).reduce((sum, value) => sum + value, 0) + Object.values(diff.member).reduce((sum, value) => sum + value, 0) + Object.values(diff.category_rule || {}).reduce((sum, value) => sum + value, 0)
      if (!window.confirm(`将创建一个新版本并恢复到 V${version} 的全局及小类映射状态，共涉及 ${count} 项变化。是否继续？`)) return null
      return restoreMappingVersion(version, diff.current_version)
    },
    onSuccess: async (result) => { if (result) { setMessage(`已创建恢复版本 V${result.version}`); await refresh() } },
    onError: (caught: any) => setError(caught.response?.data?.detail || String(caught)),
  })
  const targetMutation = useMutation({
    mutationFn: async (targetPath: string) => {
      if (!selectedId || !detailQuery.data) throw new Error('请先选择相似组')
      const matches = await getSimilarityGroups({ query: targetPath, page_size: 200 })
      const collision = matches.items.find((item) =>
        item.id !== selectedId && item.target_path.toLocaleLowerCase() === targetPath.toLocaleLowerCase(),
      )
      if (collision) {
        const confirmed = window.confirm(
          `目标已属于“${collision.target_path}”。继续将合并两个组，并清空全部普通成员优先级。是否确认？`,
        )
        if (!confirmed) return null
        const result = await commitSimilarityChanges(detailQuery.data.version, [{
          operation: 'merge_groups', source_group_id: selectedId, target_group_id: collision.id,
        }])
        return { ...result, selectedGroupId: collision.id }
      }
      const result = await commitSimilarityChanges(detailQuery.data.version, [{
        operation: 'change_target', group_id: selectedId, target_path: targetPath,
      }])
      return { ...result, selectedGroupId: selectedId }
    },
    onSuccess: async (result) => {
      if (!result) return
      setSelectedId(result.selectedGroupId)
      setMessage(`统一目标已保存为 V${result.version}`)
      await refresh()
    },
    onError: (caught: any) => setError(caught.response?.data?.detail || String(caught)),
  })

  const savePriorities = () => {
    if (!selectedId) return
    const priorities: Record<string, number | null> = {}
    rankedIds.forEach((id, index) => { priorities[id] = index + 1 })
    unranked.forEach((member) => { priorities[member.id] = null })
    commitMutation.mutate([{ operation: 'set_priorities', group_id: selectedId, priorities }])
  }
  const moveRanked = (from: number, to: number) => {
    if (to < 0 || to >= rankedIds.length) return
    setRankedIds(arrayMove(rankedIds, from, to))
  }
  const onDragEnd = (event: DragEndEvent) => {
    if (!event.over || event.active.id === event.over.id) return
    const from = rankedIds.indexOf(String(event.active.id))
    const to = rankedIds.indexOf(String(event.over.id))
    if (from >= 0 && to >= 0) setRankedIds(arrayMove(rankedIds, from, to))
  }
  const createGroup = () => {
    const source = newSource.trim()
    const target = newAction === 'delete' ? source : (newTarget.trim() || source)
    if (!target || !source) { setError('请填写完整三级原路径和统一目标'); return }
    setError('')
    createGroupMutation.mutate({
      source,
      target,
      action: newAction,
      deleteReason: newDeleteReason.trim(),
      memberId: reassigningMember?.id,
    })
  }
  const beginReassign = (member: SimilarityMember) => {
    setReassigningMember(member)
    setRemovedSourcePath('')
    setLookupPath(member.source_path)
    setNewSource(member.source_path)
    setNewTarget(detailQuery.data?.target_path || member.source_path)
    setNewAction(detailQuery.data?.action || 'map')
    setMessage('')
    setError('')
  }
  const removeAndRecommend = (member: SimilarityMember) => {
    if (!window.confirm(`移出后，“${member.source_path}”将立即不再属于当前相似组，并可用于自建或加入其他组。是否继续？`)) return
    archiveMemberMutation.mutate(member)
  }
  const chooseSuggestion = (groupId: string) => {
    setSelectedId(groupId)
    const suggestion = suggestionsQuery.data?.items.find((item) => item.group_id === groupId)
    if (suggestion && newSource.trim()) {
      setNewTarget(suggestion.target_path)
      setNewAction(suggestion.action)
    }
  }
  const returnsToProductDetail = returnPath.startsWith('/product-detail-generator')
  const returnLabel = returnsToProductDetail ? '返回参数图生成' : '返回当前审核'

  return (
    <main className="min-h-dvh bg-slate-50 text-slate-950">
      <header className="border-b bg-white">
        <div className="mx-auto flex max-w-[1600px] items-center justify-between gap-4 px-4 py-4 lg:px-6">
          <div className="flex items-center gap-3">
            <Button asChild variant="ghost" size={returnPath === '/' ? 'icon' : 'default'}>{returnsToProductDetail ? <a href={returnPath} aria-label={returnLabel}><ArrowLeft className="mr-2 h-4 w-4" />{returnLabel}</a> : <Link href={returnPath} aria-label={returnPath === '/' ? '返回任务首页' : returnLabel}><ArrowLeft className={cn('h-4 w-4', returnPath !== '/' && 'mr-2')} />{returnPath !== '/' ? returnLabel : null}</Link>}</Button>
            <div><h1 className="text-xl font-bold">字段规则工作台</h1><p className="text-sm text-slate-500">相似组动作：映射或删除</p></div>
          </div>
          <div className="flex items-center gap-2 text-sm text-slate-600">
            <span className="rounded-full bg-blue-50 px-3 py-1 font-mono text-blue-800">V{versionsQuery.data?.current_version || groupsQuery.data?.version || 0}</span>
            <Button variant="outline" onClick={() => downloadGlobalMappings()}><Download className="mr-2 h-4 w-4" />导出仅全局 V5</Button>
          </div>
        </div>
      </header>

      <nav aria-label="规则管理范围" className="mx-auto flex max-w-[1600px] flex-wrap gap-2 px-4 pt-4"><Button variant={workbenchScope === 'persistent' ? 'default' : 'outline'} onClick={() => { setSelectedId(''); setWorkbenchScope('persistent') }}>持久规则</Button><Button variant={workbenchScope === 'global' ? 'default' : 'outline'} onClick={() => { setSelectedId(''); setWorkbenchScope('global') }}>全局规则</Button><Button variant={workbenchScope === 'major' ? 'default' : 'outline'} onClick={() => setWorkbenchScope('major')}>大类规则</Button><Button variant={workbenchScope === 'group' ? 'default' : 'outline'} onClick={() => {setSelectedId(''); setWorkbenchScope('group')}}>小组规则</Button><Button variant={workbenchScope === 'category' ? 'default' : 'outline'} onClick={() => setWorkbenchScope('category')}>小类规则与排序</Button><Button variant={workbenchScope === 'ai' ? 'default' : 'outline'} onClick={() => setWorkbenchScope('ai')}>AI 全局巡检</Button></nav>
      <FieldEvidencePanel sourcePath={evidencePath} initialMajor={evidenceMajor} initialMinor={evidenceMinor} onSourceSelect={(source) => {setEvidencePath(source); setLookupPath(source)}} onOpenGroup={(groupId) => {setWorkbenchScope('global'); setSelectedId(groupId)}} />
      <div hidden={workbenchScope !== 'ai'}><GlobalAiReviewPanel active={workbenchScope === 'ai'} currentVersion={versionsQuery.data?.current_version || groupsQuery.data?.version || 0} onInspect={(path, major, minor) => {setEvidencePath(path); setEvidenceMajor(major || ''); setEvidenceMinor(minor || ''); document.getElementById('field-evidence')?.scrollIntoView({behavior: 'smooth'})}} onOpenGroup={(groupId) => {setWorkbenchScope('global'); setSelectedId(groupId)}} /></div>
      {workbenchScope === 'global' || workbenchScope === 'persistent' ? (
      <div className="mx-auto grid max-w-[1600px] gap-4 p-4 lg:grid-cols-[320px_minmax(0,1fr)_360px] lg:p-6">
        <Card className="h-fit lg:sticky lg:top-4">
          <CardHeader className="p-4"><CardTitle className="text-base">相似组</CardTitle><CardDescription>按目标或任意当前成员路径搜索</CardDescription></CardHeader>
          <CardContent className="space-y-3 p-4 pt-0">
            <div className="relative"><Search className="pointer-events-none absolute left-3 top-3 h-4 w-4 text-slate-400" /><Input value={query} onChange={(event) => setQuery(event.target.value)} className="pl-9" placeholder="搜索完整路径" /></div>
            <div className="max-h-[62vh] space-y-1 overflow-y-auto pr-1">
              {groupsQuery.isLoading ? <p className="p-3 text-sm text-slate-500">正在加载…</p> : null}
              {groupsQuery.data?.items.map((group) => (
                <button key={group.id} type="button" onClick={() => setSelectedId(group.id)} className={cn('w-full rounded-lg border p-3 text-left transition-colors', selectedId === group.id ? 'border-blue-300 bg-blue-50' : 'bg-white hover:bg-slate-50')}>
                  <div className="flex items-start gap-2"><span className={cn('shrink-0 rounded px-2 py-0.5 text-xs font-semibold', group.action === 'delete' ? 'bg-red-50 text-red-700' : 'bg-blue-50 text-blue-700')}>{group.action === 'delete' ? '删除' : '映射'}</span>{group.is_persistent ? <span className="shrink-0 rounded bg-emerald-50 px-2 py-0.5 text-xs font-semibold text-emerald-700">持久</span> : null}{group.is_locked ? <span className="shrink-0 rounded bg-amber-50 px-2 py-0.5 text-xs font-semibold text-amber-800">人工固定</span> : null}<p className="break-all text-sm font-medium">{group.target_path}</p></div>
                  <p className="mt-1 text-xs text-slate-500">{group.member_count} 种原路径（含标准路径）{group.action === 'map' ? ` · ${group.ranked_count} 个已排序` : ''}</p>
                </button>
              ))}
              {!groupsQuery.isLoading && !groupsQuery.data?.items.length ? <p className="rounded-lg border border-dashed p-4 text-center text-sm text-slate-500">没有匹配的相似组</p> : null}
            </div>
          </CardContent>
        </Card>

        <section className="space-y-4" aria-live="polite">
          {reviewSourcePath ? <div className="rounded-lg border border-blue-200 bg-blue-50 p-4 text-sm text-blue-950"><p className="font-semibold">正在重新设置映射</p><p className="mt-1 break-all">{reviewSourcePath}</p><p className="mt-2 text-xs leading-5 text-blue-800">请在当前组中找到该原路径，点击“移出并推荐”，再选择推荐组或自建相似组。完成后返回来源页面；参数图生成页会自动重新预检。</p></div> : null}
          {detailQuery.isLoading ? <Card><CardContent className="flex items-center gap-2 p-6 text-sm text-slate-500"><Loader2 className="h-4 w-4 animate-spin" />加载组详情</CardContent></Card> : null}
          {detailQuery.data ? (
            <>
              <Card>
                <CardHeader className="p-4"><CardTitle className="flex items-start gap-2 break-all text-lg"><span className={cn('shrink-0 rounded px-2 py-1 text-xs', detailQuery.data.action === 'delete' ? 'bg-red-50 text-red-700' : 'bg-blue-50 text-blue-700')}>{detailQuery.data.action === 'delete' ? '删除' : '映射'}</span>{detailQuery.data.target_path}</CardTitle><CardDescription>{detailQuery.data.action === 'delete' ? `精确命中成员后自动删除并记录审计${detailQuery.data.delete_reason ? ` · ${detailQuery.data.delete_reason}` : ''}` : '修改目标发生撞组时会先展示合并确认；合并将清空普通成员优先级'}</CardDescription></CardHeader>
                <CardContent className="space-y-3 p-4 pt-0">
                  <label className="flex items-start gap-2 rounded-lg border bg-slate-50 p-3 text-sm"><input type="checkbox" className="mt-0.5 h-4 w-4" checked={detailQuery.data.is_persistent} disabled={detailQuery.data.is_locked} onChange={(event) => { const checked = event.target.checked; if (window.confirm(checked ? '设为持久字段后，组内全部原路径可由任务的持久继承开关应用。确认继续？' : '取消持久后，组内全部原路径将改为普通全局规则。确认继续？')) commitMutation.mutate([{operation: 'set_group_persistent', group_id: selectedId, is_persistent: checked}]) }} /><span><span className="font-medium">持久字段</span><span className="block text-xs text-slate-500">适用于所有大类、小类，例如名称、型号；标记作用于整个相似组。</span></span></label>
                  <label className="flex items-start gap-2 rounded-lg border border-amber-200 bg-amber-50 p-3 text-sm"><input type="checkbox" className="mt-0.5 h-4 w-4" checked={detailQuery.data.is_locked} disabled={commitMutation.isPending} onChange={(event) => { const locked = event.target.checked; if (window.confirm(locked ? '固定后，目标、成员范围及分类例外须单独解除固定才能修改。确认固定？' : '解除后可修改该规则的目标和适用范围。此次仅解除固定，不修改规则。确认继续？')) commitMutation.mutate([{operation: 'set_group_locked', group_id: selectedId, is_locked: locked}]) }} /><span><span className="font-medium">人工固定目标与范围</span><span className="block text-xs text-amber-900">长期固定的规则需单独解除固定，再修改映射。</span></span></label>
                  <FieldRuleGroupActions action={detailQuery.data.action} disabled={detailQuery.data.is_locked} onAction={(action) => { if (detailQuery.data?.action !== action && window.confirm(action === 'map' ? '切换为映射后，成员将映射到当前代表路径。是否继续？' : '切换为删除后，所有成员精确命中时会自动删除，并清空已有优先级。是否继续？')) commitMutation.mutate([{ operation: 'set_group_action', group_id: selectedId, action }]) }} onArchive={() => { if (window.confirm(`归档该相似组后，所有成员将停止运行时${detailQuery.data.action === 'delete' ? '自动删除' : '映射'}。是否继续？`)) commitMutation.mutate([{ operation: 'archive_group', group_id: selectedId }]) }} />
                  <div className={cn('rounded-lg border p-3', detailQuery.data.action === 'delete' ? 'border-red-200 bg-red-50' : 'border-emerald-200 bg-emerald-50')}><p className={cn('text-xs font-semibold', detailQuery.data.action === 'delete' ? 'text-red-800' : 'text-emerald-800')}>{detailQuery.data.action === 'delete' ? '规则代表成员' : '标准成员'}</p><p className="mt-1 break-all text-sm">{canonical?.source_path}</p>{canonical?.first_category ? <p className="mt-2 text-xs text-slate-700">品类：{canonical.first_category}</p> : null}{detailQuery.data.canonical_sample?.first_parameter_value ? <p className="mt-2 break-all rounded bg-white/70 px-2 py-1 text-xs text-slate-700">当前展示样例：{detailQuery.data.canonical_sample.first_parameter_value}</p> : null}{canonical?.source_file ? <p className="mt-2 break-all rounded bg-white/70 px-2 py-1 font-mono text-xs leading-5 text-slate-700" title={canonical.source_file}>首次图片/电脑地址：{canonical.source_file}</p> : null}</div>
                  <div className="flex flex-col gap-2 sm:flex-row"><Input value={editedTarget} disabled={detailQuery.data.is_locked} onChange={(event) => setEditedTarget(event.target.value)} aria-label={detailQuery.data.action === 'delete' ? '规则代表完整路径' : '统一目标完整路径'} /><Button variant="outline" disabled={detailQuery.data.is_locked || targetMutation.isPending || editedTarget === detailQuery.data.target_path} onClick={() => targetMutation.mutate(editedTarget.trim())}>{targetMutation.isPending ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <Merge className="mr-2 h-4 w-4" />}{detailQuery.data.action === 'delete' ? '更改代表路径' : '更改目标'}</Button></div>
                </CardContent>
              </Card>

              {detailQuery.data.action === 'map' ? <Card>
                <CardHeader className="flex-row items-center justify-between space-y-0 p-4"><div><CardTitle className="text-base">已排序区</CardTitle><CardDescription>数字越小优先级越高</CardDescription></div><Button onClick={savePriorities} disabled={commitMutation.isPending}>保存排序</Button></CardHeader>
                <CardContent className="p-4 pt-0">
                  <DndContext sensors={sensors} collisionDetection={closestCenter} onDragEnd={onDragEnd}>
                    <SortableContext items={rankedIds} strategy={verticalListSortingStrategy}>
                      <ul className="space-y-2">
                        {ranked.map((member, index) => <SortableMember key={member.id} member={member} index={index} total={ranked.length} onMove={moveRanked} onUnrank={() => setRankedIds((current) => current.filter((id) => id !== member.id))} />)}
                      </ul>
                    </SortableContext>
                  </DndContext>
                  {!ranked.length ? <p className="rounded-lg border border-dashed p-5 text-center text-sm text-slate-500">当前没有人工优先级；发生真实碰撞时系统会要求排序</p> : null}
                </CardContent>
              </Card> : null}

              <Card>
                <CardHeader className="p-4"><CardTitle className="text-base">{detailQuery.data.action === 'delete' ? '删除规则成员' : '未排序区'}</CardTitle><CardDescription>{detailQuery.data.action === 'delete' ? '以下路径精确命中后会自动删除；相似路径不会自动删除' : '可将成员加入排序区后保存'}</CardDescription></CardHeader>
                <CardContent className="space-y-2 p-4 pt-0">
                  {unranked.map((member) => (
                    <div key={member.id} className="flex items-center gap-2 rounded-lg border bg-white p-3"><div className="min-w-0 flex-1"><p className="break-all text-sm font-medium">{member.source_path}</p><p className="text-xs text-slate-500">命中 {member.hit_count} 次{member.first_category ? ` · 品类 ${member.first_category}` : ''}{member.first_sku ? ` · 首次 SKU ${member.first_sku}` : ''}</p>{member.first_parameter_value ? <p className="mt-1 break-all text-xs text-slate-700">首次参数值：{member.first_parameter_value}</p> : null}{member.source_file ? <p className="mt-1 break-all text-xs text-slate-500" title={member.source_file}>首次电脑路径：{member.source_file}</p> : null}</div><Button variant="outline" size="sm" onClick={() => {setEvidencePath(member.source_path); document.getElementById('field-evidence')?.scrollIntoView({behavior: 'smooth'})}}>查证据</Button>{detailQuery.data.action === 'map' ? <Button variant="outline" size="sm" onClick={() => setRankedIds((current) => [...current, member.id])}>加入排序</Button> : null}<Button variant="outline" size="sm" disabled={detailQuery.data.is_locked} onClick={() => beginReassign(member)}>更换目标</Button><Button variant="ghost" size="sm" disabled={detailQuery.data.is_locked || archiveMemberMutation.isPending} onClick={() => removeAndRecommend(member)}>移出并推荐</Button></div>
                  ))}
                  {!unranked.length ? <p className="text-sm text-slate-500">没有未排序成员</p> : null}
                </CardContent>
              </Card>
            </>
          ) : <Card><CardContent className="p-8 text-center text-sm text-slate-500">请选择一个相似组</CardContent></Card>}
          {message ? <p className="rounded-lg border border-emerald-200 bg-emerald-50 p-3 text-sm text-emerald-800">{message}</p> : null}
          {error ? <p role="alert" className="rounded-lg border border-red-200 bg-red-50 p-3 text-sm text-red-800">{error}</p> : null}
        </section>

        <aside className="space-y-4 lg:sticky lg:top-4 lg:h-fit">
          <GlobalFieldOrderPanel />
          <Card>
            <CardHeader className="p-4"><CardTitle className="flex items-center gap-2 text-base"><Sparkles className="h-4 w-4" />文本相似候选</CardTitle><CardDescription>固定 Top 5，仅供人工判断</CardDescription></CardHeader>
            <CardContent className="space-y-3 p-4 pt-0">
              <Input value={lookupPath} onChange={(event) => setLookupPath(event.target.value)} placeholder="一级.二级.参数名" />
              {removedSourcePath ? <p className="rounded-lg border border-blue-200 bg-blue-50 p-2 text-xs text-blue-800">“{removedSourcePath}”已移出当前组，不再是活跃成员；可在下方自建相似组，或点击推荐组查看详情。</p> : null}
              {reassigningMember ? <p className="rounded-lg border border-emerald-200 bg-emerald-50 p-2 text-xs text-emerald-800">正在为“{reassigningMember.source_path}”更换目标；保存前旧映射继续有效。</p> : null}
              {suggestionsQuery.data?.items.map((item) => (
                <button key={item.group_id} type="button" onClick={() => chooseSuggestion(item.group_id)} className={cn('w-full rounded-lg border bg-white p-3 text-left hover:border-blue-300', item.action === 'delete' && 'border-red-200 hover:border-red-400')}>
                  <div className="flex items-start justify-between gap-2"><div><span className={cn('rounded px-2 py-0.5 text-xs font-semibold', item.action === 'delete' ? 'bg-red-50 text-red-700' : 'bg-blue-50 text-blue-700')}>{item.action === 'delete' ? '建议删除' : '建议映射'}</span><p className="mt-1 break-all text-sm font-medium">{item.target_path}</p></div><span className="rounded bg-slate-100 px-2 py-0.5 font-mono text-xs text-slate-800">{item.score}</span></div>
                  <p className="mt-1 break-all text-xs text-slate-500">最佳成员：{item.matched_member_path}</p>
                  <p className="mt-1 text-xs text-slate-500">一级 {item.levels[0]?.score} · 二级 {item.levels[1]?.score} · 参数名 {item.levels[2]?.score}</p>
                </button>
              ))}
            </CardContent>
          </Card>

          <Card>
            <CardHeader className="p-4"><CardTitle className="flex items-center gap-2 text-base"><Plus className="h-4 w-4" />自建相似组</CardTitle><CardDescription>先选择组动作，再填写完整三级路径</CardDescription></CardHeader>
            <CardContent className="space-y-3 p-4 pt-0">
              <div className="grid grid-cols-2 gap-2" role="group" aria-label="相似组动作"><Button type="button" variant={newAction === 'map' ? 'default' : 'outline'} onClick={() => setNewAction('map')}>映射</Button><Button type="button" variant={newAction === 'delete' ? 'destructive' : 'outline'} onClick={() => setNewAction('delete')}>删除</Button></div>
              <div className="space-y-1.5"><label htmlFor="new-source-path" className="text-sm font-medium text-slate-700">原路径</label><Input id="new-source-path" value={newSource} disabled={Boolean(reassigningMember)} onChange={(event) => { setNewSource(event.target.value); if (!newTarget) setNewTarget(event.target.value) }} placeholder="一级.二级.参数名" /></div>
              {newAction === 'map' ? <div className="space-y-1.5"><label htmlFor="new-target-path" className="text-sm font-medium text-slate-700">统一目标</label><Input id="new-target-path" value={newTarget} onChange={(event) => setNewTarget(event.target.value)} placeholder="一级.二级.参数名" /><p className="text-xs leading-5 text-slate-500">目标已存在时加入原组；目标已归档时会先征求确认。</p></div> : <div className="space-y-1.5"><label htmlFor="new-delete-reason" className="text-sm font-medium text-slate-700">删除原因（可选）</label><Input id="new-delete-reason" value={newDeleteReason} onChange={(event) => setNewDeleteReason(event.target.value)} placeholder="说明不写入业务表的原因" /></div>}
              <Button className="w-full" variant={newAction === 'delete' ? 'destructive' : 'default'} onClick={createGroup} disabled={createGroupMutation.isPending}>{createGroupMutation.isPending ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <Plus className="mr-2 h-4 w-4" />}{reassigningMember ? '原子更换目标' : `创建或加入${newAction === 'delete' ? '删除' : '映射'}组`}</Button>
            </CardContent>
          </Card>

          <Card>
            <CardHeader className="p-4"><CardTitle className="flex items-center gap-2 text-base"><History className="h-4 w-4" />最近版本</CardTitle></CardHeader>
            <CardContent className="max-h-64 space-y-2 overflow-y-auto p-4 pt-0">{versionsQuery.data?.items.slice(0, 10).map((version) => <div key={version.version} className="flex items-center justify-between gap-2 border-b py-2 text-sm"><div className="min-w-0"><span className="font-mono">V{version.version}</span><p className="max-w-40 truncate text-xs text-slate-500">{version.action}</p></div><Button size="sm" variant="ghost" disabled={version.version === versionsQuery.data.current_version || restoreMutation.isPending} onClick={() => restoreMutation.mutate(version.version)}>恢复</Button></div>)}</CardContent>
          </Card>
        </aside>
      </div>
      ) : workbenchScope === 'group' ? <GroupFieldRulesPanel /> : workbenchScope !== 'ai' ? <CategoryFieldRulesPanel level={workbenchScope} initialMajor={searchParams.get('major') || ''} initialMinor={searchParams.get('minor') || ''} initialSource={searchParams.get('source') || ''} /> : null}
    </main>
  )
}

export default function FieldMappingsPage() {
  return <Suspense fallback={<main className="min-h-dvh bg-slate-50" />}><FieldMappingsPageContent /></Suspense>
}

function GlobalFieldOrderPanel() {
  const queryClient = useQueryClient()
  const [selected, setSelected] = useState<string[]>([])
  const [secondarySortOpen, setSecondarySortOpen] = useState(false)
  const [preview, setPreview] = useState<GlobalFieldOrderDraft | null>(null)
  const orderQuery = useQuery({ queryKey: ['global-field-order'], queryFn: getGlobalFieldOrder, refetchOnWindowFocus: false })
  const draftQuery = useQuery({ queryKey: ['global-field-order-draft'], queryFn: getGlobalFieldOrderDraft, refetchOnWindowFocus: false })
  const suggestMutation = useMutation({
    mutationFn: suggestGlobalFieldOrder,
    onSuccess: (data) => {
      queryClient.setQueryData(['global-field-order-draft'], data.draft)
      setSelected(data.selected_paths)
      setPreview(data.draft)
    },
  })
  const sensors = useSensors(
    useSensor(PointerSensor, { activationConstraint: { distance: 6 } }),
    useSensor(KeyboardSensor, { coordinateGetter: sortableKeyboardCoordinates }),
  )
  useEffect(() => {
    const draft = draftQuery.data
    if (draft?.status === 'ready' && draft.selected_paths?.length) {
      setSelected(draft.selected_paths)
      setPreview(draft)
      return
    }
    setSelected(orderQuery.data?.selected_paths || [])
    setPreview(null)
  }, [draftQuery.data, orderQuery.data])
  const saveMutation = useMutation({
    mutationFn: () => saveGlobalFieldOrder(
      orderQuery.data?.version || 0,
      selected,
      preview?.status === 'ready' ? preview.revision : undefined,
    ),
    onSuccess: () => {
      setPreview(null)
      return Promise.all([
        queryClient.invalidateQueries({ queryKey: ['global-field-order'] }),
        queryClient.invalidateQueries({ queryKey: ['global-field-order-draft'] }),
      ])
    },
  })
  const reorder = (event: DragEndEvent) => {
    if (!event.over || event.active.id === event.over.id) return
    const from = selected.indexOf(String(event.active.id))
    const to = selected.indexOf(String(event.over.id))
    if (from >= 0 && to >= 0) setSelected(arrayMove(selected, from, to))
  }
  const secondaryGroups = useMemo(() => {
    const groups = new Map<string, { primary: string; secondary: string; paths: string[] }>()
    selected.forEach((path) => {
      const [primary = '未分级', secondary = path] = parseParameterPath(path)
      const key = `${primary}.${secondary}`
      const group = groups.get(key) || { primary, secondary, paths: [] }
      group.paths.push(path)
      groups.set(key, group)
    })
    return Array.from(groups.entries()).reduce<Record<string, Array<{ key: string; secondary: string; paths: string[] }>>>((result, [key, group]) => {
      ;(result[group.primary] ||= []).push({ key, secondary: group.secondary, paths: group.paths })
      return result
    }, {})
  }, [selected])
  const reorderSecondary = (primary: string, event: DragEndEvent) => {
    if (!event.over || event.active.id === event.over.id) return
    const groups = secondaryGroups[primary] || []
    const from = groups.findIndex((group) => group.key === event.active.id)
    const to = groups.findIndex((group) => group.key === event.over?.id)
    if (from < 0 || to < 0) return
    const reorderedPaths = arrayMove(groups, from, to).flatMap((group) => group.paths)
    let index = 0
    setSelected((current) => current.map((path) => parseParameterPath(path)[0] === primary ? reorderedPaths[index++] : path))
  }
  return <Card>
    <CardHeader className="flex-row items-start justify-between gap-2 space-y-0 p-4"><div><CardTitle className="text-base">全局字段排序</CardTitle><CardDescription>全部启用标准字段默认纳入排序；仅这里可修改，任务审核可单独拖拽。</CardDescription></div><Button size="sm" variant="outline" onClick={() => setSecondarySortOpen(true)} disabled={!selected.length}>调整二级顺序</Button></CardHeader>
    <CardContent className="space-y-3 p-4 pt-0">
      <Button className="w-full" size="sm" variant="outline" onClick={() => suggestMutation.mutate()} disabled={suggestMutation.isPending || saveMutation.isPending}>{suggestMutation.isPending ? '正在生成建议…' : '生成排序建议（新版优先）'}</Button>
      {suggestMutation.error ? <p role="alert" className="text-xs text-destructive">生成失败，请重试；当前顺序已保留。</p> : null}
      {draftQuery.data?.status === 'failed' ? <p role="alert" className="rounded bg-red-50 p-2 text-xs text-red-700">自动排序草案生成失败：{draftQuery.data.error || '请手动重新生成'}</p> : null}
      {draftQuery.data?.status === 'stale' ? <p className="rounded bg-amber-50 p-2 text-xs text-amber-800">排序草案基准版本已变化，请重新生成后再审查。</p> : null}
      {preview?.status === 'ready' && preview.review ? <div className="space-y-2 rounded bg-blue-50 p-2 text-xs text-blue-900"><p>待审查草案已保存：采用 {preview.source_sku_count || 0} 个 SKU，其中新版 {preview.review.new_version_sku_count || 0} 个；未纳入 {preview.skipped_skus?.length || 0} 个 SKU。保存后生效，重新生成会替换当前草案。</p><details><summary className="cursor-pointer">查看骨架与冲突</summary>{(preview.skipped_skus || []).map(item => <p key={item.sku}>{item.sku}：{item.reason}</p>)}{preview.review.groups.map(group => <div key={`${group.primary}.${group.secondary}`} className="mt-2"><p>{group.primary} · {group.secondary}：{group.anchor_sku ? `${group.anchor_is_new_version ? '新版' : '普通'}骨架 ${group.anchor_sku}` : '无骨架证据'}</p>{group.fields.filter(field => !field.coverage || field.conflict_evidence.length).map(field => <p key={field.path} className="break-all">{field.path}：{!field.coverage ? '无排序证据；' : ''}{field.conflict_evidence.join('；')}</p>)}</div>)}</details></div> : null}
      <DndContext sensors={sensors} collisionDetection={closestCenter} onDragEnd={reorder}>
        <SortableContext items={selected} strategy={verticalListSortingStrategy}>
          <ol className="max-h-80 space-y-1 overflow-y-auto">{selected.map((path, index) => <SortableGlobalPath key={path} path={path} index={index} />)}</ol>
        </SortableContext>
      </DndContext>
      {!selected.length ? <p className="text-xs text-slate-500">暂无启用的全局标准字段。</p> : null}
      <Button className="w-full" size="sm" onClick={() => saveMutation.mutate()} disabled={saveMutation.isPending || orderQuery.isLoading || suggestMutation.isPending}>{saveMutation.isPending ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <Save className="mr-2 h-4 w-4" />}保存全局排序{orderQuery.data ? ` · V${orderQuery.data.version}` : ''}</Button>
      {saveMutation.error ? <p className="text-xs text-destructive" role="alert">{(saveMutation.error as any)?.response?.data?.detail || '保存失败'}</p> : null}
    </CardContent>
    {secondarySortOpen ? <GlobalSecondarySortDialog groupsByPrimary={secondaryGroups} sensors={sensors} onDragEnd={reorderSecondary} onClose={() => setSecondarySortOpen(false)} /> : null}
  </Card>
}

function GlobalSecondarySortDialog({
  groupsByPrimary, sensors, onDragEnd, onClose,
}: {
  groupsByPrimary: Record<string, Array<{ key: string; secondary: string; paths: string[] }>>
  sensors: ReturnType<typeof useSensors>
  onDragEnd: (primary: string, event: DragEndEvent) => void
  onClose: () => void
}) {
  return <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/40 p-4" role="alertdialog" aria-modal="true" aria-label="调整全局二级顺序">
    <Card className="max-h-[85vh] w-full max-w-2xl overflow-y-auto shadow-xl">
      <CardHeader><CardTitle>调整二级顺序</CardTitle><CardDescription>拖动二级名称会整体移动其下三级字段；点击下方保存后才会更新全局排序。</CardDescription></CardHeader>
      <CardContent className="space-y-5">
        {Object.entries(groupsByPrimary).map(([primary, groups]) => <section key={primary}><p className="mb-2 text-sm font-semibold">{primary}</p><DndContext sensors={sensors} collisionDetection={closestCenter} onDragEnd={(event) => onDragEnd(primary, event)}><SortableContext items={groups.map((group) => group.key)} strategy={verticalListSortingStrategy}><div className="space-y-2">{groups.map((group, index) => <CompactGlobalSecondary key={group.key} group={group} position={index + 1} />)}</div></SortableContext></DndContext></section>)}
      </CardContent>
      <div className="sticky bottom-0 border-t bg-white p-4 text-right"><Button onClick={onClose}>完成</Button></div>
    </Card>
  </div>
}

function CompactGlobalSecondary({ group, position }: { group: { key: string; secondary: string; paths: string[] }; position: number }) {
  const { attributes, listeners, setNodeRef, transform, transition, isDragging } = useSortable({ id: group.key })
  return <div ref={setNodeRef} style={{ transform: CSS.Transform.toString(transform), transition }} className={cn('flex items-center gap-3 rounded-lg border bg-white p-3', isDragging && 'z-50 border-blue-400 shadow-lg')}><button type="button" className="cursor-grab text-slate-500" aria-label={`拖拽调整 ${group.secondary}`} {...attributes} {...listeners}><GripVertical className="h-5 w-5" /></button><span className="w-6 text-center font-mono text-sm text-slate-400">{position}</span><span className="min-w-0 flex-1 break-all text-sm font-medium">{group.secondary}</span><span className="text-xs text-slate-500">{group.paths.length} 个字段</span></div>
}
