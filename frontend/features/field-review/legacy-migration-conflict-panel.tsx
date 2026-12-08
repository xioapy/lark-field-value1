'use client'

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { CheckCircle2, GitCompareArrows, Loader2 } from 'lucide-react'

import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import {
  DetailLegacyMigrationConflict,
  getDetailLegacyMigrationConflicts,
  resolveDetailLegacyMigrationConflict,
} from '@/lib/api'


function ConflictRow({ item }: { item: DetailLegacyMigrationConflict }) {
  const queryClient = useQueryClient()
  const mutation = useMutation({
    mutationFn: (decision: 'current' | 'legacy' | 'skip') => resolveDetailLegacyMigrationConflict(item.id, decision),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['detail-legacy-migration-conflicts'] })
      queryClient.invalidateQueries({ queryKey: ['detail-categories'] })
      queryClient.invalidateQueries({ queryKey: ['detail-paths'] })
      queryClient.invalidateQueries({ queryKey: ['detail-skus'] })
    },
  })
  const currentAvailable = item.current_action === 'map' && Boolean(item.current_target_path)

  return (
    <article className="space-y-3 border-t px-4 py-4 first:border-t-0">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <p className="font-medium">{item.source_path}</p>
          <p className="mt-1 text-sm text-slate-500">影响 {item.sku_count} 个 SKU、{item.field_count} 个字段值</p>
        </div>
        <div className="flex flex-wrap gap-2">
          <Button type="button" size="sm" variant="outline" disabled={!currentAvailable || mutation.isPending} onClick={() => mutation.mutate('current')}>
            {mutation.isPending && <Loader2 className="mr-1 h-4 w-4 animate-spin" />}采用当前映射
          </Button>
          <Button type="button" size="sm" disabled={!item.legacy_target_path || mutation.isPending} onClick={() => mutation.mutate('legacy')}>采用历史映射</Button>
          <Button type="button" size="sm" variant="ghost" disabled={mutation.isPending} onClick={() => mutation.mutate('skip')}>暂不迁移</Button>
        </div>
      </div>
      <div className="grid gap-2 text-sm md:grid-cols-2">
        <p className="rounded bg-slate-50 p-2 text-slate-700"><span className="text-slate-500">当前：</span>{currentAvailable ? item.current_target_path : '当前未提供可用映射'}</p>
        <p className="rounded bg-blue-50 p-2 text-slate-800"><span className="text-slate-500">历史：</span>{item.legacy_target_path || '历史未提供标准路径'}</p>
      </div>
      {mutation.isError ? <p role="alert" className="text-sm text-red-700">保存失败；该项可能已被处理，或当前映射已失效。</p> : null}
    </article>
  )
}


export function LegacyMigrationConflictPanel() {
  const conflictsQuery = useQuery({
    queryKey: ['detail-legacy-migration-conflicts'],
    queryFn: getDetailLegacyMigrationConflicts,
  })
  if (conflictsQuery.isLoading) {
    return <div className="flex min-h-24 items-center justify-center text-sm text-slate-500"><Loader2 className="mr-2 h-4 w-4 animate-spin" />正在读取历史迁移冲突…</div>
  }
  if (conflictsQuery.isError) {
    return <p role="alert" className="rounded-lg border border-red-200 bg-red-50 p-4 text-sm text-red-800">无法读取历史迁移冲突。</p>
  }
  if (!conflictsQuery.data?.items.length) {
    return <div className="flex min-h-32 flex-col items-center justify-center rounded-lg border border-dashed bg-white text-center"><CheckCircle2 className="mb-2 h-7 w-7 text-green-600" /><p className="font-medium">没有待确认的历史字段冲突</p></div>
  }
  return (
    <section className="space-y-4">
      <div className="rounded-lg border border-amber-200 bg-amber-50 p-4 text-sm text-amber-950"><GitCompareArrows className="mr-1 inline h-4 w-4" />共 {conflictsQuery.data.pending_categories} 个品类、{conflictsQuery.data.pending_fields} 个字段映射待确认。采用历史映射只作用于本次迁移的 SKU，不会修改全局字段映射。</div>
      {conflictsQuery.data.items.map((group) => (
        <Card key={`${group.major}/${group.minor}`}>
          <CardHeader><CardTitle className="text-lg">{group.major} / {group.minor}</CardTitle><CardDescription>请逐字段选择采用当前标准映射、历史标准映射，或暂不迁移。</CardDescription></CardHeader>
          <CardContent className="p-0"><div>{group.items.map((item) => <ConflictRow key={item.id} item={item} />)}</div></CardContent>
        </Card>
      ))}
    </section>
  )
}
