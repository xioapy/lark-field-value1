'use client'

import { useState } from 'react'
import * as DropdownMenu from '@radix-ui/react-dropdown-menu'
import { useQuery } from '@tanstack/react-query'
import { ChevronDown } from 'lucide-react'
import { getOriginalParameterSources } from '@/lib/api'
import { cn, copyText } from '@/lib/utils'

export function OriginalParameterButton({ name, standardPath, sameName, matched }: {
  name: string; standardPath: string; sameName: boolean; matched: boolean
}) {
  const [open, setOpen] = useState(false)
  const [feedback, setFeedback] = useState('')
  const sources = useQuery({
    queryKey: ['original-parameter-sources', standardPath, name],
    queryFn: () => getOriginalParameterSources(standardPath, name),
    enabled: open,
    staleTime: 30_000,
    refetchInterval: open && process.env.NEXT_PUBLIC_DESIGN_VIEWER === 'true' ? 15_000 : false,
  })
  const copy = async (value: string, label: string) => {
    try {
      await copyText(value)
      setFeedback(`${label}已复制`)
    } catch {
      setFeedback('复制失败，请手动选择下方文本复制')
    }
  }
  const actionClass = 'shrink-0 rounded border px-2 py-1 text-xs text-blue-700 outline-none data-[highlighted]:bg-blue-50 data-[disabled]:cursor-not-allowed data-[disabled]:text-slate-400'
  return <DropdownMenu.Root open={open} onOpenChange={(value) => { setOpen(value); setFeedback('') }}>
    <DropdownMenu.Trigger asChild>
      <button type="button" title={sameName ? '与当前参数名称相同，点击查看来源 SKU' : '查看来源 SKU'} className={cn(
        'inline-flex items-center gap-0.5 rounded px-1.5 py-0.5 text-left hover:ring-1 hover:ring-slate-400 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500',
        sameName ? 'bg-violet-100 text-violet-950' : matched ? 'bg-amber-100 text-amber-950' : 'bg-slate-100 text-slate-600',
      )}>{name}<ChevronDown aria-hidden="true" className="h-3 w-3 shrink-0" /></button>
    </DropdownMenu.Trigger>
    <DropdownMenu.Portal>
      <DropdownMenu.Content align="end" sideOffset={6} collisionPadding={12} aria-label={`${name}的来源 SKU`} className="z-50 flex max-h-[min(28rem,var(--radix-dropdown-menu-content-available-height))] w-[420px] max-w-[calc(100vw-24px)] flex-col rounded-lg border bg-white text-sm text-slate-900 shadow-lg">
        <DropdownMenu.Label className="border-b px-3 py-2 font-semibold">{name} · {sources.data ? `${sources.data.total} 个 SKU` : '来源 SKU'}</DropdownMenu.Label>
        <div className="min-h-0 overflow-y-auto overscroll-contain p-2">
          {sources.isLoading ? <p className="p-2 text-slate-500">正在查询来源…</p> : sources.isError ? <div className="p-2"><p role="alert">来源加载失败</p><DropdownMenu.Item onSelect={(event) => { event.preventDefault(); void sources.refetch() }} className={actionClass}>重试</DropdownMenu.Item></div> : sources.data ? <>
            {sources.data.items.map((item) => <div key={item.sku} className="border-b px-1 py-3 last:border-0">
              <div className="flex items-center gap-2">
                <div className="flex min-w-0 flex-1 flex-wrap items-center gap-1.5">
                  <span className="min-w-0 select-text break-all font-mono font-semibold">{item.sku}</span>
                  {item.is_new_version ? <span title="原路径的一级标题仅有技术参数、接口说明" className="shrink-0 rounded bg-emerald-100 px-1.5 py-0.5 text-xs font-medium text-emerald-800">新版</span> : null}
                </div>
                <DropdownMenu.Item asChild onSelect={(event) => { event.preventDefault(); void copy(item.sku, `SKU ${item.sku}`) }}><button type="button" aria-label={`复制 SKU ${item.sku}`} className={actionClass}>复制 SKU</button></DropdownMenu.Item>
                <DropdownMenu.Item asChild disabled={!item.directories.length} onSelect={(event) => { event.preventDefault(); void copy(item.directories.join('\n'), `${item.sku} 的目录地址`) }}><button type="button" disabled={!item.directories.length} aria-label={`复制 ${item.sku} 的目录地址`} className={actionClass}>复制地址</button></DropdownMenu.Item>
              </div>
              <p className="mt-1 text-xs text-slate-500">{item.category || '未分类'}{item.historical ? ' · 历史首次出现记录' : ''}</p>
              {item.directories.length ? <div className="mt-1 select-text break-all text-xs text-slate-600">{item.directories.length > 1 ? <p>记录了 {item.directories.length} 个目录，复制时每行一个</p> : null}{item.directories.map((directory) => <p key={directory}>{directory}</p>)}</div> : <p className="mt-1 text-xs text-slate-500">未记录原始目录，无法复制地址</p>}
            </div>)}
            {!sources.data.total ? <div className="space-y-2 p-2 text-slate-600"><p>{sources.data.message}</p>{sources.data.provenance.map((origin) => <p key={origin} className="break-all text-xs">{origin}</p>)}</div> : null}
          </> : null}
        </div>
        <p role="status" aria-live="polite" className="shrink-0 border-t px-3 py-2 text-xs text-slate-600">{feedback || '地址为 SKU 原始电脑目录'}</p>
      </DropdownMenu.Content>
    </DropdownMenu.Portal>
  </DropdownMenu.Root>
}
