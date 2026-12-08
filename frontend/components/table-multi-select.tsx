'use client'

import { useEffect, useMemo, useRef, useState } from 'react'
import { Search, Table2 } from 'lucide-react'
import { Input } from '@/components/ui/input'
import { Button } from '@/components/ui/button'
import { cn } from '@/lib/utils'
import { LarkTableMetadata } from '@/lib/api'

interface TableMultiSelectProps {
  tables: LarkTableMetadata[]
  selectedIds: string[]
  onChange: (ids: string[]) => void
}

export function TableMultiSelect({ tables, selectedIds, onChange }: TableMultiSelectProps) {
  const [query, setQuery] = useState('')
  const selectAllRef = useRef<HTMLInputElement>(null)
  const selected = useMemo(() => new Set(selectedIds), [selectedIds])
  const visibleTables = useMemo(() => {
    const keyword = query.trim().toLocaleLowerCase()
    return keyword
      ? tables.filter((table) => table.name.toLocaleLowerCase().includes(keyword))
      : tables
  }, [query, tables])
  const allSelected = tables.length > 0 && selectedIds.length === tables.length
  const partiallySelected = selectedIds.length > 0 && !allSelected

  useEffect(() => {
    if (selectAllRef.current) selectAllRef.current.indeterminate = partiallySelected
  }, [partiallySelected])

  const toggle = (tableId: string) => {
    const next = new Set(selected)
    if (next.has(tableId)) next.delete(tableId)
    else next.add(tableId)
    onChange(tables.map((table) => table.table_id).filter((id) => next.has(id)))
  }

  return (
    <fieldset className="overflow-hidden rounded-xl border border-slate-200 bg-white">
      <legend className="sr-only">选择飞书数据表</legend>
      <div className="flex flex-col gap-3 border-b border-slate-200 bg-slate-50/80 p-3 sm:flex-row sm:items-center">
        <div className="relative flex-1">
          <Search className="pointer-events-none absolute left-3 top-2.5 h-4 w-4 text-slate-400" />
          <Input
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            placeholder="搜索数据表"
            aria-label="搜索数据表"
            className="h-9 bg-white pl-9"
          />
        </div>
        <div className="flex items-center gap-2 text-xs">
          <label className="flex min-h-9 cursor-pointer items-center gap-2 rounded-md px-2 font-medium text-slate-700 hover:bg-slate-100">
            <input
              ref={selectAllRef}
              type="checkbox"
              checked={allSelected}
              onChange={() => onChange(allSelected ? [] : tables.map((table) => table.table_id))}
              className="h-4 w-4 rounded border-slate-300 accent-slate-900"
            />
            全选
          </label>
          <Button type="button" variant="ghost" size="sm" onClick={() => onChange([])} disabled={!selectedIds.length}>
            清空
          </Button>
          <span className="whitespace-nowrap text-slate-500">已选 {selectedIds.length}/{tables.length}</span>
        </div>
      </div>
      <div className="max-h-64 overflow-y-auto p-2" role="list" aria-label="飞书数据表列表">
        {visibleTables.length ? visibleTables.map((table) => {
          const checked = selected.has(table.table_id)
          return (
            <label
              key={table.table_id}
              className={cn(
                'flex min-h-11 cursor-pointer items-center gap-3 rounded-lg px-3 py-2 transition-colors',
                checked ? 'bg-blue-50 text-blue-950' : 'hover:bg-slate-50'
              )}
            >
              <input
                type="checkbox"
                checked={checked}
                onChange={() => toggle(table.table_id)}
                className="h-4 w-4 rounded border-slate-300 accent-blue-700"
              />
              <Table2 className="h-4 w-4 shrink-0 text-slate-500" />
              <span className="min-w-0 flex-1 truncate text-sm font-medium">{table.name}</span>
              <span className="text-xs text-slate-500">{table.views.length} 个视图</span>
            </label>
          )
        }) : (
          <p className="px-3 py-8 text-center text-sm text-slate-500">没有匹配的数据表</p>
        )}
      </div>
    </fieldset>
  )
}
