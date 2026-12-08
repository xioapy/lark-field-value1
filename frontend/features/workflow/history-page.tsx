'use client'

import { useRef, useState } from 'react'
import { useRouter } from 'next/navigation'
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import { ArrowLeft, Search, Trash2, Eye, Download, RefreshCw, Upload, Loader2, AlertTriangle, Tags } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import { downloadGlobalMappings, getApiBase, getGlobalMappingSummary, getTaskList, deleteTask, previewGlobalMappingReplacement, replaceGlobalMappings, GlobalMappingPreview, Task, DetailCategoryImportPreview, DetailCategoryWorkbookInspection, getDetailCategoryImportStatus, inspectDetailCategoryWorkbook, previewDetailCategoryImport, replaceDetailCategoryImport } from '@/lib/api'
import { formatDate } from '@/lib/utils'

export default function HistoryPage() {
  const router = useRouter()
  const queryClient = useQueryClient()

  // 筛选状态
  const [status, setStatus] = useState<string>('all')
  const [search, setSearch] = useState('')
  const [dateFrom, setDateFrom] = useState('')
  const [dateTo, setDateTo] = useState('')
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useState(10)
  const [globalMessage, setGlobalMessage] = useState('')
  const [globalError, setGlobalError] = useState('')
  const [replacement, setReplacement] = useState<{ file: File; preview: GlobalMappingPreview } | null>(null)
  const globalFileInputRef = useRef<HTMLInputElement>(null)
  const categoryFileInputRef = useRef<HTMLInputElement>(null)
  const [categoryWorkbook, setCategoryWorkbook] = useState<{ file: File; inspection: DetailCategoryWorkbookInspection } | null>(null)
  const [categoryPreview, setCategoryPreview] = useState<DetailCategoryImportPreview | null>(null)
  const [categorySheet, setCategorySheet] = useState('')
  const [majorColumn, setMajorColumn] = useState('')
  const [minorColumn, setMinorColumn] = useState('')
  const [skuColumn, setSkuColumn] = useState('')
  const [categoryMessage, setCategoryMessage] = useState('')
  const [categoryError, setCategoryError] = useState('')
  const [overwriteManualCategories, setOverwriteManualCategories] = useState(false)

  // 加载任务列表
  const { data, isLoading, refetch } = useQuery({
    queryKey: ['tasks', page, pageSize, status, search, dateFrom, dateTo],
    queryFn: () =>
      getTaskList({
        page,
        page_size: pageSize,
        status: status === 'all' ? undefined : status,
        search: search.trim() || undefined,
        date_from: dateFrom ? `${dateFrom}T00:00:00` : undefined,
        date_to: dateTo ? `${dateTo}T23:59:59.999` : undefined,
      }),
  })

  const { data: globalSummary, refetch: refetchGlobalSummary } = useQuery({
    queryKey: ['global-mapping-summary'],
    queryFn: getGlobalMappingSummary,
  })
  const { data: categoryStatus, refetch: refetchCategoryStatus } = useQuery({
    queryKey: ['detail-category-import-status'],
    queryFn: getDetailCategoryImportStatus,
  })

  const previewGlobalMutation = useMutation({
    mutationFn: (file: File) => previewGlobalMappingReplacement(file),
    onSuccess: (preview, file) => {
      setGlobalError('')
      setGlobalMessage('')
      setReplacement({ file, preview })
    },
    onError: (error: any) => {
      setReplacement(null)
      setGlobalError(error.response?.data?.detail || '全局映射文件预检失败')
    },
  })

  const replaceGlobalMutation = useMutation({
    mutationFn: () => replaceGlobalMappings(replacement!.file, replacement!.preview),
    onSuccess: (result) => {
      setReplacement(null)
      setGlobalError('')
      setGlobalMessage(
        `全局规则已覆盖：新增 ${result.created}、更新 ${result.updated}、删除 ${result.deleted}、冲突 ${result.conflicted}。`,
      )
      refetchGlobalSummary()
    },
    onError: (error: any) => setGlobalError(
      error.response?.data?.detail || '全局映射覆盖失败，请重新预检',
    ),
  })

  const inspectCategoryMutation = useMutation({
    mutationFn: inspectDetailCategoryWorkbook,
    onSuccess: (inspection, file) => {
      const firstSheet = inspection.sheets[0]
      setCategoryWorkbook({ file, inspection })
      setCategoryPreview(null)
      setCategorySheet(firstSheet?.name || '')
      setMajorColumn(firstSheet?.headers.find((item) => item.includes('大类')) || '')
      setMinorColumn(firstSheet?.headers.find((item) => item.includes('小类')) || '')
      setSkuColumn(firstSheet?.headers.find((item) => /^(SKU|商品编号)$/i.test(item)) || '')
      setCategoryError('')
      setCategoryMessage('')
      setOverwriteManualCategories(false)
    },
    onError: (error: any) => setCategoryError(error.response?.data?.detail || '无法读取分类 Excel'),
  })
  const previewCategoryMutation = useMutation({
    mutationFn: () => previewDetailCategoryImport(categoryWorkbook!.file, {
      sheet_name: categorySheet,
      major_column: majorColumn,
      minor_column: minorColumn,
      sku_column: skuColumn,
    }),
    onSuccess: (preview) => {
      setCategoryPreview(preview)
      setCategoryError(preview.valid ? '' : (preview.errors[0] || '分类数据预检失败'))
    },
    onError: (error: any) => setCategoryError(error.response?.data?.detail || '分类数据预检失败'),
  })
  const replaceCategoryMutation = useMutation({
    mutationFn: () => replaceDetailCategoryImport(categoryWorkbook!.file, {
      sheet_name: categorySheet,
      major_column: majorColumn,
      minor_column: minorColumn,
      sku_column: skuColumn,
    }, categoryPreview!, overwriteManualCategories),
    onSuccess: (result) => {
      setCategoryWorkbook(null)
      setCategoryPreview(null)
      setCategoryError('')
      setOverwriteManualCategories(false)
      setCategoryMessage(`SKU 分类 V${result.version} 已生效，共覆盖 ${result.row_count} 个 SKU。`)
      refetchCategoryStatus()
      queryClient.invalidateQueries({ queryKey: ['detail-categories'] })
    },
    onError: (error: any) => setCategoryError(error.response?.data?.detail || '分类替换失败，请重新预检'),
  })

  // 删除任务
  const deleteMutation = useMutation({
    mutationFn: deleteTask,
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['tasks'] })
    },
  })

  const handleDelete = (taskId: string) => {
    if (confirm('确定要删除这个任务吗？')) {
      deleteMutation.mutate(taskId)
    }
  }

  const filteredTasks = data?.items || []

  const getStatusBadge = (task: Task) => {
    const status = task.status
    if (task.task_type === 'product_detail_generation' && status === 'awaiting_review') {
      return <span className="rounded bg-amber-100 px-2 py-0.5 text-xs text-amber-900">编辑中</span>
    }
    if (status === 'completed' && task.fill_summary?.has_warnings) {
      return <span className="rounded bg-amber-100 px-2 py-0.5 text-xs text-amber-800">完成有警告</span>
    }
    const styles: Record<string, string> = {
      pending: 'bg-gray-100 text-gray-700',
      running: 'bg-blue-100 text-blue-700',
      awaiting_review: 'bg-amber-100 text-amber-900',
      completed: 'bg-green-100 text-green-700',
      failed: 'bg-red-100 text-red-700',
      cancelled: 'bg-amber-100 text-amber-700',
    }
    const labels: Record<string, string> = {
      pending: '等待中',
      running: '执行中',
      awaiting_review: '待审核',
      completed: '已完成',
      failed: '失败',
      cancelled: '已取消',
    }
    return (
      <span className={`px-2 py-0.5 rounded text-xs ${styles[status] || styles.pending}`}>
        {labels[status] || status}
      </span>
    )
  }

  return (
    <div className="min-h-screen bg-gradient-to-b from-slate-50 to-white">
      {/* 顶部导航 */}
      <header className="border-b bg-white/80 backdrop-blur-sm sticky top-0 z-50">
        <div className="container mx-auto px-4 py-4 flex items-center gap-4">
          <Button variant="ghost" size="sm" onClick={() => router.push('/')}>
            <ArrowLeft className="h-4 w-4 mr-2" />
            返回首页
          </Button>
          <h1 className="text-lg font-medium">历史任务</h1>
        </div>
      </header>

      {/* 主内容 */}
      <main className="container mx-auto px-4 py-8">
        <div className="max-w-4xl mx-auto">
          <Card className="mb-6">
            <CardHeader>
              <CardTitle className="flex flex-wrap items-center gap-2">
                全局字段映射
                {globalSummary && (
                  <span className="text-sm font-normal text-muted-foreground">
                    版本 {globalSummary.version}
                  </span>
                )}
              </CardTitle>
              <CardDescription>
                支持一级、一级.二级和完整路径前缀替换；完整路径优先。全局上传会把 Excel 作为完整快照，文件中缺失的当前规则将被删除；删除记录仍保留在变更历史中。
              </CardDescription>
            </CardHeader>
            <CardContent className="space-y-4">
              <div className="grid grid-cols-3 gap-3">
                {[
                  ['启用', globalSummary?.enabled ?? 0, 'text-green-700'],
                  ['停用', globalSummary?.disabled ?? 0, 'text-slate-700'],
                  ['冲突', globalSummary?.conflict ?? 0, 'text-amber-700'],
                ].map(([label, value, className]) => (
                  <div key={String(label)} className="rounded-lg border bg-slate-50 p-3 text-center">
                    <p className={`text-2xl font-semibold tabular-nums ${className}`}>{value}</p>
                    <p className="mt-1 text-xs text-muted-foreground">{label}</p>
                  </div>
                ))}
              </div>
              {(globalSummary?.conflict ?? 0) > 0 && (
                <div className="flex items-start gap-2 rounded-lg border border-amber-200 bg-amber-50 p-3 text-sm text-amber-900" role="status">
                  <AlertTriangle className="mt-0.5 h-4 w-4 flex-none" aria-hidden="true" />
                  <p>存在冲突规则，它们不会参与填写匹配。请下载 Excel，按“状态”筛选后人工处理。</p>
                </div>
              )}
              <p className="rounded-lg border bg-slate-50 px-3 py-2 text-sm text-muted-foreground">
                示例：<span className="font-medium text-foreground">A.B → X.Y</span> 会将
                <span className="font-medium text-foreground"> A.B.C </span>匹配为
                <span className="font-medium text-foreground"> X.Y.C</span>；Excel 中的“映射层级”列会自动生成，可直接筛选。
              </p>
              <input
                ref={globalFileInputRef}
                type="file"
                accept=".xlsx"
                className="hidden"
                aria-label="上传完整全局映射 Excel"
                onChange={(event) => {
                  const file = event.target.files?.[0]
                  event.target.value = ''
                  if (file) {
                    setReplacement(null)
                    setGlobalError('')
                    setGlobalMessage('')
                    previewGlobalMutation.mutate(file)
                  }
                }}
              />
              <div className="flex flex-col gap-3 sm:flex-row">
                <Button variant="outline" className="min-h-11 flex-1" onClick={() => downloadGlobalMappings()}>
                  <Download className="mr-2 h-4 w-4" aria-hidden="true" />下载全局映射 Excel
                </Button>
                <Button
                  className="min-h-11 flex-1"
                  disabled={previewGlobalMutation.isPending || replaceGlobalMutation.isPending}
                  onClick={() => globalFileInputRef.current?.click()}
                >
                  {previewGlobalMutation.isPending ? (
                    <Loader2 className="mr-2 h-4 w-4 animate-spin" aria-hidden="true" />
                  ) : (
                    <Upload className="mr-2 h-4 w-4" aria-hidden="true" />
                  )}
                  {previewGlobalMutation.isPending ? '正在预检…' : '上传完整快照'}
                </Button>
              </div>
              {replacement && (
                <div className="space-y-3 rounded-lg border border-amber-300 bg-amber-50 p-4">
                  <div>
                    <p className="font-medium text-amber-950">确认覆盖全局规则</p>
                    <p className="mt-1 text-sm text-amber-900">
                      文件：{replacement.file.name}；新增 {replacement.preview.created}、更新 {replacement.preview.updated}、
                      删除 {replacement.preview.deleted}、停用 {replacement.preview.disabled}、冲突 {replacement.preview.conflicted}。
                    </p>
                  </div>
                  <div className="flex flex-col gap-2 sm:flex-row">
                    <Button
                      className="min-h-11 flex-1"
                      disabled={replaceGlobalMutation.isPending}
                      onClick={() => replaceGlobalMutation.mutate()}
                    >
                      {replaceGlobalMutation.isPending && <Loader2 className="mr-2 h-4 w-4 animate-spin" aria-hidden="true" />}
                      确认覆盖
                    </Button>
                    <Button
                      variant="outline"
                      className="min-h-11 flex-1 bg-white"
                      disabled={replaceGlobalMutation.isPending}
                      onClick={() => setReplacement(null)}
                    >
                      取消
                    </Button>
                  </div>
                </div>
              )}
              {globalMessage && <p className="text-sm text-green-700" aria-live="polite">{globalMessage}</p>}
              {globalError && <p className="text-sm text-destructive" role="alert">{globalError}</p>}
            </CardContent>
          </Card>

          <Card className="mb-6">
            <CardHeader>
              <CardTitle className="flex flex-wrap items-center gap-2"><Tags className="h-5 w-5 text-blue-600" />SKU 分类配置{categoryStatus ? <span className="text-sm font-normal text-muted-foreground">V{categoryStatus.version} · {categoryStatus.row_count} 个 SKU</span> : null}</CardTitle>
              <CardDescription>上传 Excel 并指定大类、小类、SKU 列。确认后会原子替换当前全部分类；SKU 参数目录不会被删除。</CardDescription>
            </CardHeader>
            <CardContent className="space-y-4">
              {categoryStatus?.version ? <p className="rounded-lg border bg-slate-50 px-3 py-2 text-sm text-slate-600">当前文件：{categoryStatus.source_file} · 工作表：{categoryStatus.sheet_name} · 更新于 {categoryStatus.updated_at ? formatDate(categoryStatus.updated_at) : '未知'}</p> : <p className="rounded-lg border border-dashed px-3 py-4 text-sm text-slate-500">尚未导入分类 Excel。未分类 SKU 仍可在详情页字段查询中直接搜索。</p>}
              <input ref={categoryFileInputRef} type="file" accept=".xlsx" className="hidden" aria-label="上传 SKU 分类 Excel" onChange={(event) => { const file = event.target.files?.[0]; event.target.value = ''; if (file) inspectCategoryMutation.mutate(file) }} />
              <Button variant="outline" className="min-h-11 w-full" disabled={inspectCategoryMutation.isPending || replaceCategoryMutation.isPending} onClick={() => categoryFileInputRef.current?.click()}>{inspectCategoryMutation.isPending ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <Upload className="mr-2 h-4 w-4" />}{inspectCategoryMutation.isPending ? '正在读取…' : '选择分类 Excel'}</Button>
              {categoryWorkbook ? <div className="space-y-4 rounded-lg border bg-slate-50 p-4">
                <p className="text-sm font-medium">文件：{categoryWorkbook.file.name}</p>
                <div className="grid gap-3 md:grid-cols-4">
                  <Select value={categorySheet} onValueChange={(value) => { setCategorySheet(value); setMajorColumn(''); setMinorColumn(''); setSkuColumn(''); setCategoryPreview(null) }}><SelectTrigger aria-label="分类工作表"><SelectValue placeholder="选择工作表" /></SelectTrigger><SelectContent>{categoryWorkbook.inspection.sheets.map((sheet) => <SelectItem key={sheet.name} value={sheet.name}>{sheet.name}</SelectItem>)}</SelectContent></Select>
                  {(['大类列', '小类列', 'SKU 列'] as const).map((label, index) => { const values = [majorColumn, minorColumn, skuColumn]; const setters = [setMajorColumn, setMinorColumn, setSkuColumn]; const headers = categoryWorkbook.inspection.sheets.find((sheet) => sheet.name === categorySheet)?.headers.filter(Boolean) || []; return <Select key={label} value={values[index]} onValueChange={(value) => { setters[index](value); setCategoryPreview(null) }}><SelectTrigger aria-label={label}><SelectValue placeholder={label} /></SelectTrigger><SelectContent>{headers.map((header) => <SelectItem key={header} value={header}>{header}</SelectItem>)}</SelectContent></Select> })}
                </div>
                <Button className="min-h-11 w-full" disabled={!categorySheet || !majorColumn || !minorColumn || !skuColumn || previewCategoryMutation.isPending || replaceCategoryMutation.isPending} onClick={() => previewCategoryMutation.mutate()}>{previewCategoryMutation.isPending && <Loader2 className="mr-2 h-4 w-4 animate-spin" />}预览全量替换</Button>
              </div> : null}
              {categoryPreview ? <div className={`space-y-3 rounded-lg border p-4 ${categoryPreview.valid ? 'border-amber-300 bg-amber-50' : 'border-red-200 bg-red-50'}`}><p className="font-medium">预检结果：{categoryPreview.row_count} 个 SKU、{categoryPreview.major_count} 个大类、{categoryPreview.minor_count} 个小类，去重 {categoryPreview.duplicate_count} 行。</p>{categoryPreview.unclassified_sku_count ? <p className="text-sm text-slate-700">{categoryPreview.unclassified_sku_count} 个 SKU 缺少大类或小类，保留为未分类状态，可在详情字段查询中人工处理。</p> : null}{categoryPreview.skipped_without_sku_count ? <p className="text-sm text-slate-700">{categoryPreview.skipped_without_sku_count} 行 SKU 为空，已忽略该行的大类和小类。</p> : null}{categoryPreview.errors.length ? <ul className="list-disc space-y-1 pl-5 text-sm text-red-800">{categoryPreview.errors.slice(0, 5).map((item) => <li key={item}>{item}</li>)}</ul> : null}{categoryPreview.valid ? <><label className="flex items-start gap-2 rounded-lg border border-amber-300 bg-white p-3 text-sm"><input type="checkbox" className="mt-0.5 h-4 w-4" checked={overwriteManualCategories} onChange={(event) => setOverwriteManualCategories(event.target.checked)} /><span><span className="font-medium">覆盖同 SKU 的人工分类</span><span className="block text-slate-600">默认关闭；开启后，本次 Excel 中出现的 SKU 将恢复使用 Excel 分类。</span></span></label><div className="flex gap-2"><Button className="min-h-11 flex-1" disabled={replaceCategoryMutation.isPending} onClick={() => replaceCategoryMutation.mutate()}>{replaceCategoryMutation.isPending && <Loader2 className="mr-2 h-4 w-4 animate-spin" />}确认全量替换</Button><Button variant="outline" className="min-h-11 bg-white" onClick={() => setCategoryPreview(null)}>取消</Button></div></> : null}</div> : null}
              {categoryMessage ? <p className="text-sm text-green-700" aria-live="polite">{categoryMessage}</p> : null}
              {categoryError ? <p className="text-sm text-destructive" role="alert">{categoryError}</p> : null}
            </CardContent>
          </Card>

          {/* 筛选栏 */}
          <Card className="mb-6">
            <CardContent className="py-4">
              <div className="grid gap-3 md:grid-cols-[minmax(0,1fr)_9rem_9rem_8rem_auto]">
                <div className="flex-1 relative">
                  <Search className="absolute left-3 top-1/2 -translate-y-1/2 h-4 w-4 text-muted-foreground" />
                  <Input
                    placeholder="搜索任务名称..."
                    value={search}
                    onChange={(e) => {
                      setSearch(e.target.value)
                      setPage(1)
                    }}
                    className="pl-9"
                  />
                </div>
                <Input
                  type="date"
                  aria-label="开始日期"
                  value={dateFrom}
                  onChange={(e) => {
                    setDateFrom(e.target.value)
                    setPage(1)
                  }}
                />
                <Input
                  type="date"
                  aria-label="结束日期"
                  value={dateTo}
                  min={dateFrom || undefined}
                  onChange={(e) => {
                    setDateTo(e.target.value)
                    setPage(1)
                  }}
                />
                <Select value={status} onValueChange={(value) => { setStatus(value); setPage(1) }}>
                  <SelectTrigger aria-label="任务状态" className="w-full">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="all">全部状态</SelectItem>
                    <SelectItem value="pending">等待中</SelectItem>
                    <SelectItem value="running">执行中</SelectItem>
                    <SelectItem value="awaiting_review">待审核</SelectItem>
                    <SelectItem value="completed">已完成</SelectItem>
                    <SelectItem value="failed">失败</SelectItem>
                    <SelectItem value="cancelled">已取消</SelectItem>
                  </SelectContent>
                </Select>
                <Button
                  variant="outline"
                  size="icon"
                  aria-label="刷新任务列表"
                  title="刷新任务列表"
                  onClick={() => refetch()}
                  className="h-10 w-10"
                >
                  <RefreshCw className="h-4 w-4" />
                </Button>
              </div>
            </CardContent>
          </Card>

          {/* 任务列表 */}
          <Card>
            <CardHeader>
              <CardTitle>
                任务列表
                {data?.total !== undefined && (
                  <span className="text-sm font-normal text-muted-foreground ml-2">
                    ({data.total} 个任务)
                  </span>
                )}
              </CardTitle>
            </CardHeader>
            <CardContent>
              {isLoading ? (
                <div className="text-center py-12 text-muted-foreground">
                  加载中...
                </div>
              ) : filteredTasks.length === 0 ? (
                <div className="text-center py-12">
                  <p className="text-muted-foreground">暂无任务</p>
                  <Button
                    variant="link"
                    onClick={() => router.push('/')}
                    className="mt-2"
                  >
                    创建第一个任务
                  </Button>
                </div>
              ) : (
                <div className="space-y-3">
                  <div className="overflow-x-auto" role="region" aria-label="历史任务列表" tabIndex={0}>
                    <div className="min-w-[760px]">
                      {/* 表头 */}
                      <div className="grid grid-cols-12 gap-4 text-sm font-medium text-muted-foreground border-b pb-2">
                        <div className="col-span-4">任务名称</div>
                        <div className="col-span-2">状态</div>
                        <div className="col-span-3">创建时间</div>
                        <div className="col-span-3">操作</div>
                      </div>

                      {/* 任务行 */}
                      {filteredTasks.map((task) => (
                        <div
                          key={task.id}
                          className="grid grid-cols-12 gap-4 items-center py-3 border-b last:border-0"
                        >
                          <div className="col-span-4 min-w-0" title={task.name}>
                            <div className="truncate font-medium">{task.name}</div>
                            <span className="mt-1 inline-block rounded bg-slate-100 px-1.5 py-0.5 text-[10px] font-medium text-slate-600">
                              {task.task_type === 'sku_field_review'
                                ? 'SKU 字段审核'
                                : task.task_type === 'additional_field_review'
                                  ? '新增参数字段审核'
                                  : task.task_type === 'fill_parameters'
                                    ? '填写参数值'
                                    : task.task_type === 'product_detail_batch'
                                      ? '批量参数图'
                                    : task.task_type === 'product_detail_generation'
                                      ? '参数图生成'
                                      : '历史提取审核'}
                            </span>
                          </div>
                          <div className="col-span-2">
                            {getStatusBadge(task)}
                          </div>
                          <div className="col-span-3 text-sm text-muted-foreground">
                            {formatDate(task.created_at)}
                          </div>
                          <div className="col-span-3 flex items-center gap-1">
                            <Button
                              variant="ghost"
                              size="sm"
                              onClick={() => router.push(task.task_type === 'product_detail_batch'
                                ? `/product-detail-generator/batch/${task.id}`
                                : task.task_type === 'product_detail_generation'
                                ? task.status === 'completed' || task.status === 'running' || task.status === 'failed'
                                  ? `/product-detail-generator/tasks/${task.id}`
                                  : `/product-detail-generator?taskId=${task.id}`
                                : `/run/${task.id}`)}
                              className="min-h-10"
                            >
                              <Eye className="h-4 w-4 mr-1" />
                              查看
                            </Button>
                            {task.task_type !== 'product_detail_batch' && task.status === 'completed' && (task.review_file || task.fill_log_available || task.task_type === 'product_detail_generation') && (
                              <Button
                                variant="ghost"
                                size="sm"
                                className="min-h-10"
                                onClick={() => {
                                  if (task.task_type === 'product_detail_generation') window.open(`${getApiBase()}/api/product-detail/tasks/${task.id}/archive`, '_blank')
                                  else { const artifact = task.task_type === 'fill_parameters' ? 'fill-log' : 'review-excel'; window.open(`${getApiBase()}/api/tasks/${task.id}/${artifact}`, '_blank') }
                                }}
                              >
                                <Download className="h-4 w-4 mr-1" />
                                下载
                              </Button>
                            )}
                            <Button
                              variant="ghost"
                              size="icon"
                              aria-label={`删除任务 ${task.name}`}
                              title="删除任务"
                              onClick={() => handleDelete(task.id)}
                              className="h-10 w-10 text-destructive hover:text-destructive"
                            >
                              <Trash2 className="h-4 w-4" />
                            </Button>
                          </div>
                        </div>
                      ))}
                    </div>
                  </div>

                  {/* 分页 */}
                  {data && data.total > 0 && (
                    <div className="flex flex-col items-center justify-between gap-3 pt-4 sm:flex-row">
                      <div className="flex items-center gap-2 text-sm text-muted-foreground">
                        <span>每页</span>
                        <Select
                          value={String(pageSize)}
                          onValueChange={(value) => {
                            setPageSize(Number(value))
                            setPage(1)
                          }}
                        >
                          <SelectTrigger aria-label="每页显示条数" className="h-10 w-20">
                            <SelectValue />
                          </SelectTrigger>
                          <SelectContent>
                            <SelectItem value="10">10</SelectItem>
                            <SelectItem value="20">20</SelectItem>
                            <SelectItem value="50">50</SelectItem>
                          </SelectContent>
                        </Select>
                        <span>条</span>
                      </div>
                      <div className="flex items-center gap-2">
                        <Button
                          variant="outline"
                          size="sm"
                          disabled={page === 1}
                          onClick={() => setPage((p) => p - 1)}
                        >
                          上一页
                        </Button>
                        <span className="px-3 py-2 text-sm">
                          第 {page} / {Math.ceil(data.total / pageSize)} 页
                        </span>
                        <Button
                          variant="outline"
                          size="sm"
                          disabled={page >= Math.ceil(data.total / pageSize)}
                          onClick={() => setPage((p) => p + 1)}
                        >
                          下一页
                        </Button>
                      </div>
                    </div>
                  )}
                </div>
              )}
            </CardContent>
          </Card>
        </div>
      </main>
    </div>
  )
}
