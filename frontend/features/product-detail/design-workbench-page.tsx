'use client'

import { useEffect, useRef, useState } from 'react'
import Link from 'next/link'
import { useRouter } from 'next/navigation'
import { ArrowLeft, Check, Download, FileImage, ImagePlus, Loader2, Redo2, RefreshCw, Save, Search, Type, Undo2 } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Textarea } from '@/components/ui/textarea'
import {
  copyDesignTemplate, exportDesignSample, getApiBase, getDesignPreviewImageOcr, getDesignTemplateCatalog, getProductDetailAssets,
  inspectLarkBase, listDesignRecords, openDesignGalleryWorkbench, openDesignSample,
  previewDesignTemplate, publishDesignContent, regenerateDesignGallery, saveDesignContent, saveDesignTemplate, startDesignGallery, updateDesignGalleryDraft, uploadProductDetailAsset,
  type DesignRecord, type DesignRule, type DesignSample, type DesignScope, type DesignSelector, type DesignTemplateCatalog,
  type DesignContentEdit, type DesignGalleryScope, type DesignPreviewEdit, type DesignSource, type DesignTemplateContext, type LarkInspectResponse, type ProductDetailAsset,
} from '@/lib/api'
import { parseParameterPath } from '@/lib/parameter-path'
import { parseSkuInput } from '@/lib/sku-input'
import DesignCanvas, { type DesignHit } from './design-canvas'
import DesignInspector, { pathLabel, roleNames, sameRule } from './design-inspector'
import DesignTemplateActivation from './design-template-activation'
import { ContentEditor, ContentPublishDialog, type ContentTarget } from './design-content-editor'
import { designSourceStoragePrefix as sourceStoragePrefix, updateProductDetailSearch, useProductDetailSearch } from './location-state'

const canvasSelector: DesignSelector = { role: 'canvas', path: '', content: 'all', position: 'any' }
const clearedProperty = { role: null, path: null, content: null, position: null, image: null }
const selectClass = 'h-9 w-full min-w-0 rounded-md border border-slate-200 bg-white px-2 text-sm'

function errorText(error: unknown) {
  const response = error as { response?: { data?: { detail?: unknown } }; message?: string }
  const detail = response?.response?.data?.detail
  return typeof detail === 'string' ? detail : response?.message || '操作失败'
}

type Editor = { saved: DesignTemplateContext; draft: DesignRule[]; past: DesignRule[][]; future: DesignRule[][] }
const newEditor = (saved: DesignTemplateContext): Editor => ({ saved, draft: saved.rules, past: [], future: [] })

export default function DesignWorkbenchPage() {
  const router = useRouter()
  const locationSearch = useProductDetailSearch()
  const location = new URLSearchParams(locationSearch)
  const sourceKey = location.get('source')
  const targetRecord = location.get('record')
  const galleryTask = location.get('gallery')
  const galleryTable = location.get('table')
  const restoredSourceKey = useRef<string | null>(null)
  const loadedRecord = useRef<string | null>(null)
  const [url, setUrl] = useState('')
  const [galleryScope, setGalleryScope] = useState<DesignGalleryScope>('table')
  const [extractOpen, setExtractOpen] = useState(false)
  const [extractInput, setExtractInput] = useState('')
  const [base, setBase] = useState<LarkInspectResponse | null>(null)
  const [source, setSource] = useState<DesignSource | null>(null)
  const [activeSource, setActiveSource] = useState<DesignSource | null>(null)
  const [records, setRecords] = useState<DesignRecord[]>([])
  const [query, setQuery] = useState('')
  const [selected, setSelected] = useState<DesignRecord | null>(null)
  const [sample, setSample] = useState<DesignSample | null>(null)
  const [templateSelection, setTemplateSelection] = useState('sku')
  const [catalog, setCatalog] = useState<DesignTemplateCatalog>({
    templates: [{ id: 'preset', name: '预设最新模板', version: 0 }], bindings: [],
  })
  const [catalogToken, setCatalogToken] = useState<string>()
  const scope: DesignScope = templateSelection === 'sku' ? 'sku' : templateSelection === 'legacy-category' ? 'category' : 'global'
  const templateId = scope === 'global' ? templateSelection : undefined
  const [editor, setEditor] = useState<Editor | null>(null)
  const [selector, setSelector] = useState<DesignSelector>(canvasSelector)
  const [selectedImageId, setSelectedImageId] = useState('')
  const [tab, setTab] = useState<'products' | 'fields' | 'assets'>('products')
  const [assets, setAssets] = useState<ProductDetailAsset[]>([])
  const [markup, setMarkup] = useState('')
  const [hits, setHits] = useState<DesignHit[]>([])
  const [canvas, setCanvas] = useState<Record<string, string>>({})
  const [previewDraft, setPreviewDraft] = useState<DesignRule[] | null>(null)
  const [zoom, setZoom] = useState<number | null>(null)
  const [focusTop, setFocusTop] = useState<number | null>(null)
  const [busy, setBusy] = useState('')
  const [notice, setNotice] = useState('')
  const [downloadFile, setDownloadFile] = useState<{ url: string; name: string } | null>(null)
  const [error, setError] = useState('')
  const [previewError, setPreviewError] = useState('')
  const [ocrPendingToken, setOcrPendingToken] = useState<string>()
  const [copyName, setCopyName] = useState<string | null>(null)
  const [activationOpen, setActivationOpen] = useState(false)
  const [refresh, setRefresh] = useState(0)
  const [sourceOpen, setSourceOpen] = useState(true)
  const [galleryTableName, setGalleryTableName] = useState('')
  const [restoreAttempt, setRestoreAttempt] = useState(0)
  const [contentTarget, setContentTarget] = useState<ContentTarget | null>(null)
  const [contentPublish, setContentPublish] = useState(false)
  const [liveEdit, setLiveEdit] = useState<DesignPreviewEdit>()
  const [savedGalleryDraft, setSavedGalleryDraft] = useState<string>()
  const gallerySync = useRef<{ key: string; revision: number }>()
  const sampleRequest = useRef<AbortController | null>(null)
  const previewVersion = useRef<Pick<DesignTemplateContext, 'version' | 'global_version'> | null>(null)
  const editorRef = useRef(editor)
  editorRef.current = editor

  const table = base?.tables.find(item => item.table_id === source?.table_id)
  const dirty = Boolean(editor && JSON.stringify(editor.draft) !== JSON.stringify(editor.saved.rules))
  const draft = editor?.draft ?? null
  const content = sample?.content
  const galleryItem = activeSource && selected ? `${activeSource.table_id}:${selected.record_id}` : undefined
  const updating = Boolean(sample && (draft === null || previewDraft !== draft))
  const canOutput = Boolean(sample && editor && markup && !busy && !updating && !previewError)
  const activeHit = hits.find(hit => hit.role === selector.role &&
    (hit.role === 'image' ? hit.id === selectedImageId : hit.path === selector.path))
  const namedTemplate = catalog.templates.find(template => template.id === templateId)
  const activeBindings = catalogToken === sample?.token
    ? catalog.bindings.filter(binding => binding.template_id === templateId) : []
  const hasEarlierBinding = activeBindings.some(binding => binding.version !== namedTemplate?.version)

  useEffect(() => {
    let current = true
    getProductDetailAssets().then(result => {
      if (current) setAssets(result.items)
    }).catch(cause => { if (current) setError(errorText(cause)) })
    return () => { current = false }
  }, [])

  useEffect(() => {
    let current = true
    const token = sample?.token
    getDesignTemplateCatalog(token).then(result => {
      if (!current) return
      setCatalog(result)
      setCatalogToken(token)
    }).catch(cause => { if (current) setError(errorText(cause)) })
    return () => { current = false }
  }, [sample?.token])

  useEffect(() => {
    if (!sample) return
    const controller = new AbortController()
    const timer = window.setTimeout(() => {
      previewDesignTemplate({ token: sample.token, scope, template_id: templateId, rules: draft, edit: liveEdit }, controller.signal).then(response => {
        if (controller.signal.aborted) return
        setMarkup(response.html)
        setOcrPendingToken(response.image_ocr_pending ? sample.token : undefined)
        setPreviewError('')
        if (draft === null) {
          const initial = newEditor(response.template)
          setEditor(initial)
          setPreviewDraft(initial.draft)
          previewVersion.current = response.template
        } else if (previewVersion.current &&
          (previewVersion.current.version !== response.template.version || previewVersion.current.global_version !== response.template.global_version)) {
          setPreviewError('模板已被其他操作更新。请重新载入模板后核对草稿。')
        } else {
          setPreviewDraft(draft)
        }
      }).catch(cause => { if (!controller.signal.aborted) setPreviewError(errorText(cause)) })
    }, liveEdit ? 400 : draft ? 220 : 0)
    return () => { controller.abort(); window.clearTimeout(timer) }
  }, [sample, scope, templateId, draft, refresh, liveEdit])

  useEffect(() => {
    if (!ocrPendingToken || sample?.token !== ocrPendingToken) return
    const controller = new AbortController()
    let timer: number | undefined
    async function check() {
      try {
        const result = await getDesignPreviewImageOcr(ocrPendingToken!, controller.signal)
        if (controller.signal.aborted) return
        if (result.pending) timer = window.setTimeout(check, 1500)
        else { setOcrPendingToken(undefined); setRefresh(value => value + 1) }
      } catch {
        if (!controller.signal.aborted) timer = window.setTimeout(check, 3000)
      }
    }
    timer = window.setTimeout(check, 1500)
    return () => { controller.abort(); window.clearTimeout(timer) }
  }, [ocrPendingToken, sample?.token])

  async function syncGalleryDraft(taskId: string, key: string, token: string, enabled: boolean,
    rules: DesignRule[] | null, change?: DesignPreviewEdit, signal?: AbortSignal) {
    const previous = gallerySync.current?.revision ?? 0
    const revision = Math.max(Date.now() * 1000, previous + 1)
    gallerySync.current = { key, revision }
    const response = await updateDesignGalleryDraft(taskId, { key, token, revision, enabled, rules, edit: change }, signal)
    if (response.updated && typeof BroadcastChannel !== 'undefined') {
      const channel = new BroadcastChannel(`parameter-gallery:${taskId}`)
      channel.postMessage(key)
      channel.close()
    }
  }

  useEffect(() => {
    if (scope !== 'sku' || !galleryTask || !galleryItem || !sample || !draft) return
    const enabled = Boolean(liveEdit || dirty || savedGalleryDraft === galleryItem || content?.cell_changes.length)
    if (!enabled && gallerySync.current?.key !== galleryItem) return
    const controller = new AbortController()
    const timer = window.setTimeout(() => {
      void syncGalleryDraft(galleryTask, galleryItem, sample.token, enabled, draft, liveEdit, controller.signal).catch(cause => {
        if (!controller.signal.aborted) setNotice('缩略图草稿更新失败：' + errorText(cause))
      })
    }, liveEdit || dirty ? 650 : 0)
    return () => { window.clearTimeout(timer); controller.abort() }
  }, [scope, galleryTask, galleryItem, sample, draft, dirty, savedGalleryDraft, liveEdit, content?.cell_changes.length])

  useEffect(() => {
    if (!dirty) return
    const prevent = (event: BeforeUnloadEvent) => { event.preventDefault(); event.returnValue = '' }
    window.addEventListener('beforeunload', prevent)
    return () => window.removeEventListener('beforeunload', prevent)
  }, [dirty])

  useEffect(() => {
    if (!downloadFile) return
    return () => URL.revokeObjectURL(downloadFile.url)
  }, [downloadFile])

  useEffect(() => { setDownloadFile(null) }, [sample, scope, templateId, draft])

  useEffect(() => {
    const controller = new AbortController()

    async function restoreLocation() {
      const identity = galleryTask && (galleryTable || sourceKey) ? `${galleryTask}:${galleryTable || sourceKey}` : sourceKey
      if (restoredSourceKey.current === identity && loadedRecord.current === targetRecord) return
      if (!identity) {
        if (restoredSourceKey.current) {
          restoredSourceKey.current = null
          loadedRecord.current = null
          setBase(null)
          setSource(null)
          setActiveSource(null)
          setSelected(null)
          setSample(null)
          setMarkup('')
          setHits([])
          setRecords([])
          setSourceOpen(true)
          setGalleryTableName('')
          resetContext()
        }
        return
      }

      setBusy('恢复工作台预览')
      setError('')
      try {
        let request = activeSource
        let entries = records
        let next: DesignSample | null = null
        const saved = sourceKey ? localStorage.getItem(sourceStoragePrefix + sourceKey) : null
        const storedSource = saved ? JSON.parse(saved) as DesignSource : null
        const tableId = galleryTable || storedSource?.table_id
        if (galleryTask && tableId) {
          const result = await openDesignGalleryWorkbench(galleryTask, tableId, targetRecord, controller.signal)
          if (controller.signal.aborted) return
          request = result.source
          entries = result.records
          next = result.sample
          restoredSourceKey.current = identity
          setUrl(request.lark_url)
          setSource(request)
          setActiveSource(request)
          setRecords(entries)
          setGalleryTableName(result.table_name)
          setSourceOpen(!entries.length)
          setBase(null)
        } else if (restoredSourceKey.current !== identity || !request) {
          if (!storedSource) {
            updateProductDetailSearch({source:null,record:null,template:null,tab:null,...clearedProperty},true)
            throw new Error('此浏览器没有保存该预览来源，请重新读取飞书视图')
          }
          request = storedSource
          entries = (await listDesignRecords(request, controller.signal)).records
          if (controller.signal.aborted) return
          restoredSourceKey.current = sourceKey
          setUrl(request.lark_url)
          setSource(request)
          setActiveSource(request)
          setRecords(entries)
          setSourceOpen(!entries.length)
          setBase(null)
          const restoredLink = request.lark_url
          void inspectLarkBase(restoredLink).then(result => {
            if (restoredSourceKey.current === sourceKey) setBase(result)
          }).catch(() => undefined)
        }
        const record = entries.find(entry => entry.record_id === targetRecord)
        if (!record) {
          loadedRecord.current = null
          if (targetRecord) {
            setNotice('该 SKU 已不在原视图中，已返回商品列表')
            updateProductDetailSearch({record:null,...clearedProperty},true)
          }
          setSelected(null)
          setSample(null)
          setMarkup('')
          setHits([])
          resetContext()
          return
        }
        if (!next) next = await openDesignSample(request, record.record_id, controller.signal)
        if (controller.signal.aborted) return
        loadedRecord.current = record.record_id
        const requestedTemplate = new URLSearchParams(window.location.search).get('template') || 'sku'
        const nextTemplate = requestedTemplate === 'legacy-category' && next.category.length < 2 ? 'preset' : requestedTemplate
        resetContext()
        setTemplateSelection(nextTemplate)
        setSelected(record)
        setSample(next)
        setMarkup('')
        setHits([])
        setFocusTop(null)
      } catch (cause) {
        if (!controller.signal.aborted) setError(errorText(cause))
      } finally {
        if (!controller.signal.aborted) setBusy('')
      }
    }

    void restoreLocation()
    return () => controller.abort()
    // A location change reinstates the saved selection using the latest loaded sources.
  }, [sourceKey, targetRecord, galleryTask, galleryTable, restoreAttempt]) // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    const params = new URLSearchParams(locationSearch)
    const requestedTab = params.get('tab')
    setTab(requestedTab === 'fields' || requestedTab === 'assets' ? requestedTab : 'products')
    const requestedTemplate = params.get('template') || 'sku'
    if (sample && selected?.record_id === targetRecord && requestedTemplate !== templateSelection) {
      if (requestedTemplate === 'legacy-category' && sample.category.length < 2) {
        updateProductDetailSearch({template:null,...clearedProperty},true)
        return
      }
      resetContext()
      setTemplateSelection(requestedTemplate)
      return
    }
    const role = params.get('role')
    if (!sample || selected?.record_id !== targetRecord) return
    if (!role) {
      setSelector(canvasSelector)
      setSelectedImageId('')
      return
    }
    if (!Object.prototype.hasOwnProperty.call(roleNames, role)) {
      updateProductDetailSearch(clearedProperty,true)
      return
    }
    if (!hits.length) return
    const path = params.get('path') || ''
    const content = params.get('content')
    const position = params.get('position')
    const image = params.get('image') || ''
    const hit = hits.find(item => item.role === role && (!path || item.path === path || item.path.startsWith(path + '.')) &&
      (!image || item.id === image))
    if (path && !hit) {
      setNotice('原参数在此成图中已不可用')
      updateProductDetailSearch(clearedProperty,true)
      return
    }
    setSelector({
      role: role as DesignSelector['role'], path,
      content: content === 'image' || content === 'mixed' || content === 'text' ? content : 'all',
      position: position === 'before' || position === 'after' ? position : 'any',
    })
    setSelectedImageId(image)
    if (hit) setFocusTop(hit.top)
  }, [locationSearch, hits, sample, selected?.record_id, targetRecord, templateSelection])

  function resetContext() {
    setEditor(null)
    setPreviewDraft(null)
    setSelector(canvasSelector)
    setSelectedImageId('')
    previewVersion.current = null
  }

  function chooseTable(result: LarkInspectResponse, link: string, tableId: string, viewId = '') {
    const next = result.tables.find(item => item.table_id === tableId)
    if (!next) return
    const fields = next.fields.map(field => field.name)
    setSource({
      lark_url: link, table_id: tableId,
      view_id: next.views.find(view => view.view_id === viewId)?.view_id ??
        next.views.find(view => view.type === 'grid')?.view_id ?? next.views[0]?.view_id ?? '',
      sku_field: fields.includes('商品编号') ? '商品编号' : next.fields.find(field => field.sku_eligible)?.name ?? '',
      name_field: fields.find(field => ['商品名称', '产品名称', '商品名'].includes(field)) ?? '',
      model_field: fields.find(field => ['型号', '产品型号', '商品型号'].includes(field)) ?? '',
    })
  }

  async function inspect() {
    const link = url.trim()
    if (!link) return
    setBusy('读取飞书链接')
    setError('')
    try {
      const result = await inspectLarkBase(link)
      setBase(result)
      setSource(null)
      const tableId = result.default_table_id ?? result.tables[0]?.table_id
      if (tableId) chooseTable(result, link, tableId, result.default_view_id)
      else setError('该多维表中没有可读数据表')
    } catch (cause) { setError(errorText(cause)) }
    finally { setBusy('') }
  }

  async function openGallery(extractSkus?: string[]) {
    const link = url.trim()
    if (!link || dirty && !window.confirm('打开缩略图预览会离开当前未保存样式。继续吗？')) return
    setBusy('正在解析飞书链接')
    setError('')
    try {
      const result = await startDesignGallery(link, galleryScope, extractSkus)
      router.push(`/product-detail-generator/preview/${result.task_id}`)
    } catch (cause) {
      setError(errorText(cause))
      setBusy('')
    }
  }

  async function pickRecord(record: DesignRecord, request = activeSource) {
    if (!request || scope === 'sku' && dirty && selected?.record_id !== record.record_id &&
      !window.confirm('切换 SKU 会丢弃该记录未保存的样式。继续吗？')) return
    sampleRequest.current?.abort()
    const controller = new AbortController()
    sampleRequest.current = controller
    setBusy('读取商品参数和附件')
    setError('')
    setNotice('')
    try {
      const next = await readCurrentSample(request, record.record_id, controller.signal)
      if (controller.signal.aborted) return
      const sameCategory = sample?.category.join('\0') === next.category.join('\0')
      let reset = scope === 'sku'
      if (scope === 'category' && !sameCategory) {
        if (dirty && !window.confirm('切换到其他小类会丢弃当前小类未保存的设置。继续吗？')) return
        if (next.category.length < 2) setTemplateSelection('preset')
        reset = true
      }
      if (reset) resetContext()
      loadedRecord.current = record.record_id
      setSelected(record)
      setSelectedImageId('')
      setHits([])
      setPreviewDraft(null)
      setPreviewError('')
      setMarkup('')
      setSample(next)
      setFocusTop(null)
      if (restoredSourceKey.current) updateProductDetailSearch({
        record:record.record_id,...clearedProperty,
        ...(scope === 'category' && next.category.length < 2 ? {template:null} : {}),
      })
    } catch (cause) { if (!controller.signal.aborted) setError(errorText(cause)) }
    finally { if (!controller.signal.aborted) setBusy('') }
  }

  async function readCurrentSample(request: DesignSource, recordId: string, signal?: AbortSignal) {
    if (!galleryTask) return openDesignSample(request, recordId, signal)
    const result = await openDesignGalleryWorkbench(galleryTask, request.table_id, recordId, signal)
    if (!result.sample) throw new Error('该 SKU 已不在当前缩略图任务中')
    return result.sample
  }

  async function loadRecords() {
    if (!source || !source.table_id || !source.view_id || !source.sku_field) return
    if (dirty && !window.confirm('读取其他飞书视图会丢弃未保存的设置。继续吗？')) return
    setBusy('读取飞书视图')
    setError('')
    setNotice('')
    try {
      const result = await listDesignRecords(source)
      setActiveSource(source)
      setRecords(result.records)
      setSourceOpen(!result.records.length)
      setSelected(null)
      setSample(null)
      setMarkup('')
      setHits([])
      setQuery('')
      setTab('products')
      resetContext()
      loadedRecord.current = null
      try {
        const key = Array.from(crypto.getRandomValues(new Uint32Array(4)), number => number.toString(16)).join('-')
        localStorage.setItem(sourceStoragePrefix + key, JSON.stringify(source))
        restoredSourceKey.current = key
        updateProductDetailSearch({source:key,gallery:null,table:null,record:null,tab:null,template:templateSelection==='sku'?null:templateSelection,...clearedProperty})
      } catch {
        setNotice('浏览器无法保存来源，本次刷新后需要重新读取视图')
      }
      if (!result.records.length) setNotice('当前视图没有包含商品编号的记录')
    } catch (cause) { setError(errorText(cause)) }
    finally { setBusy('') }
  }

  function changeTemplate(next: string) {
    if (next === templateSelection || (dirty && !window.confirm('切换模板会丢弃当前未保存的设置。继续吗？'))) return
    resetContext()
    setTemplateSelection(next)
    updateProductDetailSearch({template:next==='sku'?null:next,...clearedProperty})
    setCopyName(null)
    setNotice('')
  }

  function edit(values: Record<string, string | number | undefined>) {
    setEditor(current => {
      if (!current) return current
      const previous = current.draft.find(rule => sameRule(rule, selector))
      const updatedValues = { ...previous?.values }
      for (const [key, value] of Object.entries(values)) {
        if (value === undefined) delete updatedValues[key]
        else updatedValues[key] = value
      }
      const rules = current.draft.filter(rule => !sameRule(rule, selector))
      if (Object.keys(updatedValues).length) {
        const { role, path, content, position } = selector
        rules.push({ role, path, content, position, values: updatedValues })
      }
      return { ...current, draft: rules, past: [...current.past.slice(-39), current.draft], future: [] }
    })
    setNotice('')
  }

  function undo() {
    setEditor(current => current?.past.length ? {
      ...current, draft: current.past[current.past.length - 1], past: current.past.slice(0, -1), future: [current.draft, ...current.future],
    } : current)
  }

  function redo() {
    setEditor(current => current?.future.length ? {
      ...current, draft: current.future[0], past: [...current.past, current.draft], future: current.future.slice(1),
    } : current)
  }

  function changeSelector(next: DesignSelector) {
    const image = activeHit?.role === 'image' && next.role === 'image' &&
      (!next.path || activeHit.path === next.path || activeHit.path.startsWith(next.path + '.')) ? activeHit.id : ''
    setSelectedImageId(image)
    setSelector(next)
    savePropertyLocation(next, image)
  }

  function savePropertyLocation(next: DesignSelector, image: string) {
    if (!restoredSourceKey.current || !loadedRecord.current) return
    updateProductDetailSearch({role:next.role==='canvas'?null:next.role,path:next.path,
      content:next.content==='all'?null:next.content,position:next.position==='any'?null:next.position,image})
  }

  function pickHit(hit: DesignHit, scroll = false) {
    setSelectedImageId(hit.role === 'image' ? hit.id : '')
    const next: DesignSelector = { role: hit.role, path: hit.path, content: 'all', position: 'any' }
    setSelector(next)
    savePropertyLocation(next, hit.role==='image'?hit.id:'')
    if (scroll) setFocusTop(hit.top)
  }

  async function upload(kind: ProductDetailAsset['kind'], file: File | undefined) {
    if (!file) return
    setBusy(kind === 'font' ? '上传字体' : '上传图片')
    setError('')
    try {
      const asset = await uploadProductDetailAsset(kind, file)
      setAssets(current => [...current.filter(item => item.id !== asset.id), asset])
      setNotice(`${kind === 'font' ? '字体' : '图片'}已加入素材库`)
      return asset
    } catch (cause) { setError(errorText(cause)) }
    finally { setBusy('') }
  }

  async function save(name?: string) {
    const current = editorRef.current
    const savedName = name ?? (scope === 'sku' ? `SKU ${selected?.sku}` : namedTemplate?.name)
    if (!sample || !current || !canOutput || !savedName || (name === undefined && !dirty)) return
    setBusy(name === undefined ? '保存模板' : '另存为模板')
    setError('')
    try {
      const request = { token: sample.token, scope, template_id: templateId, rules: current.draft,
        version: current.saved.version, global_version: current.saved.global_version }
      const saved = name === undefined ? await saveDesignTemplate(request) : await copyDesignTemplate({ ...request, name })
      if (scope === 'sku') {
        previewVersion.current = saved
        setEditor({ ...current, saved, draft: saved.rules })
        setPreviewDraft(saved.rules)
        setSavedGalleryDraft(galleryItem)
        setNotice(`已保存 ${savedName} 样式`)
        return
      }
      const savedId = saved.template_id
      if (!savedId) throw new Error('保存结果缺少模板标识，请重新载入')
      setCatalog(previous => ({
        ...previous,
        templates: name === undefined
          ? previous.templates.map(template => template.id === savedId ? { ...template, version: saved.version } : template)
          : [...previous.templates, { id: savedId, name: savedName, version: saved.version }],
      }))
      previewVersion.current = saved
      if (name === undefined) {
        setEditor({ ...current, saved, draft: saved.rules })
        setPreviewDraft(saved.rules)
      } else {
        setTemplateSelection(savedId)
        updateProductDetailSearch({template:savedId})
        setEditor(newEditor(saved))
        setPreviewDraft(null)
        setCopyName(null)
      }
      setNotice(`已保存 ${savedName} V${saved.version} 草稿`)
    } catch (cause) { setError(errorText(cause)) }
    finally { setBusy('') }
  }

  async function download() {
    if (!sample || !editor || !canOutput) return
    setBusy('导出样图')
    setError('')
    try {
      const response = await exportDesignSample({ token: sample.token, scope, template_id: templateId, rules: editor.draft })
      const fileUrl = URL.createObjectURL(response.data)
      const filename = String(response.headers['content-disposition'] ?? '').match(/filename\*=UTF-8''([^;]+)/)
      const name = filename ? decodeURIComponent(filename[1]) : `${selected?.sku || '参数图'}.${response.data.type === 'application/zip' ? 'zip' : 'jpg'}`
      setDownloadFile({ url: fileUrl, name })
      setNotice('当前 SKU 样图已就绪')
    } catch (cause) {
      const data = (cause as { response?: { data?: unknown } })?.response?.data
      let message = errorText(cause)
      if (data instanceof Blob) {
        try { message = JSON.parse(await data.text()).detail || message } catch { /* 响应可能为纯文本 */ }
      }
      setError(message)
    } finally { setBusy('') }
  }

  const filtered = records.filter(record => [record.sku, record.product_name, record.product_model]
    .some(value => value.toLowerCase().includes(query.toLowerCase())))
  const fieldList = Array.from(new Map(hits.map(hit => [hit.id, hit])).values())
  const status = busy || (updating && !previewError ? '正在更新预览' : '') || notice
  function targetFor(hit: DesignHit): ContentTarget | null {
    if (!content || busy || scope !== 'sku') return null
    if (hit.role === 'image') {
      const slot = content.image_keys[hit.imageKey || '']
      return slot ? { kind: 'image', ...slot } : null
    }
    if (hit.role === 'title' || hit.role === 'section' || hit.role === 'label') {
      const name = content.names[hit.path] ?? parseParameterPath(hit.path).at(-1)
      return name ? { kind: 'name', path: hit.path, value: name } : null
    }
    if ((hit.role === 'content' || hit.role === 'row') && content.values[hit.path]) {
      return { kind: 'value', path: hit.path, value: content.values[hit.path].value }
    }
    return null
  }

  async function saveContent(change: DesignContentEdit) {
    if (!sample) return
    const next = await saveDesignContent(sample.token, change)
    setPreviewDraft(null)
    setSample(previous => previous?.token === sample.token ? { ...previous, content: next } : previous)
    setSavedGalleryDraft(galleryItem)
    setLiveEdit(undefined)
    setDownloadFile(null)
    setNotice('内容草稿已保存')
  }

  async function writeContent() {
    if (!sample || !activeSource || !selected) return
    await publishDesignContent(sample.token, 'sku', sample.content.cell_signature)
    setNotice('飞书已写回并核验')
    setSavedGalleryDraft(undefined)
    gallerySync.current = undefined
    setSample(previous => previous?.token === sample.token ? {
      ...previous,
      content: { ...previous.content, cell_changes: [] },
    } : previous)
    setBusy('正在重新读取飞书并更新成图')
    setError('')
    async function refreshAfterWrite(request: DesignSource, record: DesignRecord, token: string) {
      try {
        let refreshed
        try { refreshed = await readCurrentSample(request, record.record_id) }
        catch (cause) {
          if ((cause as { response?: { status?: number } }).response?.status !== 502) throw cause
          refreshed = await readCurrentSample(request, record.record_id)
        }
        if (loadedRecord.current === record.record_id) {
          setPreviewDraft(null)
          setSample(previous => previous?.token === token ? refreshed : previous)
        }
      } catch (cause) {
        setError('已写回飞书。重新读取成图失败：' + errorText(cause))
      } finally {
        setBusy('')
      }
      if (galleryTask) {
        void regenerateDesignGallery(galleryTask, `${request.table_id}:${record.record_id}`).catch(cause => {
          setNotice('飞书已写回。所在任务重新生成未启动：' + errorText(cause))
        })
      }
    }
    void refreshAfterWrite(activeSource, selected, sample.token)
  }

  const activeContentTarget = activeHit ? targetFor(activeHit) : null

  return <main className="flex min-h-screen flex-col bg-slate-100 text-slate-900 xl:h-dvh xl:min-h-0">
    <header className="flex flex-wrap items-center justify-between gap-3 bg-slate-950 px-4 py-3 text-white sm:px-6">
      <div className="flex min-w-0 items-center gap-3">
        <Link href="/product-detail-generator" className="inline-flex shrink-0 items-center gap-1.5 rounded p-1.5 text-sm text-slate-300 hover:bg-white/10 hover:text-white">
          <ArrowLeft aria-hidden="true" className="h-4 w-4" />
          返回参数图生成
        </Link>
        <div className="hidden rounded-md bg-cyan-700 p-2 sm:block"><FileImage className="h-5 w-5" /></div>
        <h1 className="text-lg font-semibold tracking-tight">参数图模板工作台</h1>
      </div>
      <div className="flex flex-wrap items-center gap-2">
        <Button variant="ghost" size="icon" title="撤销" aria-label="撤销" className="text-slate-200 hover:bg-white/15 hover:text-white"
          disabled={!editor?.past.length || Boolean(busy)} onClick={undo}><Undo2 className="h-4 w-4" /></Button>
        <Button variant="ghost" size="icon" title="重做" aria-label="重做" className="text-slate-200 hover:bg-white/15 hover:text-white"
          disabled={!editor?.future.length || Boolean(busy)} onClick={redo}><Redo2 className="h-4 w-4" /></Button>
        <Button variant="outline" size="sm" className="border-slate-600 bg-transparent text-white hover:bg-white/15 hover:text-white"
          disabled={!canOutput} onClick={download}><Download className="mr-1.5 h-4 w-4" />导出样图</Button>
        {scope !== 'sku' && <Button variant="outline" size="sm" className="border-slate-600 bg-transparent text-white hover:bg-white/15 hover:text-white"
          disabled={!canOutput || activationOpen} onClick={() => setCopyName('')}>另存为</Button>}
        <Button size="sm" className="bg-cyan-700 text-white hover:bg-cyan-600"
          disabled={!canOutput || !dirty || (!namedTemplate && scope !== 'sku') || activationOpen} onClick={() => void save()}>
          <Save className="mr-1.5 h-4 w-4" />{scope === 'sku' ? '保存当前 SKU 样式' : '保存草稿'}</Button>
        {scope !== 'sku' && <Button variant="outline" size="sm" className="border-slate-600 bg-transparent text-white hover:bg-white/15 hover:text-white"
          disabled={!namedTemplate || !sample?.category[0] || catalogToken !== sample.token || dirty || Boolean(busy) || activationOpen || copyName !== null}
          onClick={() => setActivationOpen(true)}>设为生效模板</Button>}
      </div>
    </header>

    <div className="flex flex-wrap items-center gap-x-4 gap-y-2 border-b bg-white px-4 py-2.5 sm:px-6">
      <Button size="sm" variant={scope === 'sku' ? 'default' : 'outline'} disabled={Boolean(busy) || activationOpen}
        aria-pressed={scope === 'sku'} onClick={() => changeTemplate('sku')}>编辑当前 SKU</Button>
      <Button size="sm" variant={scope !== 'sku' ? 'default' : 'outline'} disabled={Boolean(busy) || activationOpen}
        aria-pressed={scope !== 'sku'} onClick={() => { if (scope === 'sku') changeTemplate('preset') }}>模板管理</Button>
      {scope !== 'sku' && <label className="flex items-center gap-2 text-xs font-medium text-slate-600">模板库
        <select className={selectClass + ' w-auto max-w-64'} value={templateSelection} aria-label="模板"
          disabled={Boolean(busy) || activationOpen} onChange={event => changeTemplate(event.target.value)}>
          {catalog.templates.map(template => <option key={template.id} value={template.id}>{template.name}</option>)}
          {scope === 'category' && sample?.category && sample.category.length >= 2 &&
            <option value="legacy-category">现有小类模板 · {sample.category.join(' / ')}</option>}
        </select>
      </label>}
      <span className="text-xs text-slate-600">
        {scope === 'sku' ? `SKU 样式 V${editor?.saved.version ?? 0} · ${selected?.sku ?? '请选择 SKU'}`
          : namedTemplate ? `草稿 V${namedTemplate.version}` : editor?.saved.inherits ? '未设置项继承全局' : '现有小类模板'}
        {activeBindings.length ? ` · 当前多维表 ${activeBindings.length} 个生效范围${hasEarlierBinding ? '含旧版本' : ''}` : ''}
        {dirty ? ' · 有未保存设置' : ''}
      </span>
      {scope === 'sku' && editor?.saved.effective_template && <span className="text-xs text-slate-700">
        当前生效模板 · {editor.saved.effective_template.name} V{editor.saved.effective_template.version} ·
        {' '}{({ category: '小类', major: '大类', global: '全局默认' })[editor.saved.effective_template.scope]}
        {' '}· SKU 单独样式 {editor.draft.reduce((sum, rule) => sum + Object.keys(rule.values).length, 0)} 项
      </span>}
      <div aria-live="polite" className="ml-auto flex items-center gap-1.5 text-xs text-slate-600">
        {status && (busy || updating ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Check className="h-3.5 w-3.5 text-emerald-700" />)}
        {status}
        {downloadFile && <a className="ml-2 font-medium text-cyan-800 underline" href={downloadFile.url} download={downloadFile.name}>
          下载 {downloadFile.name}
        </a>}
      </div>
    </div>
    {copyName !== null && <form aria-label="另存为命名模板" className="flex flex-wrap items-center gap-2 border-b border-cyan-200 bg-cyan-50 px-4 py-2 text-sm"
      onSubmit={event => { event.preventDefault(); if (copyName.trim()) void save(copyName.trim()) }}>
      <label htmlFor="design-template-name" className="font-medium">模板名称</label>
      <Input id="design-template-name" className="w-64" maxLength={80} value={copyName} disabled={Boolean(busy)}
        onChange={event => setCopyName(event.target.value)} autoFocus />
      <Button variant="outline" size="sm" type="button" disabled={Boolean(busy)} onClick={() => setCopyName(null)}>取消</Button>
      <Button size="sm" type="submit" disabled={!canOutput || !copyName.trim()}>保存为新模板</Button>
    </form>}
    {activationOpen && namedTemplate && sample && <DesignTemplateActivation
      token={sample.token} major={sample.category[0]} template={namedTemplate} bindings={catalog.bindings} errorText={errorText}
      onClose={() => setActivationOpen(false)}
      onPublished={(next, count) => {
        setCatalog(next); setActivationOpen(false)
        setNotice(`${namedTemplate.name} V${namedTemplate.version} 已在 ${count} 个小类生效`)
      }} />}
    {(error || previewError) && <div role="alert" className="flex flex-wrap items-center justify-between gap-2 border-b border-red-200 bg-red-50 px-4 py-2 text-sm text-red-800">
      <span>{error || previewError}</span>
      {!sample && targetRecord && (sourceKey || galleryTask) && <button className="flex items-center gap-1.5 underline" type="button" onClick={() => {
        restoredSourceKey.current = null
        loadedRecord.current = null
        setRestoreAttempt(value => value + 1)
      }}><RefreshCw className="h-3.5 w-3.5" />重新读取当前 SKU</button>}
      {sample && <button className="flex items-center gap-1.5 underline" type="button" onClick={() => {
        if (dirty && !window.confirm('重新载入会丢弃未保存的设置。继续吗？')) return
        if (previewError.includes('样品已过期') && selected) { void pickRecord(selected); return }
        setError(''); setPreviewError(''); resetContext(); setRefresh(value => value + 1)
      }}><RefreshCw className="h-3.5 w-3.5" />重新载入</button>}
    </div>}

    <div className="grid min-h-0 flex-1 grid-cols-1 overflow-hidden lg:grid-cols-[240px_minmax(0,1fr)_320px] xl:grid-cols-[260px_minmax(0,1fr)_340px]">
      <aside aria-label="预览资料" className="flex min-h-0 flex-col overflow-y-auto border-r bg-white">
        <details open={sourceOpen} onToggle={event => setSourceOpen(event.currentTarget.open)} className="border-b">
          <summary className="cursor-pointer px-4 py-3 text-sm font-semibold">飞书数据来源</summary>
          <form className="space-y-2.5 px-4 pb-4" onSubmit={event => { event.preventDefault(); void openGallery() }}>
            <label className="block space-y-1 text-xs font-medium text-slate-600">多维表链接
              <Input value={url} onChange={event => setUrl(event.target.value)} placeholder="粘贴飞书多维表链接" />
            </label>
            <label className="block space-y-1 text-xs font-medium text-slate-600">预览范围
              <select className={selectClass} value={galleryScope} onChange={event => setGalleryScope(event.target.value as DesignGalleryScope)}>
                <option value="table">当前数据表</option>
                <option value="base">整个多维表</option>
              </select>
            </label>
            <Button type="submit" size="sm" className="w-full" disabled={Boolean(busy) || !url.trim()}>解析链接并预览</Button>
            <Button type="button" size="sm" variant="outline" className="w-full" disabled={Boolean(busy)}
              aria-expanded={extractOpen} onClick={() => {
                if (!extractOpen && !extractInput && selected) setExtractInput(selected.sku)
                setExtractOpen(value => !value)
              }}>自动截图</Button>
            {extractOpen && <div className="space-y-2 rounded-md border bg-slate-50 p-2">
              <label htmlFor="design-extract-skus" className="block text-xs font-medium text-slate-700">截图 SKU 清单</label>
              <Textarea id="design-extract-skus" rows={3} value={extractInput} placeholder="粘贴要截图的 SKU"
                onChange={event => setExtractInput(event.target.value)} />
              <Button type="button" size="sm" className="w-full" disabled={Boolean(busy) || !url.trim() || !parseSkuInput(extractInput).length}
                onClick={() => void openGallery(parseSkuInput(extractInput))}>开始截图并写回飞书</Button>
              <p className="text-xs text-slate-600">成图后自动写回清单内的 SKU。截图归属有冲突时，可在预览中查看原因。</p>
            </div>}
            <Button type="button" size="sm" variant="outline" className="w-full" disabled={Boolean(busy) || !url.trim()}
              onClick={() => void inspect()}>选择视图编辑</Button>
            {base && source && <div className="space-y-2">
              <label className="block space-y-1 text-xs font-medium text-slate-600">数据表
                <select className={selectClass} value={source.table_id} onChange={event => chooseTable(base, source.lark_url, event.target.value)}>
                  {base.tables.map(item => <option key={item.table_id} value={item.table_id}>{item.name}</option>)}
                </select>
              </label>
              <label className="block space-y-1 text-xs font-medium text-slate-600">视图
                <select className={selectClass} value={source.view_id} onChange={event => setSource({ ...source, view_id: event.target.value })}>
                  {table?.views.map(view => <option key={view.view_id} value={view.view_id}>{view.name}</option>)}
                </select>
              </label>
              <label className="block space-y-1 text-xs font-medium text-slate-600">商品编号字段
                <select className={selectClass} value={source.sku_field} onChange={event => setSource({ ...source, sku_field: event.target.value })}>
                  <option value="">请选择</option>
                  {table?.fields.filter(field => field.sku_eligible || field.name === source.sku_field).map(field =>
                    <option key={field.name} value={field.name}>{field.name}</option>)}
                </select>
              </label>
              <Button type="button" size="sm" className="w-full bg-slate-800" disabled={Boolean(busy) || !source.view_id || !source.sku_field}
                onClick={loadRecords}>读取飞书视图</Button>
            </div>}
          </form>
        </details>
        <div className="flex border-b" aria-label="资料类型">
          {(['products', 'fields', 'assets'] as const).map(value => <button type="button" key={value}
            aria-pressed={tab === value} onClick={() => {
              setTab(value)
              updateProductDetailSearch({tab:value==='products'?null:value})
            }}
            className={`flex-1 border-b-2 py-2.5 text-sm ${tab === value ? 'border-cyan-700 font-semibold text-cyan-800' : 'border-transparent text-slate-600'}`}>
            {{ products: '商品', fields: '图层', assets: '素材' }[value]}
          </button>)}
        </div>
        {tab === 'products' ? <>
          <div className="border-b px-3 py-3">
            <label className="relative block"><Search className="absolute left-2.5 top-2.5 h-4 w-4 text-slate-400" />
              <Input aria-label="搜索 SKU 或型号" placeholder="搜索 SKU 或型号" value={query} onChange={event => setQuery(event.target.value)} className="pl-8" />
            </label>
            <p className="mt-2 text-xs text-slate-500">{filtered.length} 条商品记录</p>
          </div>
          <div className="min-h-0 flex-1 overflow-y-auto p-2">
            {filtered.map(record => <button type="button" key={record.record_id} aria-pressed={record.record_id === selected?.record_id}
              className={`block w-full rounded-md px-2 py-2 text-left hover:bg-slate-100 ${record.record_id === selected?.record_id ? 'bg-cyan-50 ring-1 ring-inset ring-cyan-200' : ''}`}
              disabled={Boolean(busy)} onClick={() => pickRecord(record)}>
              <span className="block font-mono text-sm font-medium">{record.sku}</span>
              <span className="block truncate text-xs text-slate-600">{[record.product_model, record.product_name].filter(Boolean).join(' · ')}</span>
              {filtered.filter(item => item.sku === record.sku).length > 1 && <span className="block truncate text-xs text-slate-500">记录 {record.record_id}</span>}
            </button>)}
          </div>
        </> : tab === 'assets' ? <div className="min-h-0 flex-1 space-y-2 overflow-y-auto p-2">
          <div className="grid grid-cols-2 gap-2">
            {(['image', 'font'] as const).map(kind => <label key={kind} className="inline-flex cursor-pointer items-center gap-1 rounded-md border px-2 py-1.5 text-xs hover:bg-slate-100">
              {kind === 'image' ? <ImagePlus className="h-4 w-4" /> : <Type className="h-4 w-4" />}
              {kind === 'image' ? '上传图片' : '上传字体'}
              <input type="file" className="sr-only" disabled={Boolean(busy)}
                accept={kind === 'image' ? 'image/png,image/jpeg,image/webp' : '.ttf,.otf'}
                onChange={event => { void upload(kind, event.target.files?.[0]) }} />
            </label>)}
          </div>
          {assets.map(asset => <div key={asset.id} className="flex min-w-0 items-center gap-2 rounded-md border px-2 py-1.5 text-xs">
            {asset.kind === 'image' ? <img className="h-7 w-7 object-contain" src={`${getApiBase()}/api/product-detail/assets/${encodeURIComponent(asset.id)}`} alt="" />
              : <Type className="h-4 w-4 shrink-0" />}
            <span className="truncate" title={asset.name}>{asset.name}</span>
          </div>)}
        </div> : <div className="min-h-0 flex-1 overflow-y-auto p-2">
          {!fieldList.length && <p className="p-2 text-xs text-slate-500">选择商品后可定位参数图中的元素</p>}
          {fieldList.map(hit => {
            const parts = parseParameterPath(hit.path)
            return <button type="button" key={hit.id} title={pathLabel(hit.path)} onClick={() => pickHit(hit, true)}
              onDoubleClick={() => setContentTarget(targetFor(hit))}
              aria-pressed={hit.id === activeHit?.id}
              style={{ paddingLeft: 8 + Math.max(0, parts.length - 1) * 12 }}
              className={`flex w-full items-center gap-1.5 rounded px-2 py-1.5 text-left text-xs hover:bg-slate-100 ${hit.id === activeHit?.id ? 'bg-cyan-50 text-cyan-800' : ''}`}>
              <span className="shrink-0 text-slate-500">{roleNames[hit.role]}</span><span className="truncate">{hit.text || parts[parts.length - 1]}</span>
            </button>
          })}
        </div>}
      </aside>

      <section aria-label="成图预览" className="flex min-h-0 min-w-0 flex-col border-b lg:border-b-0">
        <div className="flex min-h-11 flex-wrap items-center justify-between gap-1 border-b bg-white px-4 py-2">
          <h2 className="text-sm font-semibold">成图预览</h2>
          {sample && ocrPendingToken === sample.token && <span role="status" className="text-xs text-slate-600">正在后台核对图片中的重复参数</span>}
          {selected && <span className="text-xs text-slate-600">{selected.sku}{selected.product_model && ` · ${selected.product_model}`}</span>}
          {activeContentTarget && <Button size="sm" variant="outline" onClick={() => setContentTarget(activeContentTarget)}>
            {activeContentTarget.kind === 'name' ? '改名' : activeContentTarget.kind === 'image' ? '编辑附件' : '编辑参数值'}
          </Button>}
        </div>
        {content && scope === 'sku' && <div className="flex flex-wrap items-start gap-2 border-b bg-white px-4 py-2 text-xs">
          {galleryTask && <Link className="px-1 py-2 text-cyan-800 underline" href={`/product-detail-generator/preview/${encodeURIComponent(galleryTask)}`}>打开所在缩略图任务</Link>}
          {content.cell_changes.length > 0 && <Button size="sm" variant="outline" onClick={() => setContentPublish(true)}>写回当前 SKU（{content.cell_changes.length}）</Button>}
          {Object.entries(content.values).some(([, field]) => !field.value) && <details>
            <summary className="cursor-pointer py-2">填写空参数</summary>
            <ul className="max-h-32 overflow-auto">
              {Object.entries(content.values).filter(([, field]) => !field.value).map(([path]) =>
                <li key={path}><button type="button" className="rounded px-2 py-1 text-left hover:bg-slate-100" onClick={() => setContentTarget({ kind: 'value', path, value: '' })}>{pathLabel(path)}</button></li>)}
            </ul>
          </details>}
          {Object.entries(content.images).some(([, image]) => image.count === 0 && !image.draft) && <details>
            <summary className="cursor-pointer py-2">补图到空附件字段</summary>
            <ul className="max-h-32 overflow-auto">
              {Object.entries(content.images).filter(([, image]) => image.count === 0 && !image.draft).map(([field]) =>
                <li key={field}><button type="button" className="rounded px-2 py-1 text-left hover:bg-slate-100" onClick={() => setContentTarget({ kind: 'image', field, index: 0 })}>{field}</button></li>)}
            </ul>
          </details>}
        </div>}
        {sample?.warnings.length ? <details className="border-b border-amber-200 bg-amber-50 px-4 py-2 text-xs text-amber-900">
          <summary className="cursor-pointer">数据提示（{sample.warnings.length}）</summary>
          <ul className="mt-1 max-h-32 list-disc space-y-1 overflow-y-auto pl-4">{sample.warnings.map(item => <li key={item}>{item}</li>)}</ul>
        </details> : null}
        <DesignCanvas markup={markup} zoom={zoom} selectedId={activeHit?.id || ''} focusTop={focusTop}
          onFit={() => setZoom(value => value === null ? 1 : null)}
          onSelect={pickHit} onEdit={hit => setContentTarget(targetFor(hit))}
          onLayout={(next, _pages, values) => { setHits(next); setCanvas(values) }} />
      </section>

      <DesignInspector selector={selector} setSelector={changeSelector} hits={hits} activeHit={activeHit} draft={draft ?? []}
        context={editor?.saved ?? null} canvas={canvas} update={edit} disabled={!editor || Boolean(busy) || activationOpen} assets={assets} upload={upload} />
    </div>
    {contentTarget && <ContentEditor target={contentTarget} onClose={() => { setContentTarget(null); setLiveEdit(undefined) }}
      onSave={saveContent} onDraft={setLiveEdit} errorText={errorText} />}
    {contentPublish && content && selected && <ContentPublishDialog scope="sku" content={content}
      table={table?.name || galleryTableName || activeSource?.table_id || '当前数据表'} sku={selected.sku}
      onClose={() => setContentPublish(false)} onPublish={writeContent} errorText={errorText} />}
  </main>
}
