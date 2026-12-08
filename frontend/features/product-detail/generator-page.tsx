'use client'

import { type MouseEvent, useEffect, useMemo, useRef, useState } from 'react'
import { useMutation, useQuery } from '@tanstack/react-query'
import { useRouter } from 'next/navigation'
import Link from 'next/link'
import { ArrowDown, ArrowLeft, ArrowUp, Download, Eye, ImagePlus, Loader2, Pencil, Redo2, Save, Trash2, Undo2, Upload } from 'lucide-react'

import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import {
  ProductDetailDraft, ProductDetailDraftPayload, ProductDetailPreflight, ProductDetailRecord, ProductDetailSource,
  createProductDetailTask, createProductDetailVisualSyncTask, deleteProductDetailAsset, getApiBase, getProductDetailAssets, getProductDetailDraft, getProductDetailTemplate,
  exportProductDetailPreview, inspectLarkBase, preflightProductDetail, previewProductDetail, saveProductDetailDraft, saveProductDetailTemplate,
  renameProductDetailAsset, resetProductDetailTemplate, uploadProductDetailAsset,
} from '@/lib/api'
import { parseParameterPath } from '@/lib/parameter-path'
import BatchSetup from './batch-setup'
import LarkButtonSetup from './lark-button-setup'
import TemplateSettingsFields from './template-settings-fields'
import { ScopedStyleEditor, scopeContext } from './scoped-style-editor'

type Template = any

const clone = <T,>(value: T): T => JSON.parse(JSON.stringify(value))
let legacyDraftRequest: Promise<ProductDetailDraft> | null = null

function errorText(error: any) {
  const detail = error?.response?.data?.detail
  return typeof detail === 'string' ? detail : detail ? '数据预检未通过' : error?.message || '操作失败'
}

function reconcile(template: Template, paths: string[]): Template {
  const next = clone(template)
  const oldFields = new Map<string, any>()
  const legacyFields = new Map<string, any>()
  const oldSections = new Map<string, any>()
  for (const section of next.sections || []) {
    oldSections.set(`${section.primary || ''}\u0000${section.title}`, section)
    for (const field of section.fields || []) {
      oldFields.set(field.key, field)
      legacyFields.set(`${section.title}\u0000${field.label}`, field)
    }
  }
  const groups = new Map<string, { primary: string; secondary: string; paths: string[] }>()
  for (const path of paths) {
    const [primary, secondary] = parseParameterPath(path)
    const key = `${primary}\u0000${secondary}`
    const group = groups.get(key) || { primary, secondary, paths: [] }
    group.paths.push(path); groups.set(key, group)
  }
  next.schema_version = 3
  next.scope_overrides ||= {}
  next.divider_defaults ||= { visible: true, color: '#000000', width: 1, style: 'solid', space_before: 29, space_after: 30 }
  next.text_defaults.row ||= { style: {}, prefix: null, box: { x_offset: 0, min_height: 0, space_before: 0, space_after: 4 }, content_layout: { compact: false, gap: 0, horizontal_gap: 0, vertical_gap: 4, justify: 'start', align: 'baseline', max_per_row: 2, snap: 'start' } }
  next.text_defaults.content ||= { style: {}, prefix: null, box: {}, content_layout: {} }
  next.text_defaults.caption ||= { style: {}, prefix: null, box: {}, content_layout: {} }
  next.text_defaults.content.style ||= {}; next.text_defaults.content.style.font_weight ??= 700
  next.text_defaults.row.box ||= {}; next.text_defaults.row.box.min_height ??= 0
  next.text_defaults.row.content_layout ||= {}; next.text_defaults.row.content_layout.justify ||= 'start'; next.text_defaults.row.content_layout.align ||= 'baseline'; next.text_defaults.row.content_layout.max_per_row ||= 2; next.text_defaults.row.content_layout.snap ||= 'start'
  next.title = ''
  next.sections = Array.from(groups.values()).map((group, order) => {
    const previous = oldSections.get(`${group.primary}\u0000${group.secondary}`) || {}
    return {
      key: `${group.primary}.${group.secondary}`,
      visible: true, x_offset: 0, y_offset: 0, space_before: 14, space_after: 6,
      title_style: {}, title_box: {}, prefix: null, title_override: { style: {}, prefix: null, box: {}, content_layout: {} },
      inline_heading: false, inline_gap: 12, inline_align: 'baseline', ...previous,
      primary: group.primary, title: group.secondary, order,
      fields: group.paths.map((path, fieldOrder) => ({
        value_template: '{value}', visible: true,
        x_offset: 0, y_offset: 0, space_before: 0, space_after: 4,
        label_width: 0, style: {}, label_style: {}, content_style: {}, label_box: {}, content_box: {},
        label_prefix: null, content_prefix: null,
        label_override: { style: {}, prefix: null, box: {}, content_layout: {} },
        content_override: { style: {}, prefix: null, box: {}, content_layout: {} },
        row_override: { style: {}, prefix: null, box: {}, content_layout: {} },
        content: { mode: 'text', asset_id: '', image_width: 120, x_offset: 0, y_offset: 0 },
        ...(oldFields.get(path) || legacyFields.get(`${group.secondary}\u0000${parseParameterPath(path)[2]}`) || {}), key: path, label: parseParameterPath(path)[2], order: fieldOrder,
      })),
    }
  })
  return next
}

function categoryOrder(data: ProductDetailPreflight, category: string[]) {
  return (data.category_orders || []).find(item => item.category[0] === category[0] && item.category[1] === category[1])
}

function FieldSelect({ label, value, items, onChange, optional = false, labels = {} }: { label: string; value: string; items: string[]; onChange: (value: string) => void; optional?: boolean; labels?: Record<string, string> }) {
  return <div className="space-y-2"><label className="text-sm font-medium">{label}</label><Select value={value || '__none__'} onValueChange={(item) => onChange(item === '__none__' ? '' : item)}><SelectTrigger><SelectValue /></SelectTrigger><SelectContent>{optional ? <SelectItem value="__none__">不使用</SelectItem> : null}{items.map(item => <SelectItem key={item} value={item}>{labels[item] || item}</SelectItem>)}</SelectContent></Select></div>
}

function FieldTree({ template, selectedPath, select, mutate, moveSection, move, drop, canReorder }: {
  template: Template
  selectedPath: string
  select: (path: string) => void
  mutate: (change: (draft: Template) => void) => void
  moveSection: (sectionIndex: number, delta: number) => void
  move: (sectionIndex: number, fieldIndex: number, delta: number) => void
  drop: (sectionIndex: number, fieldIndex: number, sourceKey: string) => void
  canReorder: boolean
}) {
  const groups: Array<{ primary: string; sections: Array<{ section: any; sectionIndex: number }> }> = []
  for (const [sectionIndex, section] of (template.sections || []).entries()) {
    let group = groups.find(item => item.primary === section.primary)
    if (!group) { group = { primary: section.primary, sections: [] }; groups.push(group) }
    group.sections.push({ section, sectionIndex })
  }
  return <div className="min-h-0 flex-1 space-y-3 overflow-y-auto pr-1">{groups.map(group => <section key={group.primary} className="space-y-1 rounded-lg border bg-slate-50 p-1">
    <button type="button" className={`w-full rounded px-2 py-1.5 text-left text-sm font-bold ${selectedPath === group.primary ? 'bg-blue-100 text-blue-900' : 'bg-white'}`} onClick={() => select(group.primary)}>一级：{group.primary}</button>
    {group.sections.map(({ section, sectionIndex }) => <div key={section.key} className="space-y-1 pl-2">
      <p className={`flex items-center gap-2 rounded px-2 py-1 text-sm font-semibold ${selectedPath === section.key ? 'bg-blue-50 text-blue-900' : ''}`}><input type="checkbox" checked={section.visible} onChange={event => mutate(draft => { draft.sections[sectionIndex].visible = event.target.checked })} /><button type="button" className="min-w-0 flex-1 text-left" onClick={() => select(section.key)}>二级：{section.title}</button>{canReorder ? <><Button size="icon" variant="ghost" className="h-7 w-7" onClick={() => moveSection(sectionIndex, -1)}><ArrowUp className="h-3 w-3" /></Button><Button size="icon" variant="ghost" className="h-7 w-7" onClick={() => moveSection(sectionIndex, 1)}><ArrowDown className="h-3 w-3" /></Button></> : null}</p>
      {section.fields.map((field: any, fieldIndex: number) => <div key={field.key} draggable={canReorder} onDragStart={event => { if (canReorder) event.dataTransfer.setData('text/plain', field.key) }} onDragOver={event => { if (canReorder) event.preventDefault() }} onDrop={event => { if (!canReorder) return; event.preventDefault(); drop(sectionIndex, fieldIndex, event.dataTransfer.getData('text/plain')) }} className={`ml-3 flex items-center gap-1 rounded border p-2 text-xs ${canReorder ? 'cursor-grab' : ''} ${selectedPath === field.key ? 'border-blue-400 bg-blue-50' : 'bg-white'}`}><input type="checkbox" checked={field.visible} onChange={event => mutate(draft => { draft.sections[sectionIndex].fields[fieldIndex].visible = event.target.checked })} /><button className="min-w-0 flex-1 truncate text-left" onClick={() => select(field.key)} title={field.key}>{field.label}</button>{canReorder ? <><Button size="icon" variant="ghost" className="h-7 w-7" onClick={() => move(sectionIndex, fieldIndex, -1)}><ArrowUp className="h-3 w-3" /></Button><Button size="icon" variant="ghost" className="h-7 w-7" onClick={() => move(sectionIndex, fieldIndex, 1)}><ArrowDown className="h-3 w-3" /></Button></> : null}</div>)}
    </div>)}
  </section>)}</div>
}

export default function ProductDetailGeneratorPage() {
  const router = useRouter()
  const [taskId, setTaskId] = useState('')
  const [larkUrl, setLarkUrl] = useState('')
  const [structure, setStructure] = useState<any>(null)
  const [tableId, setTableId] = useState('')
  const [viewId, setViewId] = useState('')
  const [skuField, setSkuField] = useState('')
  const [nameField, setNameField] = useState('')
  const [modelField, setModelField] = useState('')
  const [templateMode, setTemplateMode] = useState<'global' | 'category'>('global')
  const [checked, setChecked] = useState<ProductDetailPreflight | null>(null)
  const [fieldDecisions, setFieldDecisions] = useState<Record<string, string>>({})
  const [fieldSignature, setFieldSignature] = useState('')
  const [selectedSku, setSelectedSku] = useState('')
  const [template, setTemplate] = useState<Template | null>(null)
  const [templateVersion, setTemplateVersion] = useState(0)
  const [preview, setPreview] = useState('')
  const [message, setMessage] = useState('')
  const [history, setHistory] = useState<Template[]>([])
  const [future, setFuture] = useState<Template[]>([])
  const [selectedField, setSelectedField] = useState('')
  const [draftHydrated, setDraftHydrated] = useState(false)
  const [draftStatus, setDraftStatus] = useState<'loading' | 'saving' | 'saved' | 'error'>('loading')
  const [draftUpdatedAt, setDraftUpdatedAt] = useState<string | null>(null)
  const [taskStatus, setTaskStatus] = useState('')
  const [refreshStatus, setRefreshStatus] = useState<'idle' | 'cached' | 'refreshing' | 'fresh' | 'error'>('idle')
  const [skuChoice, setSkuChoice] = useState<{ path: string; records: ProductDetailRecord[] } | null>(null)
  const [resetConfirm, setResetConfirm] = useState(false)
  const importRef = useRef<HTMLInputElement>(null)

  const selectedTable = structure?.tables?.find((item: any) => item.table_id === tableId)
  const fieldNames = (selectedTable?.fields || []).map((item: any) => item.name)
  const selectedRecord = checked?.records.find(item => item.sku === selectedSku) || checked?.records[0]
  const category = selectedRecord?.category || []
  const templateScope = templateMode === 'category' && category.length === 2 ? 'category' : 'global'
  const source: ProductDetailSource = { lark_url: larkUrl.trim(), table_id: tableId, table_name: selectedTable?.name || '', view_id: viewId, sku_field: skuField, name_field: nameField, model_field: modelField, template_mode: templateMode, field_decisions: fieldDecisions, field_signature: fieldSignature }
  const draftPayload: ProductDetailDraftPayload = {
    source, selected_sku: selectedSku, selected_field: selectedField,
    template, template_scope: templateScope, template_version: templateVersion,
  }
  const draftLabel = draftStatus === 'loading' ? '正在读取草稿'
    : draftStatus === 'saving' ? '正在保存草稿'
      : draftStatus === 'error' ? '草稿保存失败'
        : draftUpdatedAt ? `草稿已保存 ${new Date(draftUpdatedAt).toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' })}` : '草稿已保存'

  const loadEditorTemplate = async (
    data: ProductDetailPreflight,
    record: ProductDetailRecord,
    mode = templateMode,
    editorDraft?: ProductDetailDraftPayload | null,
  ) => {
    const recordCategory = record.category || []
    const scope = mode === 'category' && recordCategory.length === 2 ? 'category' : 'global'
    const loaded = await getProductDetailTemplate(scope, recordCategory[0], recordCategory[1])
    const related = scope === 'global'
      ? data.records
      : data.records.filter(item => item.category?.[0] === recordCategory[0] && item.category?.[1] === recordCategory[1])
    const available = new Set(related.flatMap(item => Object.keys(item.values)))
    const canRestoreTemplate = Boolean(
      editorDraft?.template && editorDraft.template_scope === scope && editorDraft.template_version === loaded.version,
    )
    const baseTemplate = canRestoreTemplate ? editorDraft!.template : loaded.template
    const preferredOrder = record.ordered_paths || (scope === 'category' ? categoryOrder(data, recordCategory)?.paths || data.global_order : data.global_order)
    const paths = [...preferredOrder, ...Array.from(available).sort()].filter((path, index, all) => available.has(path) && all.indexOf(path) === index)
    const nextTemplate = reconcile(baseTemplate, paths)
    if (!baseTemplate.text_defaults?.caption && loaded.template.text_defaults?.caption) {
      nextTemplate.text_defaults.caption = clone(loaded.template.text_defaults.caption)
    }
    setTemplate(nextTemplate); setTemplateVersion(loaded.version)
    setHistory([]); setFuture([])
    return { restored: canRestoreTemplate, stale: Boolean(editorDraft?.template) && !canRestoreTemplate }
  }

  useEffect(() => {
    let active = true
    void (async () => {
      const query = new URLSearchParams(window.location.search)
      const queryUrl = query.get('larkUrl') || ''
      let restoredTaskId = query.get('taskId') || ''
      if (!restoredTaskId && queryUrl) {
        setLarkUrl(queryUrl); setDraftHydrated(true); setDraftStatus('saved')
        return
      }
      try {
        const saved = restoredTaskId
          ? await getProductDetailDraft(restoredTaskId)
          : await (legacyDraftRequest ||= getProductDetailDraft())
        if (!saved.exists) {
          setLarkUrl(queryUrl); setDraftStatus('saved')
          return
        }
        restoredTaskId = saved.task_id
        if (!query.get('taskId')) router.replace(`/product-detail-generator?taskId=${encodeURIComponent(restoredTaskId)}`)
        const editorDraft = saved.payload
        if (!editorDraft) throw new Error('参数图编辑任务没有可恢复状态')
        const restoredSource = editorDraft.source
        setFieldDecisions(restoredSource.field_decisions || {}); setFieldSignature(restoredSource.field_signature || '')
        setTaskId(restoredTaskId); setDraftUpdatedAt(saved.updated_at); setTaskStatus(saved.task_status)
        setLarkUrl(restoredSource.lark_url); setTableId(restoredSource.table_id); setViewId(restoredSource.view_id)
        setSkuField(restoredSource.sku_field); setNameField(restoredSource.name_field || ''); setModelField(restoredSource.model_field || '')
        setTemplateMode(restoredSource.template_mode); setSelectedField(editorDraft.selected_field || '')
        const cached = saved.preflight_cache
        const cacheMatches = Boolean(cached && JSON.stringify(cached.source) === JSON.stringify(restoredSource))
        if (cacheMatches && cached) {
          const cachedSelected = cached.result.records.find(item => item.sku === editorDraft.selected_sku) || cached.result.records[0]
          setChecked(cached.result); setSelectedSku(cachedSelected?.sku || '')
          if (cachedSelected) await loadEditorTemplate(cached.result, cachedSelected, restoredSource.template_mode, editorDraft)
          setRefreshStatus('cached')
          setMessage(`已加载上次预检：${cached.result.record_count} 个 SKU，正在同步飞书最新数据`)
        }
        setDraftStatus('saved'); setDraftHydrated(true); setRefreshStatus('refreshing')
        const [nextStructure, data] = await Promise.all([
          inspectLarkBase(restoredSource.lark_url),
          preflightProductDetail(restoredSource, restoredTaskId),
        ])
        setStructure(nextStructure)
        const selected = data.records.find(item => item.sku === editorDraft.selected_sku) || data.records[0]
        setChecked(data); setSelectedSku(selected?.sku || '')
        setFieldSignature(data.field_signature || '')
        const templateRestore = data.valid && selected
          ? await loadEditorTemplate(data, selected, restoredSource.template_mode, editorDraft)
          : null
        setMessage(templateRestore?.stale
          ? `草稿基于旧模板版本，已加载最新模板；重新预检通过 ${data.record_count} 个 SKU`
          : data.valid ? `已恢复草稿并重新预检：${data.record_count} 个 SKU 通过` : '已恢复草稿并重新预检，仍有字段需要处理')
        setDraftStatus('saved'); setRefreshStatus('fresh')
      } catch (error) {
        setMessage(`飞书最新数据刷新失败，已保留上次编辑内容：${errorText(error)}`)
        setRefreshStatus('error')
      } finally {
        if (active) setDraftHydrated(true)
      }
    })()
    return () => { active = false }
  }, []) // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    if (!draftHydrated || !taskId || !larkUrl.trim() || !tableId || !viewId || !skuField) return
    setDraftStatus('saving')
    const timer = window.setTimeout(() => {
      void saveProductDetailDraft(draftPayload, taskId).then(saved => {
        setDraftUpdatedAt(saved.updated_at); setDraftStatus('saved')
      }).catch(() => setDraftStatus('error'))
    }, 800)
    return () => window.clearTimeout(timer)
  }, [draftHydrated, taskId, larkUrl, tableId, viewId, skuField, nameField, modelField, templateMode, selectedSku, selectedField, template, templateScope, templateVersion, fieldDecisions, fieldSignature]) // eslint-disable-line react-hooks/exhaustive-deps

  const assetsQuery = useQuery({ queryKey: ['product-detail-assets'], queryFn: getProductDetailAssets })
  const inspectMutation = useMutation({
    mutationFn: () => inspectLarkBase(larkUrl.trim()),
    onSuccess: async data => {
      setStructure(data)
      const table = data.tables.find((item: any) => item.table_id === data.default_table_id) || data.tables[0]
      const nextTableId = table?.table_id || ''
      setTableId(nextTableId)
      const view = table?.views.find((item: any) => item.view_id === data.default_view_id) || table?.views[0]
      const nextViewId = view?.view_id || ''
      setViewId(nextViewId)
      const names = (table?.fields || []).map((item: any) => item.name)
      const nextSkuField = names.find((name: string) => ['SKU', 'SKU编码', '商品编号', '产品编号'].includes(name)) || names[0] || ''
      const nextNameField = names.find((name: string) => ['产品名称', '商品名称', '产品名', '名称'].includes(name)) || ''
      const nextModelField = names.find((name: string) => ['产品型号', '商品型号', '型号', 'Model'].includes(name)) || ''
      setSkuField(nextSkuField); setNameField(nextNameField); setModelField(nextModelField)
      setChecked(null)
      setFieldDecisions({}); setFieldSignature(''); setTemplate(null); setPreview('')
      if (nextTableId && nextViewId && nextSkuField) {
        setDraftStatus('saving')
        try {
          const saved = await saveProductDetailDraft({
            ...draftPayload,
            source: { ...source, table_id: nextTableId, view_id: nextViewId, sku_field: nextSkuField, name_field: nextNameField, model_field: nextModelField, field_decisions: {}, field_signature: '' },
          }, taskId)
          setTaskId(saved.task_id); setDraftUpdatedAt(saved.updated_at); setDraftStatus('saved')
          router.replace(`/product-detail-generator?taskId=${encodeURIComponent(saved.task_id)}`)
        } catch (error) {
          setDraftStatus('error'); setMessage(`创建参数图编辑任务失败：${errorText(error)}`)
        }
      }
    },
  })
  const preflightMutation = useMutation({
    mutationFn: () => preflightProductDetail(source, taskId),
    onSuccess: async data => {
      const first = data.records[0]
      setChecked(data); setSelectedSku(first?.sku || '')
      setFieldSignature(data.field_signature || '')
      if (source.field_signature && source.field_signature !== data.field_signature) setFieldDecisions({})
      if (!data.valid) { setTemplate(null); setPreview('') }
      if (data.valid && first) await loadEditorTemplate(data, first)
    },
  })
  const saveMutation = useMutation({
    mutationFn: () => saveProductDetailTemplate(templateScope, template, templateVersion, category[0], category[1]),
    onSuccess: data => { setTemplate(data.template); setTemplateVersion(data.version); setMessage(`模板 V${data.version} 已保存`) },
  })
  const resetTemplateMutation = useMutation({
    mutationFn: () => resetProductDetailTemplate(templateScope, template, templateVersion, category[0], category[1]),
    onSuccess: data => {
      const paths = template.sections.flatMap((section: any) => section.fields.map((field: any) => field.key))
      setTemplate(reconcile(data.template, paths)); setTemplateVersion(data.version)
      setHistory([]); setFuture([]); setResetConfirm(false)
      setMessage(`已恢复系统默认样式并保存模板 V${data.version}`)
    },
  })
  const taskMutation = useMutation({
    mutationFn: () => createProductDetailTask(source, taskId),
    onSuccess: task => router.push(`/product-detail-generator/tasks/${task.id}`),
  })
  const visualTaskMutation = useMutation({
    mutationFn: () => createProductDetailVisualSyncTask(source),
    onSuccess: task => router.push(`/product-detail-generator/tasks/${task.id}`),
  })
  const savedCategoryOrder = templateScope === 'category' && checked ? categoryOrder(checked, category)?.paths || checked.global_order : checked?.global_order || []
  const previewOrder = templateScope === 'category' && template
    ? template.sections.flatMap((section: any) => section.fields.map((field: any) => field.key))
    : selectedRecord?.ordered_paths || checked?.global_order || []
  const previewSequence = useRef(0)
  const previewMutation = useMutation({
    mutationFn: async () => {
      const sequence = ++previewSequence.current
      const markup = await previewProductDetail(selectedRecord as ProductDetailRecord, template, previewOrder)
      return { sequence, markup }
    },
    onSuccess: ({ sequence, markup }) => {
      if (sequence === previewSequence.current) setPreview(markup)
    },
  })
  const exportMutation = useMutation({
    mutationFn: () => exportProductDetailPreview(selectedRecord as ProductDetailRecord, template, previewOrder),
    onSuccess: ({ blob, filename }) => {
      const url = URL.createObjectURL(blob)
      const link = document.createElement('a'); link.href = url; link.download = filename; link.click()
      window.setTimeout(() => URL.revokeObjectURL(url), 1000)
      setMessage(`已导出当前 SKU：${selectedRecord?.sku || ''}`)
    },
  })

  useEffect(() => { if (checked?.valid && selectedRecord && template) previewMutation.mutate() }, [template, selectedSku, checked]) // eslint-disable-line react-hooks/exhaustive-deps

  const selectSku = async (sku: string) => {
    setSelectedSku(sku)
    const record = checked?.records.find(item => item.sku === sku)
    if (checked && record && templateMode === 'category') await loadEditorTemplate(checked, record)
  }
  const selectStylePath = async (path: string) => {
    setSelectedField(path)
    if (!template || !checked || !path) return
    const context = scopeContext(template, path)
    const matches = (record: ProductDetailRecord) => {
      const keys = Object.keys(record.values || {})
      return context.level === 'field' ? keys.includes(path) : keys.some(key => key.startsWith(`${path}.`))
    }
    if (selectedRecord && matches(selectedRecord)) return
    const currentCategory = selectedRecord?.category || []
    const candidates = checked.records.filter(record => matches(record) && (
      templateMode !== 'category' || (record.category?.[0] === currentCategory[0] && record.category?.[1] === currentCategory[1])
    ))
    if (candidates.length === 1) {
      await selectSku(candidates[0].sku)
      setMessage(`当前 SKU 没有该参数，已切换到 ${candidates[0].sku}`)
    } else if (candidates.length > 1) {
      setSkuChoice({ path, records: candidates })
    } else {
      setMessage('当前模板范围内没有 SKU 包含该参数，已保留当前 SKU')
    }
  }
  const selectTemplateMode = async (mode: 'global' | 'category') => {
    setTemplateMode(mode)
    if (checked?.valid && selectedRecord) await loadEditorTemplate(checked, selectedRecord, mode)
    setSelectedField('')
  }
  const prepareMappingReturn = async (event: MouseEvent<HTMLAnchorElement>, href: string) => {
    event.preventDefault()
    if (!taskId) return
    setDraftStatus('saving')
    try {
      const saved = await saveProductDetailDraft(draftPayload, taskId)
      setDraftUpdatedAt(saved.updated_at); setDraftStatus('saved')
      window.location.assign(href)
    } catch {
      setDraftStatus('error'); setMessage('编辑状态保存失败，暂未跳转映射工作台')
    }
  }

  const mutateTemplate = (change: (draft: Template) => void) => {
    if (!template) return
    const next = clone(template); change(next)
    setHistory(current => [...current.slice(-29), clone(template)]); setFuture([]); setTemplate(next)
  }
  const undo = () => { if (!history.length || !template) return; setFuture(current => [clone(template), ...current]); setTemplate(history.at(-1)); setHistory(current => current.slice(0, -1)) }
  const redo = () => { if (!future.length || !template) return; setHistory(current => [...current, clone(template)]); setTemplate(future[0]); setFuture(current => current.slice(1)) }
  const move = (sectionIndex: number, fieldIndex: number, delta: number) => mutateTemplate(draft => {
    const fields = draft.sections[sectionIndex].fields; const target = fieldIndex + delta
    if (target < 0 || target >= fields.length) return
    ;[fields[fieldIndex], fields[target]] = [fields[target], fields[fieldIndex]]
    fields.forEach((field: any, index: number) => { field.order = index })
  })
  const moveSection = (sectionIndex: number, delta: number) => mutateTemplate(draft => {
    const section = draft.sections[sectionIndex]
    const peers = draft.sections.map((item: any, index: number) => ({ item, index })).filter(({ item }: any) => item.primary === section.primary)
    const peerIndex = peers.findIndex(({ index }: any) => index === sectionIndex)
    const target = peers[peerIndex + delta]?.index
    if (target == null) return
    ;[draft.sections[sectionIndex], draft.sections[target]] = [draft.sections[target], draft.sections[sectionIndex]]
    draft.sections.forEach((item: any, index: number) => { item.order = index })
  })
  const dropField = (sectionIndex: number, targetIndex: number, sourceKey: string) => mutateTemplate(draft => {
    const fields = draft.sections[sectionIndex].fields
    const sourceIndex = fields.findIndex((field: any) => field.key === sourceKey)
    if (sourceIndex < 0 || sourceIndex === targetIndex) return
    const [field] = fields.splice(sourceIndex, 1)
    fields.splice(targetIndex, 0, field)
    fields.forEach((item: any, index: number) => { item.order = index })
  })
  const resizePreviewFrame = (frame: HTMLIFrameElement) => {
    const previewWindow = frame.contentWindow as (Window & { __pdgPaginate?: () => number }) | null
    const applySize = () => {
      previewWindow?.__pdgPaginate?.()
      const documentHeight = frame.contentDocument?.querySelector('#pdg-document')?.getBoundingClientRect().height || 0
      frame.style.height = `${Math.max(1, Math.ceil(documentHeight))}px`
    }
    applySize()
    void frame.contentDocument?.fonts?.ready.then(applySize)
  }

  const uploadAsset = async (kind: 'image' | 'font', file?: File) => {
    if (!file) return
    await uploadProductDetailAsset(kind, file); await assetsQuery.refetch(); setMessage(`${kind === 'image' ? '图片' : '字体'}素材已上传`)
  }
  const renameAsset = async (asset: any) => {
    const name = window.prompt('素材名称', asset.name)?.trim()
    if (!name) return
    try { await renameProductDetailAsset(asset.id, name); await assetsQuery.refetch() } catch (error) { setMessage(errorText(error)) }
  }
  const deleteAsset = async (asset: any) => {
    if (!window.confirm(`删除素材“${asset.name}”？`)) return
    try { await deleteProductDetailAsset(asset.id); await assetsQuery.refetch() } catch (error) { setMessage(errorText(error)) }
  }
  const importTemplate = async (file?: File) => {
    if (!file) return
    const form = new FormData(); form.append('file', file)
    const query = new URLSearchParams({ major: category[0] || '', minor: category[1] || '' })
    const response = await fetch(`${getApiBase()}/api/product-detail/templates/${templateScope}/import?${query}`, { method: 'POST', body: form })
    if (!response.ok) throw new Error('模板包导入失败')
    const loaded = await response.json(); setTemplate(reconcile(loaded.template, savedCategoryOrder)); setTemplateVersion(loaded.version)
  }

  return <main className="min-h-dvh bg-slate-50 text-slate-950">
    <header className="border-b bg-white"><div className="mx-auto flex max-w-[1700px] items-center justify-between gap-4 px-4 py-4"><div className="flex items-center gap-3"><Button asChild variant="ghost" size="icon"><Link href="/"><ArrowLeft className="h-4 w-4" /></Link></Button><div><h1 className="text-xl font-bold">参数图生成</h1><p className="text-sm text-slate-500">飞书参数值 → 模板编辑 → 参数图任务</p></div></div><div className="flex items-center gap-3"><span aria-live="polite" className={`hidden text-xs sm:inline ${draftStatus === 'error' ? 'text-red-700' : 'text-slate-500'}`}>{draftStatus === 'saving' ? <Loader2 className="mr-1 inline h-3 w-3 animate-spin" /> : null}{draftLabel}</span>{template ? <div className="flex gap-2"><Button variant="outline" onClick={undo} disabled={!history.length}><Undo2 className="mr-2 h-4 w-4" />撤销</Button><Button variant="outline" onClick={redo} disabled={!future.length}><Redo2 className="mr-2 h-4 w-4" />重做</Button><Button onClick={() => saveMutation.mutate()} disabled={saveMutation.isPending}><Save className="mr-2 h-4 w-4" />保存模板</Button></div> : null}</div></div></header>
    <div className="mx-auto max-w-[1700px] space-y-4 p-4 lg:p-6">
      <BatchSetup />
      <div className="flex justify-end">
        <Button asChild variant="outline"><Link href="/product-detail-generator/templates">参数图模板工作台</Link></Button>
      </div>
      <LarkButtonSetup />
      <Card><CardHeader><CardTitle>1. 读取飞书视图</CardTitle><CardDescription>任务状态：{taskStatus === 'awaiting_review' ? '编辑中' : taskStatus || '尚未创建'} · 数据状态：{refreshStatus === 'refreshing' ? '正在后台同步飞书' : refreshStatus === 'cached' ? '已显示上次预检' : refreshStatus === 'fresh' ? '已是最新数据' : refreshStatus === 'error' ? '刷新失败，显示缓存' : '等待预检'}。生成时会再次读取并冻结最新数据。</CardDescription></CardHeader><CardContent className="space-y-4">
        <div className="flex gap-2"><Input value={larkUrl} onChange={event => setLarkUrl(event.target.value)} placeholder="粘贴飞书多维表格链接" /><Button variant="outline" onClick={() => inspectMutation.mutate()} disabled={!larkUrl.trim() || inspectMutation.isPending}>{inspectMutation.isPending ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : null}解析链接</Button></div>
        {structure ? <div className="grid gap-3 md:grid-cols-3 lg:grid-cols-6">
          <FieldSelect label="数据表" value={tableId} items={structure.tables.map((item: any) => item.table_id)} labels={Object.fromEntries(structure.tables.map((item: any) => [item.table_id, item.name || item.table_id]))} onChange={value => { setTableId(value); setViewId('') }} />
          <FieldSelect label="视图" value={viewId} items={(selectedTable?.views || []).map((item: any) => item.view_id)} labels={Object.fromEntries((selectedTable?.views || []).map((item: any) => [item.view_id, item.name || item.view_id]))} onChange={setViewId} />
          <FieldSelect label="SKU 字段" value={skuField} items={fieldNames} onChange={setSkuField} />
          <FieldSelect label="产品名称" value={nameField} items={fieldNames} onChange={setNameField} optional />
          <FieldSelect label="产品型号" value={modelField} items={fieldNames} onChange={setModelField} optional />
        </div> : null}
        <Button onClick={() => preflightMutation.mutate()} disabled={!taskId || !tableId || !viewId || !skuField || preflightMutation.isPending}>{preflightMutation.isPending ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : null}读取并预检</Button>
        {checked?.records.filter(record => record.structure_warnings?.length).map(record => <p key={record.sku} className="text-sm text-amber-800">SKU {record.sku}：以下同名层级缺少有效原图证据，已保留名称，请核对原拼接图：{record.structure_warnings?.join('、')}</p>)}
        {inspectMutation.error || preflightMutation.error ? <p role="alert" className="text-sm text-red-700">{errorText(inspectMutation.error || preflightMutation.error)}</p> : null}
        {checked ? <div className={`rounded-lg border p-3 text-sm ${checked.valid ? 'border-emerald-200 bg-emerald-50' : 'border-amber-300 bg-amber-50'}`}><p className="font-semibold">{checked.valid ? `预检通过：${checked.record_count} 个 SKU` : '预检未通过'}</p>{checked.unmapped_fields.map(item => <p key={item.source_path} className="mt-2">未映射：{item.source_path} <Link className="text-blue-700 underline" href={item.workbench_url} onClick={event => void prepareMappingReturn(event, item.workbench_url)}>前往映射</Link></p>)}{checked.errors.map((item, index) => <pre key={index} className="mt-2 whitespace-pre-wrap text-xs">{JSON.stringify(item, null, 2)}</pre>)}{checked.ignored_fields.length ? <p className="mt-2 text-xs">已忽略非参数字段：{checked.ignored_fields.join('、')}</p> : null}</div> : null}
      </CardContent></Card>

      {checked?.field_differences?.length ? <Card><CardHeader><CardTitle>确认字段差异与图片归属</CardTitle><CardDescription>将历史字段对应到当前飞书字段；已减少的字段选择“不再使用”。确认后统一排序并生成。</CardDescription></CardHeader><CardContent className="space-y-3">
        {checked.field_differences.map(item => <section key={item.key} className="grid gap-3 rounded border p-3 md:grid-cols-2">
          <div className="space-y-1 text-sm"><p className="font-medium">{item.category.join(' / ') || '未分类'} · {item.kind === 'image' ? '图片归属' : '历史字段'}</p><p className="break-all">{item.source_path}</p>{item.previous_target ? <p className="break-all text-xs text-slate-500">原映射：{item.previous_target}</p> : null}{item.samples.map(sample => <p key={sample.sku} className="break-all text-xs text-slate-600">{sample.sku}：{sample.value || '无文字值'}</p>)}{item.images?.map(path => <img key={path} alt={`${item.source_path} 对应图片`} className="max-h-48 max-w-full object-contain" src={`${getApiBase()}/api/product-detail/tasks/${taskId}/source-image?path=${encodeURIComponent(path)}`} />)}</div>
          <FieldSelect label={`当前对应字段：${item.source_path}`} value={Object.prototype.hasOwnProperty.call(fieldDecisions, item.key) ? fieldDecisions[item.key] || '__excluded__' : '__pending__'} items={['__pending__', '__excluded__', ...item.candidates]} labels={{ __pending__: '请选择对应关系', __excluded__: '不再使用' }} onChange={value => { setFieldDecisions(current => { const next = { ...current }; if (value === '__pending__') delete next[item.key]; else next[item.key] = value === '__excluded__' ? '' : value; return next }); setChecked(current => current ? { ...current, valid: false } : current); setPreview('') }} />
        </section>)}
        <Button onClick={() => preflightMutation.mutate()} disabled={preflightMutation.isPending}>{preflightMutation.isPending ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : null}确认对应关系并重新预检</Button>
      </CardContent></Card> : null}

      {checked?.valid && template ? <div className="grid gap-4 xl:h-[calc(100dvh-2rem)] xl:min-h-[720px] xl:grid-cols-[300px_minmax(420px,1fr)_360px]">
        <Card className="flex min-h-0 flex-col overflow-hidden"><CardHeader><CardTitle>产品与字段</CardTitle><CardDescription>点击任意层级设置样式。字段跟随飞书视图；排序调整请在批量审核的“字段与图片排序”中预览保存。</CardDescription></CardHeader><CardContent className="flex min-h-0 flex-1 flex-col gap-3"><Select value={selectedRecord?.sku} onValueChange={selectSku}><SelectTrigger><SelectValue /></SelectTrigger><SelectContent>{checked.records.map(record => <SelectItem key={record.record_id} value={record.sku}>{record.sku} {record.product_model}</SelectItem>)}</SelectContent></Select>
          <div className="space-y-2"><label className="text-sm font-medium">编辑模板</label><Select value={templateMode} onValueChange={selectTemplateMode}><SelectTrigger aria-label="编辑模板"><SelectValue /></SelectTrigger><SelectContent><SelectItem value="global">全局模板</SelectItem><SelectItem value="category">按 SKU 品类</SelectItem></SelectContent></Select></div>
          <Button type="button" size="sm" variant={!selectedField ? 'default' : 'outline'} onClick={() => setSelectedField('')}>整体样式</Button><FieldTree template={template} selectedPath={selectedField} select={path => void selectStylePath(path)} mutate={mutateTemplate} moveSection={moveSection} move={move} drop={dropField} canReorder={false} /></CardContent></Card>
        <Card className="flex min-h-0 flex-col overflow-hidden"><CardHeader className="flex-row items-center justify-between gap-3"><div><CardTitle>实时预览</CardTitle><CardDescription>{selectedRecord?.sku} · 飞书视图顺序</CardDescription></div><div className="flex gap-2"><Button variant="outline" onClick={() => previewMutation.mutate()} disabled={previewMutation.isPending}><Eye className="mr-2 h-4 w-4" />刷新</Button><Button data-testid="export-current-sku" onClick={() => exportMutation.mutate()} disabled={!selectedRecord || exportMutation.isPending}>{exportMutation.isPending ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <Download className="mr-2 h-4 w-4" />}导出当前 SKU</Button></div></CardHeader><CardContent className="flex min-h-0 flex-1 p-4 pt-0"><div data-testid="product-detail-preview-viewport" className="flex h-[70vh] min-h-[560px] w-full items-start justify-center overflow-y-auto overflow-x-auto rounded-lg border bg-slate-200 p-6 xl:h-full">{preview ? <iframe title="参数图预览" srcDoc={preview} scrolling="no" onLoad={event => resizePreviewFrame(event.currentTarget)} style={{ width: `${Math.max(260, Number(template.canvas.width) || 379)}px` }} className="shrink-0 border-0 bg-white shadow" /> : <Loader2 className="mt-20 h-6 w-6 animate-spin" />}</div></CardContent></Card>
        <div className="min-h-0 space-y-4 overflow-y-auto pr-1"><Card><CardHeader><CardTitle>画布与样式</CardTitle><CardDescription>当前编辑：{templateScope === 'global' ? '全局模板' : `${category.join(' / ')} 品类模板`} V{templateVersion}</CardDescription></CardHeader><CardContent className="grid gap-3 sm:grid-cols-2 xl:grid-cols-1">
          <TemplateSettingsFields template={template} selectedPath={selectedField} mutate={mutateTemplate} assets={assetsQuery.data?.items || []} />
          <ScopedStyleEditor template={template} selectedPath={selectedField} mutate={mutateTemplate} fonts={(assetsQuery.data?.items || []).filter(item => item.kind === 'font').map(item => item.metadata.family)} />
          <div className="space-y-2 sm:col-span-2 xl:col-span-1">
            <Button type="button" variant="outline" className="w-full" disabled={saveMutation.isPending || resetTemplateMutation.isPending} onClick={() => setResetConfirm(true)}>恢复全局默认模板</Button>
            {resetConfirm ? <section role="alertdialog" aria-modal="false" aria-label="确认恢复全局默认模板" className="space-y-3 rounded-md border border-amber-300 bg-amber-50 p-3 text-xs"><p>将当前{templateScope === 'global' ? '全局' : '品类'}模板恢复为系统初始样式并立即保存，不影响字段顺序、内容和素材绑定。</p><div className="flex justify-end gap-2"><Button type="button" size="sm" variant="outline" disabled={resetTemplateMutation.isPending} onClick={() => setResetConfirm(false)}>取消</Button><Button type="button" size="sm" disabled={resetTemplateMutation.isPending} onClick={() => resetTemplateMutation.mutate()}>{resetTemplateMutation.isPending ? '正在恢复…' : '确认恢复'}</Button></div></section> : null}
            {resetTemplateMutation.error ? <p role="alert" className="text-xs text-red-700">{errorText(resetTemplateMutation.error)}</p> : null}
          </div>
        </CardContent></Card>
        <Card><CardHeader><CardTitle>素材与模板包</CardTitle></CardHeader><CardContent className="space-y-2"><label className="flex cursor-pointer items-center justify-center rounded border p-2 text-sm"><ImagePlus className="mr-2 h-4 w-4" />上传图片<input hidden type="file" accept="image/png,image/jpeg,image/webp" onChange={event => uploadAsset('image', event.target.files?.[0])} /></label><label className="flex cursor-pointer items-center justify-center rounded border p-2 text-sm"><Upload className="mr-2 h-4 w-4" />上传字体<input hidden type="file" accept=".ttf,.otf" onChange={event => uploadAsset('font', event.target.files?.[0])} /></label>{(assetsQuery.data?.items || []).map(asset => <div key={asset.id} className="flex items-center gap-1 rounded border p-1 text-xs"><span className="min-w-0 flex-1 truncate">{asset.name}</span><Button size="icon" variant="ghost" className="h-7 w-7" onClick={() => renameAsset(asset)}><Pencil className="h-3 w-3" /></Button><Button size="icon" variant="ghost" className="h-7 w-7" onClick={() => deleteAsset(asset)}><Trash2 className="h-3 w-3" /></Button></div>)}<input ref={importRef} hidden type="file" accept=".pdgt" onChange={event => importTemplate(event.target.files?.[0])} /><Button variant="outline" className="w-full" onClick={() => importRef.current?.click()}>导入模板包</Button><Button asChild variant="outline" className="w-full"><a href={`${getApiBase()}/api/product-detail/templates/${templateScope}/export?major=${encodeURIComponent(category[0] || '')}&minor=${encodeURIComponent(category[1] || '')}`}><Download className="mr-2 h-4 w-4" />导出模板包</a></Button></CardContent></Card>
        <Button size="lg" className="w-full" onClick={() => taskMutation.mutate()} disabled={taskMutation.isPending}>{taskMutation.isPending ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : null}重新读取并批量生成</Button><Button size="lg" variant="outline" className="w-full" onClick={() => visualTaskMutation.mutate()} disabled={visualTaskMutation.isPending}>{visualTaskMutation.isPending ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : null}分级图片闭环试跑</Button>{message ? <p className="text-sm text-emerald-700">{message}</p> : null}{saveMutation.error || taskMutation.error || visualTaskMutation.error || exportMutation.error ? <p className="text-sm text-red-700">{errorText(saveMutation.error || taskMutation.error || visualTaskMutation.error || exportMutation.error)}</p> : null}</div>
      </div> : null}
      {skuChoice ? <div data-testid="sku-preview-choice" className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/40 p-4" role="dialog" aria-modal="true" aria-label="选择预览 SKU"><div className="w-full max-w-md rounded-xl bg-white p-5 shadow-xl"><h2 className="text-lg font-bold">选择有该参数的 SKU</h2><p className="mt-1 break-all text-sm text-slate-500">{skuChoice.path.replaceAll('.', ' / ')}</p><div className="mt-4 max-h-72 space-y-2 overflow-y-auto">{skuChoice.records.map(record => <Button key={record.record_id} type="button" variant="outline" className="h-auto w-full justify-start py-3 text-left" onClick={() => { setSkuChoice(null); void selectSku(record.sku); setMessage(`已切换到 ${record.sku}`) }}><span><strong>{record.sku}</strong>{record.product_model ? ` · ${record.product_model}` : ''}</span></Button>)}</div><Button type="button" variant="ghost" className="mt-4 w-full" onClick={() => setSkuChoice(null)}>取消</Button></div></div> : null}
    </div>
  </main>
}
