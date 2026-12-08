'use client'

import { useEffect, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Loader2, Sparkles } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { parseParameterPath } from '@/lib/parameter-path'
import { HistoryCoveragePanel } from '@/features/field-review/history-coverage-panel'
import {
  approveGlobalReview, getGlobalReviewImpactSkus, getGlobalReviewScan, getGlobalReviewSchedule, getGlobalReviewModels, listGlobalReviewScans,
  previewGlobalReview, retryGlobalReviewScan, startGlobalReviewScan,
  type GlobalReviewItem, type ImpactPreview,
} from '@/lib/global-ai-review-api'

const scopes: Record<string, string> = {all: '全部', global: '普通全局', persistent: '持久', major: '大类', minor: '小类', insufficient: '证据不足', none: '待判定'}
const scanStates = {queued: '等待扫描', running: '扫描中', completed: '扫描完成', failed: '扫描失败'}
const views = {pending: '待审批', insufficient: '待判定', approved: '已批准', all: '全部'}
function fieldName(path: string): string {
  try {return parseParameterPath(path).at(-1) || path} catch {return path}
}
function errorText(error: unknown): string {
  const detail = (error as {response?: {data?: {detail?: unknown}}})?.response?.data?.detail
  return typeof detail === 'string' ? detail : detail ? JSON.stringify(detail) : String(error)
}
function PageButtons({page, next, disabled, onPrevious, onNext}: {page: number; next?: string; disabled?: boolean; onPrevious: () => void; onNext: () => void}) {
  return <div className="flex items-center gap-2"><Button size="sm" variant="outline" disabled={disabled || !page} onClick={onPrevious}>上一页</Button><span className="text-xs text-slate-500">第 {page + 1} 页</span><Button size="sm" variant="outline" disabled={disabled || !next} onClick={onNext}>下一页</Button></div>
}

export function GlobalAiReviewPanel({active, currentVersion, onInspect, onOpenGroup}: {
  active: boolean
  currentVersion: number
  onInspect: (path: string, major?: string, minor?: string) => void
  onOpenGroup: (group: string) => void
}) {
  const queryClient = useQueryClient()
  const [scanId, setScanId] = useState('')
  const [model, setModel] = useState('gpt-6-sol')
  const [effort, setEffort] = useState('high')
  const [scope, setScope] = useState('all')
  const [view, setView] = useState('pending')
  const [action, setAction] = useState('all')
  const [search, setSearch] = useState('')
  const [selected, setSelected] = useState<string[]>([])
  const [preview, setPreview] = useState<ImpactPreview | null>(null)
  const [previewKey, setPreviewKey] = useState('')
  const [error, setError] = useState('')
  const [message, setMessage] = useState('')
  const [scanCursors, setScanCursors] = useState([''])
  const [scanPage, setScanPage] = useState(0)
  const [cursors, setCursors] = useState([''])
  const [page, setPage] = useState(0)
  const [skuCursors, setSkuCursors] = useState([''])
  const [skuPage, setSkuPage] = useState(0)
  const models = useQuery({queryKey: ['global-ai-models'], queryFn: getGlobalReviewModels, enabled: active, retry: false})
  const selectedModel = models.data?.models.find((item) => item.model === model)
  const supportedConfig = Boolean(selectedModel?.supported_efforts.includes(effort))
  const schedule = useQuery({queryKey: ['global-ai-schedule'], queryFn: getGlobalReviewSchedule, enabled: active})
  const scans = useQuery({queryKey: ['global-ai-scans', scanCursors[scanPage]], queryFn: () => listGlobalReviewScans(scanCursors[scanPage]), enabled: active, refetchInterval: active ? 5000 : false})
  const scan = useQuery({queryKey: ['global-ai-scan', scanId, scope, view, action, search, cursors[page]], queryFn: () => getGlobalReviewScan(scanId, cursors[page], scope, view, action, search), placeholderData: (previous) => previous, enabled: active && Boolean(scanId), refetchInterval: (query) => active && ['running', 'queued'].includes(query.state.data?.status || '') ? 3000 : false})
  const stale = Boolean(scan.data && currentVersion && scan.data.base_version !== currentVersion)
  const inProgress = scan.data?.status === 'running' || scan.data?.status === 'queued'
  const selectionKey = JSON.stringify([scanId, scan.data?.base_version, selected])
  const matchingPreview = previewKey === selectionKey ? preview : null
  const skuQuery = useQuery({queryKey: ['global-ai-impact-skus', scanId, scan.data?.base_version, selected, skuCursors[skuPage]], queryFn: () => getGlobalReviewImpactSkus(scanId, scan.data!.base_version, selected, skuCursors[skuPage]), enabled: active && Boolean(matchingPreview?.valid && !stale)})
  useEffect(() => {if (!scanId && scans.data?.items.length) setScanId(scans.data.items[0].id)}, [scanId, scans.data])
  useEffect(() => {setSelected([]); setPreview(null); setMessage(''); setError(''); setCursors(['']); setPage(0); setScope('all'); setView('pending'); setAction('all'); setSearch('')}, [scanId])
  useEffect(() => {setPreview(null); setSkuCursors(['']); setSkuPage(0)}, [selected, currentVersion])
  useEffect(() => {if (scan.data?.status === 'completed') queryClient.invalidateQueries({queryKey: ['field-history-coverage']})}, [queryClient, scan.data?.id, scan.data?.status, scan.data?.approved_count])
  const refresh = async () => {
    await Promise.all([queryClient.invalidateQueries({queryKey: ['global-ai-scans']}), queryClient.invalidateQueries({queryKey: ['global-ai-scan']})])
  }
  const start = useMutation({mutationFn: () => startGlobalReviewScan({model, effort}), onSuccess: async (job) => {setScanId(job.id); setError(''); await refresh()}, onError: (caught) => setError(errorText(caught))})
  const retry = useMutation({mutationFn: () => retryGlobalReviewScan(scanId), onSuccess: async () => {setError(''); setPreview(null); await refresh()}, onError: (caught) => setError(errorText(caught))})
  const previewMutation = useMutation({mutationFn: (request: {id: string; version: number; ids: string[]}) => previewGlobalReview(request.id, request.version, request.ids), onSuccess: (result, request) => {setError(''); setMessage(''); setPreview(result); setPreviewKey(JSON.stringify([request.id, request.version, request.ids]))}, onError: (caught) => {setPreview(null); setError(errorText(caught))}})
  const approve = useMutation({mutationFn: () => approveGlobalReview(scanId, scan.data!.base_version, selected), onSuccess: async () => {setMessage(`已批准 ${selected.length} 条意向，待飞书迁移功能执行。正式规则与飞书数据尚未变更。`); setError(''); setSelected([]); setPreview(null); await refresh()}, onError: (caught) => {setPreview(null); setError(errorText(caught))}})
  const busy = previewMutation.isPending || approve.isPending || retry.isPending || start.isPending
  const canOperate = Boolean(scan.data?.history_revision) && !busy && !stale && !scan.isFetching && !scan.isPlaceholderData && !scan.isError && scan.data?.id === scanId && scan.data?.status === 'completed'
  const selectable = scan.data?.items.filter((item) => item.status === 'pending' && item.action !== 'insufficient' && !item.fixed && !item.unresolved?.length) || []
  const allPageSelected = selectable.length > 0 && selectable.every((item) => selected.includes(item.id))
  const toggle = (id: string, checked: boolean) => setSelected((old) => checked ? Array.from(new Set([...old, id])).slice(0, 500) : old.filter((item) => item !== id))
  const togglePage = () => {
    const next = allPageSelected ? selected.filter((id) => !selectable.some((item) => item.id === id)) : Array.from(new Set([...selected, ...selectable.map((item) => item.id)]))
    if (next.length > 500) {setError('已选项与当页建议合计超过 500 条，请减少选择后再全选'); return}
    setError(''); setSelected(next)
  }
  const resetPage = () => {setCursors(['']); setPage(0)}
  const inspect = (item: GlobalReviewItem) => onInspect(item.source_path, item.major_category, item.minor_category)
  return <section className="mx-auto max-w-[1600px] space-y-4 p-4 lg:p-6" aria-label="全局 AI 巡检">
    <Card><CardHeader className="flex flex-wrap flex-row items-start justify-between gap-3 space-y-0 p-3"><div><CardTitle className="flex items-center gap-2 text-lg"><Sparkles className="h-5 w-5" />全局 AI 巡检</CardTitle><CardDescription className="mt-1">勾选 → 预览 → 批量批准，仅登记待执行意向</CardDescription></div><Button size="sm" onClick={() => start.mutate()} disabled={start.isPending || busy || inProgress || !supportedConfig}>{start.isPending ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : null}手动扫描</Button></CardHeader></Card>
    <div className="flex flex-wrap items-center gap-3 rounded border bg-white p-3 text-sm"><label>模型 <select aria-label="扫描模型" className="rounded border p-2" value={model} disabled={busy || inProgress || models.isLoading} onChange={(event) => setModel(event.target.value)}>{!selectedModel ? <option value={model}>{model}（当前不可用）</option> : null}{models.data?.models.map((item) => <option key={item.model} value={item.model}>{item.display_name || item.model}</option>)}</select></label><label>思考强度 <select aria-label="思考强度" className="rounded border p-2" value={effort} disabled={busy || inProgress || models.isLoading} onChange={(event) => setEffort(event.target.value)}>{!selectedModel?.supported_efforts.includes(effort) ? <option value={effort}>{effort}（不支持）</option> : null}{selectedModel?.supported_efforts.map((value) => <option key={value} value={value}>{value}</option>)}</select></label><span className="text-xs text-slate-500">首轮默认 GPT-6 Sol / high；失败续跑保持原配置</span>{models.isError ? <p role="alert" className="text-red-700">模型选项加载失败：{errorText(models.error)} <button className="underline" onClick={() => models.refetch()}>重试</button></p> : !models.isLoading && !supportedConfig ? <p role="alert" className="text-red-700">所选模型或强度不可用，请明确选择支持的组合。系统不会自动替换。</p> : null}</div>
    {error ? <p role="alert" className="break-all rounded border border-red-200 bg-red-50 p-3 text-sm text-red-800">{error}</p> : null}
    {message ? <p role="status" className="rounded border border-emerald-200 bg-emerald-50 p-3 text-sm text-emerald-800">{message}</p> : null}
    <HistoryCoveragePanel active={active} disabled={busy || inProgress} onInspect={onInspect} onChanged={() => {setSelected([]); setPreview(null); refresh()}} />
    <fieldset disabled={busy} className="min-w-0 space-y-3">
      <details className="rounded border bg-white p-3"><summary className="cursor-pointer text-sm font-medium">扫描记录 · {scan.data ? `${scanStates[scan.data.status]} · V${scan.data.base_version}` : '选择历史扫描'}</summary><div className="mt-3 space-y-3">
        {scans.isLoading ? <p className="text-sm">正在加载…</p> : null}
        {scans.isError ? <p role="alert" className="text-sm text-red-700">扫描记录加载失败。<button className="underline" onClick={() => scans.refetch()}>重试</button></p> : null}
        {scans.data?.items.map((job) => <button key={job.id} className={`w-full rounded border p-3 text-left text-sm ${job.id === scanId ? 'border-blue-300 bg-blue-50' : 'bg-white'}`} onClick={() => setScanId(job.id)}><strong>{scanStates[job.status]} · V{job.base_version}</strong><span className="mt-1 block text-xs text-slate-500">{job.created_at} · {job.trigger === 'manual' ? '手动' : '定时'}</span><span className="mt-1 block text-xs">{job.item_count} 条建议 · 已批准 {job.approved_count}</span></button>)}
        {!scans.isLoading && !scans.data?.items.length ? <p className="text-sm text-slate-500">暂无扫描，点击“手动扫描”开始。</p> : null}
        {scans.data ? <PageButtons page={scanPage} next={scans.data.next_cursor} disabled={scans.isFetching} onPrevious={() => setScanPage(scanPage - 1)} onNext={() => {setScanCursors([...scanCursors.slice(0, scanPage + 1), scans.data!.next_cursor!]); setScanPage(scanPage + 1)}} /> : null}
      </div></details>
      <div className="min-w-0 space-y-4">
        {scan.isLoading ? <p className="text-sm">正在加载建议单…</p> : null}
        {scan.isError ? <p role="alert" className="text-sm text-red-700">{errorText(scan.error)} <button className="underline" onClick={() => scan.refetch()}>重试</button></p> : null}
        {scan.data ? <>
          <div className="flex flex-wrap items-center gap-3 text-xs text-slate-500"><span>{scanStates[scan.data.status]} · V{scan.data.base_version} · 已处理 {scan.data.progress.processed_subjects}/{scan.data.progress.total_subjects} 字段</span><details><summary className="cursor-pointer">扫描信息</summary><div className="mt-2 space-y-1"><p>{scan.data.progress.completed_batches}/{scan.data.progress.total_batches} 批 · 来源 IP：{scan.data.source_ip || '未记录'}</p><p>请求模型：{scan.data.model || '历史未记录'} / {scan.data.effort || '未记录'} · 实际运行：{scan.data.actual_model || '尚未记录'} / {scan.data.actual_effort || '尚未记录'}</p>{scan.data.history_revision ? <><p className="break-all">历史覆盖版本：{scan.data.history_revision}</p><p>本次历史快照：已审核任务 {String(scan.data.history_coverage?.approved_task_count ?? 0)} · 品类 {String(scan.data.history_coverage?.category_count ?? 0)} · 缺失 {String(scan.data.history_coverage?.gap_count ?? 0)} · 分类待确认 {String(scan.data.history_coverage?.pending_difference_count ?? 0)}</p></> : <p className="text-amber-800">此旧扫描未核对全量审核历史，不能据此认定历史全局拆分完成。</p>}{schedule.data ? <p>每周一 02:00（北京时间） · {schedule.data.enabled ? `已启用，下次 ${schedule.data.next_run}` : '定时扫描未启用'}{schedule.data.catch_up_due ? ' · 本周待补跑' : ''}</p> : schedule.isError ? <p role="alert" className="text-red-700">定时扫描配置加载失败。</p> : null}</div></details>{scan.data.status === 'failed' ? <Button variant="outline" size="sm" disabled={retry.isPending || stale} onClick={() => retry.mutate()}>从失败进度续跑</Button> : null}{inProgress ? <span role="status" className="flex items-center gap-1"><Loader2 className="h-3 w-3 animate-spin" />扫描中</span> : null}</div>
          {!scan.data.history_revision ? <p role="alert" className="rounded border border-amber-200 bg-amber-50 p-3 text-sm text-amber-800">此旧建议单仅供查看，未覆盖完整审核历史。请重新扫描后再处理历史全局字段。</p> : null}{scan.data.error ? <p role="alert" className="break-all text-sm text-red-700">{scan.data.error}</p> : null}{stale ? <p role="alert" className="rounded border border-amber-200 bg-amber-50 p-3 text-sm text-amber-800">建议已过期：基于 V{scan.data.base_version}，当前 V{currentVersion}。请重新扫描后预览和批准。</p> : null}
          <div className="flex flex-wrap gap-2" aria-label="建议职责范围">{Object.entries(scopes).filter(([key]) => key !== 'none' && key !== 'insufficient').map(([key, name]) => <Button key={key} size="sm" variant={scope === key ? 'default' : 'outline'} onClick={() => {resetPage(); setScope(key)}}>{name}</Button>)}</div>
          <div className="flex flex-wrap items-center gap-2" aria-label="建议状态">{Object.entries(views).map(([key, label]) => <Button key={key} size="sm" variant={view === key ? 'default' : 'outline'} onClick={() => {resetPage(); setView(key)}}>{label} {key === 'all' ? '' : scan.data.counts?.[key as 'pending' | 'approved' | 'insufficient'] ?? 0}</Button>)}<label className="ml-auto text-xs">类型 <select aria-label="建议类型" className="rounded border bg-white p-2 text-sm" value={action} onChange={(event) => {resetPage(); setAction(event.target.value)}}><option value="all">全部类型</option><option value="migrate">迁移职责</option><option value="merge">整合字段</option><option value="split">拆分去向</option></select></label><input aria-label="搜索字段或分类" type="search" maxLength={200} className="min-w-0 rounded border p-2 text-sm" placeholder="搜索字段或分类" value={search} onChange={(event) => {resetPage(); setSearch(event.target.value)}} /></div>
          <div className="sticky top-0 z-10 flex flex-wrap items-center gap-2 rounded border bg-white p-2 shadow-sm"><span className="text-sm">已选 {selected.length}/500 条 · 跨页保留</span><Button size="sm" variant="outline" disabled={!canOperate || !selectable.length || (!allPageSelected && selected.length >= 500)} onClick={togglePage}>{allPageSelected ? '取消当页选择' : '当页全选'}</Button><Button size="sm" variant="outline" disabled={!selected.length} onClick={() => setSelected([])}>清空选择</Button><Button size="sm" disabled={!selected.length || !canOperate} onClick={() => previewMutation.mutate({id: scanId, version: scan.data!.base_version, ids: [...selected]})}>{previewMutation.isPending ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : null}预览组合影响</Button><span className="text-xs text-slate-500">{scan.data.total} 条结果{scan.isFetching ? ' · 更新中…' : ''}</span></div>
          <div className="overflow-x-auto rounded border bg-white"><table className="w-full min-w-[880px] table-fixed text-left text-sm"><caption className="sr-only">全局字段建议批量审查表</caption><thead className="bg-slate-50 text-xs text-slate-600"><tr><th className="w-10 p-3"><input aria-label="当页全选" type="checkbox" checked={allPageSelected} disabled={!canOperate || !selectable.length || (!allPageSelected && selected.length >= 500)} onChange={togglePage} /></th><th className="w-[46%] p-3">原字段 → 建议字段</th><th className="w-[22%] p-3">职责 / 分类</th><th className="w-20 p-3">SKU</th><th className="p-3">状态 / 查证据</th></tr></thead><tbody>
          {scan.data.items.map((item) => <tr key={item.id} className={`border-t align-top ${selected.includes(item.id) ? 'bg-blue-50' : ''}`}>
            <td className="p-3"><input type="checkbox" className="h-4 w-4" aria-label={`选择建议 ${item.source_path}`} checked={selected.includes(item.id)} disabled={!canOperate || item.status !== 'pending' || item.action === 'insufficient' || item.fixed || Boolean(item.unresolved?.length) || (!selected.includes(item.id) && selected.length >= 500)} onChange={(event) => toggle(item.id, event.target.checked)} /></td>
            <td className="p-3"><p className="font-medium" title={item.source_path}>{fieldName(item.source_path)}{item.action === 'split' ? <span className="text-blue-800"> → {item.destinations?.length || 0} 个去向</span> : item.action !== 'insufficient' ? <span className="text-blue-800" title={item.target_path}> → {fieldName(item.target_path)}</span> : null}</p><p className="mt-1 truncate text-xs text-slate-500" title={item.source_path}>{item.source_path}</p>{item.mapping_action === 'delete' ? <p className="mt-1 text-xs text-amber-800">删除规则 · 建议仅调整职责范围，仍保持删除</p> : null}{item.action !== 'insufficient' && item.action !== 'split' && item.target_path !== item.source_path ? <p className="truncate text-xs text-blue-700" title={item.target_path}>→ {item.target_path}</p> : null}
              {item.destinations?.length ? <details className="mt-2 text-xs"><summary className="cursor-pointer font-medium text-blue-800">展开全部 {item.destinations.length} 个拆分去向</summary><div className="mt-2 space-y-2">{item.destinations.map((destination, index) => <div key={index} className="rounded border p-2"><p className="font-medium">{scopes[destination.target_scope]} · {[destination.major_category, destination.minor_category].filter(Boolean).join(' / ') || '跨分类'}</p><p className="break-all">→ {destination.target_path}</p>{destination.source_paths.map((path) => <button key={path} className="mt-1 block break-all text-left text-blue-700 underline" onClick={() => onInspect(path, destination.major_category, destination.minor_category)}>原路径：{path}</button>)}<p className="mt-1 break-all text-slate-500">证据：{destination.evidence_refs.join('、') || '无'}</p></div>)}</div></details> : null}
              {item.unresolved?.length ? <details className="mt-2 text-xs"><summary className="cursor-pointer text-amber-800">待确认 {item.unresolved.length} 项，整份拆分不可批准</summary>{item.unresolved.map((entry, index) => <p key={index} className="mt-2 break-all">{entry.source_path} · {[entry.major_category, entry.minor_category].filter(Boolean).join(' / ')} · {entry.reason}</p>)}</details> : null}
              <details className="mt-2 text-xs"><summary className="cursor-pointer text-slate-600">理由与原始证据</summary><div className="mt-2 space-y-2"><p className="whitespace-pre-wrap break-words">{item.reason}</p><p>置信度 {item.confidence} · 未分类 {item.evidence_summary.unclassified_sku_count} 个 SKU</p>{item.source_paths?.map((path) => <button key={path} className="block break-all text-left text-blue-700 underline" onClick={() => onInspect(path, item.major_category, item.minor_category)}>{path}</button>)}{item.evidence_summary.categories.map((category, index) => <p key={index}>{category.major || '未分类'} / {category.minor || '未分类'}：{category.sku_count} 个 SKU</p>)}{item.evidence_summary.examples.map((example, index) => <button key={index} className="block w-full rounded border bg-slate-50 p-2 text-left" onClick={() => onInspect(example.source_path, example.major, example.minor)}><strong>SKU {example.sku}</strong><span className="mt-1 block break-all">原路径：{example.source_path} · 值：{String(example.value)}</span><span className="mt-1 block">{example.major} / {example.minor} · 点击查看 MD/图片</span></button>)}<p className="break-all text-slate-500">证据引用：{item.evidence_refs.join('、') || '无'}</p>{item.source_id.startsWith('group:') ? <button className="mr-3 text-blue-700 underline" onClick={() => onOpenGroup(item.source_id.slice(6))}>查看来源组</button> : null}{item.target_id?.startsWith('group:') ? <button className="text-blue-700 underline" onClick={() => onOpenGroup(item.target_id!.slice(6))}>查看目标组</button> : null}</div></details>
            </td><td className="p-3"><p>{scopes[item.source_scope]}{item.action === 'split' ? ' → 多个分类' : item.action !== 'insufficient' ? ` → ${scopes[item.target_scope]}` : ''}</p><p className="mt-1 break-words text-xs text-slate-500">{[item.major_category, item.minor_category].filter(Boolean).join(' / ') || '跨分类'}</p><p className="mt-1 text-xs text-slate-500">{item.action === 'migrate' ? '迁移职责' : item.action === 'merge' ? '整合字段' : item.action === 'split' ? '整组拆分' : '待判定'}</p></td><td className="p-3 tabular-nums">{item.evidence_summary.sku_count}</td><td className="p-3"><p className="mb-2 text-xs">{item.fixed ? '长期固定 · 需单独解除' : item.status === 'approved_pending_execution' ? '已批准 · 待执行' : item.status === 'needs_evidence' || item.action === 'insufficient' ? '待判定' : '待审批'}</p><button className="text-xs text-blue-700 underline" onClick={() => inspect(item)}>查原路径证据</button></td>
          </tr>)}
          {!scan.data.items.length ? <tr><td colSpan={5} className="p-6 text-center text-slate-500">当前筛选无建议，切换状态或清除筛选查看。</td></tr> : null}
          </tbody></table></div>
          <PageButtons page={page} next={scan.data.next_cursor} disabled={scan.isFetching || scan.isPlaceholderData || scan.isError} onPrevious={() => setPage(page - 1)} onNext={() => {setCursors([...cursors.slice(0, page + 1), scan.data!.next_cursor!]); setPage(page + 1)}} />
          {matchingPreview ? <Card><CardHeader><CardTitle className="text-base">组合影响预览</CardTitle><CardDescription>共 {matchingPreview.selected_count} 条建议 · 影响 {matchingPreview.affected_sku_count} 个 SKU</CardDescription></CardHeader><CardContent className="space-y-3">
            {matchingPreview.conflicts.length ? <div role="alert" className="rounded bg-red-50 p-3 text-sm text-red-800"><p className="font-medium">存在冲突，不能批准：</p>{matchingPreview.conflicts.map((conflict, index) => <pre key={index} className="mt-2 whitespace-pre-wrap break-words text-xs">{typeof conflict === 'string' ? conflict : JSON.stringify(conflict, null, 2)}</pre>)}</div> : null}
            <p className="text-xs text-slate-600">影响分类：{matchingPreview.affected_categories.map((category) => `${category.major} / ${category.minor || '全部小类'}`).join('、') || '暂无记录'}</p>
            <div className="rounded border p-3"><h3 className="mb-2 text-sm font-medium">受影响 SKU · 分页查看全部</h3>{skuQuery.isLoading ? <p className="text-sm">正在加载 SKU…</p> : null}{skuQuery.isError ? <p role="alert" className="text-sm text-red-700">{errorText(skuQuery.error)} <button className="underline" onClick={() => skuQuery.refetch()}>重试</button></p> : null}<ul className="mb-3 grid gap-1 text-xs sm:grid-cols-2">{skuQuery.data?.items.map((item) => <li key={`${item.sku}:${item.major}:${item.minor}`} className="break-all"><strong className="font-mono">{item.sku}</strong> · {item.major || '未分类'} / {item.minor || '未分类'}</li>)}</ul>{skuQuery.data && !skuQuery.data.items.length ? <p className="mb-2 text-xs">无受影响 SKU</p> : null}{skuQuery.data ? <PageButtons page={skuPage} next={skuQuery.data.next_cursor} onPrevious={() => setSkuPage(skuPage - 1)} onNext={() => {setSkuCursors([...skuCursors.slice(0, skuPage + 1), skuQuery.data!.next_cursor!]); setSkuPage(skuPage + 1)}} /> : null}</div>
            <Button disabled={!matchingPreview.valid || Boolean(matchingPreview.conflicts.length) || !canOperate || !selected.length} onClick={() => approve.mutate()}>{approve.isPending ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : null}批准所选意向（待迁移执行）</Button>
          </CardContent></Card> : null}
        </> : null}
      </div>
    </fieldset>
  </section>
}
