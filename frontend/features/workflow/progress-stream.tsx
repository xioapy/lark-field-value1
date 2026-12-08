'use client'

import { useEffect, useState, useCallback, useRef } from 'react'
import { Check, Clock3, Loader2, X } from 'lucide-react'
import { Progress } from '@/components/ui/progress'
import { cn } from '@/lib/utils'
import { createSSEConnection, Task, TaskStep, SSECallback } from '@/lib/api'

interface ProgressStreamProps {
  taskId: string
  initialSteps?: TaskStep[]
  onComplete?: (data: any) => void
  onError?: (error: string) => void
  onCancelled?: (message: string) => void
  onSyncComplete?: (data: any) => void
  onSyncError?: (data: any) => void
  onAwaitingReview?: (data: any) => void
  onTaskUpdate?: (task: Task) => void
}

const STEP_NAMES: Record<string, string> = {
  image_process: '图片处理',
  extract: '大模型提取参数',
  merge: '合并参数',
  merge_extracted: '识图参数合并',
  merge_additional: '新增参数合并与映射完善',
  merge_parameters: '确定性参数合并',
  generate_review: '生成审核表',
  sync: '同步到飞书',
  read_records: '读取飞书记录',
  fill_values: '匹配并回填',
  review_mappings: '人工审核映射',
  prepare_fields: '准备飞书字段',
  apply_field_colors: '标记新增字段颜色',
  fill_empty_values: '空值补全',
  review_values: '参数值审核',
  generate_fill_log: '生成填写日志',
  read_import: '读取导入数据',
  review_order: '人工审核字段排序',
  generate_artifacts: '生成审核与导入 Excel',
}

interface TaskActivity {
  id: number
  kind: 'ocr' | 'llm' | 'selection' | string
  phase: 'started' | 'completed' | 'failed' | string
  scope?: string
  image_name?: string
  sku?: string
  category?: string
  current?: number
  total?: number
  message?: string
  elapsed_seconds?: number
  time: Date
}

const ACTIVITY_KIND_LABELS: Record<string, string> = {
  ocr: 'OCR',
  llm: '大模型',
  selection: '连续选图',
}

const ACTIVITY_PHASE_LABELS: Record<string, string> = {
  started: '进行中',
  completed: '已完成',
  failed: '失败',
}

const STEP_ORDER = ['image_process', 'extract', 'merge', 'merge_extracted', 'merge_additional', 'merge_parameters', 'generate_review', 'sync']

export function ProgressStream({
  taskId,
  initialSteps,
  onComplete,
  onError,
  onCancelled,
  onSyncComplete,
  onSyncError,
  onAwaitingReview,
  onTaskUpdate,
}: ProgressStreamProps) {
  const [logs, setLogs] = useState<{ step: string; message: string; time: Date; isError?: boolean }[]>([])
  const [currentStep, setCurrentStep] = useState<string | null>(null)
  const [stepProgress, setStepProgress] = useState(0)
  const [completedSteps, setCompletedSteps] = useState<string[]>([])
  const [activities, setActivities] = useState<TaskActivity[]>([])
  const activitySequence = useRef(0)

  useEffect(() => {
    if (!initialSteps) return

    setCompletedSteps(
      initialSteps.filter((step) => step.status === 'completed').map((step) => step.step)
    )
    const runningStep = initialSteps.find((step) => step.status === 'running')
    setCurrentStep(runningStep ? STEP_NAMES[runningStep.step] ?? runningStep.step : null)
    setStepProgress(runningStep?.progress ?? 0)
  }, [initialSteps])

  const handleMessage: SSECallback = useCallback((event) => {
    const { type, data } = event

    switch (type) {
      case 'step_start':
        setCurrentStep(getStepKey(data.step))
        setStepProgress(0)
        addLog(data.step, data.message || '开始...')
        break

      case 'step_progress':
        setStepProgress(data.progress || 0)
        if (data.message) {
          addLog(data.step, data.message)
        }
        break

      case 'step_complete':
        setCurrentStep(null)
        setStepProgress(100)
        addLog(data.step, data.message || '完成')
        setCompletedSteps((prev) => Array.from(new Set([...prev, getStepKey(data.step)])))
        break

      case 'step_error':
        setCurrentStep(null)
        addLog(data.step, `错误: ${data.error}`, true)
        onError?.(data.error)
        break

      case 'task_complete':
        onComplete?.(data)
        break

      case 'task_error':
        onError?.(data.error)
        break

      case 'task_cancelled':
        setCurrentStep(null)
        addLog('任务', data.message || '任务已取消')
        onCancelled?.(data.message || '任务已取消')
        break

      case 'task_awaiting_review':
        setCurrentStep(null)
        addLog('人工审核映射', data.message || '等待人工审核映射')
        onAwaitingReview?.(data)
        break

      case 'task_resumed':
        addLog('人工审核映射', data.message || '审核通过，任务继续执行')
        break

      case 'sync_complete':
        onSyncComplete?.(data)
        break

      case 'sync_error':
        onSyncError?.(data)
        break

      case 'log':
        addLog(data.step, data.message)
        break

      case 'activity':
        activitySequence.current += 1
        setActivities((prev) => [
          ...prev,
          { ...data, id: activitySequence.current, time: new Date() },
        ])
        break
    }
  }, [onComplete, onError, onCancelled, onSyncComplete, onSyncError, onAwaitingReview])

  const addLog = (step: string, message: string, isError = false) => {
    setLogs((prev) => [
      ...prev.slice(-99), // 保留最近100条
      { step, message, time: new Date(), isError }
    ])
  }

  const getStepKey = (name: string): string => {
    for (const [key, value] of Object.entries(STEP_NAMES)) {
      if (value === name) return key
    }
    return name
  }

  useEffect(() => {
    if (!taskId) return

    const cleanup = createSSEConnection(taskId, handleMessage)
    return cleanup
  }, [taskId, handleMessage])

  const getStepStatus = (stepKey: string) => {
    if (completedSteps.includes(stepKey)) return 'completed'
    if (currentStep === stepKey) return 'running'
    const persisted = initialSteps?.find((step) => step.step === stepKey)?.status
    if (persisted === 'failed') return 'failed'
    if (persisted === 'awaiting_review') return 'awaiting_review'
    return 'pending'
  }

  const stepOrder = initialSteps?.length ? initialSteps.map((step) => step.step) : STEP_ORDER
  const ocrStarted = activities.filter((item) => item.kind === 'ocr' && item.phase === 'started').length
  const ocrCompleted = activities.filter((item) => item.kind === 'ocr' && item.phase === 'completed').length
  const ocrFailed = activities.filter((item) => item.kind === 'ocr' && item.phase === 'failed').length
  const llmStarted = activities.filter((item) => item.kind === 'llm' && item.phase === 'started').length
  const llmCompleted = activities.filter((item) => item.kind === 'llm' && item.phase === 'completed').length
  const llmFailed = activities.filter((item) => item.kind === 'llm' && item.phase === 'failed').length

  return (
    <div className="space-y-4">
      {/* 步骤进度 */}
      <div className="space-y-3">
        {stepOrder.map((stepKey) => {
          const status = getStepStatus(stepKey)
          const isActive = currentStep === stepKey

          return (
            <div key={stepKey} className="space-y-1">
              <div className="flex items-center gap-3">
                {/* 状态图标 */}
                <div className="flex-shrink-0">
                  {status === 'completed' ? (
                    <div className="h-5 w-5 rounded-full bg-green-500 flex items-center justify-center">
                      <Check className="h-3 w-3 text-white" />
                    </div>
                  ) : status === 'running' ? (
                    <div className="h-5 w-5 rounded-full bg-primary flex items-center justify-center">
                      <Loader2 className="h-3 w-3 text-white animate-spin" />
                    </div>
                  ) : status === 'failed' ? (
                    <div className="h-5 w-5 rounded-full bg-destructive flex items-center justify-center">
                      <X className="h-3 w-3 text-white" />
                    </div>
                  ) : status === 'awaiting_review' ? (
                    <div className="flex h-5 w-5 items-center justify-center rounded-full bg-amber-500">
                      <Clock3 className="h-3 w-3 text-white" />
                    </div>
                  ) : (
                    <div className="h-5 w-5 rounded-full border-2 border-muted" />
                  )}
                </div>

                {/* 步骤名称 */}
                <span
                  className={cn(
                    'text-sm font-medium',
                    status === 'completed' && 'text-green-600',
                    status === 'running' && 'text-primary',
                    status === 'failed' && 'text-destructive',
                    status === 'awaiting_review' && 'text-amber-800',
                    status === 'pending' && 'text-muted-foreground'
                  )}
                >
                  {STEP_NAMES[stepKey] || stepKey}
                </span>

                {/* 进度百分比 */}
                {isActive && (
                  <span className="text-xs text-muted-foreground ml-auto">
                    {Math.round(stepProgress)}%
                  </span>
                )}
              </div>

              {/* 进度条 */}
              {isActive && (
                <div className="ml-8">
                  <Progress value={stepProgress} className="h-2" />
                </div>
              )}
            </div>
          )
        })}
      </div>

      {/* OCR 与模型请求逐条明细 */}
      <section className="space-y-2" aria-labelledby="activity-title">
        <div className="flex items-center justify-between gap-3">
          <h4 id="activity-title" className="text-sm font-medium">实时处理明细</h4>
          <span className="text-xs text-muted-foreground">本次任务 {activities.length} 条</span>
        </div>
        <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
          <div className="rounded-md border bg-muted/20 px-3 py-2">
            <div className="text-xs font-medium">OCR 识别</div>
            <div className="mt-1 text-xs text-muted-foreground">
              开始 {ocrStarted} · 完成 {ocrCompleted} · 失败 {ocrFailed}
            </div>
          </div>
          <div className="rounded-md border bg-muted/20 px-3 py-2">
            <div className="text-xs font-medium">大模型请求</div>
            <div className="mt-1 text-xs text-muted-foreground">
              已发送 {llmStarted} · 完成 {llmCompleted} · 失败 {llmFailed}
            </div>
          </div>
        </div>
        <div
          className="h-64 overflow-y-auto rounded-md border bg-background p-2"
          role="log"
          aria-live="polite"
          aria-relevant="additions"
        >
          {activities.length === 0 ? (
            <p className="p-1 text-xs text-muted-foreground">等待 OCR 或大模型请求...</p>
          ) : (
            activities.map((activity) => (
              <div
                key={activity.id}
                className={cn(
                  'grid grid-cols-[auto_1fr] gap-x-2 border-b px-1 py-2 text-xs last:border-b-0',
                  activity.phase === 'failed' && 'bg-destructive/5'
                )}
              >
                <div
                  className={cn(
                    'mt-0.5 h-2 w-2 rounded-full',
                    activity.phase === 'started' && 'bg-blue-500',
                    activity.phase === 'completed' && 'bg-green-500',
                    activity.phase === 'failed' && 'bg-destructive'
                  )}
                  aria-hidden="true"
                />
                <div className="min-w-0">
                  <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
                    <span className="font-medium">{ACTIVITY_KIND_LABELS[activity.kind] || activity.kind}</span>
                    <span className={cn(
                      'rounded px-1.5 py-0.5 text-[11px]',
                      activity.phase === 'started' && 'bg-blue-100 text-blue-800',
                      activity.phase === 'completed' && 'bg-green-100 text-green-800',
                      activity.phase === 'failed' && 'bg-destructive/10 text-destructive'
                    )}>
                      {ACTIVITY_PHASE_LABELS[activity.phase] || activity.phase}
                    </span>
                    <span className="ml-auto tabular-nums text-muted-foreground">
                      {activity.time.toLocaleTimeString()}
                    </span>
                  </div>
                  <div className="mt-1 break-all text-foreground">
                    {activity.image_name || activity.sku || '当前任务'}
                    {activity.current && activity.total ? `（${activity.current}/${activity.total}）` : ''}
                  </div>
                  {activity.message && (
                    <div className="mt-0.5 break-words text-muted-foreground">{activity.message}</div>
                  )}
                </div>
              </div>
            ))
          )}
        </div>
      </section>

      {/* 日志 */}
      <div className="mt-6">
        <h4 className="text-sm font-medium mb-2">执行日志</h4>
        <div className="border rounded-md bg-muted/30 p-3 h-48 overflow-y-auto font-mono text-xs">
          {logs.length === 0 ? (
            <p className="text-muted-foreground">等待执行...</p>
          ) : (
            logs.map((log, index) => (
              <div
                key={index}
                className={cn(
                  'py-0.5',
                  log.isError && 'text-destructive'
                )}
              >
                <span className="text-muted-foreground">
                  [{log.time.toLocaleTimeString()}]
                </span>{' '}
                <span className="text-primary">[{log.step}]</span>{' '}
                <span>{log.message}</span>
              </div>
            ))
          )}
        </div>
      </div>
    </div>
  )
}
