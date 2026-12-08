'use client'

import { useEffect, useRef, useState } from 'react'
import { useMutation, useQuery } from '@tanstack/react-query'
import { Button } from '@/components/ui/button'
import {
  getProductBatchRecordTemplate, getProductDetailAssets, previewProductBatchRecordTemplate,
  productBatchFile, productBatchPost, uploadProductDetailAsset, renameProductDetailAsset, deleteProductDetailAsset, type ProductBatchRecord,
} from '@/lib/api'
import { ScopedStyleEditor } from './scoped-style-editor'
import TemplateSettingsFields from './template-settings-fields'
import { updateProductDetailSearch, useProductDetailSearch } from './location-state'

function errorText(error: unknown) {
  const detail = (error as {response?: {data?: {detail?: unknown}}})?.response?.data?.detail
  return typeof detail === 'string' ? detail : '操作失败，请重试'
}

export default function BatchSkuTemplateEditor({ taskId, record, busy, onClose, onSaved }: {
  taskId: string
  record: ProductBatchRecord
  busy: boolean
  onClose: () => void
  onSaved: () => Promise<void>
}) {
  const { record_id: recordId, revision } = record
  const requestedPath = new URLSearchParams(useProductDetailSearch()).get('field') || ''
  const [draft, setDraft] = useState<any>()
  const [previewDraft, setPreviewDraft] = useState<any>()
  const [scale, setScale] = useState(1)
  const [markup, setMarkup] = useState('')
  const [assetError, setAssetError] = useState('')
  const viewport = useRef<HTMLDivElement>(null)

  const initial = useQuery({
    queryKey: ['batch-sku-template', taskId, recordId, revision],
    queryFn: () => getProductBatchRecordTemplate(taskId, recordId, revision),
    staleTime: Infinity,
    gcTime: 0,
    retry: false,
  })
  const assets = useQuery({ queryKey: ['product-detail-assets'], queryFn: getProductDetailAssets })
  const preview = useQuery({
    queryKey: ['batch-sku-template-preview', taskId, recordId, revision, previewDraft],
    queryFn: ({ signal }) => previewProductBatchRecordTemplate(taskId, recordId, revision, previewDraft, signal),
    enabled: Boolean(previewDraft),
    gcTime: 0,
    retry: false,
    refetchOnWindowFocus: false,
  })
  const save = useMutation({
    mutationFn: (scope: 'record' | 'global') => productBatchPost('tasks/' + taskId + '/records/' + recordId + '/template', {
      revision, template: draft || initial.data?.template, template_version: initial.data?.template_version, scope,
    }),
    onSuccess: onSaved,
  })

  useEffect(() => {
    const node = viewport.current
    if (!node) return
    const observer = new ResizeObserver(([entry]) => setScale(Math.min(1, entry.contentRect.width / 800)))
    observer.observe(node)
    return () => observer.disconnect()
  }, [])
  useEffect(() => {
    if (!draft) return
    const timer = window.setTimeout(() => setPreviewDraft(draft), 350)
    return () => window.clearTimeout(timer)
  }, [draft])
  useEffect(() => {
    const html = preview.data?.html || initial.data?.html
    if (html) setMarkup(current => preview.data?.html || current || html)
  }, [preview.data, initial.data])

  const template = draft || initial.data?.template
  const selectedPath = requestedPath && template?.sections.some((section: any) =>
    section.primary === requestedPath || section.key === requestedPath ||
    section.fields.some((field: any) => field.key === requestedPath)) ? requestedPath : ''
  const missingPath = Boolean(template && requestedPath && !selectedPath)
  const mutate = (change: (value: any) => void) => {
    setDraft((current: any) => {
      const next = structuredClone(current || initial.data?.template)
      change(next)
      return next
    })
  }
  const updating = Boolean(draft && (draft !== previewDraft || preview.isFetching))
  const saveDisabled = busy || save.isPending || !template || updating || (Boolean(draft) && !preview.isSuccess)
  const fonts = (assets.data?.items || []).filter(item => item.kind === 'font').map(item => item.metadata.family)
  const previewHtml = markup && markup.replace('</head>', '<style>html,body{overflow:auto!important}</style></head>').replace('</body>', '<script>document.fonts.ready.then(() => window.__pdgPaginate())</script></body>')

  return <section aria-label="SKU 模板编辑" className="space-y-3">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <div>
        <h3 className="font-semibold">编辑 SKU {record.sku} 的模板</h3>
        <p className="text-sm text-slate-600">可仅保存到本任务的当前 SKU，或更新全局模板。保存后立即生成此 SKU。</p>
      </div>
      <div className="flex gap-2">
        <Button variant="outline" disabled={save.isPending} onClick={onClose}>关闭模板编辑</Button>
        <Button disabled={saveDisabled} onClick={() => save.mutate('record')}>仅保存并生成此 SKU</Button>
        <Button variant="outline" disabled={saveDisabled} onClick={() => save.mutate('global')}>
          保存全局模板并生成此 SKU
        </Button>
      </div>
    </div>
    {initial.error || preview.error || save.error || assetError ? <p role="alert" className="text-sm text-red-700">{assetError || errorText(initial.error || preview.error || save.error)}</p> : null}
    <div className="grid gap-3 lg:grid-cols-[minmax(0,1fr)_minmax(0,1fr)_320px]">
      <section className="min-w-0 rounded border bg-white">
        <h4 className="border-b p-2 text-sm font-medium">原拼接图</h4>
        <div className="max-h-[62vh] overflow-auto">
          {record.original ? <img src={productBatchFile(taskId, record.original, revision)} alt="模板对照原拼接图" className="mx-auto block w-full max-w-[800px]" /> : <p className="p-2 text-sm">缺少原拼接图</p>}
        </div>
      </section>
      <section className="min-w-0 rounded border bg-white">
        <h4 className="border-b p-2 text-sm font-medium">参数图实时预览{updating ? ' · 更新中' : ''}</h4>
        <div ref={viewport} className="overflow-hidden">
          {previewHtml && scale > 0 ? <iframe title="SKU 模板实时预览" sandbox="allow-scripts"
            srcDoc={previewHtml} className="mx-auto block border-0" style={{width: 800, height: 'calc(62vh / ' + scale + ')', zoom: scale}} />
            : <p className="p-2 text-sm">{initial.isError ? '预览加载失败' : '正在准备预览…'}</p>}
        </div>
      </section>
      <div className="max-h-[65vh] space-y-3 overflow-auto">
        {template ? <>
          <label className="block space-y-1 text-sm">
            <span>样式范围</span>
            <select value={selectedPath} onChange={event => updateProductDetailSearch({field:event.target.value})} className="w-full rounded border bg-white p-2">
              <option value="">整体样式</option>
              {Array.from(new Set<string>(template.sections.map((section: any) => section.primary))).map(primary =>
                <option key={primary} value={primary}>一级 · {primary}</option>)}
              {template.sections.map((section: any) => <optgroup key={section.key} label={section.key}>
                <option value={section.key}>二级 · {section.title}</option>
                {section.fields.map((field: any) => <option key={field.key} value={field.key}>参数 · {field.label}</option>)}
              </optgroup>)}
            </select>
          </label>
          {missingPath && <p role="status" className="text-sm text-amber-800">原参数已不可用，当前显示整体样式</p>}
          <TemplateSettingsFields template={template} selectedPath={selectedPath} mutate={mutate} assets={assets.data?.items || []} />
          <ScopedStyleEditor template={template} selectedPath={selectedPath} mutate={mutate} fonts={fonts} baseLabel="整体样式" />
          <fieldset className="space-y-2 rounded border p-2 text-sm"><legend>素材</legend>
            {(['image', 'font'] as const).map(kind => <label key={kind} className="block cursor-pointer rounded border p-2">
              上传{kind === 'image' ? '图片' : '字体'}
              <input type="file" className="sr-only" accept={kind === 'image' ? 'image/png,image/jpeg,image/webp' : '.ttf,.otf'}
                onChange={async event => {
                  const file = event.target.files?.[0]
                  try { if (file) { await uploadProductDetailAsset(kind, file); await assets.refetch() }; setAssetError('') }
                  catch (error) { setAssetError(errorText(error)) }
                  event.target.value = ''
                }} />
            </label>)}
            {(assets.data?.items || []).map(asset => <div key={asset.id} className="flex items-center gap-2">
              <span className="min-w-0 flex-1 truncate">{asset.name}</span>
              <button type="button" className="underline" onClick={async () => {
                const name = window.prompt('素材名称', asset.name)?.trim()
                if (!name) return
                try { await renameProductDetailAsset(asset.id, name); await assets.refetch(); setAssetError('') }
                catch (error) { setAssetError(errorText(error)) }
              }}>重命名</button>
              <button type="button" className="underline" onClick={async () => {
                if (!window.confirm(`删除素材“${asset.name}”？`)) return
                try { await deleteProductDetailAsset(asset.id); await assets.refetch(); setAssetError('') }
                catch (error) { setAssetError(errorText(error)) }
              }}>删除</button>
            </div>)}
          </fieldset>
        </> : null}
      </div>
    </div>
  </section>
}
