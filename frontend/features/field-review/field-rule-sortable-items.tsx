'use client'

import { useSortable } from '@dnd-kit/sortable'
import { CSS } from '@dnd-kit/utilities'
import { ArrowDown, ArrowUp, GripVertical, Unlink } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { cn } from '@/lib/utils'
import type { SimilarityMember } from '@/lib/api'

export function SortableMember({
  member,
  index,
  total,
  onMove,
  onUnrank,
}: {
  member: Pick<SimilarityMember, 'id' | 'source_path'> & Partial<SimilarityMember>
  index: number
  total: number
  onMove: (from: number, to: number) => void
  onUnrank: () => void
}) {
  const { attributes, listeners, setNodeRef, transform, transition, isDragging } = useSortable({ id: member.id })
  return (
    <li
      ref={setNodeRef}
      style={{ transform: CSS.Transform.toString(transform), transition }}
      className={cn('flex items-center gap-2 rounded-lg border bg-white p-2', isDragging && 'z-10 shadow-lg')}
    >
      <button
        type="button"
        className="flex h-10 w-10 cursor-grab items-center justify-center rounded-md text-slate-500 hover:bg-slate-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500"
        aria-label={`拖拽调整 ${member.source_path} 的优先级`}
        {...attributes}
        {...listeners}
      >
        <GripVertical className="h-4 w-4" aria-hidden="true" />
      </button>
      <span className="w-8 text-center font-mono text-sm font-semibold text-blue-700">{index + 1}</span>
      <div className="min-w-0 flex-1">
        <p className="break-all text-sm font-medium text-slate-900">{member.source_path}</p>
        <p className="text-xs text-slate-500">{member.hit_count !== undefined ? `命中 ${member.hit_count} 次` : member.note}{member.first_category ? ` · 品类 ${member.first_category}` : ''}{member.first_sku ? ` · 首次 SKU ${member.first_sku}` : ''}</p>
        {member.first_parameter_value ? <p className="mt-1 break-all text-xs text-slate-700">首次参数值：{member.first_parameter_value}</p> : null}
        {member.source_file ? <p className="mt-1 break-all text-xs text-slate-500" title={member.source_file}>首次电脑路径：{member.source_file}</p> : null}
      </div>
      <Button size="icon" variant="ghost" onClick={() => onMove(index, index - 1)} disabled={index === 0} aria-label="上移">
        <ArrowUp className="h-4 w-4" />
      </Button>
      <Button size="icon" variant="ghost" onClick={() => onMove(index, index + 1)} disabled={index === total - 1} aria-label="下移">
        <ArrowDown className="h-4 w-4" />
      </Button>
      <Button size="icon" variant="ghost" onClick={onUnrank} aria-label="移至未排序区">
        <Unlink className="h-4 w-4" />
      </Button>
    </li>
  )
}


export function SortableFieldPath({ path, index, disabled = false }: { path: string; index: number; disabled?: boolean }) {
  const { attributes, listeners, setNodeRef, transform, transition } = useSortable({ id: path, disabled: {draggable: disabled} })
  return <li ref={setNodeRef} style={{ transform: CSS.Transform.toString(transform), transition }} className="flex items-center gap-1 rounded border bg-white p-1.5 text-xs"><button type="button" disabled={disabled} className="cursor-grab text-slate-500 disabled:cursor-default disabled:opacity-40" aria-label={`拖拽调整 ${path}`} {...attributes} {...listeners}><GripVertical className="h-4 w-4" /></button><span className="w-5 text-center font-mono text-slate-400">{index + 1}</span><span className="min-w-0 flex-1 break-all">{path}</span></li>
}
