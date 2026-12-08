'use client'

import { useEffect, useRef, useState } from 'react'
import * as Dialog from '@radix-ui/react-dialog'
import Link from 'next/link'
import { useParams, useRouter } from 'next/navigation'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import axios from 'axios'
import { ArrowDown, ArrowUp, Download, Loader2, MessageSquare, Upload, X } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { Textarea } from '@/components/ui/textarea'
import { parseParameterPath } from '@/lib/parameter-path'
import { applyMeetingPreview, completeMeetingReview, downloadMeetingWorkbook, getMeetingReview,
  meetingEvidenceUrl, meetingQuestionImageUrl, MeetingState, MergeSetting, previewMeetingWorkbook,
  saveMeetingQuestion, saveMeetingSettings, startMeetingOperation } from '@/lib/meeting-review-api'

function message(error: unknown) {
  return axios.isAxiosError(error) ? String(error.response?.data?.detail || error.message) : String(error)
}

export default function MeetingReviewPage() {
  const { taskId } = useParams<{ taskId: string }>()
  const router = useRouter(); const client = useQueryClient()
  const [error, setError] = useState('')
  const [settings, setSettings] = useState<Record<string, MergeSetting>>({})
  const [corrections, setCorrections] = useState<Record<string, string>>({})
  const [orders, setOrders] = useState<Record<string, number[]>>({})
  const [dirty, setDirty] = useState(false)
  const [range, setRange] = useState<'all' | 'pending' | 'processed'>('all')
  const [selectedIds, setSelectedIds] = useState<number[]>([])
  const selectionTask = useRef('')
  const [questionField, setQuestionField] = useState<number | null>(null)
  const [questionText, setQuestionText] = useState('')
  const [savedImages, setSavedImages] = useState<string[]>([])
  const [newImages, setNewImages] = useState<{ file: File; url: string }[]>([])
  const query = useQuery({ queryKey: ['meeting-review', taskId], queryFn: () => getMeetingReview(taskId),
    refetchInterval: q => ['queued', 'running'].includes(q.state.data?.operation?.status || '') ? 1500 : false })
  const state = query.data
  const busy = ['queued', 'running'].includes(state?.operation?.status || '')
  useEffect(() => {
    if (state && !dirty) { setSettings(state.merge_settings || {}); setOrders(state.orders || {}); setCorrections({}) }
  }, [state?.revision, dirty]) // 后台轮询不能覆盖人工尚未保存的填写。
  useEffect(() => {
    if (state?.catalog && selectionTask.current !== taskId) {
      setSelectedIds(state.catalog.map(field => field.id))
      selectionTask.current = taskId
    }
  }, [state?.catalog, taskId])
  const action = useMutation({ mutationFn: (work: () => Promise<MeetingState>) => work(),
    onMutate: () => setError(''), onError: e => setError(message(e)),
    onSuccess: value => { setDirty(false); client.setQueryData(['meeting-review', taskId], value); client.invalidateQueries({ queryKey: ['meeting-review', taskId] }) } })
  if (query.isLoading) return <main className="p-8">正在读取会议审核…</main>
  if (!state) return <main className="p-8 text-red-700" role="alert">{message(query.error)}</main>
  const fields = new Map((state.export?.fields || []).map(field => [field.id, field]))
  const merges = state.applied?.merges || []
  const disabled = busy || action.isPending || state.stale || state.status === 'completed'
  const catalog = state.catalog || []
  const closeQuestion = () => {
    newImages.forEach(image => URL.revokeObjectURL(image.url))
    setNewImages([]); setQuestionField(null)
  }
  const openQuestion = (id: number) => {
    const question = state.questions?.[String(id)]
    setQuestionText(question?.text || ''); setSavedImages(question?.images || []); setNewImages([]); setQuestionField(id)
  }
  const addQuestionImages = (files: File[]) => {
    setNewImages(current => [...current, ...files.filter(file => file.type.startsWith('image/')).map(file => ({ file, url: URL.createObjectURL(file) }))])
  }
  const chooseRange = (next: typeof range) => {
    setRange(next)
    setSelectedIds(catalog.filter(field => next === 'all' || Boolean(field.processed) === (next === 'processed')).map(field => field.id))
  }
  const edit = (key: string, value: MergeSetting) => { setSettings(current => ({ ...current, [key]: value })); setDirty(true) }
  const save = () => action.mutate(() => saveMeetingSettings(taskId, state.revision, settings,
    Object.entries(corrections).map(([key, value]) => ({ key, value })), Object.keys(orders).length ? orders : undefined))
  const moveField = (scope: string, number: number, direction: number) => {
    const current = orders[scope]; const index = current.indexOf(number); const adjacent = index + direction
    if (adjacent < 0 || adjacent >= current.length) return
    const byId = new Map((state.target_inventory?.[scope] || []).map(item => [item.id, parseParameterPath(item.path)]))
    const left = byId.get(number)!; const right = byId.get(current[adjacent])!
    const level = left[0] !== right[0] ? 1 : left[1] !== right[1] ? 2 : 3
    const key = (id: number) => byId.get(id)!.slice(0, level).join('\u001f')
    const blocks: number[][] = []
    for (const id of current) {
      if (!blocks.length || key(blocks[blocks.length - 1][0]) !== key(id)) blocks.push([])
      blocks[blocks.length - 1].push(id)
    }
    const blockIndex = blocks.findIndex(block => block.includes(number)); const other = blockIndex + direction
    if (other < 0 || other >= blocks.length) return
    ;[blocks[blockIndex], blocks[other]] = [blocks[other], blocks[blockIndex]]
    setOrders(value => ({ ...value, [scope]: blocks.flat() })); setDirty(true)
  }
  return <main className="mx-auto max-w-[1500px] space-y-5 p-4 lg:p-8">
    <div className="flex flex-wrap items-center justify-between gap-3">
      <div><Link className="text-sm text-blue-700 underline" href={`/run/${taskId}/mapping-review`}>返回字段审核</Link>
        <h1 className="mt-2 text-2xl font-semibold">会议字段审核</h1>
        <p className="mt-1 text-sm text-slate-600">会议决定字段关系，AI按各SKU原值拆分填入，并生成字段顺序。</p></div>
      <div className="flex gap-2"><Button variant="outline" disabled={dirty || action.isPending} onClick={() => query.refetch()}>刷新状态</Button><Button variant="outline" asChild><Link href={`/run/${taskId}`}>查看任务</Link></Button></div>
    </div>
    {(error || state.operation?.error || state.stale) && <p role="alert" className="rounded border border-red-200 bg-red-50 p-3 text-red-800">{error || (state.stale ? '规则或任务来源已变化，请重新导出会议表并预览。' : state.operation?.error)}</p>}
    {state.status === 'completed' && <p role="status" className="rounded border border-green-200 bg-green-50 p-3 text-green-800">会议审核已保存。可在任务页查看审核表与参数填写导入表的生成进度。</p>}
    {busy && <div role="status" className="flex items-center gap-3 rounded bg-blue-50 p-3"><Loader2 className="h-4 w-4 animate-spin" />
      {state.operation?.kind === 'export' ? '正在排序并生成会议表' : '正在生成拆值及最终排序'} · {state.operation?.progress}%
      <Button variant="outline" size="sm" onClick={() => action.mutate(() => startMeetingOperation(taskId, 'cancel', state.revision))}>取消操作</Button></div>}
    {state.inherited && <p className="rounded bg-blue-50 p-3 text-sm">已带入本小类批准过的转换方法。请为本任务生成实际参数值并核对。</p>}
    <Card><CardHeader><CardTitle>1. 导出并填写会议表</CardTitle><CardDescription>沿用字段审核顺序；每个小类一个工作表。原图嵌入 Excel，已处理字段沿用已有决定，未处理字段可分批导入。</CardDescription></CardHeader>
      <CardContent className="space-y-3">
        <div className="flex flex-wrap items-center gap-2">{([['all', '全部'], ['pending', '未处理'], ['processed', '已处理']] as const).map(([value, label]) =>
          <Button key={value} size="sm" variant={range === value ? 'default' : 'outline'} aria-pressed={range === value} onClick={() => chooseRange(value)}>{label} {catalog.filter(field => value === 'all' || Boolean(field.processed) === (value === 'processed')).length}</Button>)}
          <span className="text-sm text-slate-600">已勾选 {selectedIds.length} 项 · 尚需确认 {state.remaining_count ?? 0} 项</span></div>
        <div className="max-h-72 overflow-y-auto rounded border">{catalog.map(field => <div key={field.id} className="flex items-center gap-2 border-b px-3 py-2 text-sm last:border-0">
          <input type="checkbox" aria-label={`导出原字段 ${field.source}`} checked={selectedIds.includes(field.id)} onChange={event => setSelectedIds(current => event.target.checked ? [...current, field.id] : current.filter(id => id !== field.id))} />
          <span className="min-w-0 flex-1 break-all">{field.major} / {field.minor} · {field.source}</span>
          <span className={field.processed ? 'text-emerald-700' : 'text-amber-700'}>{field.processed ? '已处理' : '未处理'}</span>
          <Button size="sm" variant="ghost" disabled={disabled} aria-label={`填写疑问 ${field.source}`} onClick={() => openQuestion(field.id)}><MessageSquare className="mr-1 h-3.5 w-3.5" />疑问{state.questions?.[String(field.id)]?.rendered ? ' ✓' : ''}</Button>
        </div>)}{!catalog.length && <p className="p-3 text-sm text-slate-500">没有可导出的原字段。</p>}</div>
        <div className="flex flex-wrap gap-3">
        <Button disabled={busy || action.isPending || state.status === 'completed' || dirty || !selectedIds.length} onClick={() => action.mutate(() => startMeetingOperation(taskId, 'export', state.revision, selectedIds))}>生成所选字段会议表</Button>
        {state.export?.artifact && <Button variant="outline" onClick={() => downloadMeetingWorkbook(taskId, state.export!.export_id).catch(e => setError(message(e)))}><Download className="mr-2 h-4 w-4" />下载会议Excel</Button>}
        <Button variant="outline" asChild disabled={disabled || !state.export || dirty}><label className="cursor-pointer"><Upload className="mr-2 h-4 w-4" />上传并预览
          <input aria-label="上传会议审核Excel" type="file" accept=".xlsx" className="sr-only" disabled={disabled || !state.export || dirty}
            onChange={event => { const file = event.target.files?.[0]; if (file) action.mutate(() => previewMeetingWorkbook(taskId, file)); event.target.value = '' }} /></label></Button>
        </div>
      </CardContent></Card>
    <Dialog.Root open={questionField !== null} onOpenChange={open => { if (!open) closeQuestion() }}><Dialog.Portal><Dialog.Overlay className="fixed inset-0 z-50 bg-slate-950/60" /><Dialog.Content className="fixed left-1/2 top-1/2 z-50 w-[calc(100%-2rem)] max-w-2xl -translate-x-1/2 -translate-y-1/2 rounded-xl bg-white p-5 shadow-xl">
      <Dialog.Title className="font-semibold">原字段疑问</Dialog.Title><Dialog.Description className="mb-3 break-all text-sm text-slate-600">{catalog.find(field => field.id === questionField)?.source}；文字和图片将合成为图片放入 Excel 的“疑问”列。</Dialog.Description>
      <Textarea aria-label="疑问文字与图片粘贴区" className="min-h-32" value={questionText} onChange={event => setQuestionText(event.target.value)} onPaste={event => {
        const images = Array.from(event.clipboardData.files).filter(file => file.type.startsWith('image/'))
        if (images.length) { const pastedText = event.clipboardData.getData('text/plain'); event.preventDefault(); setQuestionText(value => value + pastedText); addQuestionImages(images) }
      }} placeholder="输入或粘贴文字；也可直接在此粘贴图片" />
      <div className="mt-3 flex flex-wrap gap-2">{savedImages.map(id => <div key={id} className="relative"><img alt="已保存的疑问图片" className="h-24 w-24 rounded border object-contain" src={meetingQuestionImageUrl(taskId, questionField!, id)} /><Button size="icon" variant="ghost" className="absolute right-0 top-0 h-6 w-6 bg-white" aria-label="移除已保存图片" onClick={() => setSavedImages(current => current.filter(value => value !== id))}><X className="h-3 w-3" /></Button></div>)}
        {newImages.map(image => <div key={image.url} className="relative"><img alt="新粘贴的疑问图片" className="h-24 w-24 rounded border object-contain" src={image.url} /><Button size="icon" variant="ghost" className="absolute right-0 top-0 h-6 w-6 bg-white" aria-label="移除新图片" onClick={() => { URL.revokeObjectURL(image.url); setNewImages(current => current.filter(value => value.url !== image.url)) }}><X className="h-3 w-3" /></Button></div>)}</div>
      <div className="mt-4 flex justify-end gap-2"><Button variant="outline" onClick={closeQuestion}>取消</Button><Button disabled={action.isPending || savedImages.length + newImages.length > 6 || questionText.length > 4000} onClick={() => { const id = questionField!; action.mutate(() => saveMeetingQuestion(taskId, id, state.revision, questionText, savedImages, newImages.map(image => image.file)), { onSuccess: closeQuestion }) }}>保存疑问</Button></div>
    </Dialog.Content></Dialog.Portal></Dialog.Root>
    {state.preview && <Card><CardHeader><CardTitle>2. 核对会议决定</CardTitle><CardDescription>应用后先保存到任务草稿，最后确认时保存正式小类规则。“忽略”仅本任务生效。</CardDescription></CardHeader><CardContent>
      <p className="mb-3 text-sm">{Object.entries(state.preview.counts).map(([label, count]) => `${label} ${count}项`).join(' · ')}</p>
      <details className="mb-4"><summary className="cursor-pointer text-sm text-blue-700">展开字段变化</summary><div className="mt-3 max-h-96 overflow-auto"><table className="w-full text-left text-sm"><thead><tr><th>原字段</th><th>处理方式</th><th>最新字段</th><th>备注</th></tr></thead><tbody>
        {Object.entries(state.preview.decisions).flatMap(([id, decisions]) => decisions.map((decision, index) => <tr key={`${id}-${index}`} className="border-t align-top"><td className="p-2">{id} · {fields.get(Number(id))?.source}</td><td className="p-2">{decision.action}</td><td className="p-2">{decision.target || '本任务忽略'}</td><td className="p-2">{decision.note}</td></tr>))}</tbody></table></div></details>
      <Button disabled={disabled || dirty || state.last_applied_preview_id === state.preview.id || state.applied?.id === state.preview.id} onClick={() => action.mutate(() => applyMeetingPreview(taskId, state.preview!.id, state.revision))}>
        {state.last_applied_preview_id === state.preview.id || state.applied?.id === state.preview.id ? '本批已累计' : '确认本批并累计'}</Button>
    </CardContent></Card>}
    {state.applied && <Card><CardHeader><CardTitle>3. 合并设置与AI拆值</CardTitle><CardDescription>合并方式、来源次序由人工确认；拼接使用“名称：值”，缺值跳过。AI只填写会议指定的字段。</CardDescription></CardHeader><CardContent className="space-y-5">
      {merges.map(group => {
        const config = settings[group.key]
        const order = config?.order || group.sources
        return <fieldset key={group.key} className="space-y-3 rounded border p-4"><legend className="px-2 font-medium">{group.major} / {group.minor} · {group.target}</legend>
          <label className="flex items-center gap-2 text-sm">合并方式<select aria-label={`${group.target}合并方式`} className="rounded border bg-white p-2" value={config?.mode || ''} disabled={disabled}
            onChange={e => { if (e.target.value) edit(group.key, { mode: e.target.value as MergeSetting['mode'], order,
              labels: config?.labels || Object.fromEntries(group.sources.map(id => [String(id), parseParameterPath(fields.get(id)!.source).at(-1)!])) }) }}>
            <option value="">请选择</option><option value="priority">按优先级取首个非空值</option><option value="concat">多个来源按顺序拼接</option></select></label>
          <p className="text-xs text-slate-500">请核对下面的来源次序并保存确认。</p>
          {order.map((id, index) => <div key={id} className="flex flex-wrap items-center gap-2 text-sm"><span className="min-w-0 flex-1">{index + 1}. {fields.get(id)?.source}</span>
            {config?.mode === 'concat' && <Input className="w-48" aria-label={`${id}拼接标签`} disabled={disabled} value={config.labels[String(id)] || ''} onChange={e => edit(group.key, { ...config, labels: { ...config.labels, [String(id)]: e.target.value } })} />}
            <Button variant="outline" size="sm" aria-label={`${id}来源上移`} disabled={disabled || !config || index === 0} onClick={() => { const next = [...order]; [next[index - 1], next[index]] = [next[index], next[index - 1]]; edit(group.key, { ...config!, order: next }) }}><ArrowUp className="h-3 w-3" /></Button>
            <Button variant="outline" size="sm" aria-label={`${id}来源下移`} disabled={disabled || !config || index === order.length - 1} onClick={() => { const next = [...order]; [next[index + 1], next[index]] = [next[index], next[index + 1]]; edit(group.key, { ...config!, order: next }) }}><ArrowDown className="h-3 w-3" /></Button>
          </div>)}</fieldset>
      })}
      <div className="flex flex-wrap gap-3"><Button variant="outline" disabled={disabled || !dirty} onClick={save}>保存设置与修正</Button>
        <Button disabled={disabled || dirty} onClick={() => action.mutate(() => startMeetingOperation(taskId, 'prepare', state.revision))}>生成 / 继续AI拆值与排序</Button></div>
      {state.operation?.message && <p role="status" className="text-sm text-amber-800">{state.operation.message}</p>}
      {!!Object.keys(state.values || {}).length && <div className="max-h-[600px] overflow-auto"><table className="w-full min-w-[1000px] text-left text-sm"><thead><tr>{['SKU', '原字段及原值', '取值依据', '最新字段', '填写值', '状态', '原图'].map(label => <th key={label} className="p-2">{label}</th>)}</tr></thead><tbody>
        {Object.values(state.values!).map(value => <tr key={value.key} className={`border-t align-top ${value.status === 'needs_review' ? 'bg-amber-50' : ''}`}><td className="p-2">{value.sku}</td><td className="max-w-sm whitespace-pre-wrap p-2">{value.source}<br />{value.original_value}</td><td className="max-w-xs whitespace-pre-wrap p-2">{value.evidence}</td><td className="p-2">{value.target}</td>
          <td className="p-2"><Input aria-label={`${value.sku} ${value.target}填写值`} disabled={disabled} value={corrections[value.key] ?? value.value} onChange={e => { setCorrections(current => ({ ...current, [value.key]: e.target.value })); setDirty(true) }} />
            {value.status === 'needs_review' && <Button variant="ghost" size="sm" disabled={disabled} onClick={() => { setCorrections(current => ({ ...current, [value.key]: current[value.key] ?? value.value })); setDirty(true) }}>确认当前值 / 空值</Button>}</td>
          <td className="p-2">{{ extracted: '已提取', not_present: '未提供', needs_review: '待确认', manual: '人工确认' }[value.status]}</td>
          <td className="p-2"><a target="_blank" rel="noreferrer" className="text-blue-700 underline" href={meetingEvidenceUrl(taskId, value.evidence_id)}>查看原图</a></td></tr>)}</tbody></table></div>}
    </CardContent></Card>}
    {state.target_inventory && <Card><CardHeader><CardTitle>4. 核对最终字段顺序</CardTitle><CardDescription>可人工上移、下移。跨层级移动时整体移动区块，保持一级和二级连续。</CardDescription></CardHeader><CardContent className="space-y-5">
      {!!Object.keys(state.results || {}).length && <details><summary className="cursor-pointer text-sm text-blue-700">核对各SKU最终参数值（含合并结果）</summary><div className="mt-3 max-h-96 overflow-auto"><table className="w-full text-left text-sm"><thead><tr><th className="p-2">SKU</th><th className="p-2">最终字段</th><th className="p-2">实际参数值</th></tr></thead><tbody>{Object.entries(state.results!).flatMap(([key, result]) => result.parameters.map((parameter, index) => <tr key={`${key}-${index}`} className="border-t align-top"><td className="p-2">{result.sku}</td><td className="p-2">{[parameter.一级, parameter.二级, parameter.参数名称].join(' / ')}</td><td className="whitespace-pre-wrap p-2">{parameter.参数值 || '未提供'}</td></tr>))}</tbody></table></div></details>}
      {Object.entries(state.target_inventory).map(([scope, inventory]) => { const byId = new Map(inventory.map(item => [item.id, item.path])); return <section key={scope}><h2 className="mb-2 font-medium">{(JSON.parse(scope) as string[]).join(' / ')}</h2>
        {(orders[scope] || []).map((id, index, ids) => <div key={id} className="flex items-center gap-2 border-t py-2 text-sm"><span className="flex-1">{index + 1}. {byId.get(id)}</span><Button variant="outline" size="sm" aria-label={`${byId.get(id)}上移`} disabled={disabled || index === 0} onClick={() => moveField(scope, id, -1)}><ArrowUp className="h-3 w-3" /></Button><Button variant="outline" size="sm" aria-label={`${byId.get(id)}下移`} disabled={disabled || index === ids.length - 1} onClick={() => moveField(scope, id, 1)}><ArrowDown className="h-3 w-3" /></Button></div>)}</section> })}
      <Button variant="outline" disabled={disabled || !dirty} onClick={save}>保存调整</Button>
    </CardContent></Card>}
    {state.applied && <div className="flex flex-wrap items-center gap-4 rounded border bg-white p-4"><Button disabled={disabled || dirty || state.status !== 'prepared'} onClick={() => action.mutate(async () => { const value = await completeMeetingReview(taskId, state.revision); router.push(`/run/${taskId}`); return value })}>{state.status === 'completed' ? '会议审核已保存' : '确认审核并保存小类'}</Button><span className="text-sm text-slate-600">保存字段规则与顺序，继续生成审核表和参数填写导入表。</span></div>}
  </main>
}
