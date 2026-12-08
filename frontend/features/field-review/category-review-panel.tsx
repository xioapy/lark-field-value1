'use client'

import { useMemo, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { AlertTriangle, CheckCircle2, Loader2 } from 'lucide-react'

import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import {
  DetailCategoryReviewGroup,
  getDetailCategories,
  getDetailCategoryReviews,
  resolveDetailCategoryReviews,
} from '@/lib/api'


function ReviewGroupCard({ group }: { group: DetailCategoryReviewGroup }) {
  const queryClient = useQueryClient()
  const [major, setMajor] = useState('')
  const [minor, setMinor] = useState('')
  const [selected, setSelected] = useState<string[]>([])
  const [message, setMessage] = useState('')
  const categoriesQuery = useQuery({ queryKey: ['detail-categories'], queryFn: getDetailCategories })
  const majorOptions = useMemo(
    () => (categoriesQuery.data?.items || []).map((item) => item.major),
    [categoriesQuery.data],
  )
  const minorOptions = useMemo(
    () => categoriesQuery.data?.items.find((item) => item.major === major)?.minors || [],
    [categoriesQuery.data, major],
  )
  const listId = group.root_task_id.replace(/[^a-zA-Z0-9_-]/g, '')

  const mutation = useMutation({
    mutationFn: (skus: string[]) => resolveDetailCategoryReviews({ skus, major, minor }),
    onSuccess: (result) => {
      setSelected([])
      setMessage(`已保存 ${result.updated} 个 SKU 的人工分类。`)
      queryClient.invalidateQueries({ queryKey: ['detail-category-reviews'] })
      queryClient.invalidateQueries({ queryKey: ['detail-categories'] })
      queryClient.invalidateQueries({ queryKey: ['detail-skus'] })
    },
    onError: () => setMessage('保存失败，请确认大类、小类已填写且 SKU 仍待处理。'),
  })

  const chooseCandidate = (candidateMajor: string, candidateMinor: string) => {
    setMajor(candidateMajor)
    setMinor(candidateMinor)
    setMessage('')
  }
  const toggleSku = (sku: string) => {
    setSelected((current) => current.includes(sku)
      ? current.filter((item) => item !== sku)
      : [...current, sku])
  }
  const canSave = Boolean(major.trim() && minor.trim() && !mutation.isPending)

  return (
    <Card>
      <CardHeader>
        <CardTitle className="flex flex-wrap items-center gap-2 text-lg">
          <AlertTriangle className="h-5 w-5 text-amber-600" />
          {group.task_name}
          <span className="text-sm font-normal text-slate-500">{group.skus.length} 个待处理 SKU</span>
        </CardTitle>
        <CardDescription>
          {group.conflict_type === 'multiple'
            ? '任务链中存在多个分类组合，请显式选择后保存。'
            : group.conflict_type === 'manual_required'
              ? '该 SKU 已进入人工处理，不会随同任务其他 SKU 自动批量归类。'
              : '任务链中没有可参考的已分类 SKU，请从已有分类选择或手动填写。'}
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-4">
        {group.candidates.length ? (
          <div className="flex flex-wrap gap-2">
            {group.candidates.map((candidate) => (
              <Button
                key={`${candidate.major}/${candidate.minor}`}
                type="button"
                variant={major === candidate.major && minor === candidate.minor ? 'default' : 'outline'}
                className="h-auto min-h-10 whitespace-normal py-2 text-left"
                onClick={() => chooseCandidate(candidate.major, candidate.minor)}
                title={`示例：${candidate.examples.join('、')}`}
              >
                {candidate.major} / {candidate.minor}（{candidate.sku_count}）
              </Button>
            ))}
          </div>
        ) : null}

        <div className="grid gap-3 md:grid-cols-2">
          <div>
            <label htmlFor={`major-${listId}`} className="mb-1 block text-sm font-medium">大类</label>
            <Input id={`major-${listId}`} list={`major-options-${listId}`} value={major} placeholder="选择已有大类或手动输入" onChange={(event) => { setMajor(event.target.value); setMinor(''); setMessage('') }} />
            <datalist id={`major-options-${listId}`}>{majorOptions.map((item) => <option key={item} value={item} />)}</datalist>
          </div>
          <div>
            <label htmlFor={`minor-${listId}`} className="mb-1 block text-sm font-medium">小类</label>
            <Input id={`minor-${listId}`} list={`minor-options-${listId}`} value={minor} placeholder="选择已有小类或手动输入" onChange={(event) => { setMinor(event.target.value); setMessage('') }} />
            <datalist id={`minor-options-${listId}`}>{minorOptions.map((item) => <option key={item} value={item} />)}</datalist>
          </div>
        </div>

        <div className="rounded-lg border">
          <div className="flex flex-wrap items-center justify-between gap-2 border-b bg-slate-50 px-3 py-2">
            <span className="text-sm text-slate-600">已选择 {selected.length} / {group.skus.length}</span>
            <div className="flex gap-2">
              <Button type="button" size="sm" variant="outline" onClick={() => setSelected(selected.length === group.skus.length ? [] : [...group.skus])}>{selected.length === group.skus.length ? '取消全选' : '选择全部'}</Button>
              <Button type="button" size="sm" disabled={!canSave || !selected.length} onClick={() => mutation.mutate(selected)}>{mutation.isPending && <Loader2 className="mr-1 h-4 w-4 animate-spin" />}保存所选 SKU</Button>
            </div>
          </div>
          <div className="max-h-72 divide-y overflow-auto">
            {group.skus.map((sku) => (
              <div key={sku} className="flex items-center gap-3 px-3 py-2">
                <input type="checkbox" className="h-4 w-4" checked={selected.includes(sku)} onChange={() => toggleSku(sku)} aria-label={`选择 SKU ${sku}`} />
                <span className="min-w-0 flex-1 break-all font-mono text-sm">{sku}</span>
                <Button type="button" size="sm" variant="outline" disabled={!canSave} onClick={() => mutation.mutate([sku])}>保存此 SKU</Button>
              </div>
            ))}
          </div>
        </div>
        {message ? <p className="text-sm text-slate-700" aria-live="polite">{message}</p> : null}
      </CardContent>
    </Card>
  )
}


export function CategoryReviewPanel() {
  const reviewsQuery = useQuery({
    queryKey: ['detail-category-reviews'],
    queryFn: getDetailCategoryReviews,
  })

  if (reviewsQuery.isLoading) {
    return <div className="flex min-h-40 items-center justify-center text-sm text-slate-500"><Loader2 className="mr-2 h-4 w-4 animate-spin" />正在整理任务链分类…</div>
  }
  if (reviewsQuery.isError) {
    return <p role="alert" className="rounded-lg border border-red-200 bg-red-50 p-4 text-sm text-red-800">无法读取待处理分类。</p>
  }
  if (!reviewsQuery.data?.items.length) {
    return <div className="flex min-h-48 flex-col items-center justify-center rounded-lg border border-dashed bg-white text-center"><CheckCircle2 className="mb-3 h-8 w-8 text-green-600" /><p className="font-medium">没有待处理的分类冲突</p><p className="mt-1 text-sm text-slate-500">唯一分类的任务链已自动归类。</p></div>
  }
  return (
    <div className="space-y-4">
      <div className="rounded-lg border bg-white p-4 text-sm text-slate-600">共 {reviewsQuery.data.pending_tasks} 个任务链、{reviewsQuery.data.pending_skus} 个 SKU 待处理。默认不选择任何 SKU，保存操作只影响你明确选择的项目。</div>
      {reviewsQuery.data.items.map((group) => <ReviewGroupCard key={group.root_task_id} group={group} />)}
    </div>
  )
}
