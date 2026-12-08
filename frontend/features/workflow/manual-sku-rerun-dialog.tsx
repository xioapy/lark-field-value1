'use client'

import { useEffect, useState } from 'react'
import * as Dialog from '@radix-ui/react-dialog'
import { Check, CheckSquare, Eye, ImageOff, Loader2, RefreshCw, Square } from 'lucide-react'
import { Button } from '@/components/ui/button'
import {
  createManualSkuRerun,
  getManualSkuRerunImageUrl,
  ManualSkuRerunPreflight,
  preflightManualSkuRerun,
  runTask,
  previewFieldManualImages,
  saveFieldManualImages,
  previewMappingReviewManualRerun,
  rerunMappingReviewSku,
  getMappingReviewManualRerunImageUrl,
  getApiBase,
  getCachedManualPreviewUrl,
} from '@/lib/api'

interface ManualSkuRerunDialogProps {
  taskId: string
  open: boolean
  onOpenChange: (open: boolean) => void
  onCreated: (taskId: string) => void
  fieldReview?: boolean
  mappingReview?: boolean
  initialSku?: string
  beforeRun?: (taskId: string) => Promise<void>
  recordId?: string
  recordLabel?: string
  initialImageIds?: string[]
  onImagesSelected?: (preview:ManualSkuRerunPreflight, imageIds:string[]) => void
  preparedPreview?: ManualSkuRerunPreflight
  thumbnailUrls?: Record<string,string>
}

export function ManualSkuRerunDialog({ taskId, open, onOpenChange, onCreated, fieldReview = false, mappingReview = false, initialSku, beforeRun, recordId, recordLabel, initialImageIds, onImagesSelected, preparedPreview, thumbnailUrls }: ManualSkuRerunDialogProps) {
  const [sku, setSku] = useState('')
  const [preview, setPreview] = useState<ManualSkuRerunPreflight | null>(null)
  const [selectedIds, setSelectedIds] = useState<string[]>([])
  const [previewImageId, setPreviewImageId] = useState<string | null>(null)
  const [failedImageIds, setFailedImageIds] = useState<string[]>([])
  const [error, setError] = useState('')
  const [isLoading, setIsLoading] = useState(false)
  const [isCreating, setIsCreating] = useState(false)

  useEffect(() => {
    if (open && initialSku) setSku(initialSku)
    if (open && preparedPreview) {
      setPreview(preparedPreview)
      setSelectedIds((initialImageIds||[]).filter(id=>preparedPreview.images.some(image=>image.id===id)))
      setPreviewImageId(null)
    }
    if (!open) {
      setSku('')
      setPreview(null)
      setSelectedIds([])
      setPreviewImageId(null)
      setFailedImageIds([])
      setError('')
      setIsLoading(false)
      setIsCreating(false)
    }
  }, [open, initialSku, preparedPreview])

  const normalizedSku = sku.trim()
  const imageUrl = (imageId: string, original=false) => !original&&thumbnailUrls?.[imageId] ? thumbnailUrls[imageId] : preview?.preview_token
    ? getCachedManualPreviewUrl(taskId,preview.preview_token,imageId,original)
    : mappingReview
    ? getMappingReviewManualRerunImageUrl(taskId, preview?.sku || normalizedSku, imageId)
    : fieldReview
      ? `${getApiBase()}/api/tasks/${encodeURIComponent(taskId)}/image-scan/manual/images/${encodeURIComponent(preview?.sku || normalizedSku)}/${encodeURIComponent(imageId)}`
      : getManualSkuRerunImageUrl(taskId, preview?.sku || normalizedSku, imageId, recordId || preview?.record_id)
  const toggleImage = (imageId: string) => {
    setSelectedIds((current) => current.includes(imageId)
      ? current.filter((value) => value !== imageId)
      : [...current, imageId])
  }
  const markImageFailed = (imageId: string) => {
    setFailedImageIds((current) => current.includes(imageId) ? current : [...current, imageId])
  }

  const loadImages = async () => {
    if (!normalizedSku) {
      setError('请输入一个 SKU')
      return
    }
    setError('')
    setIsLoading(true)
    try {
      const response = await (mappingReview
        ? previewMappingReviewManualRerun(taskId, normalizedSku)
        : fieldReview ? previewFieldManualImages(taskId, normalizedSku) : preflightManualSkuRerun(taskId, normalizedSku, recordId))
      setPreview(response)
      setSelectedIds((initialImageIds||[]).filter(id=>response.images.some(image=>image.id===id)))
      setPreviewImageId(response.images[0]?.id || null)
      setFailedImageIds([])
    } catch (requestError: any) {
      setError(requestError.response?.data?.detail || '无法加载详情图，请检查 SKU 后重试')
    } finally {
      setIsLoading(false)
    }
  }

  const createRerun = async () => {
    if (!preview) {
      await loadImages()
      return
    }
    if (!selectedIds.length) {
      setError('请至少选择一张要拼接的参数图')
      return
    }
    if (onImagesSelected) {
      onImagesSelected(preview, selectedIds)
      return
    }
    setError('')
    setIsCreating(true)
    try {
      if (mappingReview) {
        await rerunMappingReviewSku(taskId, preview.sku, selectedIds)
        onCreated(taskId)
        return
      }
      if (fieldReview) {
        await saveFieldManualImages(taskId, preview.sku, selectedIds)
        onCreated(taskId)
        return
      }
      const child = await createManualSkuRerun(taskId, preview.sku, selectedIds)
      await beforeRun?.(child.id)
      await runTask(child.id)
      onCreated(child.id)
    } catch (requestError: any) {
      setError(requestError.response?.data?.detail || '无法创建手动选图重跑任务，请重新校验后重试')
    } finally {
      setIsCreating(false)
    }
  }

  const selectAll = () => setSelectedIds(preview?.images.map((image) => image.id) || [])
  const clearSelection = () => setSelectedIds([])

  return (
    <Dialog.Root open={open} onOpenChange={onOpenChange}>
      <Dialog.Portal>
        <Dialog.Overlay className="fixed inset-0 z-50 bg-slate-950/50" />
        <Dialog.Content className="fixed left-1/2 top-1/2 z-50 flex max-h-[calc(100dvh-2rem)] w-[calc(100%-2rem)] max-w-5xl -translate-x-1/2 -translate-y-1/2 flex-col overflow-hidden rounded-xl border bg-background shadow-xl focus:outline-none">
          <div className="border-b p-5 sm:p-6">
            <Dialog.Title className="text-lg font-semibold text-slate-950">{recordLabel|| (mappingReview ? '手动选图重跑 SKU' : fieldReview ? '手动选择参数图' : '手动选图重跑')}</Dialog.Title>
            <Dialog.Description className="mt-2 text-sm leading-6 text-muted-foreground">
              {mappingReview ? '输入要重跑的 SKU 后，从该详情目录手动选择参数图。系统仅重新提取该 SKU，并重建字段映射审核；其他 SKU 的提取结果会保留。' : fieldReview ? '从详情目录选图；若没有详情类目录，则从当前路径及其一级子目录选图。不会默认勾选，请人工确认参数图。' : '输入一个 SKU 后，从该详情目录的全部图片中手动选择参数图。不会默认勾选；拼接时按文件名自然顺序排列。'}
            </Dialog.Description>
          </div>

          <div className="min-h-0 flex-1 overflow-y-auto p-5 sm:p-6">
            {!preview ? (
              <div className="space-y-3">
                <label htmlFor="manual-sku-rerun-input" className="text-sm font-medium">SKU</label>
                <input
                  id="manual-sku-rerun-input"
                  value={sku}
                  readOnly={Boolean(initialSku)}
                  onChange={(event) => { setSku(event.target.value); setError('') }}
                  onKeyDown={(event) => { if (event.key === 'Enter') { event.preventDefault(); void loadImages() } }}
                  className="flex h-11 w-full rounded-md border border-input bg-background px-3 py-2 text-sm outline-none ring-offset-background placeholder:text-muted-foreground focus-visible:ring-2 focus-visible:ring-ring"
                  placeholder="例如：100009900494"
                  autoFocus
                  aria-describedby="manual-sku-rerun-help"
                  aria-invalid={Boolean(error)}
                />
                <p id="manual-sku-rerun-help" className="text-xs text-muted-foreground">系统会校验飞书记录与图片路径。</p>
              </div>
            ) : (
              <div className="space-y-4">
                <section className="rounded-lg border border-sky-200 bg-sky-50 p-3 text-sm text-sky-950" aria-live="polite">
                  <p className="font-medium">{preview.sku} · {preview.table_name} / {preview.view_name}</p>
                  <p className="mt-1 break-all text-xs text-sky-800">共 {preview.images.length} 张候选图，已选择 {selectedIds.length} 张。</p>
                </section>
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <p className="text-sm font-medium">选择要拼接的参数图</p>
                  <div className="flex gap-2">
                    <Button type="button" variant="outline" size="sm" onClick={selectAll} disabled={isCreating}>全选</Button>
                    <Button type="button" variant="outline" size="sm" onClick={clearSelection} disabled={!selectedIds.length || isCreating}>清空</Button>
                  </div>
                </div>
                <div className="grid grid-cols-2 gap-3 sm:grid-cols-3 lg:grid-cols-4" role="group" aria-label="详情图选择列表">
                  {preview.images.map((image) => {
                    const selected = selectedIds.includes(image.id)
                    const failed = failedImageIds.includes(image.id)
                    return (
                      <article key={image.id} className={`overflow-hidden rounded-lg border bg-white transition-colors ${selected ? 'border-blue-600 ring-2 ring-blue-200' : 'border-slate-200 hover:border-slate-400'}`}>
                        <button
                          type="button"
                          onClick={() => toggleImage(image.id)}
                          className="relative block min-h-11 w-full cursor-pointer bg-slate-100 text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring"
                          aria-pressed={selected}
                          aria-label={`${selected ? '取消选择' : '选择'} ${image.filename}`}
                          disabled={isCreating}
                        >
                          {failed ? <div className="flex aspect-square items-center justify-center text-xs text-slate-500"><ImageOff className="mr-1 h-4 w-4" />预览失败</div> : <img src={imageUrl(image.id)} alt="" width={image.width || 240} height={image.height || 240} loading="lazy" onError={() => markImageFailed(image.id)} className="aspect-square w-full object-cover" />}
                          <span className={`absolute right-2 top-2 flex h-6 w-6 items-center justify-center rounded-full shadow ${selected ? 'bg-blue-600 text-white' : 'bg-white/95 text-slate-500'}`} aria-hidden="true">{selected ? <CheckSquare className="h-4 w-4" /> : <Square className="h-4 w-4" />}</span>
                        </button>
                        <div className="flex items-center gap-1 p-2">
                          <p className="min-w-0 flex-1 truncate text-xs font-medium" title={image.filename}>{image.filename}</p>
                          <Button type="button" variant="ghost" size="icon" className="h-9 w-9 shrink-0" onClick={() => setPreviewImageId(image.id)} aria-label={`放大预览 ${image.filename}`} disabled={isCreating}><Eye className="h-4 w-4" /></Button>
                        </div>
                      </article>
                    )
                  })}
                </div>
                {previewImageId ? <section className="rounded-lg border bg-slate-50 p-3" aria-label="当前图片预览"><img src={imageUrl(previewImageId,true)} alt={`预览 ${preview.images.find((image) => image.id === previewImageId)?.filename || ''}`} width={1200} height={1200} onError={() => markImageFailed(previewImageId)} className="mx-auto max-h-96 max-w-full rounded bg-white object-contain" /></section> : null}
              </div>
            )}
            {error ? <p role="alert" className="mt-3 text-sm text-destructive">{error}</p> : null}
          </div>

          <div className="flex flex-col-reverse gap-2 border-t p-5 sm:flex-row sm:justify-end sm:p-6">
            <Dialog.Close asChild><Button type="button" variant="outline" disabled={isLoading || isCreating}>取消</Button></Dialog.Close>
            {!preview ? <Button type="button" onClick={() => void loadImages()} disabled={!normalizedSku || isLoading}>{isLoading ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <Check className="mr-2 h-4 w-4" />}{isLoading ? '正在校验并加载…' : '校验并加载图片'}</Button> : <Button type="button" onClick={() => void createRerun()} disabled={!selectedIds.length || isCreating}>{isCreating ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <RefreshCw className="mr-2 h-4 w-4" />}{isCreating ? '正在保存并处理…' : onImagesSelected ? `保存本条选图（${selectedIds.length} 张）` : mappingReview ? `重跑 SKU（${selectedIds.length} 张）` : fieldReview ? `保存 ${selectedIds.length} 张参数图` : `拼接 ${selectedIds.length} 张并开始重跑`}</Button>}
          </div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  )
}
