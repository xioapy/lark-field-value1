'use client'
import Link from 'next/link'

import { useEffect, useRef, useState } from 'react'
import { useRouter, useParams } from 'next/navigation'
import { useQuery, useMutation } from '@tanstack/react-query'
import { ArrowLeft, Download, Upload, RefreshCw, Check, X, AlertCircle, AlertTriangle, Clock3, Cloud, Loader2, Ban, FolderOpen, Archive, Play, ClipboardCheck, FileImage, Network } from 'lucide-react'
import * as Dialog from '@radix-ui/react-dialog'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardHeader, CardTitle, CardDescription } from '@/components/ui/card'
import { Textarea } from '@/components/ui/textarea'
import { ProgressStream } from '@/features/workflow/progress-stream'
import { downloadExtractionMarkdown, downloadStageMarkdown, downloadTraceabilityExcel, downloadMergedMarkdown, downloadFillImport, getApiBase, getTask, getTaskResult, Task, resumeFromMarkdown, rerunBySkus, preflightRerunBySkus, SkuRerunPreflight, runTask, startSync, startColorBrowserLogin, getSyncColors, checkSyncAuth, getLarkTables, SyncResult, uploadReviewFile, uploadReviewFiles, cancelTask, retryTask, reopenMappingReviewAfterFailure, returnFieldReviewToOrder } from '@/lib/api'
import type { FillSummary } from '@/lib/api'
import { ImagePreview } from '@/features/parameter-extraction/image-preview'
import { ManualSkuRerunDialog } from '@/features/workflow/manual-sku-rerun-dialog'
import { ParameterTree } from '@/features/parameter-extraction/parameter-tree'
import { FieldVisibilitySwitch } from '@/features/field-review/field-visibility-switch'
import { OverwriteExistingValuesSwitch } from '@/features/value-fill/overwrite-existing-values-switch'
import { LarkCliAuth } from '@/features/lark-sync/lark-cli-auth'
import { reviewPathForNextAction } from '@/lib/task-navigation'
import { confirmFieldImages, getFieldImageScan, getFieldProcessedImageUrl, rescanFieldImages, setFieldImageSkuIgnored } from '@/lib/api'
import { copyText } from '@/lib/utils'

function VerifiedFieldsSummary({categoryFields}: {categoryFields: NonNullable<FillSummary['category_fields']>}) {
  return (
    <section aria-label="成功字段加入小类" className={`rounded-lg border p-3 text-sm ${categoryFields.status === 'failed' ? 'border-amber-300 bg-amber-50' : 'border-emerald-200 bg-emerald-50'}`}>
      <p className="font-medium">{categoryFields.status === 'failed' ? '填写已完成，小类字段登记待处理' : '小类字段登记完成'}</p>
      {categoryFields.status === 'failed' ? <p className="mt-1 text-xs">{categoryFields.error}</p> : (
        <>
          <p className="mt-1">本次核验{categoryFields.eligible_fields || 0}项字段，新增{categoryFields.added.length}项，保留已有{categoryFields.preserved_fields || 0}项。</p>
          {categoryFields.protected_fields ? <p className="mt-1 text-xs">另有{categoryFields.protected_fields}项受固定规则保护，未加入。</p> : null}
          <p className="mt-1 text-xs">只登记实际写入并回读成功的参数字段；补横线、跳过与失败项不加入，原小类规则保留。</p>
          {Array.from(new Map(categoryFields.added.map(row => [`${row.major}\u001f${row.minor}`, row])).values()).map(row => (
            <Button asChild size="sm" variant="link" className="px-0" key={`${row.major}/${row.minor}`}>
              <Link href={{pathname: '/field-mappings', query: {scope: 'category', major: row.major, minor: row.minor}}}>查看{row.major} / {row.minor}小类</Link>
            </Button>
          ))}
          {categoryFields.added.length ? (
            <details className="mt-2">
              <summary className="cursor-pointer">查看新增字段</summary>
              <ul className="mt-1 space-y-1 text-xs">
                {categoryFields.added.map(row => <li key={`${row.major}/${row.minor}/${row.target_path}`}>{row.major} / {row.minor}：{row.target_path}</li>)}
              </ul>
            </details>
          ) : null}
        </>
      )}
    </section>
  )
}

export default function RunPage() {
  const router = useRouter()
  const params = useParams()
  const taskId = params.taskId as string

  const [isCompleted, setIsCompleted] = useState(false)
  const [completedData, setCompletedData] = useState<any>(null)
  const [isError, setIsError] = useState(false)
  const [isCancelled, setIsCancelled] = useState(false)
  const [errorMessage, setErrorMessage] = useState('')
  const [syncResult, setSyncResult] = useState<SyncResult | null>(null)
  const [isSyncRunning, setIsSyncRunning] = useState(false)
  const [browserLoginMessage, setBrowserLoginMessage] = useState('')
  const [selectedColor, setSelectedColor] = useState('basetoken-table-bg-purple-02')
  const [waitForFieldVisibility, setWaitForFieldVisibility] = useState(false)
  const [overwriteExistingValues, setOverwriteExistingValues] = useState(true)
  const [showUploadReview, setShowUploadReview] = useState(false)
  const [reviewedArtifact, setReviewedArtifact] = useState<{
    kind: 'file' | 'directory'
    files: File[]
    label: string
  } | null>(null)
  const [reviewUploadError, setReviewUploadError] = useState('')
  const [mappingUploadMessage, setMappingUploadMessage] = useState('')
  const [markdownDownloadError, setMarkdownDownloadError] = useState('')
  const [stageDownloadError, setStageDownloadError] = useState('')
  const [skuRerunOpen, setSkuRerunOpen] = useState(false)
  const [manualSkuRerunOpen, setManualSkuRerunOpen] = useState(false)
  const [skuRerunInput, setSkuRerunInput] = useState('')
  const [skuRerunError, setSkuRerunError] = useState('')
  const [skuRerunPreview, setSkuRerunPreview] = useState<SkuRerunPreflight | null>(null)
  const [startTaskError, setStartTaskError] = useState('')
  const [fieldReviewReturnError, setFieldReviewReturnError] = useState('')
  const [fieldReviewReturnConfirmOpen, setFieldReviewReturnConfirmOpen] = useState(false)
  const reviewDirectoryInputRef = useRef<HTMLInputElement>(null)
  const [scanMessage, setScanMessage] = useState('')
  const [fieldManualOpen, setFieldManualOpen] = useState(false)
  const [pendingManualSku, setPendingManualSku] = useState('')

  // 检查同步认证状态
  const { data: authStatus, refetch: refetchAuthStatus } = useQuery({
    queryKey: ['sync-auth'],
    queryFn: checkSyncAuth,
    retry: false,
  })

  // 定时刷新任务状态
  const { data: task, refetch } = useQuery({
    queryKey: ['task', taskId],
    queryFn: () => getTask(taskId),
    refetchInterval: (query) => {
      const task = query.state.data as Task | undefined
      if (task?.status === 'completed' || task?.status === 'awaiting_review' || task?.status === 'failed' || task?.status === 'cancelled') {
        return false
      }
      return 3000
    },
  })

  const scanWaiting = task?.task_type === 'sku_field_review' && task.status === 'awaiting_review'
    && task.steps.some((step) => step.step === 'image_process' && step.status === 'awaiting_review')
  const scanQuery = useQuery({
    queryKey: ['field-image-scan', taskId],
    queryFn: () => getFieldImageScan(taskId),
    enabled: task?.task_type === 'sku_field_review',
    refetchInterval: task?.status === 'running' || scanWaiting ? 3000 : false,
  })
  const rescanMutation = useMutation({
    mutationFn: (mode: 'missing' | 'all') => rescanFieldImages(taskId, mode),
    onSuccess: async () => { setScanMessage(''); await refetch() },
    onError: (error: any) => setScanMessage(error.response?.data?.detail || '重新扫描失败'),
  })
  const confirmImagesMutation = useMutation({
    mutationFn: () => confirmFieldImages(taskId),
    onSuccess: async () => { setScanMessage(''); await refetch() },
    onError: (error: any) => setScanMessage(error.response?.data?.detail || '确认参数图失败'),
  })
  const ignoreImageSkuMutation = useMutation({
    mutationFn: ({ sku, ignored }: { sku: string; ignored: boolean }) => setFieldImageSkuIgnored(taskId, sku, ignored),
    onSuccess: async (_, variables) => {
      setScanMessage(variables.ignored ? `已忽略 SKU ${variables.sku}` : `已恢复 SKU ${variables.sku}`)
      await scanQuery.refetch()
    },
    onError: (error: any) => setScanMessage(error.response?.data?.detail || '更新 SKU 忽略状态失败'),
  })
  const copyMissingSkus = async () => {
    try {
      if (!scanQuery.data) throw new Error('未命中列表尚未加载，请稍后重试')
      const skus = Array.from(new Set([...scanQuery.data.missing_skus, ...scanQuery.data.unavailable_skus]))
      await copyText(skus.join('\n'))
      setScanMessage(`已复制 ${skus.length} 个 SKU`)
    } catch (error: any) { setScanMessage(error.message || '复制失败') }
  }

  const { data: taskResult } = useQuery({
    queryKey: ['task-result', taskId],
    queryFn: async () => {
      try {
        return await getTaskResult(taskId)
      } catch (error: any) {
        if (error.response?.status === 404 && task?.status === 'running') return undefined
        throw error
      }
    },
    enabled: task?.status === 'completed' || task?.status === 'awaiting_review' || ((task?.pipeline_version ?? 1) >= 2 && task?.status === 'running'),
    retry: false,
    refetchInterval: task?.status === 'running' ? 3000 : false,
  })

  const parameterCount =
    completedData?.total_params ?? taskResult?.parameters?.length ?? 0
  const isBatchReview = taskResult?.review_artifact_type === 'zip'
  const isFillTask = task?.task_type === 'fill_parameters'
  const isFieldWorkflow = Boolean(
    task && (
      task.task_type === 'sku_field_review'
      || task.task_type === 'additional_field_review'
      || (task.task_type === 'fill_parameters' && Boolean(task.import_file_available || task.source_task_id))
    )
  )
  const isFillPreparing = Boolean(
    isFillTask
    && task?.status === 'running'
    && !task.steps?.some((step) => step.step === 'fill_values' && ['running', 'completed'].includes(step.status)),
  )
  const canReopenMapping = Boolean(
    task?.status === 'failed'
    && task.mapping_review?.status === 'completed'
    && (
      (task.task_type === 'sku_field_review' && !task.order_review)
      || (task.task_type === 'fill_parameters' && task.steps.some((step) => step.step === 'prepare_fields' && step.status === 'failed'))
    ),
  )
  const fillSummary = completedData?.fill_summary ?? task?.fill_summary ?? taskResult?.fill_summary
  const categoryFields = (fillSummary as FillSummary | undefined)?.category_fields
  const skuRerunValues = Array.from(new Set(
    skuRerunInput.split(/[\s,，]+/).map((value) => value.trim()).filter(Boolean),
  ))

  useEffect(() => {
    if (isBatchReview) setShowUploadReview(true)
  }, [isBatchReview])

  // 同步 mutation
  const syncMutation = useMutation({
    mutationFn: async () => {
      setIsSyncRunning(true)
      setSyncResult(null)
      setMappingUploadMessage('')
      let uploadResult
      if (reviewedArtifact?.kind === 'directory') {
        uploadResult = await uploadReviewFiles(taskId, reviewedArtifact.files)
      } else if (reviewedArtifact?.files[0]) {
        uploadResult = await uploadReviewFile(taskId, reviewedArtifact.files[0])
      }
      if (uploadResult) setMappingUploadMessage('审核表已上传并校验')
      await startSync(taskId, {
        color_token: selectedColor,
        wait_for_field_visibility: waitForFieldVisibility,
        overwrite_existing_values: overwriteExistingValues,
      })
    },
    onSuccess: () => undefined,
    onError: (error: any) => {
      setIsSyncRunning(false)
      setSyncResult({
        success: false,
        message: error.response?.data?.detail || '同步失败',
        total: 0,
        categories: {},
        errors: [],
      })
    },
  })

  const { data: syncColors } = useQuery({
    queryKey: ['sync-colors'],
    queryFn: getSyncColors,
  })

  const browserLoginMutation = useMutation({
    mutationFn: () => startColorBrowserLogin(taskId),
    onSuccess: (result) => {
      setBrowserLoginMessage(result.message)
      window.setTimeout(() => refetchAuthStatus(), 1500)
    },
    onError: (error: any) => {
      setBrowserLoginMessage(error.response?.data?.detail || '无法打开填色浏览器登录窗口')
    },
  })

  const cancelMutation = useMutation({
    mutationFn: () => cancelTask(taskId),
    onSuccess: () => {
      setIsCancelled(true)
      refetch()
    },
    onError: (error: any) => {
      setIsError(true)
      setErrorMessage(error.response?.data?.detail || '取消任务失败，请重试')
      refetch()
    },
  })

  const retryMutation = useMutation({
    mutationFn: () => retryTask(taskId),
    onSuccess: () => {
      setIsError(false)
      setErrorMessage('')
      refetch()
    },
    onError: (error: any) => {
      setErrorMessage(error.response?.data?.detail || '重新发送任务失败，请稍后重试')
    },
  })

  const reopenMappingMutation = useMutation({
    mutationFn: () => reopenMappingReviewAfterFailure(taskId),
    onSuccess: () => router.push(`/run/${taskId}/mapping-review`),
    onError: (error: any) => setErrorMessage(error.response?.data?.detail || '返回映射审核失败，请稍后重试'),
  })

  const returnFieldReviewMutation = useMutation({
    mutationFn: () => returnFieldReviewToOrder(taskId),
    onSuccess: async () => {
      setFieldReviewReturnError('')
      setFieldReviewReturnConfirmOpen(false)
      await refetch()
      router.replace(`/run/${taskId}/order-review`)
    },
    onError: (error: any) => setFieldReviewReturnError(error.response?.data?.detail || String(error)),
  })

  const startPendingTaskMutation = useMutation({
    mutationFn: () => runTask(taskId),
    onSuccess: () => {
      setStartTaskError('')
      refetch()
    },
    onError: (error: any) => {
      setStartTaskError(error.response?.data?.detail || '启动任务失败，请稍后重试')
    },
  })

  const resumeMarkdownMutation = useMutation({
    mutationFn: async () => {
      const childTask = await resumeFromMarkdown(taskId)
      await runTask(childTask.id)
      return childTask
    },
    onSuccess: (childTask) => router.push(`/run/${childTask.id}`),
    onError: (error: any) => setMarkdownDownloadError(
      error.response?.data?.detail || '无法创建或启动 Markdown 续跑任务，请稍后重试',
    ),
  })

  const skuRerunMutation = useMutation({
    mutationFn: async () => {
      const childTask = await rerunBySkus(taskId, skuRerunValues)
      await runTask(childTask.id)
      return childTask
    },
    onSuccess: (childTask) => {
      setSkuRerunOpen(false)
      router.push(`/run/${childTask.id}`)
    },
    onError: (error: any) => setSkuRerunError(
      error.response?.data?.detail || '无法创建按 SKU 重跑任务，请稍后重试',
    ),
  })

  const skuRerunPreflightMutation = useMutation({
    mutationFn: () => preflightRerunBySkus(taskId, skuRerunValues),
    onSuccess: (preview) => {
      setSkuRerunPreview(preview)
      setSkuRerunError('')
    },
    onError: (error: any) => setSkuRerunError(
      error.response?.data?.detail || 'SKU 预校验失败，请稍后重试',
    ),
  })

  const openSkuRerunDialog = () => {
    setSkuRerunError('')
    setSkuRerunPreview(null)
    setSkuRerunOpen(true)
  }

  const canCreateSkuRerun = Boolean(
    isFillTask
    && task
    && task.status !== 'running'
    && task.status !== 'awaiting_review'
  )

  const skuRerunCard = canCreateSkuRerun ? (
    <div className="rounded-lg border border-blue-200 bg-blue-50 p-4">
      <p className="text-sm font-medium text-blue-950">按 SKU 重新找图重跑</p>
      <p className="mt-1 text-sm text-blue-900">
        从飞书当前图片路径重新找图和识图；写入前逐项审核新旧值，原任务记录保持不变。
      </p>
      <Button type="button" variant="outline" className="mt-3 min-h-11 w-full border-blue-300 bg-white text-blue-950 hover:bg-blue-100" onClick={openSkuRerunDialog}>
        <RefreshCw className="mr-2 h-4 w-4" />按 SKU 创建重跑任务
      </Button>
    </div>
  ) : null

  const manualSkuRerunCard = canCreateSkuRerun ? (
    <div className="rounded-lg border border-violet-200 bg-violet-50 p-4">
      <p className="text-sm font-medium text-violet-950">手动选图重跑</p>
      <p className="mt-1 text-sm text-violet-900">仅重跑一个 SKU；从详情目录中手动选择参数图后拼接，避免自动找图漏选或误选。</p>
      <Button type="button" variant="outline" className="mt-3 min-h-11 w-full border-violet-300 bg-white text-violet-950 hover:bg-violet-100" onClick={() => setManualSkuRerunOpen(true)}>
        <FolderOpen className="mr-2 h-4 w-4" />手动选图重跑
      </Button>
    </div>
  ) : null

  useEffect(() => {
    if (task) {
      setIsCompleted(task.status === 'completed')
      setIsCancelled(task.status === 'cancelled')
      if (task.status === 'failed') {
        setIsError(true)
        const failedStep = task.steps?.find((s) => s.status === 'failed')
        if (failedStep?.error) {
          setErrorMessage(failedStep.error)
        }
      } else {
        setIsError(false)
        setErrorMessage('')
      }
    }
  }, [task])

  const handleComplete = (data: any) => {
    setIsCompleted(true)
    setCompletedData(data)
    refetch()
  }

  const handleError = (error: string) => {
    setIsError(true)
    setErrorMessage(error)
    refetch()
  }

  const handleCancelled = () => {
    setIsCancelled(true)
    refetch()
  }

  const handleSyncComplete = (data: SyncResult) => {
    setIsSyncRunning(false)
    setSyncResult(data)
    refetch()
  }

  const handleSyncError = (data: Partial<SyncResult> & { error?: string }) => {
    setIsSyncRunning(false)
    setSyncResult({
      success: false,
      message: data.message || data.error || '同步失败',
      total: data.total || 0,
      categories: data.categories || {},
      errors: data.errors || [],
    })
    refetch()
  }

  const handleDownloadReview = () => {
    window.open(`${getApiBase()}/api/tasks/${taskId}/review-excel`, '_blank')
  }

  const handleDownloadFillLog = () => {
    window.open(`${getApiBase()}/api/tasks/${taskId}/fill-log`, '_blank')
  }

  const handleDownloadMarkdown = async () => {
    setMarkdownDownloadError('')
    try {
      await downloadExtractionMarkdown(taskId)
    } catch (error: any) {
      setMarkdownDownloadError(
        error.response?.data?.detail || '提取 Markdown 下载失败，请稍后重试',
      )
    }
  }

  const handleDownloadStage = async (stage: 1 | 2) => {
    setStageDownloadError('')
    try {
      await downloadStageMarkdown(taskId, stage)
    } catch (error: any) {
      setStageDownloadError(error.response?.data?.detail || `第 ${stage} 阶段 Markdown 下载失败`)
    }
  }

  const handleDownloadTraceability = async () => {
    setStageDownloadError('')
    try {
      await downloadTraceabilityExcel(taskId)
    } catch (error: any) {
      setStageDownloadError(error.response?.data?.detail || '字段对比表下载失败，请稍后重试')
    }
  }

  const handleDownloadMergedMarkdown = async () => {
    setStageDownloadError('')
    try {
      await downloadMergedMarkdown(taskId)
    } catch (error: any) {
      setStageDownloadError(error.response?.data?.detail || '统一参数合并 Markdown 下载失败，请稍后重试')
    }
  }

  const handleSync = () => {
    if (!authStatus?.authenticated) {
      alert('请先安装并登录 lark-cli')
      return
    }
    if (!authStatus.browser_login_state) {
      alert('请先初始化填色浏览器登录态')
      return
    }
    if (!task?.lark_url) {
      alert('任务未配置飞书 URL')
      return
    }
    syncMutation.mutate()
  }

  const handleBack = () => {
    router.push('/')
  }

  if (task && isFieldWorkflow) {
    const title = task.task_type === 'sku_field_review'
      ? 'SKU 字段审核'
      : task.task_type === 'additional_field_review'
        ? '新增参数字段审核'
        : '填写参数值'
    const mappingPending = task.mapping_review?.status === 'pending'
    const mappingCompleted = task.mapping_review?.status === 'completed'
    const orderPending = task.order_review?.status === 'pending'
    const valuePending = task.value_review?.status === 'pending'
    const nextAction = task.next_action || (
      valuePending ? 'value_review'
        : mappingPending ? 'mapping_review'
          : orderPending ? 'order_review'
            : mappingCompleted ? 'mapping_review'
              : 'awaiting_review'
    )
    const pendingReviewPath = reviewPathForNextAction(taskId, nextAction)
    const canDownloadImport = Boolean(task.fill_import_available || taskResult?.fill_import_available)
    const summary = (isFillTask ? fillSummary || {} : taskResult?.summary || task.fill_summary || taskResult?.fill_summary || {}) as Record<string, any>
    return (
      <div className="min-h-screen bg-gradient-to-b from-slate-50 to-white">
        <header className="sticky top-0 z-50 border-b bg-white/90 backdrop-blur-sm">
          <div className="container mx-auto flex items-center justify-between gap-4 px-4 py-4">
            <div className="flex items-center gap-3"><Button variant="ghost" size="sm" onClick={handleBack}><ArrowLeft className="mr-2 h-4 w-4" />返回首页</Button><div><h1 className="font-semibold">{title}</h1><p className="text-xs text-slate-500">{task.name}</p></div></div>
            <span className={`rounded-full px-3 py-1 text-xs font-medium ${task.status === 'completed' ? 'bg-emerald-50 text-emerald-700' : task.status === 'failed' ? 'bg-red-50 text-red-700' : task.status === 'awaiting_review' ? 'bg-amber-50 text-amber-800' : 'bg-blue-50 text-blue-700'}`}>{task.status === 'completed' ? '已完成' : task.status === 'failed' ? '失败' : task.status === 'awaiting_review' ? '待人工审核' : task.status === 'pending' ? '待执行' : '执行中'}</span>
          </div>
        </header>
        <main className="container mx-auto px-4 py-8">
          <div className="mx-auto max-w-4xl space-y-5">
            {scanWaiting ? <Card className="border-amber-300"><CardHeader><CardTitle>{scanQuery.data?.ready_for_review ? '确认参数图与忽略项' : '等待路径与参数图处理'}</CardTitle><CardDescription>{scanQuery.data?.review_required ? '请核对已拼接的 SKU；没有参数图的 SKU 可单独忽略。确认后才会开始参数提取。' : '无可用参数图的 SKU 可先用“补扫缺失路径”重新查找，路径命中后仍可按原流程选图；也可直接忽略。'}</CardDescription></CardHeader><CardContent className="space-y-3">
              <p className="text-sm" role="status">{scanQuery.data ? `路径下没有可用图片：${scanQuery.data.missing_skus.length} 个；待人工选择参数图：${scanQuery.data.unavailable_skus.length} 个；已忽略：${scanQuery.data.ignored_skus.length} 个。` : '正在加载扫描结果…'}</p>
              {scanQuery.data?.review_required ? <div className="space-y-3">{scanQuery.data.processed_skus.map((sku, index) => <details key={`${sku}-${index}`} className="rounded border bg-white p-3" open={index === 0}><summary className="cursor-pointer font-medium">{sku} · 查看拼接图</summary><div className="mt-3 space-y-3"><img src={getFieldProcessedImageUrl(taskId, sku)} alt={`${sku} 拼接后的参数图`} className="mx-auto max-h-[70vh] max-w-full rounded border object-contain" loading="lazy" /><Button variant="outline" size="sm" onClick={() => { setPendingManualSku(sku); setFieldManualOpen(true) }}>重新选图</Button></div></details>)}</div> : null}
              {scanQuery.data?.missing_skus.map((sku) => <div key={sku} className="flex items-center justify-between rounded border p-2 text-sm"><span>{sku} · 路径无可用图片</span><Button type="button" variant="outline" size="sm" disabled={ignoreImageSkuMutation.isPending} onClick={() => ignoreImageSkuMutation.mutate({ sku, ignored: true })}>忽略此 SKU</Button></div>)}
              {scanQuery.data?.unavailable_skus.map((sku) => <div key={sku} className="flex items-center justify-between rounded border p-2 text-sm"><span>{sku} · 待选图</span><div className="flex gap-2"><Button type="button" variant="outline" size="sm" disabled={ignoreImageSkuMutation.isPending} onClick={() => { setPendingManualSku(sku); setFieldManualOpen(true) }}>选择参数图</Button><Button type="button" variant="outline" size="sm" disabled={ignoreImageSkuMutation.isPending} onClick={() => ignoreImageSkuMutation.mutate({ sku, ignored: true })}>忽略此 SKU</Button></div></div>)}
              {scanQuery.data?.ignored_skus.length ? <div className="space-y-2 rounded border border-slate-200 bg-slate-50 p-3"><p className="text-sm font-medium">已忽略</p>{scanQuery.data.ignored_skus.map((sku) => <div key={sku} className="flex items-center justify-between text-sm"><span>{sku} · 不进入后续参数填写</span><Button type="button" variant="outline" size="sm" disabled={ignoreImageSkuMutation.isPending} onClick={() => ignoreImageSkuMutation.mutate({ sku, ignored: false })}>恢复处理</Button></div>)}</div> : null}
              {scanQuery.data?.ready_for_review ? <Button className="min-h-11 w-full" onClick={() => confirmImagesMutation.mutate()} disabled={confirmImagesMutation.isPending || rescanMutation.isPending || ignoreImageSkuMutation.isPending}>{confirmImagesMutation.isPending ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <Check className="mr-2 h-4 w-4" />}{scanQuery.data.review_required ? '确认并开始提取参数' : '忽略缺图项并继续任务'}</Button> : null}
              <div className="flex flex-wrap gap-3">
                <Button variant="outline" onClick={() => void copyMissingSkus()} disabled={!scanQuery.data || rescanMutation.isPending}>复制未命中 SKU</Button>
                <Button onClick={() => rescanMutation.mutate('missing')} disabled={rescanMutation.isPending || fieldManualOpen}>{rescanMutation.isPending ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <RefreshCw className="mr-2 h-4 w-4" />}补扫缺失路径</Button>
                <Button variant="secondary" onClick={() => rescanMutation.mutate('all')} disabled={rescanMutation.isPending || fieldManualOpen}>{rescanMutation.isPending ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <RefreshCw className="mr-2 h-4 w-4" />}全部重新拼接</Button>
                <Button variant="outline" onClick={() => { setPendingManualSku(''); setFieldManualOpen(true) }} disabled={rescanMutation.isPending || !scanQuery.data?.unavailable_skus.length}>手动选择参数图</Button>
              </div>
              {scanQuery.isError ? <p role="alert" className="text-sm text-destructive">扫描结果加载失败，请刷新重试。</p> : null}
              {scanMessage ? <p role="status" className="text-sm">{scanMessage}</p> : null}
              <ManualSkuRerunDialog taskId={taskId} open={fieldManualOpen} onOpenChange={setFieldManualOpen} fieldReview initialSku={pendingManualSku} onCreated={() => { setFieldManualOpen(false); setPendingManualSku(''); setScanMessage('已拼接所选参数图，请核对长图。'); void scanQuery.refetch() }} />
            </CardContent></Card> : null}
            {!scanWaiting && scanQuery.data?.fallback_skus.length ? <Card><CardHeader><CardTitle>无详情类目录的参数图</CardTitle><CardDescription>这些 SKU 已在当前路径下自动找图；展开可核对拼接结果，需要调整时也可手动选图。</CardDescription></CardHeader><CardContent className="space-y-3">{scanQuery.data.fallback_skus.map((sku) => {
              const processed = scanQuery.data?.processed_skus.includes(sku)
              return <details key={sku} className="rounded border p-3"><summary className="cursor-pointer font-medium">{sku} · {processed ? '查看拼接后的参数图' : '尚无自动拼接结果'}</summary><div className="mt-3 space-y-3">{processed ? <img src={getFieldProcessedImageUrl(taskId, sku)} alt={`${sku} 拼接后的参数图`} className="mx-auto max-h-[70vh] max-w-full rounded border object-contain" loading="lazy" /> : <p className="text-sm text-muted-foreground">可手动选择参数图。</p>}{scanWaiting ? <Button variant="outline" size="sm" onClick={() => { setPendingManualSku(sku); setFieldManualOpen(true) }}>手动选择参数图</Button> : <p className="text-xs text-muted-foreground">如需更换图片，可在字段映射审核页手动选图重跑该 SKU。</p>}</div></details>
            })}</CardContent></Card> : null}
            {task.source_task_id ? <div className="rounded-lg border border-blue-200 bg-blue-50 p-3 text-sm text-blue-900">本任务复用上游任务产物：{task.source_task_id}</div> : null}
            {(task.task_type === 'additional_field_review' || task.task_type === 'fill_parameters') ? <Card className="border-sky-200 bg-sky-50/60"><CardHeader className="pb-2"><CardTitle className="text-base text-sky-950">字段填色与参考值规则</CardTitle><CardDescription className="text-sky-900">以当前任务全部参与审核的 SKU 参数图提取并映射结果为准。</CardDescription></CardHeader><CardContent className="space-y-1 text-sm text-sky-950"><p>任一当前 SKU 已映射该完整路径：不填色，仅写各 SKU 的实际提取值。</p><p>所有当前 SKU 均未提取、仅由新增参数表补入：整列填色，并写入“参考:参数值”。</p></CardContent></Card> : null}
            {task.status === 'pending' ? <Card><CardHeader><CardTitle>任务尚未启动</CardTitle><CardDescription>{scanQuery.data?.manual_image_skus.length ? '请先为以下 SKU 选择参数图。保存后会立即生成并展示拼接长图。' : '点击后开始执行当前阶段。'}</CardDescription></CardHeader><CardContent className="space-y-3">{scanQuery.data?.manual_image_skus.map((sku) => {
              const selected = scanQuery.data?.selected_manual_skus.includes(sku)
              const processed = scanQuery.data?.processed_skus.includes(sku)
              return <div key={sku} className="space-y-3 rounded border p-3 text-sm"><div className="flex items-center justify-between gap-3"><span>{sku} · {processed ? '已拼接长图' : selected ? '已选图' : '待选图'}</span><Button type="button" variant="outline" size="sm" onClick={() => { setPendingManualSku(sku); setFieldManualOpen(true) }}>{selected ? '重新选图' : '选择参数图'}</Button></div>{processed ? <><img src={getFieldProcessedImageUrl(taskId, sku)} alt={`${sku} 拼接后的参数图`} className="mx-auto max-h-[70vh] max-w-full rounded border object-contain" loading="lazy" /><p className="text-xs text-emerald-700" role="status">已生成拼接长图，请核对后再开始执行。</p></> : null}</div>
            })}<Button className="min-h-11 w-full" onClick={() => startPendingTaskMutation.mutate()} disabled={startPendingTaskMutation.isPending || Boolean(scanQuery.data?.manual_image_skus.some((sku) => !scanQuery.data?.selected_manual_skus.includes(sku)))}>{startPendingTaskMutation.isPending ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <Play className="mr-2 h-4 w-4" />}开始执行</Button>{startTaskError ? <p className="mt-2 text-sm text-destructive" role="alert">{startTaskError}</p> : null}<ManualSkuRerunDialog taskId={taskId} open={fieldManualOpen} onOpenChange={setFieldManualOpen} fieldReview initialSku={pendingManualSku} onCreated={() => { setFieldManualOpen(false); setScanMessage('已拼接所选参数图，请核对长图。'); void scanQuery.refetch() }} /></CardContent></Card> : null}
            {task.status === 'running' ? <Card><CardHeader><CardTitle>执行进度</CardTitle><CardDescription>任务会在字段映射或排序需要人工确认时自动暂停。</CardDescription></CardHeader><CardContent><ProgressStream taskId={taskId} initialSteps={task.steps} onComplete={handleComplete} onError={handleError} onCancelled={handleCancelled} onAwaitingReview={() => refetch()} /></CardContent></Card> : null}
            {task.status === 'awaiting_review' && !scanWaiting ? <Card className="border-amber-300 bg-amber-50/70"><CardHeader><CardTitle className="text-amber-950">等待人工审核</CardTitle><CardDescription className="text-amber-800">这里只显示服务端确认的当前审核步骤；完成后任务会自动继续。</CardDescription></CardHeader><CardContent className="space-y-3">{pendingReviewPath ? <Button className="min-h-11 w-full" onClick={() => router.push(pendingReviewPath)}>{nextAction === 'mapping_review' ? <Network className="mr-2 h-4 w-4" /> : <ClipboardCheck className="mr-2 h-4 w-4" />}{nextAction === 'value_review' ? '打开参数值差异审核' : nextAction === 'order_review' ? '打开字段排序审核' : mappingCompleted ? '继续已完成的映射审核' : '打开字段映射审核'}</Button> : <p className="text-sm text-amber-900" role="status">审核状态正在刷新，请稍候。</p>}</CardContent></Card> : null}
            {task.status === 'completed' ? <>
              {isFillTask && categoryFields ? <VerifiedFieldsSummary categoryFields={categoryFields} /> : null}
              {task.lark_url ? <Card><CardContent className="pt-6"><Button variant="outline" className="w-full" onClick={() => router.push(`/product-detail-generator?larkUrl=${encodeURIComponent(task.lark_url || '')}`)}><FileImage className="mr-2 h-4 w-4" />使用该飞书来源生成参数图</Button></CardContent></Card> : null}
              <Card className="border-emerald-200"><CardHeader><CardTitle className="flex items-center gap-2 text-emerald-700"><Check className="h-5 w-5" />阶段已完成</CardTitle><CardDescription>产物已锁定，可下载或直接进入下一阶段。</CardDescription></CardHeader><CardContent className="grid gap-3 sm:grid-cols-2">{task.task_type !== 'fill_parameters' ? <Button variant="outline" className="min-h-11" onClick={handleDownloadReview}><Download className="mr-2 h-4 w-4" />下载字段审核表</Button> : null}{canDownloadImport ? <Button variant="outline" className="min-h-11" onClick={() => downloadFillImport(taskId)}><Download className="mr-2 h-4 w-4" />下载方便填写参数数据</Button> : null}{task.task_type === 'sku_field_review' ? <Button variant="outline" className="min-h-11 sm:col-span-2" disabled={returnFieldReviewMutation.isPending} onClick={() => setFieldReviewReturnConfirmOpen(true)}>{returnFieldReviewMutation.isPending ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <ArrowLeft className="mr-2 h-4 w-4" />}返回字段排序</Button> : null}{fieldReviewReturnConfirmOpen ? <section role="alertdialog" aria-modal="true" aria-label="确认返回字段排序" className="space-y-3 rounded-lg border border-amber-300 bg-amber-50 p-4 sm:col-span-2"><p className="text-sm text-amber-950">返回后，已生成的字段审核表会失效；当前已确认的排序会保留。</p><div className="flex flex-wrap justify-end gap-2"><Button variant="outline" onClick={() => setFieldReviewReturnConfirmOpen(false)}>取消</Button><Button onClick={() => returnFieldReviewMutation.mutate()} disabled={returnFieldReviewMutation.isPending}>{returnFieldReviewMutation.isPending ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : null}确认返回字段排序</Button></div></section> : null}{task.task_type === 'sku_field_review' ? <Button className="min-h-11 sm:col-span-2" onClick={() => router.push(`/?taskType=additional_field_review&sourceTaskId=${taskId}`)}><ArrowLeft className="mr-2 h-4 w-4 rotate-180" />继续新增参数字段审核</Button> : null}{task.task_type === 'additional_field_review' ? <Button className="min-h-11 sm:col-span-2" onClick={() => router.push(`/?taskType=fill_parameters&sourceTaskId=${taskId}`)}><Cloud className="mr-2 h-4 w-4" />继续填写参数值</Button> : null}{fieldReviewReturnError ? <p role="alert" className="sm:col-span-2 text-sm text-destructive">{fieldReviewReturnError}</p> : null}</CardContent></Card>
              {task.task_type === 'fill_parameters' ? <>{skuRerunCard}{manualSkuRerunCard}</> : null}
              {Object.keys(summary).length ? <Card><CardHeader><CardTitle>执行摘要</CardTitle></CardHeader><CardContent><div className="grid grid-cols-2 gap-3 text-sm sm:grid-cols-4">{(isFillTask ? [['处理记录', summary.records_processed], ['新增字段', summary.fields_created], ['写入参数', (summary.exact_writes || 0) + (summary.global_mapping_writes || 0) + (summary.llm_writes || 0)], ['错误', summary.errors]] : [['SKU 数', summary.sku_count || summary.records_updated], ['字段数', summary.field_count], ['新增字段', summary.new_field_count ?? summary.fields_created?.length], ['写入单元格', summary.values_written]]).map(([label, value]) => <div key={String(label)} className="rounded-lg border bg-slate-50 p-3"><span className="block text-xs text-slate-500">{label}</span><strong className="mt-1 block text-lg tabular-nums">{value ?? '-'}</strong></div>)}</div></CardContent></Card> : null}
            </> : null}
            {task.status === 'failed' ? <Card className="border-red-200"><CardHeader><CardTitle className="text-destructive">任务失败</CardTitle><CardDescription>{errorMessage || task.steps.find((step) => step.status === 'failed')?.error || '请检查任务输入后重试。'}</CardDescription></CardHeader><CardContent className="space-y-3">{task.task_type === 'additional_field_review' && task.source_task_id ? <section className="rounded-lg border border-amber-200 bg-amber-50 p-3"><p className="text-sm font-medium text-amber-950">需要更换新增参数表？</p><p className="mt-1 text-sm text-amber-900">返回后会保留上游 SKU 字段审核结果；重新上传 Excel 后将创建新任务，当前失败记录不会被覆盖。</p><Button className="mt-3 min-h-11 w-full" onClick={() => router.push(`/?taskType=additional_field_review&sourceTaskId=${encodeURIComponent(task.source_task_id || '')}`)}><Upload className="mr-2 h-4 w-4" />返回重新上传新增参数表</Button></section> : null}{canReopenMapping ? <Button className="min-h-11 w-full" onClick={() => reopenMappingMutation.mutate()} disabled={reopenMappingMutation.isPending}>{reopenMappingMutation.isPending ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <ArrowLeft className="mr-2 h-4 w-4" />}返回字段映射审核</Button> : null}<Button variant="outline" className="min-h-11 w-full" onClick={() => retryMutation.mutate()} disabled={retryMutation.isPending}><RefreshCw className={`mr-2 h-4 w-4 ${retryMutation.isPending ? 'animate-spin' : ''}`} />使用原文件重新发送</Button></CardContent></Card> : null}
            {task.status === 'running' ? <Button variant="destructive" className="min-h-11 w-full" onClick={() => cancelMutation.mutate()} disabled={cancelMutation.isPending}><Ban className="mr-2 h-4 w-4" />取消任务</Button> : null}
          </div>
        </main>
        <Dialog.Root open={skuRerunOpen} onOpenChange={setSkuRerunOpen}>
          <Dialog.Portal>
            <Dialog.Overlay className="fixed inset-0 z-50 bg-slate-950/50" />
            <Dialog.Content className="fixed left-1/2 top-1/2 z-50 w-[calc(100%-2rem)] max-w-lg -translate-x-1/2 -translate-y-1/2 rounded-xl border bg-background p-6 shadow-xl focus:outline-none">
              <Dialog.Title className="text-lg font-semibold">按 SKU 重新找图重跑</Dialog.Title>
              <Dialog.Description className="mt-2 text-sm text-muted-foreground">先校验 SKU、视图记录和图片路径；全部通过后才能创建独立子任务。</Dialog.Description>
              <form className="mt-5 space-y-4" onSubmit={(event) => { event.preventDefault(); if (!skuRerunValues.length) { setSkuRerunError('请至少输入一个 SKU'); return } setSkuRerunError(''); if (!skuRerunPreview) skuRerunPreflightMutation.mutate(); else if (skuRerunPreview.can_create) skuRerunMutation.mutate() }}>
                <div className="space-y-2"><label htmlFor="workflow-sku-rerun-input" className="text-sm font-medium">SKU 列表</label><Textarea id="workflow-sku-rerun-input" value={skuRerunInput} onChange={(event) => { setSkuRerunInput(event.target.value); setSkuRerunPreview(null); setSkuRerunError('') }} placeholder={'每行一个 SKU，或以逗号、空格分隔'} className="min-h-32" autoFocus /><p className="text-xs text-muted-foreground">已识别 {skuRerunValues.length} 个 SKU；重复输入会自动合并。</p>{skuRerunError ? <p role="alert" className="text-sm text-destructive">{skuRerunError}</p> : null}</div>
                {skuRerunPreview ? <div className="max-h-72 space-y-2 overflow-y-auto rounded-lg border bg-slate-50 p-3">{skuRerunPreview.warnings.map((warning) => <p key={warning} className="rounded bg-amber-50 p-2 text-xs text-amber-900"><AlertTriangle className="mr-1 inline h-3.5 w-3.5" />{warning}</p>)}{skuRerunPreview.items.map((item) => <div key={item.sku} className={`rounded border bg-white p-3 text-xs ${item.can_create ? 'border-emerald-200' : 'border-red-200'}`}><div className="flex justify-between gap-2"><strong>{item.sku}</strong><span className={item.can_create ? 'text-emerald-700' : 'text-red-700'}>{item.can_create ? '校验通过' : item.reason}</span></div>{item.can_create ? <><p className="mt-1 text-slate-600">{item.table_name} / {item.view_name}</p><p className="mt-1 break-all text-slate-500">{item.image_path}</p></> : null}</div>)}</div> : null}
                <div className="flex justify-end gap-2"><Dialog.Close asChild><Button type="button" variant="outline">取消</Button></Dialog.Close><Button type="submit" disabled={!skuRerunValues.length || skuRerunMutation.isPending || skuRerunPreflightMutation.isPending || Boolean(skuRerunPreview && !skuRerunPreview.can_create)}>{skuRerunMutation.isPending || skuRerunPreflightMutation.isPending ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <Check className="mr-2 h-4 w-4" />}{skuRerunMutation.isPending ? '正在创建并启动…' : skuRerunPreflightMutation.isPending ? '正在校验…' : skuRerunPreview ? '确认创建并开始重跑' : '校验 SKU'}</Button></div>
              </form>
            </Dialog.Content>
          </Dialog.Portal>
        </Dialog.Root>
        <ManualSkuRerunDialog
          taskId={taskId}
          open={manualSkuRerunOpen}
          onOpenChange={setManualSkuRerunOpen}
          onCreated={(childTaskId) => router.push(`/run/${childTaskId}`)}
        />
      </div>
    )
  }

  return (
    <div className="min-h-screen bg-gradient-to-b from-slate-50 to-white">
      {/* 顶部导航 */}
      <header className="border-b bg-white/80 backdrop-blur-sm sticky top-0 z-50">
        <div className="container mx-auto px-4 py-4 flex items-center gap-4">
          <Button variant="ghost" size="sm" onClick={handleBack}>
            <ArrowLeft className="h-4 w-4 mr-2" />
            返回首页
          </Button>
          <h1 className="text-lg font-medium">
            任务执行: {task?.name || taskId}
          </h1>
          {task && (
            <span
              className={`px-2 py-0.5 rounded text-xs ${
                task.status === 'completed'
                  ? 'bg-green-100 text-green-700'
                  : task.status === 'failed'
                  ? 'bg-red-100 text-red-700'
                : task.status === 'running'
                  ? 'bg-blue-100 text-blue-700'
                  : task.status === 'awaiting_review'
                  ? 'bg-amber-100 text-amber-900'
                  : task.status === 'cancelled'
                  ? 'bg-amber-100 text-amber-800'
                  : 'bg-gray-100 text-gray-700'
              }`}
            >
              {task.status === 'completed'
                ? '已完成'
                : task.status === 'failed'
                ? '失败'
                : task.status === 'running'
                ? isFillPreparing ? '填写准备中' : '执行中'
                : task.status === 'awaiting_review'
                ? '待审核'
                : task.status === 'cancelled'
                ? '已取消'
                : '等待中'}
            </span>
          )}
        </div>
      </header>

      {/* 主内容 */}
      <main className="container mx-auto px-4 py-8">
        <div className="max-w-5xl mx-auto space-y-4">
          {task?.sku_rerun ? (
            <div className="rounded-lg border border-blue-200 bg-blue-50 p-4 text-sm text-blue-950">
              <p className="font-medium">本任务为按 SKU 重跑</p>
              <p className="mt-1">来源任务：{task.sku_rerun.source_task_name || task.sku_rerun.source_task_id}</p>
              <p className="mt-1 break-words">目标 SKU（{task.sku_rerun.sku_count}）：{task.sku_rerun.skus.join('、')}</p>
              {task.sku_rerun.mode === 'manual_image_selection' ? <p className="mt-1">重跑方式：人工选图拼接（{task.sku_rerun.manual_image_count || 0} 张）</p> : null}
              {task.sku_rerun.artifact_update?<><p className="mt-1">最新产物已更新 {task.sku_rerun.artifact_update.updated.length} 个SKU，旧版本已备份。</p>{Object.entries(task.sku_rerun.artifact_update.errors).map(([id,message])=><p key={id} role="alert" className="mt-1 text-red-700">产物更新失败：{message}</p>)}</>:null}
              {task.sku_rerun.parameter_chart_task_id?<Link className="mt-1 inline-block text-blue-700 underline" href={`/product-detail-generator/batch/${task.sku_rerun.parameter_chart_task_id}`}>返回参数图批次查看更新结果</Link>:null}
            </div>
          ) : null}
          {task?.status === 'pending' && (
            <Card className="border-blue-200 bg-blue-50/70">
              <CardHeader>
                <CardTitle className="flex items-center gap-2 text-blue-950">
                  <Clock3 className="h-5 w-5" aria-hidden="true" />
                  任务尚未启动
                </CardTitle>
                <CardDescription className="text-blue-900">
                  此任务已创建但还没有开始执行。启动后会按任务配置处理并可能写入飞书。
                </CardDescription>
              </CardHeader>
              <CardContent className="space-y-3">
                <Button
                  className="min-h-11 w-full"
                  onClick={() => startPendingTaskMutation.mutate()}
                  disabled={startPendingTaskMutation.isPending}
                >
                  {startPendingTaskMutation.isPending ? (
                    <Loader2 className="mr-2 h-4 w-4 animate-spin" aria-hidden="true" />
                  ) : (
                    <Play className="mr-2 h-4 w-4" aria-hidden="true" />
                  )}
                  {startPendingTaskMutation.isPending ? '正在启动…' : '开始执行任务'}
                </Button>
                {startTaskError ? <p role="alert" className="text-sm text-destructive">{startTaskError}</p> : null}
              </CardContent>
            </Card>
          )}
          {task?.status === 'awaiting_review' && (
            <Card className="border-amber-300 bg-amber-50/70">
              <CardHeader>
                <CardTitle className="flex items-center gap-2 text-amber-950">
                  <Clock3 className="h-5 w-5" aria-hidden="true" />
                  等待人工审核字段映射
                </CardTitle>
                <CardDescription className="text-amber-900">
                  {task.mapping_review?.phase === 'extract_premerge'
                    ? '图片参数已经提取，但尚未进入合并。请完成新原路径分组和优先级冲突处理。'
                    : '参数已经提取，当前尚未创建字段或写入飞书。请完成新原路径分组、冲突排序和缺失字段选择。'}
                </CardDescription>
              </CardHeader>
              <CardContent className="space-y-4">
                <div className="grid grid-cols-2 gap-3">
                  <div className="rounded-lg border border-amber-200 bg-white p-3 text-center">
                    <p className="text-2xl font-semibold tabular-nums text-amber-950">{task.mapping_review?.pending_count ?? 0}</p>
                    <p className="mt-1 text-xs text-amber-800">待审核映射</p>
                  </div>
                  <div className="rounded-lg border border-amber-200 bg-white p-3 text-center">
                    <p className="text-2xl font-semibold tabular-nums text-amber-950">{task.mapping_review?.conflict_count ?? 0}</p>
                    <p className="mt-1 text-xs text-amber-800">当前冲突</p>
                  </div>
                </div>
                <Button className="min-h-11 w-full" onClick={() => router.push(`/run/${taskId}/mapping-review`)}>
                  打开字段映射审核工作台
                </Button>
              </CardContent>
            </Card>
          )}

          {/* 执行中 */}
          {!isCompleted && !isError && !isCancelled && (
            <Card>
              <CardHeader>
                <CardTitle>执行进度</CardTitle>
              </CardHeader>
              <CardContent>
                <ProgressStream
                  taskId={taskId}
                  initialSteps={task?.steps}
                  onComplete={handleComplete}
                  onError={handleError}
                  onCancelled={handleCancelled}
                  onSyncComplete={handleSyncComplete}
                  onSyncError={handleSyncError}
                  onAwaitingReview={() => refetch()}
                  onTaskUpdate={(t) => {
                    if (t.status === 'completed') {
                      setIsCompleted(true)
                    } else if (t.status === 'failed') {
                      setIsError(true)
                    } else if (t.status === 'cancelled') {
                      setIsCancelled(true)
                    } else if (t.status === 'awaiting_review') {
                      refetch()
                    }
                  }}
                />
                {task?.pipeline_version === 2 && (taskResult?.stage_one_markdown_available || taskResult?.stage_two_markdown_available || taskResult?.traceability_artifact_available) ? (
                  <div className="mt-5 space-y-2 rounded-lg border bg-slate-50 p-4">
                    <p className="text-sm font-medium">阶段产物</p>
                    <div className="grid gap-2 sm:grid-cols-2">
                      <Button variant="outline" disabled={!taskResult?.stage_one_markdown_available} onClick={() => handleDownloadStage(1)}>
                        <Download className="mr-2 h-4 w-4" />下载识图合并 Markdown
                      </Button>
                      <Button variant="outline" disabled={!taskResult?.stage_two_markdown_available} onClick={() => handleDownloadStage(2)}>
                        <Download className="mr-2 h-4 w-4" />下载新增参数合并 Markdown
                      </Button>
                      <Button variant="outline" disabled={!taskResult?.traceability_artifact_available} onClick={handleDownloadTraceability}>
                        <Download className="mr-2 h-4 w-4" />下载字段对比表
                      </Button>
                    </div>
                    {stageDownloadError ? <p role="alert" className="text-xs text-destructive">{stageDownloadError}</p> : null}
                  </div>
                ) : null}
                {task?.pipeline_version === 3 && (taskResult?.merged_markdown_available || taskResult?.traceability_artifact_available) ? (
                  <div className="mt-5 space-y-2 rounded-lg border bg-slate-50 p-4">
                    <p className="text-sm font-medium">统一合并产物</p>
                    <div className="grid gap-2 sm:grid-cols-2">
                      <Button variant="outline" disabled={!taskResult?.merged_markdown_available} onClick={handleDownloadMergedMarkdown}>
                        <Download className="mr-2 h-4 w-4" />下载统一参数合并 Markdown
                      </Button>
                      <Button variant="outline" disabled={!taskResult?.traceability_artifact_available} onClick={handleDownloadTraceability}>
                        <Download className="mr-2 h-4 w-4" />下载字段对比表
                      </Button>
                    </div>
                    {stageDownloadError ? <p role="alert" className="text-xs text-destructive">{stageDownloadError}</p> : null}
                  </div>
                ) : null}
                {task?.status === 'running' && (
                  <div className="mt-6 flex justify-end border-t pt-4">
                    <Button
                      variant="outline"
                      className="min-h-11 border-destructive/40 text-destructive hover:bg-destructive/10"
                      onClick={() => cancelMutation.mutate()}
                      disabled={cancelMutation.isPending}
                    >
                      {cancelMutation.isPending ? (
                        <Loader2 className="h-4 w-4 mr-2 animate-spin" />
                      ) : (
                        <Ban className="h-4 w-4 mr-2" />
                      )}
                      {cancelMutation.isPending ? '正在取消...' : '取消任务'}
                    </Button>
                  </div>
                )}
              </CardContent>
            </Card>
          )}

          {isCancelled && (
            <Card>
              <CardHeader>
                <CardTitle className="flex items-center gap-2 text-amber-800">
                  <Ban className="h-5 w-5" />
                  任务已取消
                </CardTitle>
                <CardDescription>处理已在安全阶段停止，未完成的数据不会被同步。</CardDescription>
              </CardHeader>
              <CardContent className="flex flex-col gap-3 sm:flex-row">
                <Button className="min-h-11 flex-1" onClick={() => router.push('/')}>
                  返回首页重新执行
                </Button>
                <Button variant="outline" className="min-h-11 flex-1" onClick={() => router.push('/history')}>
                  查看历史任务
                </Button>
              </CardContent>
            </Card>
          )}

          {/* 执行完成 */}
          {isCompleted && (
            <div className="space-y-4">
              <Card>
                <CardHeader>
                  <CardTitle className="flex items-center gap-2">
                    <Check className="h-5 w-5 text-green-500" />
                    执行完成
                  </CardTitle>
                  <CardDescription>
                    {isFillTask
                      ? fillSummary?.has_warnings ? '填写完成，部分记录需要查看日志' : '填写参数任务已完成'
                      : `共提取 ${parameterCount} 个参数`}
                  </CardDescription>
                </CardHeader>
                <CardContent className="space-y-6">
                  <div className="text-center py-4 space-y-4">
                    <div className="h-16 w-16 mx-auto rounded-full bg-green-100 flex items-center justify-center">
                      <Check className="h-8 w-8 text-green-500" />
                    </div>
                  </div>

                  {isFillTask ? (
                    <div className="space-y-5">
                      <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
                        {[
                          ['读取记录', fillSummary?.records_total ?? 0],
                          ['精确写入', fillSummary?.exact_writes ?? 0],
                          ['模型写入', fillSummary?.llm_writes ?? 0],
                          ['补 - 单元格', fillSummary?.empty_fallback_writes ?? 0],
                          ['跳过/保护', fillSummary?.skipped ?? 0],
                          ['低置信度', fillSummary?.low_confidence ?? 0],
                          ['错误', fillSummary?.errors ?? 0],
                        ].map(([label, value]) => (
                          <div key={String(label)} className="rounded-lg border bg-slate-50 p-3 text-center">
                            <p className="text-2xl font-semibold tabular-nums">{value}</p>
                            <p className="mt-1 text-xs text-muted-foreground">{label}</p>
                          </div>
                        ))}
                      </div>
                      <Button className="w-full" onClick={handleDownloadFillLog} disabled={!task?.fill_log_available}>
                        <Download className="mr-2 h-4 w-4" />下载填写参数日志
                      </Button>
                      {categoryFields ? <VerifiedFieldsSummary categoryFields={categoryFields} /> : null}
                      {task?.markdown_resume?.available ? (
                        <div className="rounded-lg border border-amber-200 bg-amber-50 p-4">
                          <p className="text-sm font-medium text-amber-950">可从 Markdown 续跑</p>
                          <p className="mt-1 text-sm text-amber-900">
                            将从 {task.markdown_resume.start_sku} 起复用 {task.markdown_resume.markdown_count} 份已识别 Markdown，不重新找图或识图，仅补当前飞书空字段。
                          </p>
                          <Button
                            type="button"
                            className="mt-3 min-h-11 w-full"
                            disabled={resumeMarkdownMutation.isPending}
                            onClick={() => {
                              if (window.confirm('将创建并立即启动独立续跑子任务。原任务日志保持不变，子任务仅填写当前空字段，可能写入飞书。是否继续？')) {
                                resumeMarkdownMutation.mutate()
                              }
                            }}
                          >
                            {resumeMarkdownMutation.isPending ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <RefreshCw className="mr-2 h-4 w-4" />}
                            创建并开始 Markdown 续跑
                          </Button>
                        </div>
                      ) : task?.markdown_resume?.reason ? (
                        <p className="text-center text-xs text-muted-foreground">Markdown 续跑不可用：{task.markdown_resume.reason}</p>
                      ) : null}
                      {skuRerunCard}
                      {manualSkuRerunCard}
                      {taskResult?.markdown_artifact_available ? (
                        <div className="space-y-2">
                          <Button
                            variant="outline"
                            className="min-h-11 w-full"
                            onClick={handleDownloadMarkdown}
                          >
                            <Archive className="mr-2 h-4 w-4" />
                            下载提取 Markdown
                          </Button>
                          <p className="text-center text-xs text-muted-foreground">
                            ZIP 包含成功记录的模型原始 Markdown，以及含失败原因的 manifest.json 清单
                          </p>
                        </div>
                      ) : null}
                      {markdownDownloadError ? (
                        <p role="alert" className="text-center text-xs text-destructive">
                          {markdownDownloadError}
                        </p>
                      ) : null}
                      <Button variant="outline" className="w-full" onClick={() => router.push('/history')}>
                        <RefreshCw className="mr-2 h-4 w-4" />查看历史任务
                      </Button>
                    </div>
                  ) : <>
                  <div className="space-y-3">
                    <p className="text-sm text-muted-foreground text-center">
                      {isBatchReview
                        ? `请下载包含 ${taskResult?.review_files?.length || 0} 份审核表的 ZIP，审核后上传 ZIP 或直接选择审核表目录`
                        : '请下载审核表，在本地进行人工审核后上传'}
                    </p>

                    <div className="flex gap-3">
                      <Button
                        variant="outline"
                        className="flex-1"
                        onClick={handleDownloadReview}
                      >
                        {isBatchReview ? <Archive className="h-4 w-4 mr-2" /> : <Download className="h-4 w-4 mr-2" />}
                        {isBatchReview ? '下载审核表 ZIP' : '下载审核表'}
                      </Button>
                      <Button
                        variant="outline"
                        className="flex-1"
                        onClick={() => setShowUploadReview(isBatchReview ? true : !showUploadReview)}
                      >
                        <Upload className="h-4 w-4 mr-2" />
                        {showUploadReview && !isBatchReview ? '取消上传' : '上传审核结果'}
                      </Button>
                    </div>

                    {task?.pipeline_version === 2 ? (
                      <div className="grid gap-2 sm:grid-cols-2">
                        <Button variant="outline" disabled={!taskResult?.stage_one_markdown_available} onClick={() => handleDownloadStage(1)}>
                          <Download className="mr-2 h-4 w-4" />识图合并 Markdown
                        </Button>
                        <Button variant="outline" disabled={!taskResult?.stage_two_markdown_available} onClick={() => handleDownloadStage(2)}>
                          <Download className="mr-2 h-4 w-4" />新增参数合并 Markdown
                        </Button>
                        <Button variant="outline" disabled={!taskResult?.traceability_artifact_available} onClick={handleDownloadTraceability}>
                          <Download className="mr-2 h-4 w-4" />下载字段对比表
                        </Button>
                        <p className="text-center text-xs text-muted-foreground sm:col-span-2">第二阶段会继续补全 SKU 统一字段；字段溯源请查看独立的字段对比表。</p>
                        {stageDownloadError ? <p role="alert" className="text-center text-xs text-destructive sm:col-span-2">{stageDownloadError}</p> : null}
                      </div>
                    ) : null}

                    {task?.pipeline_version === 3 ? (
                      <div className="grid gap-2 sm:grid-cols-2">
                        <Button variant="outline" disabled={!taskResult?.merged_markdown_available} onClick={handleDownloadMergedMarkdown}>
                          <Download className="mr-2 h-4 w-4" />统一参数合并 Markdown
                        </Button>
                        <Button variant="outline" disabled={!taskResult?.traceability_artifact_available} onClick={handleDownloadTraceability}>
                          <Download className="mr-2 h-4 w-4" />下载字段对比表
                        </Button>
                        {stageDownloadError ? <p role="alert" className="text-center text-xs text-destructive sm:col-span-2">{stageDownloadError}</p> : null}
                      </div>
                    ) : null}

                    {taskResult?.markdown_artifact_available ? (
                      <div className="space-y-2">
                        <Button
                          variant="outline"
                          className="min-h-11 w-full"
                          onClick={handleDownloadMarkdown}
                        >
                          <Archive className="mr-2 h-4 w-4" />
                          下载提取 Markdown
                        </Button>
                        <p className="text-center text-xs text-muted-foreground">
                          ZIP 包含每张参数图的模型原始 Markdown 和 manifest.json 清单
                        </p>
                      </div>
                    ) : null}
                    {markdownDownloadError ? (
                      <p role="alert" className="text-center text-xs text-destructive">
                        {markdownDownloadError}
                      </p>
                    ) : null}

                    {/* 上传审核表区域 */}
                    {showUploadReview && (
                      <div className="p-4 border rounded-lg bg-slate-50">
                        <p className="text-sm text-muted-foreground mb-3">
                          上传审核后的 Excel/ZIP，或选择审核表目录；每个 Excel 文件名需与目标飞书数据表同名
                        </p>
                        <div className="text-xs text-muted-foreground mb-3">
                          「人工保留」为 TRUE 的行都会建字段；同时「是否新增」为 TRUE 时，会整列填色并把参数值覆盖写入全部现有记录
                        </div>
                        <input
                          type="file"
                          accept=".xlsx,.zip"
                          className="block w-full text-sm text-slate-500 file:mr-4 file:py-2 file:px-4 file:rounded file:border-0 file:text-sm file:font-semibold file:bg-blue-50 file:text-blue-700 hover:file:bg-blue-100"
                          onChange={(e) => {
                            const file = e.target.files?.[0]
                            if (file) {
                              setReviewedArtifact({ kind: 'file', files: [file], label: file.name })
                              setReviewUploadError('')
                            }
                          }}
                        />
                        <div className="my-3 flex items-center gap-3">
                          <div className="h-px flex-1 bg-slate-200" />
                          <span className="text-xs text-muted-foreground">或</span>
                          <div className="h-px flex-1 bg-slate-200" />
                        </div>
                        <input
                          ref={reviewDirectoryInputRef}
                          id="review-directory-input"
                          type="file"
                          multiple
                          className="hidden"
                          onChange={(event) => {
                            const files = Array.from(event.target.files || [])
                            event.target.value = ''
                            if (files.length === 0) return
                            const invalid = files.find((file) => !file.name.toLowerCase().endsWith('.xlsx'))
                            if (invalid) {
                              setReviewedArtifact(null)
                              setReviewUploadError(`审核目录只能包含 .xlsx 文件：${invalid.name}`)
                              return
                            }
                            const directoryName = files[0].webkitRelativePath.split('/')[0] || '审核表目录'
                            setReviewedArtifact({ kind: 'directory', files, label: `${directoryName}（${files.length} 份审核表）` })
                            setReviewUploadError('')
                          }}
                          {...({ webkitdirectory: '', directory: '' } as React.InputHTMLAttributes<HTMLInputElement>)}
                        />
                        <button
                          type="button"
                          className="flex min-h-11 w-full items-center justify-center gap-2 rounded-md border bg-white px-4 text-sm font-medium transition-colors hover:bg-slate-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500"
                          onClick={() => reviewDirectoryInputRef.current?.click()}
                        >
                          <FolderOpen className="h-4 w-4" />
                          选择审核表目录
                        </button>
                        {reviewedArtifact && (
                          <p className="mt-2 text-xs text-emerald-700">
                            已选择：{reviewedArtifact.label}（同步前会先上传并校验）
                          </p>
                        )}
                        {reviewUploadError && (
                          <p className="mt-2 text-xs text-destructive" role="alert">{reviewUploadError}</p>
                        )}
                        {mappingUploadMessage ? <p className="mt-2 text-xs text-emerald-700" role="status">{mappingUploadMessage}</p> : null}
                      </div>
                    )}

                    <Button
                      variant="outline"
                      className="w-full"
                      onClick={() => router.push('/history')}
                    >
                      <RefreshCw className="h-4 w-4 mr-2" />
                      查看历史任务
                    </Button>
                  </div>

                  <div className="border-t pt-4">
                    <h4 className="text-sm font-medium mb-2">审核说明</h4>
                    <ul className="text-xs text-muted-foreground space-y-1">
                      <li>• 下载单个审核表，或下载包含多个分类审核表的 ZIP</li>
                      <li>• 在 Excel 中审核每行参数</li>
                      <li>• 每份文件名需为目标飞书数据表名称，例如 E1倒换设备.xlsx</li>
                      <li>• 批量任务可上传审核后的 ZIP 或直接选择审核表目录，一次同步全部分类</li>
                      <li>• 「人工保留」为 TRUE 的行按「一级.二级.参数名称」创建字段</li>
                      <li>• 同时「是否新增」为 TRUE 时，对该字段整列填色，并把审核参数值覆盖写入全部现有记录</li>
                      <li>• 不创建新记录；同一字段存在不同审核参数值时，同步会在修改飞书前失败</li>
                    </ul>
                  </div>
                  </>}
                </CardContent>
              </Card>

              {taskResult?.parameters?.length ? (
                <ParameterTree parameters={taskResult.parameters} />
              ) : null}

              {taskResult?.images?.length ? (
                <ImagePreview taskId={taskId} images={taskResult.images} />
              ) : null}

              {/* 飞书同步区域 */}
              {!isFillTask && task?.lark_url && (
                <Card>
                  <CardHeader>
                    <CardTitle className="flex items-center gap-2">
                      <Cloud className="h-5 w-5 text-blue-500" />
                      飞书同步
                    </CardTitle>
                    <CardDescription>
                      按审核表文件名定位数据表并创建分层字段
                    </CardDescription>
                  </CardHeader>
                  <CardContent className="space-y-4">
                    {/* 认证状态 */}
                    <LarkCliAuth disabled={isSyncRunning} showBrowserState />

                    <Button
                      variant="outline"
                      className="min-h-11 w-full"
                      onClick={() => browserLoginMutation.mutate()}
                      disabled={browserLoginMutation.isPending || isSyncRunning}
                    >
                      {browserLoginMutation.isPending && <Loader2 className="mr-2 h-4 w-4 animate-spin" />}
                      {authStatus?.browser_login_state ? '重新登录填色浏览器' : '登录填色浏览器'}
                    </Button>
                    {browserLoginMessage && (
                      <p className="text-xs text-muted-foreground" role="status">{browserLoginMessage}</p>
                    )}

                    {/* 同步目标 */}
                    <div className="text-sm">
                      <span className="text-muted-foreground">同步目标：</span>
                      <a
                        href={task.lark_url}
                        target="_blank"
                        rel="noopener noreferrer"
                        className="text-blue-600 hover:underline break-all"
                      >
                        {task.lark_url}
                      </a>
                    </div>

                    <div className="space-y-2">
                      <div className="flex items-center justify-between gap-3 text-sm">
                        <span className="font-medium">新增字段填色</span>
                        <span className="text-muted-foreground">
                          {syncColors?.items.find((item) => item.token === selectedColor)?.name || '紫 2'}
                        </span>
                      </div>
                      <div className="overflow-x-auto rounded-lg border bg-white p-2">
                        <div className="grid min-w-[22rem] grid-cols-11 gap-1" role="group" aria-label="选择新增字段填色">
                          {syncColors?.items.map((color) => (
                            <button
                              key={color.token}
                              type="button"
                              className={`flex h-8 w-8 items-center justify-center rounded border transition-transform hover:scale-110 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500 focus-visible:ring-offset-2 ${
                                selectedColor === color.token ? 'border-slate-900 shadow-sm' : 'border-black/5'
                              }`}
                              style={{ backgroundColor: color.hex }}
                              aria-label={color.name}
                              aria-pressed={selectedColor === color.token}
                              title={color.name}
                              onClick={() => setSelectedColor(color.token)}
                              disabled={isSyncRunning}
                            >
                              {selectedColor === color.token && <Check className="h-4 w-4 text-slate-800" aria-hidden="true" />}
                            </button>
                          ))}
                        </div>
                      </div>
                      <p className="text-xs text-muted-foreground">默认淡紫色；仅本轮在飞书中新建的字段会应用所选整列颜色。</p>
                    </div>

                    <OverwriteExistingValuesSwitch
                      id="task-sync-overwrite-existing-values"
                      checked={overwriteExistingValues}
                      onCheckedChange={setOverwriteExistingValues}
                      disabled={syncMutation.isPending || isSyncRunning}
                    />

                    <FieldVisibilitySwitch
                      id="task-sync-wait-for-field-visibility"
                      checked={waitForFieldVisibility}
                      onCheckedChange={setWaitForFieldVisibility}
                      disabled={syncMutation.isPending || isSyncRunning}
                    />

                    {/* 同步按钮 */}
                    <Button
                      className="w-full"
                      onClick={handleSync}
                      disabled={
                        !authStatus?.authenticated ||
                        !authStatus?.browser_login_state ||
                        syncMutation.isPending ||
                        isSyncRunning ||
                        (isBatchReview && !reviewedArtifact) ||
                        (showUploadReview && !reviewedArtifact)
                      }
                    >
                      {syncMutation.isPending || isSyncRunning ? (
                        <>
                          <Loader2 className="h-4 w-4 mr-2 animate-spin" />
                          {syncMutation.isPending ? '正在启动...' : '同步中...'}
                        </>
                      ) : (
                        <>
                          <Cloud className="h-4 w-4 mr-2" />
                          同步到飞书
                        </>
                      )}
                    </Button>

                    {isSyncRunning && (
                      <div className="rounded-lg border p-4">
                        <ProgressStream
                          taskId={taskId}
                          initialSteps={task?.steps}
                          onSyncComplete={handleSyncComplete}
                          onSyncError={handleSyncError}
                        />
                      </div>
                    )}

                    {/* 同步结果 */}
                    {syncResult && (
                      <div
                        className={`p-4 rounded-lg ${
                          syncResult.success
                            ? 'bg-green-50 border border-green-200'
                            : 'bg-red-50 border border-red-200'
                        }`}
                      >
                        <div className="flex items-start gap-2">
                          {syncResult.success ? (
                            <Check className="h-5 w-5 text-green-500 flex-shrink-0" />
                          ) : (
                            <X className="h-5 w-5 text-red-500 flex-shrink-0" />
                          )}
                          <div>
                            <p className="font-medium">
                              {syncResult.success ? '同步成功' : '同步失败'}
                            </p>
                            <p className="text-sm text-muted-foreground mt-1">
                              {syncResult.message}
                            </p>
                            {syncResult.total > 0 && (
                              <div className="mt-3 grid grid-cols-2 gap-2 text-sm sm:grid-cols-4">
                                <div className="rounded-md border bg-white/70 p-2"><span className="block text-xs text-muted-foreground">处理字段</span>{syncResult.total}</div>
                                <div className="rounded-md border bg-white/70 p-2"><span className="block text-xs text-muted-foreground">创建字段</span>{Object.values(syncResult.categories).reduce((sum, item) => sum + item.fields_created.length, 0)}</div>
                                <div className="rounded-md border bg-white/70 p-2"><span className="block text-xs text-muted-foreground">整列赋值</span>{Object.values(syncResult.categories).reduce((sum, item) => sum + (item.values_filled?.length || 0), 0)}</div>
                                <div className="rounded-md border bg-white/70 p-2"><span className="block text-xs text-muted-foreground">更新记录</span>{Object.values(syncResult.categories).reduce((sum, item) => sum + (item.records_updated || 0), 0)}</div>
                              </div>
                            )}
                            {syncResult.errors.length > 0 && (
                              <div className="mt-2 text-sm text-red-600">
                                {syncResult.errors.map((err, i) => (
                                  <p key={i}>• {err.category}: {err.error}</p>
                                ))}
                              </div>
                            )}
                          </div>
                        </div>
                      </div>
                    )}
                  </CardContent>
                </Card>
              )}

              {/* 未配置飞书 URL */}
              {!isFillTask && !task?.lark_url && (
                <Card>
                  <CardContent className="py-6 text-center text-muted-foreground">
                    <Cloud className="h-8 w-8 mx-auto mb-2 opacity-50" />
                    <p>任务未配置飞书 URL，无法同步</p>
                    <p className="text-xs mt-1">请在创建任务时填写飞书多维表格链接</p>
                  </CardContent>
                </Card>
              )}

            </div>
          )}

          {/* 执行失败 */}
          {isError && (
            <Card>
              <CardHeader>
                <CardTitle className="flex items-center gap-2 text-destructive">
                  <X className="h-5 w-5" />
                  执行失败
                </CardTitle>
              </CardHeader>
              <CardContent className="space-y-4">
                <div className="bg-destructive/10 text-destructive p-4 rounded-md" role="alert">
                  <div className="flex items-start gap-2">
                    <AlertCircle className="h-5 w-5 flex-shrink-0 mt-0.5" />
                    <div>
                      <p className="font-medium">任务执行出错</p>
                      <p className="text-sm mt-1">{errorMessage || '未知错误'}</p>
                    </div>
                  </div>
                </div>

                <p className="text-sm text-muted-foreground">
                  {isFillTask
                    ? '重新发送后会重新执行失败任务。'
                    : '重新发送后会从失败位置继续，已成功处理的图片不会再次调用模型。'}
                </p>

                {isFillTask && task?.markdown_resume?.available && (
                  <div className="rounded-lg border border-amber-200 bg-amber-50 p-4">
                    <p className="text-sm font-medium text-amber-950">可从 Markdown 续跑</p>
                    <p className="mt-1 text-sm text-amber-900">
                      将从 {task.markdown_resume.start_sku} 起复用 {task.markdown_resume.markdown_count} 份已识别 Markdown，不重新找图或识图，仅补当前飞书空字段。
                    </p>
                    <Button
                      type="button"
                      className="mt-3 min-h-11 w-full"
                      disabled={resumeMarkdownMutation.isPending}
                      onClick={() => {
                        if (window.confirm('将创建并立即启动独立续跑子任务。原任务日志保持不变，子任务仅填写当前空字段，可能写入飞书。是否继续？')) {
                          resumeMarkdownMutation.mutate()
                        }
                      }}
                    >
                      {resumeMarkdownMutation.isPending ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <RefreshCw className="mr-2 h-4 w-4" />}
                      创建并开始 Markdown 续跑
                    </Button>
                  </div>
                )}
                {skuRerunCard}
                {manualSkuRerunCard}

                {canReopenMapping && (
                  <Button
                    variant="outline"
                    className="w-full"
                    onClick={() => reopenMappingMutation.mutate()}
                    disabled={reopenMappingMutation.isPending}
                  >
                    {reopenMappingMutation.isPending ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <ArrowLeft className="mr-2 h-4 w-4" />}
                    返回字段映射审核
                  </Button>
                )}

                <div className="flex flex-col gap-3 sm:flex-row">
                  <Button
                    className="flex-1"
                    onClick={() => retryMutation.mutate()}
                    disabled={retryMutation.isPending}
                  >
                    {retryMutation.isPending ? (
                      <Loader2 className="mr-2 h-4 w-4 animate-spin" aria-hidden="true" />
                    ) : (
                      <RefreshCw className="mr-2 h-4 w-4" aria-hidden="true" />
                    )}
                    {retryMutation.isPending ? '正在重新发送…' : '重新发送并继续任务'}
                  </Button>
                  <Button
                    variant="outline"
                    className="flex-1"
                    onClick={() => router.push('/')}
                  >
                    返回首页重试
                  </Button>
                  <Button
                    variant="outline"
                    className="flex-1"
                    onClick={() => router.push('/history')}
                  >
                    查看历史
                  </Button>
                </div>
              </CardContent>
            </Card>
          )}
        </div>
      </main>
      <Dialog.Root open={skuRerunOpen} onOpenChange={setSkuRerunOpen}>
        <Dialog.Portal>
          <Dialog.Overlay className="fixed inset-0 z-50 bg-slate-950/50" />
          <Dialog.Content className="fixed left-1/2 top-1/2 z-50 w-[calc(100%-2rem)] max-w-lg -translate-x-1/2 -translate-y-1/2 rounded-xl border bg-background p-6 shadow-xl focus:outline-none">
            <Dialog.Title className="text-lg font-semibold text-slate-950">按 SKU 重新找图重跑</Dialog.Title>
            <Dialog.Description className="mt-2 text-sm leading-6 text-muted-foreground">
              第一步校验 SKU、视图记录和图片路径；全部通过后才能创建独立重跑子任务。
            </Dialog.Description>
            <form
              className="mt-5 space-y-4"
              onSubmit={(event) => {
                event.preventDefault()
                if (!skuRerunValues.length) {
                  setSkuRerunError('请至少输入一个 SKU')
                  return
                }
                setSkuRerunError('')
                if (!skuRerunPreview) {
                  skuRerunPreflightMutation.mutate()
                } else if (skuRerunPreview.can_create) {
                  skuRerunMutation.mutate()
                }
              }}
            >
              <div className="space-y-2">
                <label htmlFor="sku-rerun-input" className="text-sm font-medium">SKU 列表</label>
                <Textarea
                  id="sku-rerun-input"
                  value={skuRerunInput}
                  onChange={(event) => { setSkuRerunInput(event.target.value); setSkuRerunPreview(null); setSkuRerunError('') }}
                  placeholder={'每行一个 SKU，或以逗号、空格分隔\n例如：100009900494\n100009900504'}
                  aria-describedby="sku-rerun-help"
                  aria-invalid={Boolean(skuRerunError)}
                  className="min-h-32 resize-y"
                  autoFocus
                />
                <p id="sku-rerun-help" className="text-xs text-muted-foreground">
                  已识别 {skuRerunValues.length} 个 SKU；重复输入会自动合并。
                </p>
                {skuRerunError ? <p role="alert" className="text-sm text-destructive">{skuRerunError}</p> : null}
              </div>
              {skuRerunPreview ? <div className="max-h-72 space-y-2 overflow-y-auto rounded-lg border bg-slate-50 p-3" aria-live="polite">
                {skuRerunPreview.warnings.map((warning) => <p key={warning} className="rounded-md bg-amber-50 p-2 text-xs text-amber-900"><AlertTriangle className="mr-1 inline h-3.5 w-3.5" />{warning}</p>)}
                {skuRerunPreview.items.map((item) => <div key={item.sku} className={`rounded-md border bg-white p-3 text-xs ${item.can_create ? 'border-emerald-200' : 'border-red-200'}`}>
                  <div className="flex items-center justify-between gap-2"><strong className="text-sm">{item.sku}</strong><span className={item.can_create ? 'text-emerald-700' : 'text-red-700'}>{item.can_create ? '校验通过' : item.reason}</span></div>
                  {item.can_create ? <><p className="mt-1 text-slate-600">{item.table_name} / {item.view_name}</p><p className="mt-1 break-all text-slate-500">{item.image_path}</p></> : null}
                </div>)}
              </div> : null}
              <div className="flex flex-col-reverse gap-2 sm:flex-row sm:justify-end">
                <Dialog.Close asChild>
                  <Button type="button" variant="outline" disabled={skuRerunMutation.isPending || skuRerunPreflightMutation.isPending}>取消</Button>
                </Dialog.Close>
                <Button type="submit" disabled={!skuRerunValues.length || skuRerunMutation.isPending || skuRerunPreflightMutation.isPending || Boolean(skuRerunPreview && !skuRerunPreview.can_create)}>
                  {skuRerunMutation.isPending || skuRerunPreflightMutation.isPending ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : skuRerunPreview ? <RefreshCw className="mr-2 h-4 w-4" /> : <Check className="mr-2 h-4 w-4" />}
                  {skuRerunMutation.isPending ? '正在创建并启动…' : skuRerunPreflightMutation.isPending ? '正在校验飞书记录…' : skuRerunPreview ? '确认创建并开始重跑' : '校验 SKU'}
                </Button>
              </div>
            </form>
          </Dialog.Content>
        </Dialog.Portal>
      </Dialog.Root>
      <ManualSkuRerunDialog
        taskId={taskId}
        open={manualSkuRerunOpen}
        onOpenChange={setManualSkuRerunOpen}
        onCreated={(childTaskId) => router.push(`/run/${childTaskId}`)}
      />
    </div>
  )
}
