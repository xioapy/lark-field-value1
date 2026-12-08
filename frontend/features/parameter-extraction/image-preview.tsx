'use client'

import { useEffect, useMemo, useState } from 'react'
import {
  ChevronLeft,
  ChevronRight,
  Download,
  ExternalLink,
  ImageIcon,
  RotateCcw,
  ZoomIn,
  ZoomOut,
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import { TaskImage, getTaskImageUrl } from '@/lib/api'

interface ImagePreviewProps {
  taskId: string
  images: TaskImage[]
}

type ImageKind = TaskImage['kind']

const kindLabels: Record<ImageKind, string> = {
  detail: '详情图',
  parameter: '参数图',
}

export function ImagePreview({ taskId, images }: ImagePreviewProps) {
  const availableKinds = useMemo(
    () => (['detail', 'parameter'] as ImageKind[]).filter((kind) => images.some((image) => image.kind === kind)),
    [images]
  )
  const [kind, setKind] = useState<ImageKind>(availableKinds[0] || 'parameter')
  const [index, setIndex] = useState(0)
  const [zoom, setZoom] = useState(1)

  useEffect(() => {
    if (!availableKinds.includes(kind) && availableKinds[0]) {
      setKind(availableKinds[0])
    }
  }, [availableKinds, kind])

  const visibleImages = useMemo(
    () => images.filter((image) => image.kind === kind),
    [images, kind]
  )
  const current = visibleImages[index] || visibleImages[0]

  useEffect(() => {
    setIndex(0)
    setZoom(1)
  }, [kind])

  if (!images.length || !current) {
    return null
  }

  const selectImage = (nextIndex: number) => {
    const normalized = (nextIndex + visibleImages.length) % visibleImages.length
    setIndex(normalized)
    setZoom(1)
  }
  const imageUrl = getTaskImageUrl(taskId, current.id)
  const alt = `${current.category} ${current.sku ? `${current.sku} ` : ''}${current.label}`

  return (
    <section aria-labelledby="image-preview-title" className="rounded-lg border bg-card">
      <div className="flex flex-col gap-4 border-b p-4 sm:flex-row sm:items-center sm:justify-between">
        <div>
          <h2 id="image-preview-title" className="flex items-center gap-2 font-semibold">
            <ImageIcon className="h-5 w-5 text-blue-600" aria-hidden="true" />
            图片预览
          </h2>
          <p className="mt-1 text-sm text-muted-foreground">查看本次任务定位和处理的图片</p>
        </div>
        <div className="flex rounded-md bg-muted p-1" role="tablist" aria-label="图片类型">
          {availableKinds.map((itemKind) => (
            <button
              key={itemKind}
              type="button"
              role="tab"
              aria-selected={kind === itemKind}
              onClick={() => setKind(itemKind)}
              className={`min-h-11 rounded px-4 text-sm font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring ${
                kind === itemKind ? 'bg-background text-foreground shadow-sm' : 'text-muted-foreground hover:text-foreground'
              }`}
            >
              {kindLabels[itemKind]}
            </button>
          ))}
        </div>
      </div>

      <div className="space-y-4 p-4">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="min-w-0">
            <p className="truncate text-sm font-medium">{current.category} · {current.label}</p>
            <p className="text-xs text-muted-foreground">
              {current.width} × {current.height}px · {index + 1} / {visibleImages.length}
            </p>
          </div>
          <div className="flex flex-wrap gap-2">
            <Button variant="outline" size="icon" className="h-11 w-11" onClick={() => setZoom((value) => Math.max(0.5, value - 0.25))} disabled={zoom <= 0.5} aria-label="缩小图片">
              <ZoomOut className="h-4 w-4" />
            </Button>
            <Button variant="outline" size="icon" className="h-11 w-11" onClick={() => setZoom(1)} disabled={zoom === 1} aria-label="重置缩放">
              <RotateCcw className="h-4 w-4" />
            </Button>
            <Button variant="outline" size="icon" className="h-11 w-11" onClick={() => setZoom((value) => Math.min(3, value + 0.25))} disabled={zoom >= 3} aria-label="放大图片">
              <ZoomIn className="h-4 w-4" />
            </Button>
            <Button variant="outline" size="icon" className="h-11 w-11" asChild>
              <a href={imageUrl} target="_blank" rel="noopener noreferrer" aria-label="在新窗口打开原图">
                <ExternalLink className="h-4 w-4" />
              </a>
            </Button>
            <Button variant="outline" size="icon" className="h-11 w-11" asChild>
              <a href={getTaskImageUrl(taskId, current.id, true)} aria-label={`下载 ${current.filename}`}>
                <Download className="h-4 w-4" />
              </a>
            </Button>
          </div>
        </div>

        <div className="relative h-[28rem] overflow-auto rounded-md border bg-slate-100">
          <div className="flex min-h-full min-w-full items-start justify-center p-3">
            {/* 后端动态图片 URL 不经过 Next.js 优化器；真实尺寸用于避免布局抖动。 */}
            <img
              src={imageUrl}
              alt={alt}
              width={current.width}
              height={current.height}
              loading="lazy"
              className="h-auto max-w-none rounded bg-white shadow-sm transition-[width] duration-200 motion-reduce:transition-none"
              style={{ width: `${zoom * 100}%` }}
            />
          </div>
          {visibleImages.length > 1 && (
            <>
              <Button variant="secondary" size="icon" className="absolute left-3 top-1/2 h-11 w-11 -translate-y-1/2 shadow" onClick={() => selectImage(index - 1)} aria-label="上一张图片">
                <ChevronLeft className="h-5 w-5" />
              </Button>
              <Button variant="secondary" size="icon" className="absolute right-3 top-1/2 h-11 w-11 -translate-y-1/2 shadow" onClick={() => selectImage(index + 1)} aria-label="下一张图片">
                <ChevronRight className="h-5 w-5" />
              </Button>
            </>
          )}
        </div>

        {visibleImages.length > 1 && (
          <div className="flex gap-2 overflow-x-auto pb-1" aria-label="图片缩略图列表">
            {visibleImages.map((image, imageIndex) => (
              <button
                key={image.id}
                type="button"
                onClick={() => selectImage(imageIndex)}
                aria-label={`查看第 ${imageIndex + 1} 张：${image.category} ${image.label}`}
                aria-current={imageIndex === index ? 'true' : undefined}
                className={`h-20 w-20 shrink-0 overflow-hidden rounded-md border-2 bg-slate-100 p-0.5 transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring ${
                  imageIndex === index ? 'border-blue-600' : 'border-transparent hover:border-slate-400'
                }`}
              >
                <img
                  src={getTaskImageUrl(taskId, image.id)}
                  alt=""
                  width={80}
                  height={80}
                  loading="lazy"
                  className="h-full w-full rounded object-cover"
                />
              </button>
            ))}
          </div>
        )}
      </div>
    </section>
  )
}
