'use client'

import { useEffect, useState } from 'react'
import * as Dialog from '@radix-ui/react-dialog'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { AlertCircle, Check, Loader2, LogIn, QrCode, RefreshCw, X } from 'lucide-react'
import { Button } from '@/components/ui/button'
import {
  checkSyncAuth,
  getLarkCliAuthLogin,
  LarkCliAuthLogin,
  startLarkCliAuthLogin,
} from '@/lib/api'

function accountLabel(name?: string | null, openId?: string | null) {
  return name || openId || '当前用户'
}

export function LarkCliAuth({ disabled = false, showBrowserState = false }: {
  disabled?: boolean
  showBrowserState?: boolean
}) {
  const queryClient = useQueryClient()
  const [open, setOpen] = useState(false)
  const [login, setLogin] = useState<LarkCliAuthLogin | null>(null)
  const { data: authStatus } = useQuery({
    queryKey: ['sync-auth'],
    queryFn: checkSyncAuth,
    retry: false,
  })
  const loginQuery = useQuery({
    queryKey: ['lark-cli-auth-login', login?.login_id],
    queryFn: () => getLarkCliAuthLogin(login!.login_id),
    enabled: Boolean(open && login?.login_id && login.status === 'pending'),
    refetchInterval: (query) => query.state.data?.status === 'pending' || !query.state.data ? 2000 : false,
    retry: false,
  })
  const startMutation = useMutation({
    mutationFn: startLarkCliAuthLogin,
    onSuccess: (response) => {
      setLogin(response)
      setOpen(true)
    },
  })

  const activeLogin = loginQuery.data || login
  useEffect(() => {
    if (activeLogin?.status !== 'authenticated') return
    queryClient.invalidateQueries({ queryKey: ['sync-auth'] })
  }, [activeLogin?.status, queryClient])

  const detail = startMutation.error
    ? ((startMutation.error as { response?: { data?: { detail?: string } } }).response?.data?.detail || '无法发起扫码授权')
    : ''

  return (
    <div className="space-y-3 rounded-lg border bg-slate-50 p-3 text-sm">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex items-center gap-2">
          {authStatus?.authenticated ? <Check className="h-4 w-4 text-emerald-600" aria-hidden="true" /> : <X className="h-4 w-4 text-destructive" aria-hidden="true" />}
          <span className={authStatus?.authenticated ? 'text-emerald-700' : 'text-destructive'}>
            {authStatus?.authenticated ? `CLI 已授权：${accountLabel(authStatus.user?.name, authStatus.user?.open_id)}` : authStatus?.cli_available === false ? '未找到 lark-cli' : 'CLI 尚未授权'}
          </span>
        </div>
        {!authStatus?.authenticated && authStatus?.cli_available !== false ? (
          <Button type="button" size="sm" variant="outline" onClick={() => startMutation.mutate()} disabled={disabled || startMutation.isPending}>
            {startMutation.isPending ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <QrCode className="mr-2 h-4 w-4" />}
            扫码授权登录
          </Button>
        ) : null}
      </div>

      {authStatus?.authenticated && authStatus.user ? (
        <p className="text-xs text-muted-foreground">
          用户状态：{authStatus.user.status || '已授权'}；令牌：{authStatus.user.token_status || (authStatus.user.verified ? '有效' : '待验证')}
          {authStatus.user.scopes.length ? `；权限：${authStatus.user.scopes.join('、')}` : ''}
        </p>
      ) : null}
      {!authStatus?.authenticated && authStatus?.error ? <p className="text-xs text-destructive" role="alert">{authStatus.error}</p> : null}
      {detail ? <p className="text-xs text-destructive" role="alert">{detail}</p> : null}

      {showBrowserState ? (
        <div className="flex items-center gap-2 border-t pt-3">
          {authStatus?.browser_login_state ? <Check className="h-4 w-4 text-emerald-600" aria-hidden="true" /> : <AlertCircle className="h-4 w-4 text-amber-600" aria-hidden="true" />}
          <span className={authStatus?.browser_login_state ? 'text-emerald-700' : 'text-amber-700'}>
            {authStatus?.browser_login_state ? '填色浏览器已初始化' : '填色浏览器尚未登录'}
          </span>
        </div>
      ) : null}

      <Dialog.Root open={open} onOpenChange={setOpen}>
        <Dialog.Portal>
          <Dialog.Overlay className="fixed inset-0 z-50 bg-slate-950/40 backdrop-blur-[1px]" />
          <Dialog.Content className="fixed left-1/2 top-1/2 z-50 w-[calc(100%-2rem)] max-w-sm -translate-x-1/2 -translate-y-1/2 rounded-xl border bg-white p-6 shadow-xl focus:outline-none">
            <Dialog.Title className="flex items-center gap-2 text-lg font-semibold"><LogIn className="h-5 w-5 text-primary" />扫码授权飞书 CLI</Dialog.Title>
            <Dialog.Description className="mt-2 text-sm text-muted-foreground">请使用飞书扫描二维码并确认“多维表格”授权。本窗口会自动检测完成状态。</Dialog.Description>
            {activeLogin?.status === 'pending' ? (
              <div className="mt-5 space-y-4">
                {activeLogin.qr_code_data_url ? <img className="mx-auto h-64 w-64 rounded-lg border bg-white p-2" src={activeLogin.qr_code_data_url} alt="飞书 CLI 授权二维码" /> : <div className="mx-auto flex h-64 w-64 items-center justify-center rounded-lg border"><Loader2 className="h-7 w-7 animate-spin text-primary" /></div>}
                {activeLogin.verification_url ? <a className="block break-all text-center text-xs text-primary underline" href={activeLogin.verification_url} target="_blank" rel="noopener noreferrer">无法扫码？打开授权链接</a> : null}
                <p className="flex items-center justify-center gap-2 text-xs text-muted-foreground"><Loader2 className="h-3.5 w-3.5 animate-spin" />正在等待扫码确认…</p>
              </div>
            ) : activeLogin?.status === 'authenticated' ? (
              <div className="mt-5 rounded-lg bg-emerald-50 p-4 text-sm text-emerald-800" role="status"><Check className="mr-2 inline h-4 w-4" />授权完成，当前页面已刷新登录状态。</div>
            ) : (
              <div className="mt-5 rounded-lg bg-red-50 p-4 text-sm text-destructive" role="alert">{activeLogin?.error || '授权未完成，请重新发起扫码。'}</div>
            )}
            <div className="mt-6 flex justify-end gap-2">
              {activeLogin?.status && activeLogin.status !== 'pending' ? <Button type="button" variant="outline" onClick={() => startMutation.mutate()} disabled={startMutation.isPending}><RefreshCw className="mr-2 h-4 w-4" />重新发起</Button> : null}
              <Dialog.Close asChild><Button type="button" variant="outline">关闭</Button></Dialog.Close>
            </div>
          </Dialog.Content>
        </Dialog.Portal>
      </Dialog.Root>
    </div>
  )
}
