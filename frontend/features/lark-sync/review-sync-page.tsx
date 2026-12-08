'use client'

import { useEffect, useState } from 'react'
import { useRouter } from 'next/navigation'
import { useMutation, useQuery } from '@tanstack/react-query'
import {
  AlertCircle,
  ArrowLeft,
  Check,
  ClipboardCheck,
  Cloud,
  ExternalLink,
  FileSpreadsheet,
  Loader2,
  LogIn,
  Upload,
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { FieldVisibilitySwitch } from '@/features/field-review/field-visibility-switch'
import { OverwriteExistingValuesSwitch } from '@/features/value-fill/overwrite-existing-values-switch'
import { LarkCliAuth } from '@/features/lark-sync/lark-cli-auth'
import {
  checkSyncAuth,
  createSSEConnection,
  getSyncColors,
  startReviewSync,
  startReviewSyncBrowserLogin,
  SyncResult,
} from '@/lib/api'

function formatError(error: unknown, fallback: string): string {
  const detail = (error as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail
  if (typeof detail === 'string' && detail.trim()) return detail
  return fallback
}

export default function ReviewSyncPage() {
  const router = useRouter()
  const [name, setName] = useState('')
  const [larkUrl, setLarkUrl] = useState('')
  const [file, setFile] = useState<File | null>(null)
  const [selectedColor, setSelectedColor] = useState('basetoken-table-bg-purple-02')
  const [waitForFieldVisibility, setWaitForFieldVisibility] = useState(false)
  const [overwriteExistingValues, setOverwriteExistingValues] = useState(true)
  const [taskId, setTaskId] = useState('')
  const [progress, setProgress] = useState(0)
  const [logs, setLogs] = useState<string[]>([])
  const [result, setResult] = useState<SyncResult | null>(null)
  const [syncError, setSyncError] = useState('')
  const [isRunning, setIsRunning] = useState(false)

  const { data: authStatus, refetch: refetchAuth } = useQuery({
    queryKey: ['sync-auth'],
    queryFn: checkSyncAuth,
    retry: false,
  })
  const { data: syncColors } = useQuery({
    queryKey: ['sync-colors'],
    queryFn: getSyncColors,
  })

  useEffect(() => {
    if (syncColors?.default) setSelectedColor(syncColors.default)
  }, [syncColors?.default])

  const browserLoginMutation = useMutation({
    mutationFn: () => startReviewSyncBrowserLogin(larkUrl.trim()),
    onSuccess: (response) => {
      setSyncError('')
      setLogs((previous) => [...previous, response.message])
      window.setTimeout(() => refetchAuth(), 1500)
    },
    onError: (error) => setSyncError(formatError(error, '无法打开填色浏览器登录窗口')),
  })

  useEffect(() => {
    if (!taskId) return

    return createSSEConnection(taskId, (event) => {
      const data = event.data as Partial<SyncResult> & {
        message?: string
        error?: string
        progress?: number
      }
      if (event.type === 'step_start' || event.type === 'step_progress') {
        setProgress(data.progress ?? 0)
        const message = data.message
        if (message) setLogs((previous) => [...previous.slice(-49), message])
      }
      const logMessage = data.message
      if (event.type === 'log' && logMessage) {
        setLogs((previous) => [...previous.slice(-49), logMessage])
      }
      if (event.type === 'sync_complete') {
        setProgress(100)
        setResult(data as SyncResult)
        setIsRunning(false)
      }
      if (event.type === 'sync_error') {
        setProgress(0)
        setResult({
          success: false,
          message: data.message || data.error || '同步失败',
          total: data.total || 0,
          categories: data.categories || {},
          errors: data.errors || [],
        })
        setIsRunning(false)
      }
    })
  }, [taskId])

  const canStart = Boolean(
    file &&
    larkUrl.trim() &&
    authStatus?.authenticated &&
    authStatus?.browser_login_state &&
    !isRunning
  )

  const handleStart = async (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (!file || !canStart) return

    setIsRunning(true)
    setResult(null)
    setSyncError('')
    setProgress(0)
    setLogs(['正在上传并校验审核表...'])
    try {
      const response = await startReviewSync({
        file,
        larkUrl: larkUrl.trim(),
        colorToken: selectedColor,
        waitForFieldVisibility,
        overwriteExistingValues,
        name,
      })
      setTaskId(response.task_id)
      setLogs((previous) => [...previous, response.message])
    } catch (error) {
      setIsRunning(false)
      setSyncError(formatError(error, '审核表上传或同步启动失败'))
    }
  }

  const resetForm = () => {
    setName('')
    setFile(null)
    setTaskId('')
    setProgress(0)
    setLogs([])
    setResult(null)
    setSyncError('')
    setIsRunning(false)
    setWaitForFieldVisibility(false)
    setOverwriteExistingValues(true)
  }

  return (
    <div className="min-h-screen bg-gradient-to-b from-slate-50 to-white">
      <header className="sticky top-0 z-50 border-b bg-white/80 backdrop-blur-sm">
        <div className="container mx-auto flex items-center gap-4 px-4 py-4">
          <Button variant="ghost" size="sm" onClick={() => router.push('/')}>
            <ArrowLeft className="mr-2 h-4 w-4" />
            返回首页
          </Button>
          <h1 className="text-lg font-medium">审核表同步</h1>
        </div>
      </header>

      <main className="container mx-auto px-4 py-8">
        <div className="mx-auto max-w-3xl space-y-6">
          <section className="space-y-2 text-center">
            <div className="mx-auto flex h-12 w-12 items-center justify-center rounded-xl bg-primary/10 text-primary">
              <ClipboardCheck className="h-6 w-6" aria-hidden="true" />
            </div>
            <h2 className="text-3xl font-bold tracking-tight">直接同步审核表</h2>
            <p className="text-muted-foreground">
              上传已审核的文件，按现有规则创建飞书字段并为本轮新增字段填色。
            </p>
          </section>

          <Card>
            <CardHeader>
              <CardTitle>同步准备</CardTitle>
              <CardDescription>请先确认 OpenAPI 授权与填色浏览器登录态均可用。</CardDescription>
            </CardHeader>
            <CardContent className="space-y-4">
              <LarkCliAuth disabled={isRunning} showBrowserState />

              <div className="space-y-2">
                <label htmlFor="login-lark-url" className="text-sm font-medium">飞书多维表格 URL</label>
                <div className="flex flex-col gap-2 sm:flex-row">
                  <Input
                    id="login-lark-url"
                    type="url"
                    placeholder="https://xxx.feishu.cn/base/xxx"
                    value={larkUrl}
                    onChange={(event) => setLarkUrl(event.target.value)}
                    disabled={isRunning}
                  />
                  <Button
                    type="button"
                    variant="outline"
                    className="min-h-11 shrink-0"
                    onClick={() => browserLoginMutation.mutate()}
                    disabled={!larkUrl.trim() || browserLoginMutation.isPending || isRunning}
                  >
                    {browserLoginMutation.isPending ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <LogIn className="mr-2 h-4 w-4" />}
                    登录填色浏览器
                  </Button>
                </div>
                <p className="text-xs text-muted-foreground">首次同步或登录失效时，点击按钮完成飞书网页登录后再开始同步。</p>
              </div>
            </CardContent>
          </Card>

          <Card>
            <CardHeader>
              <CardTitle>上传并同步</CardTitle>
              <CardDescription>审核表文件名必须与目标飞书数据表同名；支持单个 .xlsx 或包含多份审核表的 .zip。</CardDescription>
            </CardHeader>
            <CardContent>
              <form onSubmit={handleStart} className="space-y-6">
                <div className="space-y-2">
                  <label htmlFor="review-sync-name" className="text-sm font-medium">同步任务名称（可选）</label>
                  <Input
                    id="review-sync-name"
                    placeholder="例如：E1倒换设备 8 月审核同步"
                    value={name}
                    onChange={(event) => setName(event.target.value)}
                    disabled={isRunning}
                  />
                </div>

                <div className="space-y-2">
                  <label htmlFor="review-sync-file" className="text-sm font-medium">
                    审核表 <span className="text-destructive" aria-hidden="true">*</span>
                  </label>
                  <input
                    id="review-sync-file"
                    type="file"
                    accept=".xlsx,.zip"
                    disabled={isRunning}
                    className="block w-full rounded-md border bg-background text-sm file:mr-4 file:min-h-11 file:border-0 file:bg-primary/10 file:px-4 file:font-medium file:text-primary hover:file:bg-primary/20 disabled:cursor-not-allowed disabled:opacity-50"
                    onChange={(event) => {
                      setFile(event.target.files?.[0] || null)
                      setSyncError('')
                    }}
                  />
                  {file ? (
                    <p className="flex items-center gap-2 text-xs text-emerald-700">
                      <FileSpreadsheet className="h-4 w-4" aria-hidden="true" />
                      已选择：{file.name}（{(file.size / 1024 / 1024).toFixed(2)} MB）
                    </p>
                  ) : (
                    <p className="text-xs text-muted-foreground">审核表需包含：一级、二级、参数名称、参数值、是否新增、人工保留。</p>
                  )}
                </div>

                <div className="space-y-3 rounded-xl border bg-slate-50/70 p-4">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div>
                      <p className="text-sm font-semibold">新增字段填色</p>
                      <p className="text-xs text-muted-foreground">「人工保留」和「是否新增」均为 TRUE 的字段会整列填色，并把审核参数值写入现有记录。</p>
                    </div>
                    <span className="text-sm text-muted-foreground">
                      {syncColors?.items.find((item) => item.token === selectedColor)?.name || '默认颜色'}
                    </span>
                  </div>
                  <div className="grid grid-cols-8 gap-2 sm:grid-cols-11" role="group" aria-label="选择新增字段填色">
                    {syncColors?.items.map((color) => (
                      <button
                        key={color.token}
                        type="button"
                        className={`flex h-11 w-11 items-center justify-center rounded-md border transition-transform duration-200 hover:scale-105 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 ${
                          selectedColor === color.token ? 'border-slate-900 shadow-sm' : 'border-black/10'
                        }`}
                        style={{ backgroundColor: color.hex }}
                        aria-label={color.name}
                        aria-pressed={selectedColor === color.token}
                        title={color.name}
                        onClick={() => setSelectedColor(color.token)}
                        disabled={isRunning}
                      >
                        {selectedColor === color.token && <Check className="h-4 w-4 text-slate-900" aria-hidden="true" />}
                      </button>
                    ))}
                  </div>
                </div>

                <OverwriteExistingValuesSwitch
                  id="review-sync-overwrite-existing-values"
                  checked={overwriteExistingValues}
                  onCheckedChange={setOverwriteExistingValues}
                  disabled={isRunning}
                />

                <FieldVisibilitySwitch
                  id="review-sync-wait-for-field-visibility"
                  checked={waitForFieldVisibility}
                  onCheckedChange={setWaitForFieldVisibility}
                  disabled={isRunning}
                />

                <Button type="submit" className="min-h-12 w-full" disabled={!canStart}>
                  {isRunning ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <Cloud className="mr-2 h-4 w-4" />}
                  {isRunning ? '同步中…' : '上传审核表并同步到飞书'}
                </Button>

                {!authStatus?.authenticated && <p className="text-center text-xs text-destructive" role="alert">请先完成 lark-cli 授权，再开始同步。</p>}
                {authStatus?.authenticated && !authStatus?.browser_login_state && <p className="text-center text-xs text-amber-700" role="alert">请填写飞书 URL 并登录填色浏览器。</p>}
                {syncError && <p className="text-sm text-destructive" role="alert">{syncError}</p>}
              </form>
            </CardContent>
          </Card>

          {isRunning && (
            <Card aria-live="polite">
              <CardHeader>
                <CardTitle className="flex items-center gap-2"><Loader2 className="h-5 w-5 animate-spin text-primary" />同步进度</CardTitle>
                <CardDescription>任务 ID：{taskId || '正在创建任务…'}</CardDescription>
              </CardHeader>
              <CardContent className="space-y-4">
                <div className="h-2 overflow-hidden rounded-full bg-muted" aria-label={`同步进度 ${Math.round(progress)}%`}>
                  <div className="h-full bg-primary transition-[width] duration-200 motion-reduce:transition-none" style={{ width: `${progress}%` }} />
                </div>
                <p className="text-right text-xs text-muted-foreground">{Math.round(progress)}%</p>
                <div className="h-44 overflow-y-auto rounded-md border bg-muted/30 p-3 font-mono text-xs">
                  {logs.map((log, index) => <p key={`${log}-${index}`} className="py-0.5">{log}</p>)}
                </div>
              </CardContent>
            </Card>
          )}

          {result && (
            <Card className={result.success ? 'border-emerald-200' : 'border-destructive/40'}>
              <CardHeader>
                <CardTitle className={`flex items-center gap-2 ${result.success ? 'text-emerald-700' : 'text-destructive'}`}>
                  {result.success ? <Check className="h-5 w-5" /> : <AlertCircle className="h-5 w-5" />}
                  {result.success ? '同步完成' : '同步失败'}
                </CardTitle>
                <CardDescription>{result.message}</CardDescription>
              </CardHeader>
              <CardContent className="space-y-4">
                {result.total > 0 && (
                  <div className="grid grid-cols-2 gap-3 text-sm sm:grid-cols-4">
                    <div className="rounded-lg border bg-muted/30 p-3"><span className="block text-xs text-muted-foreground">处理字段</span><strong className="text-lg tabular-nums">{result.total}</strong></div>
                    <div className="rounded-lg border bg-muted/30 p-3"><span className="block text-xs text-muted-foreground">创建字段</span><strong className="text-lg tabular-nums">{Object.values(result.categories).reduce((sum, item) => sum + item.fields_created.length, 0)}</strong></div>
                    <div className="rounded-lg border bg-muted/30 p-3"><span className="block text-xs text-muted-foreground">整列赋值</span><strong className="text-lg tabular-nums">{Object.values(result.categories).reduce((sum, item) => sum + (item.values_filled?.length || 0), 0)}</strong></div>
                    <div className="rounded-lg border bg-muted/30 p-3"><span className="block text-xs text-muted-foreground">更新记录</span><strong className="text-lg tabular-nums">{Object.values(result.categories).reduce((sum, item) => sum + (item.records_updated || 0), 0)}</strong></div>
                  </div>
                )}
                {result.errors.length > 0 && (
                  <div className="rounded-md bg-destructive/10 p-3 text-sm text-destructive" role="alert">
                    {result.errors.map((error, index) => <p key={`${error.category}-${index}`}>{error.category}：{error.error}</p>)}
                  </div>
                )}
                <div className="flex flex-col gap-3 sm:flex-row">
                  <Button type="button" className="min-h-11 flex-1" onClick={resetForm}><Upload className="mr-2 h-4 w-4" />继续同步其他审核表</Button>
                  <Button type="button" variant="outline" className="min-h-11 flex-1" onClick={() => router.push('/history')}><ExternalLink className="mr-2 h-4 w-4" />查看历史任务</Button>
                </div>
              </CardContent>
            </Card>
          )}
        </div>
      </main>
    </div>
  )
}
