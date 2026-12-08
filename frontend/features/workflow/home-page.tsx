'use client'

import { useEffect, useMemo, useState } from 'react'
import { useRouter } from 'next/navigation'
import { useMutation, useQuery } from '@tanstack/react-query'
import { ArrowRight, BookOpenCheck, Brain, ClipboardList, FileImage, FilePlus2, History, Layers3, Loader2, Network, Save, Search, TableProperties } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import { FileUpload } from '@/components/file-upload'
import { LarkCliAuth } from '@/features/lark-sync/lark-cli-auth'
import { checkSyncAuth, createTask, FileUploadResponse, getConfig, getTask, inspectLarkBase, LarkFieldMetadata, LarkInspectResponse, ModelStageSettings, runTask, updateConfig } from '@/lib/api'

type WorkflowType = 'sku_field_review' | 'additional_field_review' | 'fill_parameters'

const WORKFLOWS = [
  { id: 'sku_field_review' as const, title: 'SKU 字段审核', description: '读取指定视图全部 SKU，统一字段并审核排序。', icon: Layers3 },
  { id: 'additional_field_review' as const, title: '新增参数字段审核', description: '可选：映射新增参数，并插入对应一二级末尾。', icon: FilePlus2, optional: true },
  { id: 'fill_parameters' as const, title: '填写参数值', description: '写入各 SKU 实际值；仅新增字段填色并写入参考值。', icon: TableProperties },
]

function eligibleNames(inspect: LarkInspectResponse | null, tableId: string, predicate: (field: LarkFieldMetadata) => boolean) {
  return inspect?.tables.find((item) => item.table_id === tableId)?.fields.filter(predicate).map((item) => item.name) ?? []
}

function errorText(error: unknown, fallback: string) {
  const detail = (error as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail
  return typeof detail === 'string' && detail.trim() ? detail : fallback
}

export default function HomePage() {
  const router = useRouter()
  const [workflow, setWorkflow] = useState<WorkflowType>('sku_field_review')
  const [name, setName] = useState<string | null>(null)
  const [larkUrl, setLarkUrl] = useState('')
  const [addFieldFile, setAddFieldFile] = useState<FileUploadResponse>()
  const [importFile, setImportFile] = useState<FileUploadResponse>()
  const [sourceTaskId, setSourceTaskId] = useState('')
  const [manualSkuInput, setManualSkuInput] = useState('')
  const [inspectData, setInspectData] = useState<LarkInspectResponse | null>(null)
  const [tableId, setTableId] = useState('')
  const [viewId, setViewId] = useState('')
  const [skuField, setSkuField] = useState('商品编号')
  const [pathField, setPathField] = useState('主图详情图片路径')
  const [imageEngine, setImageEngine] = useState<'ai' | 'ocr'>('ai')
  const [ocrFailurePolicy, setOcrFailurePolicy] = useState<'strict' | 'ai_fallback'>('strict')
  const [imageConcurrency, setImageConcurrency] = useState(5)
  const [locatorOcrConcurrency, setLocatorOcrConcurrency] = useState(3)
  const [imageModelSettings, setImageModelSettings] = useState<ModelStageSettings | null>(null)
  const [modelMessage, setModelMessage] = useState('')

  useEffect(() => {
    const params = new URLSearchParams(window.location.search)
    const requested = params.get('taskType') as WorkflowType | null
    if (requested && WORKFLOWS.some((item) => item.id === requested)) setWorkflow(requested)
    setSourceTaskId(params.get('sourceTaskId') || '')
  }, [])

  const { data: config } = useQuery({ queryKey: ['config'], queryFn: getConfig })
  const { data: authStatus } = useQuery({ queryKey: ['sync-auth'], queryFn: checkSyncAuth, retry: false })
  const { data: sourceTask } = useQuery({ queryKey: ['source-task', sourceTaskId], queryFn: () => getTask(sourceTaskId), enabled: Boolean(sourceTaskId), retry: false })
  const defaultName = sourceTaskId && sourceTask?.name && workflow !== 'sku_field_review'
    ? `${sourceTask.name}_${WORKFLOWS.find((item) => item.id === workflow)?.title}`
    : ''

  useEffect(() => {
    if (!config) return
    setImageEngine(config.parameter_image_defaults.image_extraction_engine)
    setOcrFailurePolicy(config.parameter_image_defaults.ocr_failure_policy)
    setImageConcurrency(config.parameter_image_defaults.image_concurrency)
    setLocatorOcrConcurrency(config.parameter_image_defaults.locator_ocr_concurrency)
    setImageModelSettings((current) => {
      if (current) return current
      const defaults = { ...config.model_defaults.image_extraction }
      const defaultOption = config.models.find((item) => item.id === defaults.model)
      if (defaultOption?.provider === 'deepseek' && !config.deepseek_configured) {
        const fallback = config.models.find((item) => item.vision && item.provider !== 'deepseek')
        if (fallback) return { ...defaults, model: fallback.id, thinking_enabled: false }
      }
      return defaults
    })
  }, [config])
  useEffect(() => { if (sourceTask?.lark_url && !larkUrl) setLarkUrl(sourceTask.lark_url) }, [larkUrl, sourceTask?.lark_url])

  const inspectMutation = useMutation({
    mutationFn: () => inspectLarkBase(larkUrl.trim()),
    onSuccess: (data) => {
      setInspectData(data)
      const table = data.tables.find((item) => item.table_id === data.default_table_id)
      setTableId(table?.table_id || '')
      setViewId((table?.views.find((item) => item.view_id === data.default_view_id) || table?.views[0])?.view_id || '')
    },
  })
  const selectedTable = inspectData?.tables.find((item) => item.table_id === tableId)
  const skuFields = useMemo(() => eligibleNames(inspectData, tableId, (field) => field.sku_eligible), [inspectData, tableId])
  const pathFields = useMemo(() => eligibleNames(inspectData, tableId, (field) => field.path_eligible && field.name !== skuField), [inspectData, tableId, skuField])

  useEffect(() => {
    if (!selectedTable) return
    if (!selectedTable.views.some((item) => item.view_id === viewId)) setViewId(selectedTable.views[0]?.view_id || '')
    if (!skuFields.includes(skuField)) setSkuField(skuFields.includes('商品编号') ? '商品编号' : skuFields[0] || '')
    if (!pathFields.includes(pathField)) setPathField(pathFields.includes('主图详情图片路径') ? '主图详情图片路径' : pathFields[0] || '')
  }, [pathField, pathFields, selectedTable, skuField, skuFields, viewId])

  const ready = workflow === 'sku_field_review'
    ? Boolean(authStatus?.authenticated && inspectData && tableId && viewId && skuField && pathField && pathField !== skuField)
    : workflow === 'additional_field_review'
      ? Boolean(addFieldFile && (sourceTaskId ? sourceTask : importFile))
      : Boolean(authStatus?.authenticated && larkUrl.trim() && (sourceTaskId ? sourceTask : importFile))
  const manualImageSkus = Array.from(new Set(manualSkuInput.split(/[\s、，,；;]+/).map((sku) => sku.trim()).filter(Boolean)))

  const selectedImageModel = config?.models.find((item) => item.id === imageModelSettings?.model)
  const showImageModelSettings = workflow === 'sku_field_review' && (imageEngine === 'ai' || ocrFailurePolicy === 'ai_fallback')
  const saveModelDefaultsMutation = useMutation({
    mutationFn: async () => {
      if (!config || !imageModelSettings) return
      await updateConfig({
        model_defaults: { ...config.model_defaults, image_extraction: imageModelSettings },
        parameter_image_defaults: {
          image_extraction_engine: imageEngine,
          ocr_failure_policy: ocrFailurePolicy,
          image_concurrency: imageConcurrency,
          locator_ocr_concurrency: locatorOcrConcurrency,
        },
      })
    },
    onSuccess: () => setModelMessage('参数图提取设置已保存为默认；其他三个阶段默认值保持不变'),
    onError: (caught) => setModelMessage(errorText(caught, '保存默认设置失败')),
  })

  const runMutation = useMutation({
    mutationFn: async () => {
      const common = {
        name: name?.trim() || defaultName || `${WORKFLOWS.find((item) => item.id === workflow)?.title}_${Date.now()}`,
        task_type: workflow,
        source_task_id: sourceTaskId || undefined,
        import_file: importFile?.path,
      }
      const task = await createTask(workflow === 'sku_field_review' ? {
        ...common,
        lark_url: larkUrl.trim(),
        lark_image_mode: 'sku',
        extraction_method: 'markdown',
        image_extraction_engine: imageEngine,
        ocr_failure_policy: ocrFailurePolicy,
        image_concurrency: imageConcurrency,
        locator_ocr_concurrency: locatorOcrConcurrency,
        model_settings: config && imageModelSettings ? { ...config.model_defaults, image_extraction: imageModelSettings } : config?.model_defaults,
        fill_config: { tables: [{ table_id: tableId, view_id: viewId }], sku_field: skuField, path_field: pathField, overwrite_existing_values: true },
        manual_image_skus: manualImageSkus,
      } : workflow === 'additional_field_review' ? {
        ...common,
        add_field_file: addFieldFile?.path,
      } : {
        ...common,
        lark_url: larkUrl.trim(),
      })
      if (!manualImageSkus.length || workflow !== 'sku_field_review') await runTask(task.id)
      return task
    },
    onSuccess: (task) => router.push(`/run/${task.id}`),
  })

  const skipAdditionalFieldReview = () => {
    const destination = sourceTaskId
      ? `/?taskType=fill_parameters&sourceTaskId=${encodeURIComponent(sourceTaskId)}`
      : '/?taskType=fill_parameters'
    setWorkflow('fill_parameters')
    router.push(destination)
  }

  return (
    <div className="min-h-screen bg-gradient-to-b from-slate-50 to-white">
      <header className="sticky top-0 z-50 border-b bg-white/90 backdrop-blur-sm">
        <div className="container mx-auto flex items-center justify-between gap-4 px-4 py-4">
          <div><h1 className="text-xl font-bold">飞书参数字段管理系统</h1><p className="text-xs text-slate-500">字段审核 → 新增参数审核 → 参数值填写</p></div>
          <div className="flex items-center gap-1"><Button variant="ghost" size="sm" onClick={() => router.push('/product-detail-generator')}><FileImage className="mr-2 h-4 w-4" />参数图生成</Button><Button variant="ghost" size="sm" onClick={() => router.push('/detail-catalog')}><BookOpenCheck className="mr-2 h-4 w-4" />字段查询</Button><Button variant="ghost" size="sm" onClick={() => router.push('/field-mappings')}><Network className="mr-2 h-4 w-4" />映射工作台</Button><Button variant="ghost" size="sm" onClick={() => router.push('/history')}><History className="mr-2 h-4 w-4" />历史任务</Button></div>
        </div>
      </header>
      <main className="container mx-auto px-4 py-8">
        <div className="mx-auto max-w-5xl space-y-6">
          <section className="space-y-2 text-center"><h2 className="text-3xl font-bold tracking-tight">开始字段工作流</h2><p className="text-slate-600">三个阶段可以独立执行，也可以直接复用上一步任务产物；第二阶段可按需跳过。</p></section>
          <div className="grid gap-3 md:grid-cols-3" role="tablist" aria-label="字段工作流阶段">
            {WORKFLOWS.map((item, index) => { const Icon = item.icon; const active = workflow === item.id; return (
              <button key={item.id} type="button" role="tab" aria-selected={active} onClick={() => setWorkflow(item.id)} className={`min-h-32 rounded-xl border p-4 text-left transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring ${active ? 'border-blue-300 bg-blue-50 shadow-sm' : 'bg-white hover:bg-slate-50'}`}>
                <div className="flex items-center gap-2"><span className="flex h-8 w-8 items-center justify-center rounded-lg bg-white text-blue-700 shadow-sm"><Icon className="h-4 w-4" /></span><span className="text-xs font-semibold text-slate-500">阶段 {index + 1}{item.optional ? '（可选）' : ''}</span></div><p className="mt-3 font-semibold">{item.title}</p><p className="mt-1 text-xs leading-5 text-slate-600">{item.description}</p>
              </button>
            ) })}
          </div>
          <Card>
            <CardHeader><CardTitle>{WORKFLOWS.find((item) => item.id === workflow)?.title}</CardTitle><CardDescription>{sourceTaskId ? `已复用上游任务：${sourceTask?.name || sourceTaskId}` : '请填写本阶段所需输入。'}</CardDescription></CardHeader>
            <CardContent>
              <form className="space-y-6" onSubmit={(event) => { event.preventDefault(); if (ready) runMutation.mutate() }}>
                {workflow !== 'additional_field_review' ? <LarkCliAuth /> : null}
                <div className="space-y-2"><label htmlFor="task-name" className="text-sm font-medium">任务名称（可选）</label><Input id="task-name" value={name ?? defaultName} onChange={(event) => setName(event.target.value)} placeholder="例如：PDH 光端机字段审核" /></div>
                {workflow === 'sku_field_review' ? <>
                  <div className="space-y-2"><label htmlFor="lark-url" className="text-sm font-medium">飞书多维表格 URL *</label><div className="flex flex-col gap-2 sm:flex-row"><Input id="lark-url" type="url" value={larkUrl} onChange={(event) => { setLarkUrl(event.target.value); setInspectData(null); setTableId(''); setViewId('') }} placeholder="粘贴包含 table/view 的飞书链接" /><Button type="button" variant="outline" className="min-h-11 shrink-0" onClick={() => inspectMutation.mutate()} disabled={!larkUrl.trim() || inspectMutation.isPending}>{inspectMutation.isPending ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <Search className="mr-2 h-4 w-4" />}解析链接</Button></div><p className="text-xs text-slate-500">链接指定表和视图时自动选中；未指定时选择一个目标。</p>{inspectMutation.error ? <p role="alert" className="text-sm text-destructive">{errorText(inspectMutation.error, '无法读取飞书结构')}</p> : null}</div>
                  {inspectData ? <div className="grid gap-4 rounded-xl border bg-slate-50/70 p-4 sm:grid-cols-2">
                    <SelectField label="数据表" value={tableId} onChange={(value) => { setTableId(value); setViewId('') }} items={inspectData.tables.map((item) => ({ value: item.table_id, label: item.name }))} />
                    <SelectField label="视图" value={viewId} onChange={setViewId} items={(selectedTable?.views || []).map((item) => ({ value: item.view_id, label: item.name }))} />
                    <SelectField label="SKU 字段" value={skuField} onChange={setSkuField} items={skuFields.map((item) => ({ value: item, label: item }))} />
                    <SelectField label="图片路径字段" value={pathField} onChange={setPathField} items={pathFields.map((item) => ({ value: item, label: item }))} />
                  </div> : null}
                  <div className="space-y-2"><label htmlFor="manual-image-skus" className="text-sm font-medium">启动前人工选参数图的 SKU（可选）</label><textarea id="manual-image-skus" value={manualSkuInput} onChange={(event) => setManualSkuInput(event.target.value)} rows={3} className="w-full rounded-md border bg-white px-3 py-2 text-sm" placeholder="每行一个，也可用顿号、逗号或分号分隔" /><p className="text-xs text-slate-500">填写后先创建待执行任务，为每个 SKU 选图，再开始执行。</p></div>
                  <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4"><SelectField label="提取引擎" value={imageEngine} onChange={(value) => setImageEngine(value as 'ai' | 'ocr')} items={[{ value: 'ai', label: 'AI 视觉提取' }, { value: 'ocr', label: 'MinerU OCR' }]} />{imageEngine === 'ocr' ? <SelectField label="OCR 失败策略" value={ocrFailurePolicy} onChange={(value) => setOcrFailurePolicy(value as 'strict' | 'ai_fallback')} items={[{ value: 'strict', label: '严格失败' }, { value: 'ai_fallback', label: '回退 AI' }]} /> : <div className="hidden lg:block" />}<div className="space-y-2"><label htmlFor="locator-ocr-concurrency" className="text-sm font-medium">定位 OCR 并发</label><Input id="locator-ocr-concurrency" type="number" min={1} max={3} value={locatorOcrConcurrency} onChange={(event) => setLocatorOcrConcurrency(Math.max(1, Math.min(3, Number(event.target.value) || 1)))} /><p className="text-xs text-slate-500">独立 PaddleOCR 实例并行，默认 3；显存不足时调低。</p></div><div className="space-y-2"><label htmlFor="concurrency" className="text-sm font-medium">参数提取并发</label><Input id="concurrency" type="number" min={1} max={20} value={imageConcurrency} onChange={(event) => setImageConcurrency(Number(event.target.value))} /></div></div>
                  {showImageModelSettings && imageModelSettings ? <details className="group rounded-xl border bg-slate-50/70">
                    <summary className="flex min-h-12 cursor-pointer list-none items-center gap-2 px-4 py-3 text-sm font-semibold focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"><Brain className="h-4 w-4 text-blue-700" />参数图提取模型<span className="ml-auto text-xs font-normal text-slate-500">{imageEngine === 'ocr' ? 'OCR 回退模型' : selectedImageModel?.name || imageModelSettings.model}</span></summary>
                    <div className="grid gap-4 border-t p-4 sm:grid-cols-3">
                      <div className="space-y-2"><label className="text-sm font-medium">视觉模型</label><Select value={imageModelSettings.model} onValueChange={(model) => { const option = config?.models.find((item) => item.id === model); setImageModelSettings((current) => { if (!current) return current; const thinkingEnabled = Boolean(option?.supports_thinking) && current.thinking_enabled; return { ...current, model, thinking_enabled: thinkingEnabled, temperature: model === 'qwen3.8-max' && thinkingEnabled ? Math.max(0.6, current.temperature) : current.temperature } }); setModelMessage(model === 'qwen3.8-max' && imageModelSettings.thinking_enabled && imageModelSettings.temperature < 0.6 ? 'qwen3.8-max 开启深度思考时，温度已自动调整为 0.6' : '') }}><SelectTrigger className="bg-white"><SelectValue /></SelectTrigger><SelectContent>{config?.models.filter((item) => item.vision).map((item) => { const disabled = item.provider === 'deepseek' && !config.deepseek_configured; return <SelectItem key={item.id} value={item.id} disabled={disabled}>{item.name}{disabled ? '（未配置 API Key）' : ''}</SelectItem> })}</SelectContent></Select>{selectedImageModel?.provider === 'deepseek' && !config?.deepseek_configured ? <p className="text-xs text-amber-700">请先配置 DEEPSEEK_API_KEY。</p> : null}</div>
                      <div className="space-y-2"><label htmlFor="image-temperature" className="text-sm font-medium">温度（0–1.9）</label><Input id="image-temperature" type="number" min={0} max={1.9} step={0.1} value={imageModelSettings.temperature} onChange={(event) => { const temperature = Math.max(0, Math.min(1.9, Number(event.target.value))); setImageModelSettings((current) => current ? { ...current, temperature } : current); setModelMessage('') }} /><p className="text-xs text-slate-500">越低越稳定，越高输出变化越大。</p></div>
                      <div className="space-y-3"><label className="flex min-h-10 items-center gap-2 rounded-md border bg-white px-3 text-sm"><input type="checkbox" checked={imageModelSettings.thinking_enabled} disabled={!selectedImageModel?.supports_thinking} onChange={(event) => { const thinkingEnabled = event.target.checked; setImageModelSettings((current) => current ? { ...current, thinking_enabled: thinkingEnabled, temperature: current.model === 'qwen3.8-max' && thinkingEnabled ? Math.max(0.6, current.temperature) : current.temperature } : current); setModelMessage(thinkingEnabled && imageModelSettings.model === 'qwen3.8-max' && imageModelSettings.temperature < 0.6 ? 'qwen3.8-max 开启深度思考时，温度已自动调整为 0.6' : '') }} />深度思考</label><p className="text-xs text-slate-500">{selectedImageModel?.supports_thinking ? '开启后可能更慢，但适合复杂参数图。' : '当前模型不支持可切换的深度思考。'}</p><Button type="button" variant="outline" size="sm" onClick={() => saveModelDefaultsMutation.mutate()} disabled={saveModelDefaultsMutation.isPending}><Save className="mr-2 h-4 w-4" />保存为默认</Button></div>
                      {modelMessage ? <p role="status" className="text-sm text-blue-700 sm:col-span-3">{modelMessage}</p> : null}
                    </div>
                  </details> : null}
                </> : null}
                {workflow === 'additional_field_review' ? <><div className="space-y-2"><label className="text-sm font-medium">新增字段表 *</label><FileUpload value={addFieldFile} onChange={setAddFieldFile} accept=".xlsx" label="上传现有新增字段表" /></div><ArtifactSource sourceTaskId={sourceTaskId} sourceTaskName={sourceTask?.name} onClear={() => setSourceTaskId('')} importFile={importFile} onImportFileChange={setImportFile} /><div className="rounded-xl border border-slate-200 bg-slate-50 p-4"><p className="text-sm font-medium text-slate-900">没有新增参数？</p><p className="mt-1 text-xs leading-5 text-slate-600">可跳过本阶段，直接使用上游 SKU 字段审核产物填写参数值。</p><Button type="button" variant="outline" className="mt-3 min-h-11 w-full bg-white" onClick={skipAdditionalFieldReview}>跳过新增参数审核，继续填写参数值<ArrowRight className="ml-2 h-4 w-4" /></Button></div></> : null}
                {workflow === 'fill_parameters' ? <><ArtifactSource sourceTaskId={sourceTaskId} sourceTaskName={sourceTask?.name} onClear={() => setSourceTaskId('')} importFile={importFile} onImportFileChange={setImportFile} /><div className="space-y-2"><label htmlFor="fill-lark-url" className="text-sm font-medium">飞书多维表格 URL *</label><Input id="fill-lark-url" type="url" value={larkUrl} onChange={(event) => setLarkUrl(event.target.value)} placeholder="必须与导入数据中的表和视图一致" /><p className="text-xs text-slate-500">按 record_id 定位记录，并总是覆盖已有参数值。当前 SKU 曾提取并映射到的字段不会填色，也不会写入参考值。</p></div></> : null}
                {runMutation.error ? <p role="alert" className="text-sm text-destructive">{errorText(runMutation.error, '任务创建失败')}</p> : null}
                <Button type="submit" size="lg" className="min-h-12 w-full" disabled={!ready || runMutation.isPending}>{runMutation.isPending ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <ClipboardList className="mr-2 h-4 w-4" />}{runMutation.isPending ? '正在创建任务…' : workflow === 'sku_field_review' && manualImageSkus.length ? '创建任务并选择参数图' : '创建并开始执行'}<ArrowRight className="ml-2 h-4 w-4" /></Button>
              </form>
            </CardContent>
          </Card>
        </div>
      </main>
    </div>
  )
}

function SelectField({ label, value, onChange, items }: { label: string; value: string; onChange: (value: string) => void; items: Array<{ value: string; label: string }> }) {
  return <div className="space-y-2"><label className="text-sm font-medium">{label}</label><Select value={value} onValueChange={onChange}><SelectTrigger className="bg-white"><SelectValue placeholder={`请选择${label}`} /></SelectTrigger><SelectContent>{items.map((item) => <SelectItem key={item.value} value={item.value}>{item.label}</SelectItem>)}</SelectContent></Select></div>
}

function ArtifactSource({ sourceTaskId, sourceTaskName, onClear, importFile, onImportFileChange }: { sourceTaskId: string; sourceTaskName?: string; onClear: () => void; importFile?: FileUploadResponse; onImportFileChange: (file: FileUploadResponse | undefined) => void }) {
  if (sourceTaskId) return <div className="rounded-xl border border-blue-200 bg-blue-50 p-4"><p className="text-sm font-semibold text-blue-950">复用上游方便填写参数导入数据</p><p className="mt-1 text-xs text-blue-800">{sourceTaskName || sourceTaskId}</p><Button type="button" variant="outline" size="sm" className="mt-3 bg-white" onClick={onClear}>改为手动上传</Button></div>
  return <div className="space-y-2"><label className="text-sm font-medium">方便填写参数导入数据 *</label><FileUpload value={importFile} onChange={onImportFileChange} accept=".xlsx" label="上传上一步产出的宽表 Excel" /></div>
}
