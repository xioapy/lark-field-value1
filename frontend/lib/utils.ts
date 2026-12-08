import { type ClassValue, clsx } from 'clsx'
import { twMerge } from 'tailwind-merge'

export async function copyText(value: string) {
  if (navigator.clipboard?.writeText) {
    await navigator.clipboard.writeText(value)
    return
  }
  // ponytail: HTTP 内网没有 Clipboard API；兼容复制命令，部署 HTTPS 后可移除。
  const active = document.activeElement as HTMLElement | null
  const field = document.createElement('textarea')
  field.value = value
  field.readOnly = true
  field.style.cssText = 'position:fixed;opacity:0;width:1px;height:1px;pointer-events:none'
  ;(active?.closest('[role="menu"]') || document.body).appendChild(field)
  try {
    field.select()
    if (!document.execCommand('copy')) throw new Error('复制失败')
  } finally {
    field.remove()
    active?.focus({ preventScroll: true })
  }
}

export function cn(...inputs: ClassValue[]) {
  return twMerge(clsx(inputs))
}

export function formatDate(date: string | Date): string {
  const d = new Date(date)
  return d.toLocaleString('zh-CN', {
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
  })
}

export function formatFileSize(bytes: number): string {
  if (bytes < 1024) return bytes + ' B'
  if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + ' KB'
  return (bytes / (1024 * 1024)).toFixed(1) + ' MB'
}
