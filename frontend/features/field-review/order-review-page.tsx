'use client'

import { useEffect, useState } from 'react'
import { useParams, useRouter } from 'next/navigation'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { DndContext, DragEndEvent, KeyboardSensor, PointerSensor, closestCenter, useSensor, useSensors } from '@dnd-kit/core'
import { SortableContext, arrayMove, sortableKeyboardCoordinates, useSortable, verticalListSortingStrategy } from '@dnd-kit/sortable'
import { CSS } from '@dnd-kit/utilities'
import { ArrowLeft, Check, GripVertical, Loader2, RefreshCw } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { completeFieldOrderReview, FieldOrderGroup, FieldOrderItem, getFieldOrderReview, getTask, returnFieldOrderReviewToMapping, remapFieldOrderReview } from '@/lib/api'
import { destinationOutsideReview } from '@/lib/task-navigation'

type Group = FieldOrderGroup

const groupId = (group: Group) => `${group.primary}\u0000${group.secondary}`

function deviatesFromAnchor(group: Group) {
  const anchorPaths = group.anchor_paths || []
  if (!anchorPaths.length) return false
  const anchorSet = new Set(anchorPaths)
  return group.fields.filter((item) => anchorSet.has(item.path)).map((item) => item.path)
    .some((path, index) => path !== anchorPaths[index])
}

export default function FieldOrderReviewPage() {
  const params = useParams<{ taskId: string }>()
  const router = useRouter()
  const taskId = params.taskId
  const queryClient = useQueryClient()
  const [groups, setGroups] = useState<Group[]>([])
  const [returnConfirmOpen, setReturnConfirmOpen] = useState(false)
  const [secondarySortOpen, setSecondarySortOpen] = useState(false)
  const [message, setMessage] = useState('')
  const sensors = useSensors(
    useSensor(PointerSensor, { activationConstraint: { distance: 6 } }),
    useSensor(KeyboardSensor, { coordinateGetter: sortableKeyboardCoordinates }),
  )
  const reviewQuery = useQuery({ queryKey: ['field-order-review', taskId], queryFn: () => getFieldOrderReview(taskId) })
  const taskNavigationQuery = useQuery({ queryKey: ['task-navigation', taskId], queryFn: () => getTask(taskId) })

  useEffect(() => {
    const destination = destinationOutsideReview(taskId, 'order_review', taskNavigationQuery.data?.next_action)
    if (destination) router.replace(destination)
  }, [router, taskId, taskNavigationQuery.data?.next_action])

  useEffect(() => {
    if (!reviewQuery.data) return
    const positions = new Map(reviewQuery.data.final_paths.map((path, index) => [path, index]))
    setGroups(reviewQuery.data.groups.map((group) => ({
      ...group,
      fields: [...group.fields].sort((left, right) => (
        (positions.get(left.path) ?? Number.MAX_SAFE_INTEGER)
        - (positions.get(right.path) ?? Number.MAX_SAFE_INTEGER)
      )),
    })))
  }, [reviewQuery.data])

  const completeMutation = useMutation({
    mutationFn: () => completeFieldOrderReview(taskId, reviewQuery.data!, groups.flatMap((group) => group.fields.map((item) => item.path))),
    onMutate: () => setMessage('字段顺序已确认，正在生成 SKU 字段审核表和宽表 Excel…'),
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: ['task', taskId] })
      router.replace(`/run/${taskId}`)
      router.refresh()
    },
    onError: () => setMessage(''),
  })
  const returnMutation = useMutation({
    mutationFn: () => returnFieldOrderReviewToMapping(taskId),
    onSuccess: () => router.replace(`/run/${taskId}/mapping-review`),
  })
  const returnToMapping = () => setReturnConfirmOpen(true)
  const remapMutation = useMutation({
    mutationFn: () => remapFieldOrderReview(taskId),
    onMutate: () => { setSecondarySortOpen(false); setMessage('正在应用最新全局和小类映射，重新生成排序草案…') },
    onSuccess: (review) => {
      queryClient.setQueryData(['field-order-review', taskId], review)
      setMessage('已应用字段工作台最新映射，请重新确认字段顺序。')
    },
    onError: () => setMessage(''),
  })
  const busy = remapMutation.isPending || completeMutation.isPending || returnMutation.isPending
  const remap = () => {
    if (window.confirm('将应用字段工作台已保存的最新全局及小类映射，并重新生成字段排序；当前未提交的排序调整不会保留。是否继续？')) remapMutation.mutate()
  }
  const overriddenGroups = groups.filter(deviatesFromAnchor)
  const groupsByPrimary = groups.reduce<Record<string, Group[]>>((result, group) => {
    ;(result[group.primary] ||= []).push(group)
    return result
  }, {})

  const handleFieldDragEnd = (id: string, event: DragEndEvent) => {
    const { active, over } = event
    if (busy || !over || active.id === over.id) return
    setGroups((current) => current.map((group) => {
      if (groupId(group) !== id) return group
      const from = group.fields.findIndex((item) => item.path === active.id)
      const to = group.fields.findIndex((item) => item.path === over.id)
      return { ...group, fields: arrayMove(group.fields, from, to) }
    }))
  }

  const handleSecondaryDragEnd = (primary: string, event: DragEndEvent) => {
    const { active, over } = event
    if (busy || !over || active.id === over.id) return
    setGroups((current) => {
      const secondaryGroups = current.filter((group) => group.primary === primary)
      const from = secondaryGroups.findIndex((group) => groupId(group) === active.id)
      const to = secondaryGroups.findIndex((group) => groupId(group) === over.id)
      const reordered = arrayMove(secondaryGroups, from, to)
      let index = 0
      return current.map((group) => group.primary === primary ? reordered[index++] : group)
    })
  }

  if (reviewQuery.isLoading) return <div className="flex min-h-screen items-center justify-center"><Loader2 className="h-6 w-6 animate-spin" /><span className="ml-2">加载排序草案…</span></div>
  if (reviewQuery.error) return <div className="mx-auto max-w-xl p-8 text-destructive" role="alert">无法加载字段排序审核。</div>

  return (
    <div className="min-h-screen bg-slate-50 pb-28">
      <header className="sticky top-0 z-40 border-b bg-white/95 backdrop-blur-sm">
        <div className="container mx-auto flex items-center justify-between gap-4 px-4 py-4">
          <div className="flex items-center gap-3"><Button variant="ghost" size="sm" onClick={() => router.push(`/run/${taskId}`)}><ArrowLeft className="mr-2 h-4 w-4" />返回任务</Button><div><h1 className="font-semibold">字段排序审核</h1><p className="text-xs text-slate-500">每个飞书数据表独立统计；仅在同一二级内调整字段。</p></div></div>
          <div className="flex flex-wrap items-center gap-2"><Button variant="outline" className="min-h-11" onClick={remap} disabled={busy || reviewQuery.data?.status === 'completed'}>{remapMutation.isPending ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <RefreshCw className="mr-2 h-4 w-4" />}{remapMutation.isPending ? '正在重新映射' : '重新映射'}</Button><Button variant="outline" className="min-h-11" onClick={returnToMapping} disabled={busy}>{returnMutation.isPending ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <ArrowLeft className="mr-2 h-4 w-4" />}返回映射设置</Button><span className="rounded-full bg-blue-50 px-3 py-1 text-xs font-medium text-blue-800">{groups.reduce((sum, group) => sum + group.fields.length, 0)} 个字段</span></div>
        </div>
      </header>
      <main className="container mx-auto px-4 py-6">
        {returnConfirmOpen ? <section role="alertdialog" aria-modal="true" aria-label="确认返回映射设置" className="mb-4 flex flex-wrap items-center justify-between gap-3 rounded-lg border border-amber-300 bg-amber-50 p-4"><p className="text-sm text-amber-950">返回映射设置后，当前未提交的排序调整不会保留；已确认的映射会保留。</p><div className="flex gap-2"><Button variant="outline" onClick={() => setReturnConfirmOpen(false)}>取消</Button><Button onClick={() => returnMutation.mutate()} disabled={busy}>{returnMutation.isPending ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : null}确认返回映射</Button></div></section> : null}
        <div className="mx-auto max-w-5xl space-y-5">
          {reviewQuery.data?.group_orders?.filter(item => item.sources.length > 0).map(item => <p key={`${item.major}/${item.minor}`} className={item.conflict ? 'rounded border border-amber-200 bg-amber-50 p-3 text-sm text-amber-900' : 'text-sm text-slate-600'}>{item.major} / {item.minor}：{item.conflict ? '组内或当前任务的小类顺序存在差异，请人工核对顺序' : '已带入组内一致字段顺序'}（来源：{item.sources.map(source => source.minor).join('、')}）</p>)}
          <Card><CardHeader><CardTitle className="flex flex-wrap items-center gap-2"><span>排序来源</span><span className="rounded-full bg-violet-50 px-2 py-1 text-xs font-medium text-violet-800">全局排序 V{reviewQuery.data?.global_order_version ?? 0}</span><Button size="sm" variant="outline" disabled={busy} onClick={() => setSecondarySortOpen(true)}>调整二级顺序</Button></CardTitle><CardDescription>确认后自动按已审核映射保存：全局字段更新全局顺序，小类专属字段更新对应小类顺序；商品详情生成器共用小类顺序。</CardDescription></CardHeader></Card>
          {reviewQuery.data?.category_orders?.length ? <p className="rounded-lg border border-violet-200 bg-violet-50 p-3 text-sm text-violet-900">将更新的小类排序：{reviewQuery.data.category_orders.map((item) => `${item.major} / ${item.minor}（${item.paths.length} 个专属字段）`).join('、')}</p> : null}
          {overriddenGroups.length ? <section role="status" className="rounded-lg border border-amber-300 bg-amber-50 p-4 text-sm text-amber-950">当前有 {overriddenGroups.length} 个二级的人工顺序偏离自动骨架；提交后将保留人工顺序并记录偏离。</section> : null}
          {Object.entries(groupsByPrimary).map(([primary, secondaryGroups]) => (
            <DndContext key={primary} sensors={sensors} collisionDetection={closestCenter} onDragEnd={(event) => handleSecondaryDragEnd(primary, event)}>
              <SortableContext items={secondaryGroups.map(groupId)} strategy={verticalListSortingStrategy}>
                <div className="space-y-5">
                  {secondaryGroups.map((group) => <SortableSecondary
                    key={groupId(group)} group={group} sensors={sensors}
                    secondaryAnchorSku={reviewQuery.data?.secondary_anchors?.[group.primary]?.sku}
                    onFieldDragEnd={handleFieldDragEnd}
                  />)}
                </div>
              </SortableContext>
            </DndContext>
          ))}
        </div>
      </main>
      {secondarySortOpen ? <SecondarySortDialog groupsByPrimary={groupsByPrimary} sensors={sensors} onDragEnd={handleSecondaryDragEnd} onClose={() => setSecondarySortOpen(false)} /> : null}
      <div className="fixed inset-x-0 bottom-0 z-40 border-t bg-white/95 p-4 backdrop-blur-sm">
        <div className="container mx-auto flex max-w-5xl items-center justify-between gap-4"><p className="text-sm text-slate-600" role="status" aria-live="polite">{message || '确认后将按当前顺序生成 SKU 字段审核表和宽表 Excel。'}</p><Button className="min-h-11 min-w-40" onClick={() => completeMutation.mutate()} disabled={busy || reviewQuery.data?.status === 'completed'}>{completeMutation.isPending ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <Check className="mr-2 h-4 w-4" />}{completeMutation.isPending ? '正在生成产物' : reviewQuery.data?.status === 'completed' ? '字段顺序已确认' : '确认字段顺序'}</Button></div>
        {completeMutation.error || returnMutation.error || remapMutation.error ? <p className="container mx-auto mt-2 max-w-5xl text-right text-sm text-destructive" role="alert">{((completeMutation.error || returnMutation.error || remapMutation.error) as any)?.response?.data?.detail || ((completeMutation.error || returnMutation.error || remapMutation.error) as any)?.message || '操作失败'}</p> : null}
      </div>
    </div>
  )
}

function SecondarySortDialog({ groupsByPrimary, sensors, onDragEnd, onClose }: {
  groupsByPrimary: Record<string, Group[]>
  sensors: ReturnType<typeof useSensors>
  onDragEnd: (primary: string, event: DragEndEvent) => void
  onClose: () => void
}) {
  return <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/40 p-4" role="alertdialog" aria-modal="true" aria-label="调整二级顺序">
    <Card className="max-h-[85vh] w-full max-w-2xl overflow-y-auto shadow-xl">
      <CardHeader><CardTitle>调整二级顺序</CardTitle><CardDescription>这里只显示二级名称；确认后自动保存到字段对应的全局或小类排序。</CardDescription></CardHeader>
      <CardContent className="space-y-5">
        {Object.entries(groupsByPrimary).map(([primary, groups]) => <section key={primary}><p className="mb-2 text-sm font-semibold">{primary}</p><DndContext sensors={sensors} collisionDetection={closestCenter} onDragEnd={(event) => onDragEnd(primary, event)}><SortableContext items={groups.map(groupId)} strategy={verticalListSortingStrategy}><div className="space-y-2">{groups.map((group, index) => <CompactSortableSecondary key={groupId(group)} group={group} position={index + 1} />)}</div></SortableContext></DndContext></section>)}
      </CardContent>
      <div className="sticky bottom-0 border-t bg-white p-4 text-right"><Button onClick={onClose}>完成</Button></div>
    </Card>
  </div>
}

function CompactSortableSecondary({ group, position }: { group: Group; position: number }) {
  const { attributes, listeners, setNodeRef, transform, transition, isDragging } = useSortable({ id: groupId(group) })
  return <div ref={setNodeRef} style={{ transform: CSS.Transform.toString(transform), transition }} className={`flex items-center gap-3 rounded-lg border bg-white p-3 ${isDragging ? 'z-50 border-blue-400 shadow-lg' : ''}`}><button type="button" className="cursor-grab text-slate-500" aria-label={`拖拽调整 ${group.primary} · ${group.secondary}`} {...attributes} {...listeners}><GripVertical className="h-5 w-5" /></button><span className="w-6 text-center font-mono text-sm text-slate-400">{position}</span><span className="min-w-0 flex-1 break-all text-sm font-medium">{group.secondary}</span><span className="text-xs text-slate-500">{group.fields.length} 个字段</span></div>
}

function SortableSecondary({ group, sensors, secondaryAnchorSku, onFieldDragEnd }: {
  group: Group
  sensors: ReturnType<typeof useSensors>
  secondaryAnchorSku?: string
  onFieldDragEnd: (id: string, event: DragEndEvent) => void
}) {
  const id = groupId(group)
  const { attributes, listeners, setNodeRef, transform, transition, isDragging } = useSortable({ id })
  return (
    <Card ref={setNodeRef} style={{ transform: CSS.Transform.toString(transform), transition }} className={isDragging ? 'z-50 border-blue-400 shadow-lg' : ''}>
      <CardHeader className="pb-3"><CardTitle className="flex flex-wrap items-center gap-2 text-base"><button type="button" className="flex h-8 w-8 cursor-grab items-center justify-center rounded-md text-slate-500 hover:bg-slate-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring active:cursor-grabbing" aria-label={`拖拽调整 ${group.primary} · ${group.secondary} 的二级顺序`} {...attributes} {...listeners}><GripVertical className="h-5 w-5" /></button><span>{group.primary} · {group.secondary}</span>{secondaryAnchorSku ? <span className="rounded-full bg-sky-50 px-2 py-1 text-xs font-medium text-sky-800">二级顺序骨架 SKU：{secondaryAnchorSku}</span> : null}{group.anchor_sku ? <span className="rounded-full bg-blue-50 px-2 py-1 text-xs font-medium text-blue-800">{group.anchor_is_new_version ? '新版' : '普通'}参数骨架 SKU：{group.anchor_sku}</span> : null}{deviatesFromAnchor(group) ? <span className="rounded-full bg-amber-100 px-2 py-1 text-xs font-medium text-amber-900">人工顺序已偏离骨架</span> : null}</CardTitle><CardDescription>{group.fields.length} 个字段；可拖拽调整同一一级下的二级顺序。</CardDescription></CardHeader>
      <CardContent>
        <DndContext sensors={sensors} collisionDetection={closestCenter} onDragEnd={(event) => onFieldDragEnd(id, event)}>
          <SortableContext items={group.fields.map((item) => item.path)} strategy={verticalListSortingStrategy}>
            <div className="space-y-2">{group.fields.map((item, index) => <SortableField key={item.path} item={item} position={index + 1} />)}</div>
          </SortableContext>
        </DndContext>
      </CardContent>
    </Card>
  )
}

function SortableField({ item, position }: { item: FieldOrderItem; position: number }) {
  const { attributes, listeners, setNodeRef, transform, transition, isDragging } = useSortable({ id: item.path })
  const confidence = Math.round(item.confidence * 100)
  return (
    <div ref={setNodeRef} style={{ transform: CSS.Transform.toString(transform), transition }} className={`grid grid-cols-[44px_1fr] gap-3 rounded-lg border bg-white p-3 shadow-sm ${isDragging ? 'z-50 border-blue-400 shadow-lg' : ''}`}>
      <button type="button" className="flex h-11 w-11 cursor-grab items-center justify-center rounded-md text-slate-500 hover:bg-slate-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring active:cursor-grabbing" aria-label={`拖拽调整 ${item.path}`} {...attributes} {...listeners}><GripVertical className="h-5 w-5" /></button>
      <div className="min-w-0"><div className="flex flex-wrap items-start justify-between gap-2"><p className="break-all text-sm font-semibold"><span className="mr-2 font-mono text-xs text-slate-400">{position}</span>{item.path}</p><div className="flex flex-wrap gap-2">{item.order_origin ? <span className={`rounded-full px-2 py-1 text-xs font-medium ${item.order_origin === 'anchor' ? 'bg-blue-50 text-blue-800' : 'bg-violet-50 text-violet-800'}`}>{item.order_origin === 'anchor' ? '骨架字段' : `投票插入${item.insertion_gap == null ? '' : ` · 间隙 ${item.insertion_gap}`}`}</span> : null}<span className={`rounded-full px-2 py-1 text-xs font-medium ${confidence < 50 ? 'bg-red-50 text-red-700' : confidence < 75 ? 'bg-amber-50 text-amber-800' : 'bg-emerald-50 text-emerald-700'}`}>置信度 {confidence}%</span></div></div><div className="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-xs text-slate-600"><span>覆盖 {item.coverage} 个 SKU{item.new_version_coverage ? `（新版 ${item.new_version_coverage}）` : ''}</span>{item.pair_evidence ? <span>新版证据 {item.pair_evidence.filter(e => e.source === 'new').reduce((sum, e) => sum + e.before + e.after, 0)} 票 · 旧版补充 {item.pair_evidence.filter(e => e.source === 'old').reduce((sum, e) => sum + e.before + e.after, 0)} 票</span> : item.weighted_coverage != null ? <span>历史加权覆盖 {item.weighted_coverage}</span> : null}<span>位置中位数 {item.median_position}</span>{item.sample_value ? <span className="max-w-full truncate">示例：{item.sample_value}</span> : null}</div>{item.pair_evidence?.length ? <details className="mt-2 text-xs text-slate-600"><summary className="cursor-pointer">查看前后投票</summary>{item.pair_evidence.map(e => <p key={e.other} className="mt-1 break-all">相对 {e.other}：{e.source === 'new' ? '新版' : '旧版补充'}，在前 {e.before} 票 / 在后 {e.after} 票</p>)}</details> : null}{item.conflict_evidence.length ? <p className="mt-2 text-xs leading-5 text-amber-800">冲突证据：{item.conflict_evidence.join('；')}</p> : null}</div>
    </div>
  )
}
