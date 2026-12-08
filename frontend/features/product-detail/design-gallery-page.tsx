'use client'

import { useEffect, useMemo, useRef, useState } from 'react'
import Link from 'next/link'
import { useParams, useRouter } from 'next/navigation'
import { ArrowLeft, ChevronDown, ChevronUp, Search } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Textarea } from '@/components/ui/textarea'
import {
  designGalleryImage, getDesignGallery, normalizeDesignGallerySkus, publishDesignGallery, regenerateDesignGallery, retryDesignGallery,
  type DesignGalleryRecord, type DesignGalleryStatus,
} from '@/lib/api'
import { parseParameterPath } from '@/lib/parameter-path'
import { parseSkuInput } from '@/lib/sku-input'
import { updateProductDetailSearch, useProductDetailSearch } from './location-state'
import GalleryFields from './design-gallery-fields'

type ViewSettings = { width: number; height: number; locations: string[]; skuInput: string; skus: string[] }
type Preview = NonNullable<DesignGalleryRecord['thumb']>
const defaultSettings: ViewSettings = { width: 240, height: 600, locations: [], skuInput: '', skus: [] }
const workbench = '/product-detail-generator/templates'
const gallerySettingsPrefix = 'parameter-gallery-settings:'
const collator = new Intl.Collator('zh-CN', { numeric: true })

function screenshotReview(batchId: string, record?: DesignGalleryRecord, edit = false) {
  const path = '/product-detail-generator/batch/' + encodeURIComponent(batchId)
  if (!record) return path
  return path + '?' + new URLSearchParams({
    record: record.record_id, view: 'images', ...(edit ? { panel: 'template' } : {}),
  })
}

function message(error: unknown, fallback: string) {
  const detail = (error as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail
  return typeof detail === 'string' ? detail : fallback
}

function segments(heights: number[]) {
  let top = 0
  return heights.map((height, index) => {
    const result = { page: index + 1, top, height }
    top += height
    return result
  })
}

function position(preview: Preview, locations: string[]) {
  for (let index = locations.length - 1; index >= 0; index--) {
    const top = preview.anchors[locations[index]]
    if (typeof top === 'number') return top
  }
  return 0
}

function Thumbnail({ taskId, record, settings }: { taskId: string; record: DesignGalleryRecord; settings: ViewSettings }) {
  const preview = record.draft?.thumb ?? record.thumb
  if (!preview) {
    return <div className="grid min-h-24 place-items-center bg-slate-50 px-2 text-sm text-slate-600"
      style={{ aspectRatio: 800 / settings.height }}>
      {record.error ? '缩略图生成失败' : '等待缩略图'}
    </div>
  }
  const pages = segments(preview.pages)
  const start = position(preview, settings.locations)
  const total = preview.pages.reduce((sum, height) => sum + height, 0)
  const height = Math.max(1, Math.min(settings.height, total - start))
  return <div className="relative overflow-hidden bg-white" style={{ aspectRatio: preview.width / height }}
    aria-label={`原图第 ${start} 至 ${start + height} 像素`} data-image-top={start} data-image-height={height}>
    {pages.filter(page => page.top + page.height > start && page.top < start + height).map(page =>
      // A crop only moves the existing page images. Page height stays in source pixels.
      // eslint-disable-next-line @next/next/no-img-element
      <img key={page.page} src={designGalleryImage(taskId, record.key, record.draft ? 'draft' : 'thumb', page.page, false,
        record.draft?.version ?? record.image_version)} alt="" loading="lazy" decoding="async"
        className="absolute left-0 w-full max-w-none" style={{
          top: `${(page.top - start) / height * 100}%`, height: `${page.height / height * 100}%`,
        }} />,
    )}
  </div>
}

function RecordDialog({ taskId, record, start, onClose, onEdit }: {
  taskId: string; record: DesignGalleryRecord; start: number; onClose: () => void; onEdit: () => Promise<void>
}) {
  const dialog = useRef<HTMLDialogElement>(null)
  const scroll = useRef<HTMLDivElement>(null)
  const picture = useRef<HTMLDivElement>(null)
  const [editing, setEditing] = useState(false)
  const [error, setError] = useState('')
  const preview = record.draft?.thumb ?? record.thumb
  const jpg = record.draft ? null : record.jpg
  useEffect(() => {
    const element = dialog.current
    element?.showModal()
    return () => element?.close()
  }, [])
  useEffect(() => {
    if (preview && scroll.current && picture.current) {
      scroll.current.scrollTop = start * picture.current.clientWidth / preview.width
    }
  }, [preview, start])
  return <dialog ref={dialog} aria-labelledby="gallery-record-title" onCancel={event => { event.preventDefault(); onClose() }}
    className="m-auto w-[min(95vw,900px)] rounded-xl border border-slate-200 bg-white p-0 shadow-xl backdrop:bg-slate-950/45">
    <div className="flex flex-wrap items-center justify-between gap-2 border-b px-4 py-3">
      <h2 id="gallery-record-title" className="font-semibold">{record.sku} · 生成图</h2>
      <div className="flex gap-2">
        {record.batch_id && <Link className="self-center text-sm text-cyan-800 underline"
          href={screenshotReview(record.batch_id, record)}>审核截图归属</Link>}
        <Button size="sm" variant="outline" disabled={editing} onClick={async () => {
          setEditing(true)
          setError('')
          try { await onEdit() }
          catch (cause) { setError(message(cause, '无法打开 SKU 编辑')); setEditing(false) }
        }}>编辑此 SKU</Button>
        <Button size="sm" variant="outline" onClick={onClose}>关闭</Button>
      </div>
    </div>
    {error && <p role="alert" className="px-4 py-2 text-sm text-rose-700">{error}</p>}
    {jpg ? <div className="flex flex-wrap gap-x-4 gap-y-2 border-b px-4 py-2 text-sm">
      {Array.from({ length: jpg }, (_, index) => <a key={index} className="text-cyan-800 underline"
        href={designGalleryImage(taskId, record.key, 'jpg', index + 1, true, record.image_version)}>下载第 {index + 1} 页 JPG</a>)}
    </div> : <p className="px-4 py-2 text-sm text-slate-600">{record.draft ? '草稿预览 · 生成正式 JPG 后可下载及写回' : record.error || '正式 JPG 准备中'}</p>}
    <div ref={scroll} className="max-h-[70vh] overflow-auto bg-slate-100">
      {preview && <div ref={picture} className="mx-auto bg-white" style={{ maxWidth: preview.width }}>
        {preview.pages.map((height, index) =>
          // eslint-disable-next-line @next/next/no-img-element
          <img key={index} className="block h-auto w-full" width={preview.width} height={height}
            src={designGalleryImage(taskId, record.key, record.draft ? 'draft' : jpg ? 'jpg' : 'thumb', index + 1, false,
              record.draft?.version ?? record.image_version)}
            alt={`${record.sku} 参数图第 ${index + 1} 页`} />)}
      </div>}
    </div>
  </dialog>
}

export default function DesignGalleryPage() {
  const { taskId } = useParams<{ taskId: string }>()
  const router = useRouter()
  const locationSearch = useProductDetailSearch()
  const selectedKey = new URLSearchParams(locationSearch).get('record')
  const [task, setTask] = useState<DesignGalleryStatus | null>(null)
  const [records, setRecords] = useState<Map<string, DesignGalleryRecord>>(new Map())
  const cursor = useRef(0)
  const [query, setQuery] = useState('')
  const [filterOpen, setFilterOpen] = useState(false)
  const [filterBusy, setFilterBusy] = useState(false)
  const [filterError, setFilterError] = useState('')
  const [pollVersion, pollAgain] = useState(0)
  const [error, setError] = useState('')
  const [panelNotice, setPanelNotice] = useState('')
  const [fieldMode, setFieldMode] = useState<'rename' | 'create' | null>(null)
  const [fieldStatus, setFieldStatus] = useState('')
  const [retrying, setRetrying] = useState<string[]>([])
  const [checked, setChecked] = useState<string[]>([])
  const [confirmKeys, setConfirmKeys] = useState<string[]>([])
  const confirmDialog = useRef<HTMLDialogElement>(null)
  const [submitting, setSubmitting] = useState(false)
  const [stored, setStored] = useState<{ task: string; data: ViewSettings } | null>(null)
  const settingsReady = stored?.task === taskId
  const settings = settingsReady ? stored.data : defaultSettings
  const selected = selectedKey ? records.get(selectedKey) : undefined
  const skuInput = settings.skuInput
  const skuTokens = useMemo(() => parseSkuInput(skuInput), [skuInput])

  useEffect(() => {
    let data = defaultSettings
    try {
      const raw = localStorage.getItem(gallerySettingsPrefix + taskId)
      if (raw) {
        const saved = JSON.parse(raw) as Partial<ViewSettings>
        const skus = Array.isArray(saved.skus) ? saved.skus.filter(sku => typeof sku === 'string' && sku) : []
        data = {
          width: saved.width && saved.width >= 120 && saved.width <= 480 ? saved.width : defaultSettings.width,
          height: saved.height && saved.height >= 100 && saved.height <= 3000 ? saved.height : defaultSettings.height,
          locations: Array.isArray(saved.locations) ? saved.locations.filter(path => typeof path === 'string') : [],
          skuInput: typeof saved.skuInput === 'string' ? saved.skuInput : skus.join('\n'),
          skus,
        }
      }
    } catch { /* Browser storage may be disabled. */ }
    setStored({ task: taskId, data })
    setFilterOpen(false)
    setFilterBusy(false)
    setFilterError('')
    cursor.current = 0
    setRecords(new Map())
    setTask(null)
    setChecked([])
    setConfirmKeys([])
  }, [taskId])

  useEffect(() => {
    if (confirmKeys.length) confirmDialog.current?.showModal()
  }, [confirmKeys])

  useEffect(() => {
    if (stored?.task !== taskId) return
    try { localStorage.setItem(gallerySettingsPrefix + taskId, JSON.stringify(stored.data)) }
    catch { /* Keep controls available for the current page. */ }
  }, [stored, taskId])

  useEffect(() => {
    if (!settingsReady || !skuTokens.length) return
    const request = new AbortController()
    setFilterBusy(true)
    const timer = window.setTimeout(async () => {
      try {
        const { skus } = await normalizeDesignGallerySkus(skuTokens, request.signal)
        if (!request.signal.aborted) {
          setStored(previous => previous?.task === taskId && previous.data.skuInput === skuInput
            ? { task: taskId, data: { ...previous.data, skus } } : previous)
        }
      } catch {
        if (!request.signal.aborted) setFilterError('暂时无法规范化 SKU，已按输入的编号匹配')
      } finally {
        if (!request.signal.aborted) setFilterBusy(false)
      }
    }, 250)
    return () => { window.clearTimeout(timer); request.abort() }
  }, [settingsReady, skuTokens, skuInput, taskId])

  useEffect(() => {
    let timeout: number | undefined
    const cancel = new AbortController()
    async function poll() {
      try {
        const next = await getDesignGallery(taskId, cursor.current, cancel.signal)
        if (cancel.signal.aborted) return
        cursor.current = next.version
        setTask(next)
        if (next.records.length) {
          setRecords(previous => {
            const merged = new Map(previous)
            for (const item of next.records) merged.set(item.key, item)
            return merged
          })
          const finished = new Set(next.records.filter(row => row.error || row.jpg).map(row => row.key))
          setRetrying(previous => previous.filter(key => !finished.has(key)))
        }
        setError('')
        const hasWork = next.running || next.publications?.some(item => item.status === 'queued')
        if (hasWork || document.visibilityState === 'visible') timeout = window.setTimeout(poll, hasWork ? 1000 : 3500)
      } catch (cause) {
        if (cancel.signal.aborted) return
        setError(message(cause, '暂时无法获取生成进度'))
        const status = (cause as { response?: { status?: number } })?.response?.status
        if (status !== 404) timeout = window.setTimeout(poll, 3000)
      }
    }
    void poll()
    return () => { cancel.abort(); window.clearTimeout(timeout) }
  }, [taskId, pollVersion])

  useEffect(() => {
    const refresh = () => pollAgain(value => value + 1)
    window.addEventListener('focus', refresh)
    const channel = typeof BroadcastChannel === 'undefined' ? undefined : new BroadcastChannel(`parameter-gallery:${taskId}`)
    if (channel) channel.onmessage = refresh
    return () => { window.removeEventListener('focus', refresh); channel?.close() }
  }, [taskId])

  useEffect(() => {
    if (selectedKey && task && !task.running && !selected) {
      updateProductDetailSearch({ record: null }, true)
      setPanelNotice('链接中的 SKU 已不在当前预览中')
    }
  }, [selectedKey, task, selected])

  const { groups, paths, failures, matched } = useMemo(() => {
    const groups = new Map<string, Map<string, DesignGalleryRecord[]>>()
    const paths = new Map<string, number>()
    const failures: DesignGalleryRecord[] = []
    const wanted = new Set(settings.skus)
    const matched = new Set<string>()
    for (const record of Array.from(records.values())) {
      if (wanted.size && !wanted.has(record.sku)) continue
      if (wanted.size) matched.add(record.sku)
      const [major = '未分类', minor = '未分小类'] = record.category
      const small = groups.get(major) ?? new Map<string, DesignGalleryRecord[]>()
      const bucket = small.get(minor) ?? []
      if (!groups.has(major)) groups.set(major, small)
      if (!small.has(minor)) small.set(minor, bucket)
      bucket.push(record)
      if (record.error) failures.push(record)
      for (const path of Object.keys((record.draft?.thumb ?? record.thumb)?.anchors ?? {})) paths.set(path, (paths.get(path) ?? 0) + 1)
    }
    return { groups, paths, failures, matched }
  }, [records, settings.skus])
  const publications = new Map(task?.publications?.map(item => [item.key, item]))
  const eligible = Array.from(records.values()).filter(record => record.jpg && !record.error && !record.draft &&
    (!settings.skus.length || matched.has(record.sku)) &&
    publications.get(record.key)?.status !== 'queued')
  const checkedKeys = new Set(checked)
  const selectedForPublish = eligible.filter(record => checkedKeys.has(record.key))
  const search = query.trim().normalize('NFKC').toLocaleLowerCase()
  const choices = useMemo(() => search ? Array.from(paths).map(([path, count]) => ({
    path, count, parts: parseParameterPath(path),
  })).filter(({ parts }) => (
    parts.join(' / ').normalize('NFKC').toLocaleLowerCase().includes(search) ||
    parts.join('.').normalize('NFKC').toLocaleLowerCase().includes(search)
  )).sort((a, b) => Number(b.parts.at(-1)?.normalize('NFKC').toLocaleLowerCase() === search) -
    Number(a.parts.at(-1)?.normalize('NFKC').toLocaleLowerCase() === search) ||
    collator.compare(a.path, b.path)) : [], [search, paths])

  function adjust(values: Partial<ViewSettings>) {
    setStored(previous => ({ task: taskId, data: {
      ...(previous?.task === taskId ? previous.data : defaultSettings), ...values,
    } }))
  }

  function editSkuInput(input: string) {
    const skus = parseSkuInput(input)
    adjust({ skuInput: input, skus })
    setFilterBusy(skus.length > 0)
    setFilterError('')
    setChecked([])
  }

  async function publish() {
    setSubmitting(true)
    setPanelNotice('')
    try {
      await publishDesignGallery(taskId, confirmKeys)
      setChecked([])
      setConfirmKeys([])
      pollAgain(value => value + 1)
    } catch (cause) {
      setPanelNotice(message(cause, '无法开始写回飞书'))
      setConfirmKeys([])
    } finally { setSubmitting(false) }
  }

  function locate(path: string) {
    adjust({ locations: [...settings.locations.filter(value => value !== path), path] })
    setQuery('')
  }

  async function retry(record: DesignGalleryRecord, fresh = false) {
    setRetrying(previous => [...previous, record.key])
    setPanelNotice('')
    try {
      if (fresh) await regenerateDesignGallery(taskId, record.key)
      else await retryDesignGallery(taskId, record.key)
      pollAgain(value => value + 1)
    } catch (cause) {
      setPanelNotice(message(cause, '无法重试该 SKU'))
      setRetrying(previous => previous.filter(key => key !== record.key))
    }
  }

  async function openEditor(record: DesignGalleryRecord) {
    if (record.batch_id) {
      router.push(screenshotReview(record.batch_id, record, true))
      return
    }
    router.push(workbench + '?' + new URLSearchParams({ gallery: taskId, table: record.source, record: record.record_id }))
  }

  const tableNames = new Map(task?.tables.map(table => [table.id, table.name]))
  const fieldTables = task?.tables.filter(table => table.fields_available) ?? []
  const latest = settings.locations.at(-1)
  const missingSkus = task?.ready && !filterBusy ? settings.skus.filter(sku => !matched.has(sku)) : []
  return <main className="min-h-screen bg-slate-50 text-slate-900">
    <header className="sticky top-0 z-10 space-y-3 border-b border-slate-200 bg-white px-4 py-4 sm:px-6">
      <div className="flex flex-wrap items-center gap-x-5 gap-y-2">
        <Link href={workbench} className="inline-flex items-center gap-1.5 text-sm text-cyan-800 hover:underline">
          <ArrowLeft className="h-4 w-4" />模板工作台
        </Link>
        <h1 className="text-xl font-semibold">参数图缩略图预览</h1>
        {task && <span className="text-sm text-slate-600">{task.scope === 'table' ? '当前数据表' : '整个多维表'}
          {task.targets > 0 && ` · 已读取 ${task.scanned} / ${task.targets} 张表`}</span>}
        {task?.image_source_mode === 'extract' && <span className="text-sm text-slate-600">自动截图</span>}
      </div>
      <div className="flex flex-wrap items-start gap-x-3 gap-y-1">
        <label htmlFor="gallery-sku-input" className="mt-2.5 shrink-0 text-xs font-medium text-slate-700">SKU 筛选</label>
        <div className={`flex min-w-0 flex-1 items-start gap-1 ${filterOpen ? 'sm:max-w-xl' : 'sm:max-w-sm'}`}>
          <Textarea id="gallery-sku-input" rows={filterOpen ? 5 : 1} wrap={filterOpen ? 'soft' : 'off'}
            className={filterOpen ? 'resize-none' : 'h-9 min-h-9 resize-none overflow-hidden'}
            value={filterOpen ? skuInput : skuInput.replace(/[\r\n]+/g, ' ')}
            placeholder="输入或粘贴一个或多个 SKU"
            onChange={event => editSkuInput(event.target.value)}
            onBlur={event => { event.currentTarget.scrollLeft = 0; event.currentTarget.scrollTop = 0 }} />
          <Button type="button" size="icon" variant="outline" className="h-9 w-9 shrink-0"
            aria-label={filterOpen ? '收起 SKU 清单' : '展开 SKU 清单'}
            aria-expanded={filterOpen} aria-controls="gallery-sku-input" onClick={() => setFilterOpen(value => !value)}>
            {filterOpen ? <ChevronUp className="h-4 w-4" /> : <ChevronDown className="h-4 w-4" />}
          </Button>
        </div>
        {skuTokens.length > 0 && <p role="status" className="mt-2.5 text-xs text-slate-700">
          {filterBusy ? '正在匹配 SKU…' : `已匹配 ${matched.size} / ${settings.skus.length} 个 SKU`}
          {missingSkus.length > 0 && <span className="ml-2 text-amber-800">未找到 {missingSkus.length} 个</span>}
        </p>}
      </div>
      {filterOpen && missingSkus.length > 0 && <p className="max-h-16 overflow-auto break-all text-xs text-amber-800">
        当前任务未找到 {missingSkus.length} 个 SKU（{missingSkus.join('、')}）
      </p>}
      {filterError && <p role="alert" className="text-xs text-rose-800">{filterError}</p>}
      <div className="flex flex-wrap items-end gap-x-5 gap-y-3">
        <form className="relative w-full max-w-md" onSubmit={event => {
          event.preventDefault()
          if (choices.length === 1) locate(choices[0].path)
        }}>
          <label htmlFor="gallery-search" className="mb-1 block text-xs font-medium text-slate-700">定位参数</label>
          <Search aria-hidden="true" className="absolute bottom-2.5 left-2.5 h-4 w-4 text-slate-500" />
          <Input id="gallery-search" className="pl-8" value={query} onChange={event => setQuery(event.target.value)}
            onKeyDown={event => { if (event.key === 'Escape') setQuery('') }}
            placeholder="输入一级标题、二级标题或参数名称" />
          {search && <ul aria-label="匹配的参数路径"
            className="absolute z-20 mt-1 max-h-64 w-full space-y-1 overflow-auto rounded-md border bg-white p-1 text-sm shadow-lg">
            {choices.length ? choices.map(choice => <li key={choice.path}>
              <button type="button" className="flex w-full items-center justify-between gap-3 rounded px-2 py-1.5 text-left hover:bg-cyan-50 focus:bg-cyan-50"
                onClick={() => locate(choice.path)}>
                <span>{choice.parts.join(' / ')}</span><span className="shrink-0 text-xs text-slate-600">{choice.count} 个 SKU</span>
              </button>
            </li>) : <li className="p-2 text-slate-600">{task?.running ? '暂未找到，生成完成后可继续查找' : '未找到匹配项'}</li>}
          </ul>}
        </form>
        <label className="text-xs font-medium text-slate-700">展示范围 <span className="font-normal">· {settings.height} 原图像素</span>
          <input type="range" className="mt-2 block w-44 accent-cyan-700" min={100} max={3000} step={20} value={settings.height}
            onChange={event => adjust({ height: Number(event.target.value) })} />
        </label>
        <label className="text-xs font-medium text-slate-700">占用空间 <span className="font-normal">· {settings.width} 像素</span>
          <input type="range" className="mt-2 block w-44 accent-cyan-700" min={120} max={480} step={10} value={settings.width}
            onChange={event => adjust({ width: Number(event.target.value) })} />
        </label>
        <Button size="sm" variant="outline" disabled={!latest && !query} onClick={() => { adjust({ locations: [] }); setQuery('') }}>
          回到顶部
        </Button>
      </div>
      <div className="flex flex-wrap gap-x-5 gap-y-2 text-xs text-slate-600">
        {([
          ['缩略图已完成', task?.thumbnails ?? 0], ['正式 JPG 已完成', task?.jpgs ?? 0],
        ] as const).map(([label, done]) => <div key={label} className="flex items-center gap-2">
          <span>{label} {done} / {task?.total ?? 0}</span>
          <progress className="h-2 w-20 accent-cyan-700 sm:w-28" aria-label={label} value={done} max={task?.total || 1} />
        </div>)}
        {latest && <p aria-live="polite">当前定位 {parseParameterPath(latest).join(' / ')} · 命中 {paths.get(latest) ?? 0} 个 SKU</p>}
        {task?.automatic_writeback && <p role="status">
          已写回飞书 {Array.from(records.values()).filter(record => record.review_status === 'published').length} / {task.total}
        </p>}
      </div>
      {task && task.image_source_mode !== 'extract' && <div className="flex flex-wrap items-center gap-2 border-t pt-2 text-sm">
        <Button size="sm" variant="outline" disabled={filterBusy || !eligible.length}
          onClick={() => setChecked(selectedForPublish.length === eligible.length ? [] : eligible.map(record => record.key))}>
          {eligible.length > 0 && selectedForPublish.length === eligible.length ? '取消全选' : settings.skus.length ? '全选筛选结果' : '全选'}
        </Button>
        <Button size="sm" disabled={filterBusy || !selectedForPublish.length} onClick={() => setConfirmKeys(selectedForPublish.map(record => record.key))}>
          写回飞书（{selectedForPublish.length}）
        </Button>
        {!!publications.size && <span role="status" className="text-xs text-slate-700">
          已写回 {task.publications?.filter(item => item.status === 'published').length} / {publications.size}
          {!!task.publications?.some(item => item.status === 'failed') && ` · 失败 ${task.publications.filter(item => item.status === 'failed').length}`}
        </span>}
        {!!fieldTables.length && <div className="flex flex-wrap gap-2 sm:ml-auto" aria-label="飞书字段">
          <Button size="sm" variant="outline" onClick={() => setFieldMode('rename')}>修改整表字段名称</Button>
          <Button size="sm" variant="outline" onClick={() => setFieldMode('create')}>新建飞书字段</Button>
        </div>}
      </div>}
    </header>
    <div className="space-y-6 px-4 py-4 sm:px-6">
      {task?.image_source_mode === 'extract' && task.tables.length > 0 && <div className="flex flex-wrap gap-x-5 gap-y-2 text-sm">
        {task.tables.map(table => table.batch_id && <Link key={table.id} className="font-medium text-cyan-800 underline"
          href={screenshotReview(table.batch_id)}>{task.automatic_writeback ? '查看写回批次' : '审核截图并写回飞书'}{task.tables.length > 1 ? ` · ${table.name}` : ''}</Link>)}
      </div>}
      {(!task || task.running) && !error && <p className="text-sm text-slate-600" role="status">
        {task?.image_source_mode === 'extract' ? (task.tables.length
          ? (task.automatic_writeback && task.jpgs === task.total ? '正在自动写回飞书…' : '正在处理截图批次…')
          : '正在校验截图 SKU 清单…') :
          !task?.scanned ? '正在解析飞书链接和读取数据表…' : task.scanned === task.targets
          ? '正在生成参数图…' : '正在读取数据表并陆续生成参数图…'}
      </p>}
      {(error || task?.error || panelNotice) && <p role="alert" className="rounded-md bg-rose-50 px-3 py-2 text-sm text-rose-800">
        {error || task?.error || panelNotice}
      </p>}
      {fieldStatus && <p role="status" className="text-sm text-emerald-800">{fieldStatus}</p>}
      {task && task.tables.length > 0 && <details className="rounded-md border bg-white px-3 py-2 text-sm" open={task.tables.length === 1}>
        <summary className="cursor-pointer font-medium">来源数据表（{task.tables.length}）</summary>
        <ul className="mt-1 space-y-1 text-slate-700">
          {task.tables.map(table => <li key={table.id}>
            {table.name}{table.view && ` · ${table.view}`}{table.warning && <span className="ml-2 text-amber-800">{table.warning}</span>}
          </li>)}
        </ul>
      </details>}
      {task?.ready && !task.total && <p className="text-sm text-slate-600">所选范围没有可生成的 SKU。</p>}
      {failures.length > 0 && <section aria-label="生成失败记录" className="rounded-lg border border-rose-200 bg-rose-50 p-3 text-sm">
        <h2 className="font-semibold text-rose-900">生成失败（{failures.length}）</h2>
        <ul className="mt-1 max-h-44 space-y-1 overflow-auto">
          {failures.map(record => <li key={record.key} className="flex flex-wrap items-center gap-x-3">
            <span>{record.sku} · {tableNames.get(record.source)} · {record.error}</span>
            {record.batch_id ? <Link className="text-cyan-800 underline" href={screenshotReview(record.batch_id, record)}>打开截图审核</Link> :
              <Button size="sm" variant="outline" disabled={retrying.includes(record.key)}
                onClick={() => void retry(record)}>{retrying.includes(record.key) ? '重试中…' : '重试此 SKU'}</Button>}
          </li>)}
        </ul>
      </section>}
      {Array.from(groups).map(([major, small]) => <section key={major} className="space-y-4">
        <h2 className="text-lg font-semibold">{major}</h2>
        {Array.from(small).map(([minor, items]) => <section key={minor} className="space-y-2">
          <h3 className="text-sm font-semibold text-slate-700">{minor} <span className="font-normal">· {items.length} 个 SKU</span></h3>
          <div className="grid items-start gap-3" style={{ gridTemplateColumns: `repeat(auto-fill,minmax(min(100%,${settings.width}px),${settings.width}px))` }}>
            {items.map(record => <article key={record.key} className="min-w-0 overflow-hidden rounded-lg border bg-white shadow-sm">
              <div className="space-y-0.5 border-b px-3 py-2">
                {task?.image_source_mode === 'extract' ? <p className="break-all text-sm font-semibold">{record.sku}</p> :
                  <label className="flex items-center gap-2 break-all text-sm font-semibold">
                    <input type="checkbox" aria-label={`选择 SKU ${record.sku}`} checked={!record.draft && checkedKeys.has(record.key)}
                      disabled={!record.jpg || Boolean(record.error) || !!record.draft || filterBusy ||
                        publications.get(record.key)?.status === 'queued'}
                      onChange={event => setChecked(previous => event.target.checked ? [...previous, record.key] : previous.filter(key => key !== record.key))} />
                    {record.sku}
                  </label>}
                {(record.product_name || record.product_model) && <p className="break-words text-xs text-slate-700">
                  {[record.product_name, record.product_model].filter(Boolean).join(' · ')}
                </p>}
                <p className="text-xs text-slate-600">{tableNames.get(record.source)}</p>
                {record.draft && <p className="text-xs font-medium text-amber-800">草稿预览</p>}
                {record.batch_id && record.review_status === 'blocked' &&
                  <Link className="inline-block text-xs text-amber-800 underline"
                    href={screenshotReview(record.batch_id, record)}>待人工核对截图</Link>}
                {record.batch_id && record.review_status === 'publish_failed' &&
                  <Link className="inline-block text-xs text-rose-700 underline"
                    href={screenshotReview(record.batch_id, record)}>飞书写回失败</Link>}
                {record.batch_id && record.review_status === 'published' &&
                  <p className="text-xs text-emerald-700">已写回飞书</p>}
                {publications.get(record.key)?.status === 'queued' && <p className="text-xs text-slate-700">等待或正在写回飞书</p>}
                {publications.get(record.key)?.status === 'published' && <p className="text-xs text-emerald-700">已写回飞书</p>}
                {publications.get(record.key)?.status === 'failed' &&
                  <p className="text-xs text-rose-700">写回失败 · {publications.get(record.key)?.error}</p>}
                {task?.ready && task.image_source_mode !== 'extract' && (record.jpg || record.error) && publications.get(record.key)?.status !== 'queued' &&
                  <button type="button" className="text-xs text-cyan-800 underline disabled:no-underline" disabled={retrying.includes(record.key)}
                    onClick={() => void retry(record, true)}>用飞书当前值重新生成</button>}
              </div>
              <button type="button" aria-label={`查看 ${record.sku} 生成图`} disabled={!record.thumb && !record.draft}
                className="block w-full focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-cyan-700"
                onClick={() => { setPanelNotice(''); updateProductDetailSearch({ record: record.key }) }}>
                <Thumbnail taskId={taskId} record={record} settings={settings} />
              </button>
              {Boolean(record.thumb?.warnings.length) && <details className="border-t bg-amber-50 px-3 py-2 text-xs text-amber-900">
                <summary className="cursor-pointer">{record.thumb?.warnings.some(warning => warning.includes('附件')) ? '图片附件提示' : '参数排列提示'}</summary>
                <ul className="mt-1 space-y-1">{record.thumb?.warnings.map(warning => <li key={warning}>{warning}</li>)}</ul>
              </details>}
            </article>)}
          </div>
        </section>)}
      </section>)}
    </div>
    {selected && <RecordDialog key={selected.key} taskId={taskId} record={selected}
      start={selected.draft ? position(selected.draft.thumb, settings.locations) : selected.thumb ? position(selected.thumb, settings.locations) : 0}
      onClose={() => updateProductDetailSearch({ record: null })} onEdit={() => openEditor(selected)} />}
    {fieldMode && <GalleryFields taskId={taskId} tables={fieldTables} mode={fieldMode} onClose={() => setFieldMode(null)}
      onComplete={text => { setFieldMode(null); setFieldStatus(text); pollAgain(value => value + 1) }} />}
    {confirmKeys.length > 0 && <dialog aria-labelledby="gallery-publish-title" ref={confirmDialog}
      className="m-auto w-[min(90vw,540px)] rounded-xl border bg-white p-5 shadow-xl backdrop:bg-slate-950/45"
      onCancel={event => { event.preventDefault(); if (!submitting) setConfirmKeys([]) }}>
      <h2 id="gallery-publish-title" className="font-semibold">写回 {confirmKeys.length} 个 SKU 的参数图</h2>
      <p className="mt-2 text-sm text-slate-700">将替换所选记录的「新参数图」及分页附件。</p>
      <ul className="mt-2 max-h-52 space-y-1 overflow-auto text-sm">
        {confirmKeys.map(key => {
          const record = records.get(key)
          return record && <li key={key}>{tableNames.get(record.source)} · {record.sku}
            {publications.get(key)?.status === 'published' && <span className="ml-2 text-slate-600">再次写回</span>}
          </li>
        })}
      </ul>
      <div className="mt-4 flex justify-end gap-2">
        <Button size="sm" variant="outline" disabled={submitting} onClick={() => setConfirmKeys([])}>取消</Button>
        <Button size="sm" disabled={submitting} onClick={() => void publish()}>确认写回飞书</Button>
      </div>
    </dialog>}
  </main>
}
