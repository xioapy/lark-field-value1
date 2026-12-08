'use client'

import { useEffect, useRef, useState, type PointerEvent } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Button } from '@/components/ui/button'
import { getProductBatchMainPngPreview, productBatchFile } from '@/lib/api'
import type { ProductBatchRecord } from '@/lib/api'

function displayLimit(width: number, top: number, bottom: number) {
  return Math.max(1, Math.round((bottom - top) * Math.min(1, 800 / width)))
}

export default function MainPngHeightEditor({taskId, record, busy, onSave, onClose, screenshot=false}: {
  taskId: string
  record: ProductBatchRecord
  busy: boolean
  screenshot?: boolean
  onSave: (height: number, crop: [number, number]) => void
  onClose: () => void
}) {
  const sizing = screenshot ? record.screenshot_sizing! : record.main_png_sizing!
  const preview = useQuery({
    queryKey: ['main-png-height-preview', taskId, record.record_id, record.revision, screenshot],
    queryFn: ({signal}) => getProductBatchMainPngPreview(taskId, record.record_id, record.revision, signal, screenshot),
    retry: false,
    refetchOnWindowFocus: false,
  })
  const [draftHeight, setDraftHeight] = useState<number>()
  const [draftCrop, setDraftCrop] = useState<[number, number]>()
  const [sourceImage, setSourceImage] = useState<HTMLImageElement>()
  const [sourceFailed, setSourceFailed] = useState(false)
  const [frameHeight, setFrameHeight] = useState(1)
  const [scale, setScale] = useState(1)
  const [ready, setReady] = useState(false)
  const editor = useRef<HTMLElement>(null)
  const viewport = useRef<HTMLDivElement>(null)
  const frame = useRef<HTMLIFrameElement>(null)
  const crop = preview.data?.crop
  const imageSelector = `[data-image-layout-key="${preview.data?.image_key}"]`
  const [top, bottom] = draftCrop ?? crop?.bounds ?? [0, 1]
  const max = crop ? displayLimit(crop.width, top, bottom) : preview.data?.max_height ?? sizing.display_height
  const height = draftHeight ?? Math.min(max, sizing.display_height)
  const valid = Number.isInteger(height) && height >= 1 && height <= max
  const updateCrop = (bounds: [number, number]) => {
    if (!crop) return
    setDraftCrop(bounds)
    const limit = displayLimit(crop.width, ...bounds)
    setDraftHeight(current => current !== undefined && current > limit ? limit : current)
  }
  const setBoundary = (edge: number, row: number) => {
    if (crop) updateCrop(edge === 0 ? [Math.max(0, Math.min(bottom - 1, row)), bottom] :
      [top, Math.min(crop.height, Math.max(top + 1, row))])
  }
  const dragBoundary = (event: PointerEvent<HTMLButtonElement>, edge: number) => {
    if (!crop || !event.currentTarget.hasPointerCapture(event.pointerId)) return
    const box = event.currentTarget.parentElement!.getBoundingClientRect()
    setBoundary(edge, Math.round((event.clientY - box.top) * crop.height / box.height))
  }

  useEffect(() => {
    if (!ready || !sourceImage || !crop) return
    const figure = frame.current?.contentDocument?.querySelector<HTMLImageElement>(imageSelector)
    if (!figure) return
    const canvas = document.createElement('canvas')
    canvas.width = crop.width
    canvas.height = bottom - top
    const context = canvas.getContext('2d')
    if (!context) return
    context.drawImage(sourceImage, 0, top, crop.width, canvas.height, 0, 0, canvas.width, canvas.height)
    figure.src = canvas.toDataURL('image/png')
  }, [ready, sourceImage, crop, top, bottom, imageSelector])

  useEffect(() => {
    editor.current?.scrollIntoView({block: 'start'})
    const container = viewport.current
    if (!container) return
    const observer = new ResizeObserver(([entry]) => setScale(Math.min(1, entry.contentRect.width / 800)))
    observer.observe(container)
    return () => observer.disconnect()
  }, [])

  useEffect(() => {
    if (!ready || !valid) return
    const document = frame.current?.contentDocument
    const figure = document?.querySelector<HTMLElement>(imageSelector)
    const layout = document?.querySelector('#pdg-document')
    if (!figure || !layout) return
    if (screenshot && !figure.classList.contains('pdg-main-png')) {
      figure.style.width = 'auto'
      figure.style.maxWidth = '100%'
      figure.style.maxHeight = 'none'
      figure.style.height = `${height}px`
      figure.style.marginInline = 'auto'
    } else {
      figure.style.setProperty('--pdg-main-png-height', `${height}px`)
    }
    const observer = new ResizeObserver(() => setFrameHeight(Math.ceil(layout.getBoundingClientRect().height)))
    observer.observe(layout)
    return () => observer.disconnect()
  }, [ready, height, valid, screenshot, imageSelector])

  const prepareFrame = () => {
    let previous = ''
    const document = frame.current?.contentDocument
    document?.querySelectorAll<HTMLElement>('.pdg-section-group').forEach(group => {
      const heading = group.querySelector<HTMLElement>(':scope > [data-layout-kind="title"], :scope > [data-layout-kind="image-band"] [data-layout-kind="title"]')
      if (heading) heading.hidden = previous === group.dataset.primary
      previous = group.dataset.primary || ''
    })
    setReady(Boolean(document?.querySelector(imageSelector)))
  }

  return <section ref={editor} aria-label={screenshot?'截图调整':'透图调整'} className="my-3 scroll-mt-16 rounded-lg border border-blue-300 bg-blue-50 p-3">
    <div className="flex flex-wrap items-center gap-3">
      <h3 className="font-semibold">调整技术参数{screenshot?'截图':'透图'}</h3>
      {!screenshot && record.main_png_sizing ? <span className="text-sm text-slate-700">{record.main_png_sizing.reference_height === null ? '未量到原图设备高度' : `原图设备高度约 ${record.main_png_sizing.reference_height} 像素`}</span> : null}
      <label className="flex items-center gap-2 text-sm">显示高度
        <input aria-label={screenshot?'截图显示高度':'透图显示高度'} type="number" min={1} max={max} step={1} value={height} disabled={busy || !ready}
          onChange={event => setDraftHeight(Number(event.target.value))} className="w-24 rounded border bg-white px-2 py-1"/>像素
      </label>
      <input aria-label={screenshot?'实时调整截图高度':'实时调整透图高度'} type="range" min={1} max={max} value={valid ? height : Math.min(max, sizing.display_height)}
        disabled={busy || !ready} onChange={event => setDraftHeight(Number(event.target.value))} />
      <Button size="sm" disabled={busy || !ready || !valid || (!screenshot && !sourceImage)} onClick={() => onSave(height, [top, bottom])}>保存并重新生成</Button>
      <Button size="sm" variant="outline" disabled={busy} onClick={onClose}>关闭{screenshot?'截图':'透图'}调整</Button>
    </div>
    {!valid ? <p role="alert" className="mt-2 text-sm text-red-700">请输入 1–{max} 像素的整数高度。</p> : null}
    {preview.isError ? <p role="alert" className="mt-2 text-sm text-red-700">实时预览加载失败，请关闭后重试。</p> : null}
    {sourceFailed ? <p role="alert" className="mt-2 text-sm text-red-700">主图透图加载失败，请关闭后重试。</p> : null}
    <div className="mt-3 grid grid-cols-1 gap-3 md:grid-cols-2">
      <div className="min-w-0 space-y-3">
      {crop ? <section className="rounded border bg-white">
        <div className="flex flex-wrap items-center gap-2 border-b p-2">
          <h4 className="mr-auto text-sm font-medium">裁切上下留白</h4>
          <Button size="sm" variant="outline" disabled={busy || !sourceImage} onClick={() => updateCrop(crop.suggested)}>自动去留白</Button>
          <Button size="sm" variant="outline" disabled={busy || !sourceImage} onClick={() => updateCrop([0, crop.height])}>恢复完整透图</Button>
        </div>
        <div className="relative mx-auto w-fit max-w-full select-none">
          <img src={productBatchFile(taskId, crop.path, record.revision)} crossOrigin="anonymous"
            onLoad={event => setSourceImage(event.currentTarget)} onError={() => setSourceFailed(true)}
            alt="裁切前主图透图" className="block max-h-72 max-w-full bg-slate-100" draggable={false}/>
          {sourceImage ? <>
            <span className="pointer-events-none absolute inset-x-0 top-0 bg-slate-700/30" style={{height:`${top / crop.height * 100}%`}} />
            <span className="pointer-events-none absolute inset-x-0 bottom-0 bg-slate-700/30" style={{height:`${(crop.height - bottom) / crop.height * 100}%`}} />
            {[top, bottom].map((row, edge) => <button key={edge} type="button" tabIndex={-1} disabled={busy}
              aria-label={edge ? '拖动下裁切线' : '拖动上裁切线'}
              className="absolute inset-x-0 flex h-3 -translate-y-1/2 touch-none cursor-ns-resize items-center"
              style={{top:`${row / crop.height * 100}%`}} onPointerDown={event => event.currentTarget.setPointerCapture(event.pointerId)}
              onPointerMove={event => dragBoundary(event, edge)}>
              <span className="w-full border-t-2 border-blue-600" />
            </button>)}
          </> : null}
        </div>
        <div className="mt-1 grid gap-1 p-2 text-sm">
          <label className="flex items-center gap-2">上边界 <input type="range" min={0} max={crop.height - 1} value={top}
            className="min-w-0 flex-1" disabled={busy || !sourceImage} onChange={event => setBoundary(0, Number(event.target.value))} />{top} px</label>
          <label className="flex items-center gap-2">下边界 <input type="range" min={1} max={crop.height} value={bottom}
            className="min-w-0 flex-1" disabled={busy || !sourceImage} onChange={event => setBoundary(1, Number(event.target.value))} />{bottom} px</label>
        </div>
      </section> : null}
      <section className="rounded border bg-white">
        <h4 className="border-b p-2 text-sm font-medium">原拼接图</h4>
        <div className="max-h-[62vh] overflow-auto"><img src={productBatchFile(taskId, record.original, record.revision)} alt="高度对照原拼接图" className="mx-auto block w-full max-w-[800px]"/></div>
      </section>
      </div>
      <section className="min-w-0 rounded border bg-white">
        <h4 className="border-b p-2 text-sm font-medium">生成参数图实时预览</h4>
        <div ref={viewport} className="max-h-[62vh] overflow-auto [overflow-anchor:none]">
          {preview.data ? <iframe ref={frame} title="透图高度实时预览" sandbox="allow-same-origin"
            srcDoc={preview.data.html} onLoad={prepareFrame} className="mx-auto block border-0"
            style={{width:800, height:frameHeight, zoom:scale}}/> : <p className="p-2 text-sm">正在准备预览…</p>}
        </div>
      </section>
    </div>
  </section>
}
