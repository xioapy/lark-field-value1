'use client'

import {useEffect, useState} from 'react'
import {useMutation, useQuery, useQueryClient} from '@tanstack/react-query'
import {getApiBase} from '@/lib/api'
import {EvidenceFilePreview} from '@/features/field-review/field-evidence-panel'
import {Button} from '@/components/ui/button'
import {decideHistoryCategories, excludeHistoryGapTasks, getHistoryCoverage, type HistoryCoverageRow, type HistorySection} from '@/lib/global-ai-review-api'

const sections: Record<HistorySection, string> = {categories: '历史品类', tasks: '已审核任务', differences: '分类差异', gaps: '缺失清单', delete_exceptions: '删除规则', rows: '全部原字段'}
const gapReasons: Record<string, string> = {legacy_approval_unknown: '旧任务缺少整任务字段审核凭证', legacy_category_pending: '旧任务的小类标签待核对', approval_scope_pending: '自动继承任务的审核范围待确认', missing_review_artifact: '原始审核产物缺失', unreadable_artifact: '原始审核产物无法读取'}
const excludableGapReasons = new Set(['legacy_approval_unknown', 'legacy_category_pending', 'approval_scope_pending'])
const categoryBasis: Record<string, string> = {excel_sku: 'SKU 直接匹配 Excel', task_sku: '同任务 SKU 匹配 Excel', historical_minor: '同名已审核小类的 SKU 匹配 Excel', excel_minor: 'Excel 同名小类', sku_contexts: '原始 SKU 上下文', catalog: '详情目录', review_context: '审核产物上下文'}
function category(major?: string, minor?: string) {return `${major || '未分类'} / ${minor || '未分类'}`}
function errorText(error: unknown) {
  const detail = (error as {response?: {data?: {detail?: unknown}}})?.response?.data?.detail
  return typeof detail === 'string' ? detail : detail ? JSON.stringify(detail) : String(error)
}

export function HistoryCoveragePanel({active, disabled, onChanged, onInspect}: {active: boolean; disabled: boolean; onChanged: () => void; onInspect: (path: string, major?: string, minor?: string) => void}) {
  const queryClient = useQueryClient()
  const [open, setOpen] = useState(false)
  const [section, setSection] = useState<HistorySection>('categories')
  const [search, setSearch] = useState('')
  const [cursors, setCursors] = useState([''])
  const [page, setPage] = useState(0)
  const [choices, setChoices] = useState<Record<string, 'historical' | 'current'>>({})
  const [choiceRevision, setChoiceRevision] = useState('')
  const [gapTaskIds, setGapTaskIds] = useState<string[]>([])
  const [gapRevision, setGapRevision] = useState('')
  const [message, setMessage] = useState('')
  const [error, setError] = useState('')
  const coverage = useQuery({queryKey: ['field-history-coverage', section, search, cursors[page]], queryFn: () => getHistoryCoverage(section, cursors[page], search), enabled: active && open})
  useEffect(() => {
    if (choiceRevision && coverage.data && choiceRevision !== coverage.data.revision) {setChoices({}); setChoiceRevision(''); setError('历史证据或分类决定已变化，请重新选择执行归属。')}
  }, [choiceRevision, coverage.data])
  useEffect(() => {
    if (gapRevision && coverage.data && gapRevision !== coverage.data.revision) {setGapTaskIds([]); setGapRevision(''); setError('历史证据或缺失处理决定已变化，请刷新后重新选择任务。')}
  }, [gapRevision, coverage.data])
  const decide = useMutation({mutationFn: () => decideHistoryCategories(choiceRevision, Object.entries(choices).map(([difference_id, choice]) => ({difference_id, choice}))), onSuccess: async () => {setChoices({}); setChoiceRevision(''); setError(''); setMessage('分类归属已登记。历史记录与当前目录未被改写；请重新扫描生成建议。'); await queryClient.invalidateQueries({queryKey: ['field-history-coverage']}); onChanged()}, onError: (caught) => setError(errorText(caught))})
  const excludeGapTasks = useMutation({mutationFn: () => excludeHistoryGapTasks(gapRevision, gapTaskIds), onSuccess: async () => {setGapTaskIds([]); setGapRevision(''); setError(''); setMessage('任务已确认不纳入历史巡检，原文件和旧规则保留。'); resetPage(); await queryClient.invalidateQueries({queryKey: ['field-history-coverage']}); onChanged()}, onError: (caught) => setError(errorText(caught))})
  const loading = coverage.isFetching || coverage.isPlaceholderData
  const canDecide = !disabled && !decide.isPending && !loading && !coverage.isError
  const canExclude = !disabled && !excludeGapTasks.isPending && !loading && !coverage.isError
  const gapGroups = (() => {
    const grouped = new Map<string, HistoryCoverageRow[]>()
    if (section !== 'gaps') return []
    for (const row of coverage.data?.items || []) {
      const key = row.task_id || row.id || ''
      grouped.set(key, [...(grouped.get(key) || []), row])
    }
    return Array.from(grouped, ([taskId, rows]) => ({taskId, rows}))
  })()
  const resetPage = () => {setPage(0); setCursors([''])}
  function toggleGapTask(taskId: string) {
    if (!coverage.data || !taskId) return
    setGapRevision(coverage.data.revision)
    setGapTaskIds((old) => old.includes(taskId) ? old.filter((id) => id !== taskId) : [...old, taskId])
  }
  function selectExcludableGapTasks() {
    if (!coverage.data) return
    setGapRevision(coverage.data.revision)
    setGapTaskIds(Array.from(new Set([...gapTaskIds, ...gapGroups.filter((group) => group.taskId && group.rows.every((row) => excludableGapReasons.has(row.reason || '')) && group.rows.some((row) => row.reason === 'legacy_approval_unknown' || row.reason === 'approval_scope_pending')).map((group) => group.taskId)])))
  }
  function choose(id: string, choice: string) {
    const row = coverage.data?.items.find((item) => item.id === id)
    if (choice && row?.current_category_status === 'conflict') {setError('多个 Excel 分类冲突，须先核对 SKU 来源，不能直接确认归属。'); return}
    if (choice === 'historical' && row?.current_major && row.current_minor) {setError('此 SKU 已有 Excel 分类，只能采用 Excel 分类。'); return}
    if (choice && !choices[id] && Object.keys(choices).length >= 500) {setError('一次最多确认 500 个分类归属，请先提交或减少选择'); return}
    setError('')
    setChoiceRevision(coverage.data!.revision)
    setChoices((old) => {const next = {...old}; if (!choice) delete next[id]; else next[id] = choice as 'historical' | 'current'; return next})
  }
  function choosePage(choice: 'historical' | 'current') {
    if (!coverage.data) return
    const eligible = coverage.data.items.filter((row) => !row.decision && row.id && row.current_category_status !== 'conflict' &&
      (choice === 'historical' ? row.historical_major && row.historical_minor && !(row.current_major && row.current_minor) : row.current_major && row.current_minor))
    const next = {...choices}
    for (const row of eligible) {
      if (Object.keys(next).length >= 500 && !next[row.id!]) break
      next[row.id!] = choice
    }
    setChoiceRevision(coverage.data.revision)
    setChoices(next)
    setError(Object.keys(next).length >= 500 ? '一次最多确认 500 个分类归属，请先提交这批' : '')
  }
  function detail(row: HistoryCoverageRow) {
    if (section === 'categories') return <><p>审核任务 {row.task_ids?.length || 0} · SKU {row.sku_count || 0} · 原路径 {row.source_path_count || 0} · 字段证据 {row.row_count || 0} · 问题 {row.issue_count || 0}</p><p className="mt-1">普通全局原路径 {row.ordinary_global_path_count || 0} · 已建议 {row.proposed_path_count || 0} · 已批准意向 {row.approved_intent_path_count || 0} · 未覆盖 {row.unresolved_path_count || 0}</p><p className="mt-1 text-slate-500">{row.scan_id ? `依据建议单 ${row.scan_id}` : '尚无匹配历史快照的建议单'}；此处为审批意向，不能计作迁移完成</p><details className="mt-1"><summary className="cursor-pointer">任务出处</summary>{row.task_ids?.map((id) => <p key={id} className="break-all">{id}</p>)}</details></>
    if (section === 'tasks') return <><p>SKU {row.sku_count || 0} · 原字段证据 {row.row_count || 0} · {row.approval_state || row.status} · {row.approved_at || '审核时间未记录'}</p>{row.deleted_task ? <p className="text-amber-800">任务记录已删除，保留审核产物追溯</p> : null}<details className="mt-1"><summary className="cursor-pointer">产物来源与缺失</summary>{(row.artifact_files || [row.artifact_file]).filter(Boolean).map((path) => <p key={path} className="break-all">{path}</p>)}{row.issues?.map((issue, index) => <p key={index} className="text-amber-800">{issue}</p>)}</details></>
    if (section === 'differences') return <><p>历史：{category(row.historical_major, row.historical_minor)}</p><p>Excel：{row.current_category_status === 'conflict' ? '多个分类冲突，待核对' : category(row.current_major, row.current_minor)}</p>{row.current_category_basis ? <p className="text-xs text-blue-800">{categoryBasis[row.current_category_basis] || row.current_category_basis}；Excel 大小类作为反查依据</p> : null}<p className="mt-1 text-slate-500">任务 {row.task_id} · SKU {row.sku}</p>{row.decision ? <p className="mt-1 text-emerald-800">已确认采用{row.decision.choice === 'historical' ? '历史' : 'Excel'}分类 · {row.decision.time} · IP {row.decision.source_ip}{row.decision.carried_forward ? ' · 原确认沿用（分类目标未变）' : ''}</p> : <p className="mt-1 text-amber-800">待确认执行归属</p>}<label className="mt-2 block">执行归属 <select aria-label={`执行归属 ${row.sku || row.id}`} className="rounded border bg-white p-2" value={choices[row.id!] || ''} disabled={!canDecide || row.current_category_status === 'conflict'} onChange={(event) => choose(row.id!, event.target.value)}><option value="">请选择</option><option value="historical" disabled={!row.historical_major || !row.historical_minor || Boolean(row.current_major && row.current_minor)}>采用历史分类{row.current_major && row.current_minor ? '（Excel 已匹配）' : ''}</option><option value="current" disabled={!row.current_major || !row.current_minor}>采用 Excel 分类</option></select></label><details className="mt-1"><summary className="cursor-pointer">差异与证据引用</summary><p>{row.reason}</p>{row.row_ids?.map((id) => <p key={id} className="break-all">{id}</p>)}</details></>
    if (section === 'delete_exceptions') {
      const actionLabel = row.suggestion_action ? ({migrate: '迁移职责', merge: '整合字段', split: '拆分去向', insufficient: '待判定'} as const)[row.suggestion_action] : ''
      const statusLabel = row.suggestion_status && row.suggestion_status !== 'not_scanned' ? ({pending: '待审批', needs_evidence: '待判定', approved_pending_execution: '已批准待执行'} as const)[row.suggestion_status] : ''
      return <><p>{row.source_type === 'category_rule' ? '分类删除规则' : '删除字段组'} · {row.scope || '未记录范围'}</p><p className="mt-1">适用分类：{category(row.major, row.minor)}</p><p className="mt-1 break-all">原字段：{(row.source_paths || [row.source_path]).join('；')}</p><p className="mt-1">删除原因：{row.delete_reason || '未填写'}</p><p className="mt-1 text-slate-600">已纳入与映射规则相同的 AI 历史巡检；无论建议迁移、拆分或整合，动作始终保持为删除。</p><p className={`mt-1 ${row.suggestion_status === 'not_scanned' ? 'text-amber-800' : 'text-blue-800'}`}>{row.suggestion_status === 'not_scanned' ? '尚无匹配当前历史版本的 AI 建议单' : `AI 建议：${actionLabel || '待判定'} · ${statusLabel || '处理中'}${row.scan_id ? ` · 建议单 ${row.scan_id}` : ''}`}</p></>
    }
    return <><p className="break-all">原路径：{row.source_path || '缺失'}</p><p className="break-all">历史处理：{row.historical_scope === 'unmapped' ? '原样保留（当时无映射）' : row.historical_scope === 'task_discard' ? '任务内丢弃' : `${row.historical_scope || '未知范围'} · ${row.mapping_action === 'delete' ? '删除' : row.historical_target_path || '目标未记录'}`}</p><p className="break-all">值：{typeof row.value === 'object' ? JSON.stringify(row.value) : String(row.value ?? '')}</p><p className="mt-1 break-all text-slate-500">任务 {row.task_id} · SKU {row.sku} · {row.source_file}</p><p className={row.current_major && row.current_minor ? 'mt-1 text-blue-800' : 'mt-1 text-amber-800'}>Excel 反查：{row.current_major && row.current_minor ? category(row.current_major, row.current_minor) : '无唯一对应'}{row.current_category_basis ? ` · ${categoryBasis[row.current_category_basis] || row.current_category_basis}` : ''}</p>{row.category_pending ? <p className="text-amber-800">分类差异待确认</p> : null}<p className="mt-1 break-all text-slate-500">证据：{row.evidence_id}</p><EvidenceFilePreview title={`历史 SKU ${row.sku || '未记录'}`} description={`任务 ${row.task_id} · ${row.source_path}`} markdown={row.markdown_available && /^history:[0-9a-f]{64}$/.test(row.evidence_id || '') ? `/api/field-evidence/${encodeURIComponent(row.evidence_id!)}/markdown` : ''} image={row.image_available && /^history:[0-9a-f]{64}$/.test(row.evidence_id || '') ? `${getApiBase().replace(/\/$/, '')}/api/global-ai-review/history/evidence/${encodeURIComponent(row.evidence_id!)}/image` : ''} />{row.source_path ? <button className="mt-2 text-blue-700 underline" onClick={() => onInspect(row.source_path!, row.major, row.minor)}>查询当前规则与证据</button> : null}</>
  }
  function gapTable() {
    return <div className="overflow-x-auto rounded border"><table className="w-full min-w-[780px] text-left text-xs">
      <caption className="sr-only">按任务处理的历史缺失清单</caption>
      <thead className="bg-slate-50"><tr><th className="w-1/4 p-3">任务与历史小类</th><th className="w-1/3 p-3">SKU 反查 Excel 大小类</th><th className="p-3">缺失原因与处理</th></tr></thead>
      <tbody>{gapGroups.map(({taskId, rows}) => {
        const eligible = Boolean(taskId && rows.every((row) => excludableGapReasons.has(row.reason || '')) && rows.some((row) => row.reason === 'legacy_approval_unknown' || row.reason === 'approval_scope_pending'))
        const minors = Array.from(new Set(rows.map((row) => row.minor).filter(Boolean)))
        const reasons = Array.from(new Set(rows.map((row) => row.reason).filter(Boolean)))
        const messages = Array.from(new Set(rows.map((row) => row.message).filter(Boolean)))
        const files = Array.from(new Set(rows.map((row) => row.artifact_file).filter(Boolean)))
        const skuEvidence = Array.from(new Map(rows.flatMap((row) => row.sku_evidence || []).map((item) => [`${item.sku}\u0000${item.major}\u0000${item.minor}\u0000${item.source}`, item])).values())
        const excelCategories = Array.from(new Set(rows.filter((row) => row.current_major && row.current_minor).map((row) => category(row.current_major, row.current_minor))))
        const conflicted = rows.some((row) => row.sku_evidence_status === 'conflict') || excelCategories.length > 1
        return <tr key={taskId} className="border-t align-top"><td className="break-all p-3">
          <p className="font-medium">{rows[0].task_name || '旧任务'}</p>
          {eligible ? <label className="mt-1 flex items-start gap-2"><input type="checkbox" aria-label={`不纳入任务 ${taskId}`} checked={gapTaskIds.includes(taskId)} disabled={!canExclude} onChange={() => toggleGapTask(taskId)} /><span>{taskId}</span></label> : <p className="mt-1">{taskId || '无法识别任务'}</p>}
          {rows[0].task_status ? <p className="mt-1 text-slate-500">任务执行状态：{rows[0].task_status}（不代表字段审核状态）</p> : null}
          {minors.length ? <p className="mt-1">历史小类：{minors.join('、')}</p> : null}
          <p className="mt-1 text-slate-500">{rows.length} 条缺失记录，同一任务一起处理</p>
        </td><td className="p-3">
          {conflicted ? <p className="font-medium text-amber-800">查到多个 Excel 分类，待人工核对</p> : excelCategories.length ? <p className="font-medium text-emerald-800">{excelCategories[0]}</p> : <p className="font-medium text-amber-800">尚无可确认的 Excel 分类</p>}
          {skuEvidence.length ? <details className="mt-1"><summary className="cursor-pointer">查看 {skuEvidence.length} 条 SKU 证据</summary><div className="mt-1 max-h-48 overflow-y-auto rounded border bg-white p-2">{skuEvidence.map((item, index) => <p key={`${item.sku}-${item.source}-${index}`} className="border-b py-1 last:border-b-0">SKU {item.sku} → {item.major && item.minor ? category(item.major, item.minor) : 'Excel 未匹配'} · {categoryBasis[item.source] || item.source}{item.artifact_file ? <span className="block break-all text-slate-500">{item.artifact_file}</span> : null}</p>)}</div></details> : <p className="mt-1 text-slate-500">旧产物或目录没有可追溯 SKU，无法凭小类名称直接认定。</p>}
        </td><td className="p-3">
          {reasons.map((reason) => <p key={reason} className="text-amber-800">{gapReasons[reason!] || reason}</p>)}
          {rows[0].task_status === 'pending' && reasons.some((reason) => reason === 'legacy_approval_unknown' || reason === 'legacy_category_pending') ? <p className="mt-1 text-amber-800">任务仍为 pending，但留有旧审核线索；是否曾人工审核需核对旧文件。缺少整任务审核凭证，不能当作已批准的字段映射。</p> : null}
          {messages.map((message) => <p key={message} className="mt-1 text-slate-600">{message}</p>)}
          {eligible ? <p className="mt-1 text-slate-600">缺少整任务审核凭证。确认本次不纳入巡检时可勾选；不代表认定当年从未审核。</p> : <p className="mt-1 text-slate-600">需先找回或修复审核产物，不能直接排除。</p>}
          {files.length ? <details className="mt-1"><summary className="cursor-pointer">查看旧文件</summary>{files.map((path) => <p key={path} className="break-all">{path}</p>)}</details> : null}
        </td></tr>
      })}{!gapGroups.length ? <tr><td colSpan={3} className="p-4 text-center text-slate-500">当前没有待处理缺口</td></tr> : null}</tbody>
    </table></div>
  }
  return <details className="rounded border bg-white p-3" onToggle={(event) => setOpen(event.currentTarget.open)}><summary className="cursor-pointer text-sm font-medium">历史覆盖核对 · 已审核原字段与旧任务缺口</summary>{open ? <div className="mt-3 space-y-3 text-sm">
    <p className="text-xs text-slate-500">原字段证据仅纳入字段审核已批准的任务；缺失清单单列旧任务的审核凭证问题。任务执行状态与字段审核状态分别核对。</p>
    {coverage.data ? <div className="flex flex-wrap gap-3 rounded bg-slate-50 p-2 text-xs"><span>已审核任务 {coverage.data.summary.approved_task_count || 0}</span><span>未纳入任务 {coverage.data.summary.excluded_task_count || 0}</span><span>历史品类 {coverage.data.summary.category_count || 0}</span><span>SKU {coverage.data.summary.sku_count || 0}</span><span>原字段证据 {coverage.data.summary.row_count || coverage.data.summary.evidence_row_count || 0}</span><span className="text-amber-800">缺失 {coverage.data.summary.gap_count || 0} · 分类待确认 {coverage.data.summary.pending_difference_count || 0}</span><span className="text-amber-800">删除规则 {coverage.data.summary.delete_exception_count || 0}</span></div> : null}
    <div className="flex flex-wrap items-center gap-2">{Object.entries(sections).map(([key, label]) => <Button key={key} size="sm" variant={section === key ? 'default' : 'outline'} disabled={decide.isPending} onClick={() => {setSection(key as HistorySection); resetPage()}}>{label}</Button>)}<input aria-label="搜索历史任务或品类" type="search" className="min-w-0 rounded border p-2" maxLength={200} value={search} placeholder="任务 / SKU / 分类 / 原路径" disabled={decide.isPending} onChange={(event) => {setSearch(event.target.value); resetPage()}} /><Button size="sm" variant="outline" disabled={coverage.isFetching || decide.isPending} onClick={async () => {try {const updated = await getHistoryCoverage(section, cursors[page], search, true); queryClient.setQueryData(['field-history-coverage', section, search, cursors[page]], updated); setError('')} catch (caught) {setError(errorText(caught))}}}>刷新覆盖</Button></div>
    {section === 'differences' ? <div className="flex flex-wrap items-center gap-2 rounded bg-amber-50 p-2 text-xs"><span>核对当前页后批量选择：</span><Button size="sm" variant="outline" disabled={!canDecide} onClick={() => choosePage('current')}>本页采用 Excel 分类</Button><Button size="sm" variant="outline" disabled={!canDecide} onClick={() => choosePage('historical')}>本页采用历史分类（仅 Excel 无对应）</Button></div> : null}
    {section === 'gaps' ? <div className="space-y-2 rounded bg-amber-50 p-3 text-xs">
      <p>对缺少整任务审核凭证的旧任务，可确认本次不纳入巡检；原始文件、旧规则和操作记录仍保留。缺失或无法读取的产物须先修复。</p>
      <div className="flex flex-wrap items-center gap-2"><Button size="sm" variant="outline" disabled={!canExclude} onClick={selectExcludableGapTasks}>勾选本页可排除任务</Button><Button size="sm" disabled={!canExclude || !gapTaskIds.length} onClick={() => excludeGapTasks.mutate()}>确认不纳入巡检（{gapTaskIds.length} 个任务）</Button>{gapTaskIds.length ? <Button size="sm" variant="outline" onClick={() => {setGapTaskIds([]); setGapRevision('')}}>清空选择</Button> : null}</div>
    </div> : null}
    {coverage.isLoading ? <p role="status">正在核对历史…</p> : null}{coverage.isError ? <p role="alert" className="text-red-700">{errorText(coverage.error)}</p> : null}{error ? <p role="alert" className="text-red-700">{error}</p> : null}{message ? <p role="status" className="text-emerald-800">{message}</p> : null}
    {Object.keys(choices).length ? <div className="flex flex-wrap gap-2"><span>已选择 {Object.keys(choices).length} 个分类归属 · 跨页保留</span><Button size="sm" disabled={!canDecide} onClick={() => decide.mutate()}>确认所选执行归属</Button><Button size="sm" variant="outline" disabled={decide.isPending} onClick={() => {setChoices({}); setChoiceRevision('')}}>清空归属选择</Button></div> : null}
    {coverage.data ? <><p className="text-xs text-slate-500">{sections[section]}：{coverage.data.total} 条{section === 'gaps' ? ` · 当前页 ${gapGroups.length} 个任务` : ''} · {loading ? '更新中…' : '分页查看全部'}</p>{section === 'gaps' ? gapTable() : <div className="overflow-x-auto rounded border"><table className="w-full min-w-[560px] text-left text-xs"><caption className="sr-only">历史覆盖清单</caption><thead className="bg-slate-50"><tr><th className="w-1/3 p-3">{section === 'tasks' ? '任务' : section === 'differences' ? 'SKU / 分类差异' : section === 'delete_exceptions' ? '删除规则范围' : '历史品类 / 来源'}</th><th className="p-3">覆盖与证据</th></tr></thead><tbody>{coverage.data.items.map((row, index) => <tr key={row.id || row.evidence_id || row.task_id || index} className="border-t align-top"><td className="break-all p-3">{section === 'tasks' ? row.task_id : section === 'differences' ? row.sku : section === 'delete_exceptions' ? `${row.scope || '未记录'} · ${category(row.major, row.minor)}` : category(row.major, row.minor)}</td><td className="p-3">{detail(row)}</td></tr>)}{!coverage.data.items.length ? <tr><td colSpan={2} className="p-4 text-center text-slate-500">当前筛选无记录</td></tr> : null}</tbody></table></div>}<div className="flex items-center gap-2"><Button size="sm" variant="outline" disabled={loading || !page || decide.isPending} onClick={() => setPage(page - 1)}>上一页</Button><span className="text-xs">第 {page + 1} 页</span><Button size="sm" variant="outline" disabled={loading || !coverage.data.next_cursor || decide.isPending} onClick={() => {setCursors([...cursors.slice(0, page + 1), coverage.data!.next_cursor!]); setPage(page + 1)}}>下一页</Button></div></> : null}
  </div> : null}</details>
}
