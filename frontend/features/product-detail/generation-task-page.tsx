'use client'

import Link from 'next/link'
import { useParams } from 'next/navigation'
import { useMutation, useQuery } from '@tanstack/react-query'
import { ArrowLeft, Download, Loader2, RefreshCw } from 'lucide-react'
import { useEffect, useState } from 'react'

import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { approveProductDetailVisualReview, getApiBase, getProductDetailTaskImages, getProductDetailVisualReview, getTask, productDetailVisualFileUrl, retryTask } from '@/lib/api'

export default function ProductDetailTaskPage() {
  const { taskId } = useParams<{ taskId: string }>()
  const taskQuery = useQuery({ queryKey: ['task', taskId], queryFn: () => getTask(taskId), refetchInterval: query => ['pending', 'running'].includes(query.state.data?.status || '') ? 1500 : false })
  const imagesQuery = useQuery({ queryKey: ['product-detail-images', taskId, taskQuery.data?.status], queryFn: () => getProductDetailTaskImages(taskId), enabled: Boolean(taskQuery.data && !['pending'].includes(taskQuery.data.status)), refetchInterval: taskQuery.data?.status === 'running' ? 2000 : false })
  const retryMutation = useMutation({ mutationFn: () => retryTask(taskId), onSuccess: () => taskQuery.refetch() })
  const reviewQuery = useQuery({ queryKey: ['product-detail-visual-review', taskId], queryFn: () => getProductDetailVisualReview(taskId), enabled: taskQuery.data?.status === 'awaiting_review', retry: false })
  const [kept, setKept] = useState<Set<string>>(new Set())
  const [fieldPaths, setFieldPaths] = useState<Record<string, string>>({})
  useEffect(() => {
    if (!reviewQuery.data || kept.size) return
    setKept(new Set(reviewQuery.data.items.flatMap(item => item.crops.map(crop => `${item.sku}\n${crop.crop_path}`))))
  }, [reviewQuery.data])
  useEffect(() => {
    if (!reviewQuery.data || Object.keys(fieldPaths).length) return
    setFieldPaths(Object.fromEntries(reviewQuery.data.items.flatMap(item => item.crops.map(crop => [
      `${item.sku}\n${crop.crop_path}`, crop.field_path,
    ]))))
  }, [reviewQuery.data])
  const approveMutation = useMutation({
    mutationFn: () => approveProductDetailVisualReview(taskId, (reviewQuery.data?.items || []).flatMap(item => item.crops.map(crop => { const key = `${item.sku}\n${crop.crop_path}`; return {
      sku: item.sku, crop_path: crop.crop_path, action: kept.has(key) ? 'keep' as const : 'exclude' as const, field_path: fieldPaths[key] ?? crop.field_path,
    } }))),
    onSuccess: async () => { await taskQuery.refetch(); await reviewQuery.refetch() },
  })
  const task = taskQuery.data
  const unresolvedKept = (reviewQuery.data?.items || []).some(item => item.crops.some(crop => { const key = `${item.sku}\n${crop.crop_path}`; return kept.has(key) && !(fieldPaths[key] ?? crop.field_path).trim() }))
  return <main className="min-h-dvh bg-slate-50 p-4 lg:p-8"><div className="mx-auto max-w-6xl space-y-4">
    <div className="flex items-center justify-between"><div className="flex items-center gap-3"><Button asChild variant="ghost" size="icon"><Link href="/product-detail-generator"><ArrowLeft className="h-4 w-4" /></Link></Button><div><h1 className="text-xl font-bold">{task?.name || '参数图生成任务'}</h1><p className="text-sm text-slate-500">{task?.status || '加载中'}</p></div></div>{task?.status === 'completed' ? <Button asChild><a href={`${getApiBase()}/api/product-detail/tasks/${taskId}/archive`}><Download className="mr-2 h-4 w-4" />下载全部 ZIP</a></Button> : task?.status === 'failed' ? <Button onClick={() => retryMutation.mutate()} disabled={retryMutation.isPending}><RefreshCw className="mr-2 h-4 w-4" />重试失败任务</Button> : null}</div>
    <Card><CardHeader><CardTitle>执行进度</CardTitle><CardDescription>任务使用创建时冻结的飞书记录、映射、排序和模板版本。</CardDescription></CardHeader><CardContent className="space-y-3">{task?.steps.map(step => <div key={step.step} className="rounded border bg-white p-3"><div className="flex justify-between text-sm"><span className="font-medium">{step.step}</span><span>{step.status} · {Math.round(step.progress)}%</span></div>{step.error ? <pre className="mt-2 whitespace-pre-wrap text-xs text-red-700">{step.error}</pre> : null}</div>)}{taskQuery.isLoading ? <Loader2 className="h-5 w-5 animate-spin" /> : null}</CardContent></Card>
    {reviewQuery.data?.phase === 'review_pilot' ? <Card><CardHeader><CardTitle>试跑裁图人工门禁</CardTitle><CardDescription>当前飞书写入数：{reviewQuery.data.feishu_write_count}。取消勾选可排除非参数图；映射冲突时填写附件字段，确认后才创建字段并上传。</CardDescription></CardHeader><CardContent className="space-y-5">{reviewQuery.data.items.map(item => <section key={item.sku} className="space-y-3 rounded-lg border bg-white p-3"><div className="flex items-center justify-between"><strong>SKU {item.sku}</strong><a className="text-sm text-blue-700 underline" href={productDetailVisualFileUrl(taskId, item.annotated_path)} target="_blank">查看完整标注长图</a></div>{item.detection_message || !item.crops.length ? <p role="status" className="rounded border border-amber-300 bg-amber-50 p-2 text-sm text-amber-800">待人工确认：{item.detection_message || '未生成裁图，请核对原图是否包含图片。'}</p> : null}<div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">{item.crops.map(crop => { const key = `${item.sku}\n${crop.crop_path}`; return <div key={key} className="overflow-hidden rounded border"><img src={productDetailVisualFileUrl(taskId, crop.crop_path)} alt={crop.field_path || '待确认裁图'} className="max-h-80 w-full object-contain" /><div className="space-y-2 border-t p-2 text-xs"><label className="flex gap-2"><input type="checkbox" checked={kept.has(key)} onChange={event => setKept(current => { const next = new Set(current); event.target.checked ? next.add(key) : next.delete(key); return next })} /><span><b>{crop.field_path || '待人工指定附件字段'}</b><br />模型置信度 {crop.score.toFixed(3)} · {crop.start_text} → {crop.stop_text || '图片底部'}</span></label>{item.field_options?.length ? <label className="block space-y-1"><span>图片放置位置（当前字段）</span><select aria-label={`SKU ${item.sku} 图片 ${crop.start_text} 放置位置`} className="w-full rounded border px-2 py-1" value={fieldPaths[key] || ''} onChange={event => setFieldPaths(current => ({ ...current, [key]: event.target.value }))}><option value="">请选择所属一级、二级或参数名</option>{item.field_options.map(path => <option key={path} value={path}>{path}</option>)}</select></label> : crop.mapping_status === 'unresolved' ? <div className="space-y-1"><p className="text-amber-700">原映射无法唯一确定，请填写图片所属的一级、二级或参数路径。</p><input className="w-full rounded border px-2 py-1" value={fieldPaths[key] || ''} onChange={event => setFieldPaths(current => ({ ...current, [key]: event.target.value }))} placeholder={crop.mapping_candidates.join(' / ') || '一级 / 一级.二级 / 一级.二级.参数名'} /></div> : null}</div></div>})}</div></section>)}<Button onClick={() => approveMutation.mutate()} disabled={approveMutation.isPending || kept.size === 0 || unresolvedKept}>{approveMutation.isPending ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : null}确认保留并写入飞书</Button>{unresolvedKept ? <p className="text-sm text-amber-700">保留的冲突裁图必须先填写附件字段。</p> : null}{approveMutation.error ? <p className="text-sm text-red-700">{String(approveMutation.error)}</p> : null}</CardContent></Card> : null}
    <Card><CardHeader><CardTitle>已生成图片</CardTitle><CardDescription>任务全部成功后才会发布整批压缩包。</CardDescription></CardHeader><CardContent className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">{imagesQuery.data?.items.map(filename => <a key={filename} className="overflow-hidden rounded-lg border bg-white" href={`${getApiBase()}/api/product-detail/tasks/${taskId}/images/${encodeURIComponent(filename)}`} target="_blank"><img src={`${getApiBase()}/api/product-detail/tasks/${taskId}/images/${encodeURIComponent(filename)}`} alt={filename} className="max-h-80 w-full object-contain" /><p className="truncate border-t p-2 text-xs">{filename}</p></a>)}</CardContent></Card>
  </div></main>
}
