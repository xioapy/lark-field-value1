'use client'

import { useEffect, useMemo, useRef, useState } from 'react'
import { useParams, useRouter } from 'next/navigation'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { AlertTriangle, ArrowLeft, Check, Loader2, Search } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { completeValueReview, getTask, getValueReview, saveValueReview, ValueReviewRow } from '@/lib/api'
import { destinationOutsideReview } from '@/lib/task-navigation'

type Action = 'apply' | 'keep'
type Filter = 'all' | 'changed' | 'new' | 'dash' | 'same'

export default function ValueReviewPage() {
  const router = useRouter()
  const params = useParams()
  const taskId = params.taskId as string
  const queryClient = useQueryClient()
  const [selectedSku, setSelectedSku] = useState('')
  const [search, setSearch] = useState('')
  const [filter, setFilter] = useState<Filter>('all')
  const [revision, setRevision] = useState(0)
  const [pendingActions, setPendingActions] = useState<Record<string, Action>>({})
  const [message, setMessage] = useState('')
  const [confirmationOpen, setConfirmationOpen] = useState(false)
  const timerRef = useRef<ReturnType<typeof setTimeout>>()

  const summaryQuery = useQuery({
    queryKey: ['value-review', taskId, 'summary'],
    queryFn: ({ signal }) => getValueReview(taskId, undefined, signal),
  })
  const taskNavigationQuery = useQuery({ queryKey: ['task-navigation', taskId], queryFn: () => getTask(taskId) })
  useEffect(() => {
    const destination = destinationOutsideReview(taskId, 'value_review', taskNavigationQuery.data?.next_action)
    if (destination) router.replace(destination)
  }, [router, taskId, taskNavigationQuery.data?.next_action])
  useEffect(() => {
    if (!selectedSku && summaryQuery.data?.skus.length) setSelectedSku(summaryQuery.data.skus[0].sku)
    if (summaryQuery.data) setRevision((current) => Math.max(current, summaryQuery.data.revision))
  }, [selectedSku, summaryQuery.data])
  const detailQuery = useQuery({
    queryKey: ['value-review', taskId, selectedSku],
    queryFn: ({ signal }) => getValueReview(taskId, selectedSku, signal),
    enabled: Boolean(selectedSku),
    placeholderData: (previous) => previous,
  })
  useEffect(() => {
    if (detailQuery.data) setRevision((current) => Math.max(current, detailQuery.data.revision))
  }, [detailQuery.data])

  const saveMutation = useMutation({
    mutationFn: (variables: { revision: number; actions: Record<string, Action> }) =>
      saveValueReview(taskId, { expected_revision: variables.revision, actions: variables.actions }),
    onSuccess: async (data, variables) => {
      setRevision(data.revision)
      setPendingActions((current) => Object.fromEntries(Object.entries(current).filter(([key, value]) => variables.actions[key] !== value)))
      setMessage('草稿已保存')
      await queryClient.invalidateQueries({ queryKey: ['value-review', taskId] })
    },
    onError: async (error: any) => {
      setMessage(error.response?.status === 409 ? '草稿已在其他页面修改，正在重新加载' : (error.response?.data?.detail || '保存失败'))
      setPendingActions({})
      await queryClient.invalidateQueries({ queryKey: ['value-review', taskId] })
    },
  })
  useEffect(() => {
    if (!Object.keys(pendingActions).length || saveMutation.isPending) return
    if (timerRef.current) clearTimeout(timerRef.current)
    timerRef.current = setTimeout(() => saveMutation.mutate({ revision, actions: { ...pendingActions } }), 400)
    return () => { if (timerRef.current) clearTimeout(timerRef.current) }
  }, [pendingActions, revision, saveMutation.isPending])

  const bulkMutation = useMutation({
    mutationFn: (value: { action: Action; sku?: string }) => saveValueReview(taskId, {
      expected_revision: revision, bulk_action: value.action, bulk_sku: value.sku,
    }),
    onSuccess: async (data) => {
      setRevision(data.revision); setPendingActions({}); setMessage('批量操作已保存')
      await queryClient.invalidateQueries({ queryKey: ['value-review', taskId] })
    },
    onError: async (error: any) => {
      setMessage(error.response?.data?.detail || '批量保存失败')
      await queryClient.invalidateQueries({ queryKey: ['value-review', taskId] })
    },
  })
  const completeMutation = useMutation({
    mutationFn: () => completeValueReview(taskId, revision),
    onMutate: () => setMessage('审核已确认，正在提交写入任务…'),
    onSuccess: () => {
      setConfirmationOpen(false)
      setMessage('已提交，正在返回任务页查看写入进度…')
      router.replace(`/run/${taskId}`)
      router.refresh()
    },
    onError: (error: any) => {
      setConfirmationOpen(false)
      setMessage(error.response?.data?.detail || '确认审核失败，请检查后重试')
    },
  })

  const rows = useMemo(() => (detailQuery.data?.rows || []).filter((row) => {
    const keyword = search.trim().toLocaleLowerCase()
    if (keyword && !`${row.source_path} ${row.target_field}`.toLocaleLowerCase().includes(keyword)) return false
    if (filter === 'changed') return row.kind === 'extracted' && Boolean(row.review_old_value)
    if (filter === 'new') return row.kind === 'extracted' && !row.review_old_value
    if (filter === 'dash') return row.kind === 'dash'
    if (filter === 'same') return row.kind === 'same'
    return true
  }), [detailQuery.data?.rows, filter, search])
  const actionOf = (row: ValueReviewRow) => pendingActions[row.id] || row.action
  const summary = summaryQuery.data?.summary

  return <div className="min-h-screen bg-slate-50">
    <header className="sticky top-0 z-30 border-b bg-white/95 backdrop-blur"><div className="mx-auto flex max-w-[1500px] items-center justify-between gap-4 px-4 py-3"><div className="flex items-center gap-3"><Button variant="ghost" size="sm" onClick={() => router.push(`/run/${taskId}`)}><ArrowLeft className="mr-2 h-4 w-4" />返回任务</Button><div><h1 className="font-semibold">参数值差异审核</h1><p className="text-xs text-slate-500">仅写入明确采用的行；未识别字段不会清空</p></div></div><span className="text-xs text-slate-500">修订 {revision}{saveMutation.isPending ? ' · 正在保存' : ''}</span></div></header>
    <main className="mx-auto grid max-w-[1500px] gap-4 p-4 lg:grid-cols-[260px_minmax(0,1fr)_300px]">
      <aside className="space-y-2"><Card><CardHeader className="pb-3"><CardTitle className="text-sm">SKU（{summaryQuery.data?.skus.length || 0}）</CardTitle></CardHeader><CardContent className="max-h-[72vh] space-y-1 overflow-y-auto p-2 pt-0">{summaryQuery.data?.skus.map((item) => <button key={item.sku} onClick={() => setSelectedSku(item.sku)} className={`w-full rounded-md border p-2 text-left text-sm ${selectedSku === item.sku ? 'border-blue-300 bg-blue-50' : 'bg-white hover:bg-slate-50'} ${item.failed ? 'border-red-300' : ''}`}><span className="flex items-center justify-between"><strong>{item.sku}</strong><span className={item.failed ? 'text-red-700' : 'text-slate-500'}>{item.failed ? '失败' : `${item.change_count} 项`}</span></span>{item.failure_reason ? <span className="mt-1 block text-xs text-red-700">{item.failure_reason}</span> : null}</button>)}</CardContent></Card></aside>
      <section className="min-w-0 space-y-3">
        <Card><CardContent className="space-y-3 p-4"><div className="flex flex-wrap gap-2"><div className="relative min-w-52 flex-1"><Search className="absolute left-3 top-2.5 h-4 w-4 text-slate-400" /><Input className="pl-9" value={search} onChange={(event) => setSearch(event.target.value)} placeholder="搜索原路径或标准字段" /></div>{(['all','changed','new','dash','same'] as Filter[]).map((value) => <Button key={value} size="sm" variant={filter === value ? 'default' : 'outline'} onClick={() => setFilter(value)}>{{all:'全部',changed:'变更',new:'新增',dash:'补横杠',same:'相同'}[value]}</Button>)}</div><div className="flex flex-wrap gap-2"><Button size="sm" variant="outline" onClick={() => bulkMutation.mutate({ action: 'apply', sku: selectedSku })}>本 SKU 全部采用</Button><Button size="sm" variant="outline" onClick={() => bulkMutation.mutate({ action: 'keep', sku: selectedSku })}>本 SKU 全部保留</Button></div></CardContent></Card>
        {detailQuery.isFetching && detailQuery.data ? <p className="text-xs text-blue-700"><Loader2 className="mr-1 inline h-3.5 w-3.5 animate-spin" />正在更新当前 SKU，不影响操作</p> : null}
        {rows.map((row) => <Card key={row.id} className={row.kind === 'dash' ? 'border-amber-200' : row.kind === 'same' ? 'border-slate-200 opacity-80' : ''}><CardContent className="grid gap-3 p-4 md:grid-cols-[minmax(0,1.2fr)_minmax(0,1fr)_auto]"><div className="min-w-0"><p className="break-all text-xs text-slate-500">{row.source_path || (row.kind === 'dash' ? '未识别字段' : '-')}</p><p className="mt-1 break-all font-medium">{row.target_field}</p>{row.record_id?<p className="mt-1 text-xs text-slate-500">记录 {row.record_id}</p>:null}<p className="mt-1 text-xs text-slate-500">{row.method} · {row.reason}</p></div><div className="grid grid-cols-2 gap-2 text-sm"><div className="rounded bg-slate-100 p-2"><span className="block text-xs text-slate-500">审核时旧值</span><span className="break-all">{row.review_old_value || '空白'}</span></div><div className="rounded bg-blue-50 p-2"><span className="block text-xs text-blue-600">本次识别值</span><span className="break-all font-medium">{row.proposed_value}</span></div></div><div className="flex min-w-32 flex-col gap-2">{row.editable ? <><Button size="sm" variant={actionOf(row) === 'apply' ? 'default' : 'outline'} onClick={() => setPendingActions((current) => ({ ...current, [row.id]: 'apply' }))}>采用新值</Button><Button size="sm" variant={actionOf(row) === 'keep' ? 'secondary' : 'outline'} onClick={() => setPendingActions((current) => ({ ...current, [row.id]: 'keep' }))}>保留现值</Button></> : <span className="rounded bg-emerald-50 p-2 text-center text-xs text-emerald-700"><Check className="mr-1 inline h-3.5 w-3.5" />无需写入</span>}</div></CardContent></Card>)}
        {!detailQuery.isLoading && !rows.length ? <div className="rounded-lg border border-dashed bg-white p-8 text-center text-sm text-slate-500">当前筛选没有差异行</div> : null}
      </section>
      <aside><Card className="sticky top-20"><CardHeader><CardTitle className="text-sm">提交摘要</CardTitle></CardHeader><CardContent className="space-y-4"><div className="grid grid-cols-2 gap-2 text-sm">{[['覆盖 SKU',summary?.sku_count],['识别字段',summary?.field_count],['补横杠',summary?.dash_count],['失败 SKU',summary?.failure_count]].map(([label,value]) => <div key={String(label)} className="rounded border bg-slate-50 p-2"><span className="block text-xs text-slate-500">{label}</span><strong className="text-lg">{value ?? 0}</strong></div>)}</div>{summary?.failure_count ? <p className="text-xs text-amber-800"><AlertTriangle className="mr-1 inline h-4 w-4" />失败 SKU 不写入，不阻止其他 SKU。</p> : null}<div className="space-y-2"><Button variant="outline" className="w-full" onClick={() => bulkMutation.mutate({ action: 'apply' })}>全任务全部采用</Button><Button variant="outline" className="w-full" onClick={() => bulkMutation.mutate({ action: 'keep' })}>全任务全部保留</Button><Button className="w-full" disabled={saveMutation.isPending || bulkMutation.isPending || completeMutation.isPending || Boolean(Object.keys(pendingActions).length) || summaryQuery.data?.status !== 'pending'} onClick={() => setConfirmationOpen(true)}>{completeMutation.isPending ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <Check className="mr-2 h-4 w-4" />}{completeMutation.isPending ? '正在提交写入任务' : summaryQuery.data?.status === 'completed' ? '审核已提交' : '确认审核并写入'}</Button></div>{message ? <p role="status" aria-live="polite" className="rounded border bg-slate-50 p-2 text-xs text-slate-700">{message}</p> : null}</CardContent></Card></aside>
    </main>
    {confirmationOpen ? <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/50 p-4" onMouseDown={() => !completeMutation.isPending && setConfirmationOpen(false)}><section role="dialog" aria-modal="true" aria-labelledby="value-review-confirm-title" className="w-full max-w-lg rounded-xl border bg-white p-6 shadow-2xl" onMouseDown={(event) => event.stopPropagation()}><h2 id="value-review-confirm-title" className="text-lg font-semibold">确认提交审核并开始写入？</h2><p className="mt-2 text-sm leading-6 text-slate-600">将覆盖 <strong className="text-slate-900">{summary?.sku_count || 0}</strong> 个 SKU 的 <strong className="text-slate-900">{summary?.field_count || 0}</strong> 个识别字段，并补 <strong className="text-slate-900">{summary?.dash_count || 0}</strong> 个横杠。审核期间飞书值若变化，仍按本次审核结果覆盖。</p><div className="mt-5 flex justify-end gap-2"><Button variant="outline" disabled={completeMutation.isPending} onClick={() => setConfirmationOpen(false)}>返回检查</Button><Button disabled={completeMutation.isPending} onClick={() => completeMutation.mutate()}>{completeMutation.isPending ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <Check className="mr-2 h-4 w-4" />}{completeMutation.isPending ? '正在提交…' : '确认并开始写入'}</Button></div>{completeMutation.isPending ? <p role="status" aria-live="polite" className="mt-3 text-sm text-blue-700">正在保存审核结论并启动写入，请勿重复提交。</p> : null}</section></div> : null}
  </div>
}
