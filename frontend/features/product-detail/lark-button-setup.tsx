'use client'

import { type ClipboardEvent, type FormEvent, useRef, useState } from 'react'
import { useMutation } from '@tanstack/react-query'
import { isAxiosError } from 'axios'
import { Loader2 } from 'lucide-react'

import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { setupLarkImageButtons } from '@/lib/api'

const statusLabels = {
  configured: '已配置并启用',
  existing: '已配置，已复用',
  skipped: '已跳过',
  failed: '配置失败',
}

export default function LarkButtonSetup() {
  const [url, setUrl] = useState('')
  const inFlight = useRef(false)
  const setup = useMutation({
    mutationFn: setupLarkImageButtons,
    onSettled: () => { inFlight.current = false },
  })

  function configure(link: string) {
    if (!link || inFlight.current) return
    inFlight.current = true
    setup.mutate(link)
  }

  function paste(event: ClipboardEvent<HTMLInputElement>) {
    const link = event.clipboardData.getData('text').trim()
    if (!/^https:\/\/\S+$/i.test(link)) return
    event.preventDefault()
    setUrl(link)
    configure(link)
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    configure(url.trim())
  }

  const results = setup.data?.tables
  const detail = isAxiosError(setup.error) ? setup.error.response?.data?.detail : undefined
  return (
    <Card>
      <CardHeader>
        <CardTitle>批量配置飞书生成按钮</CardTitle>
        <CardDescription>
          粘贴后，系统会为该多维表内所有含「商品编号」的数据表配置重跑工作流，把「生成」按钮、「请求状态」和「最新生成时间」排在参数列之前。
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-4">
        <form onSubmit={submit} className="flex flex-col gap-2 sm:flex-row">
          <Input
            aria-label="批量配置的飞书多维表链接"
            placeholder="粘贴飞书多维表链接"
            type="url"
            value={url}
            onChange={event => setUrl(event.target.value)}
            onPaste={paste}
            disabled={setup.isPending}
          />
          <Button type="submit" disabled={setup.isPending || !url.trim()}>
            {setup.isPending && <Loader2 className="mr-2 size-4 animate-spin" />}
            {setup.isPending ? '正在检查并配置数据表' : '开始配置'}
          </Button>
        </form>
        {setup.error && (
          <p role="alert" className="text-sm text-red-700">
            {typeof detail === 'string' ? detail : '批量配置未返回结果，可重新提交同一链接检查并继续配置。'}
          </p>
        )}
        {results && (
          <div aria-live="polite" className="space-y-2 text-sm">
            <p className="font-medium">
              共 {results.length} 张数据表，已配置 {results.filter(row => row.status === 'configured' || row.status === 'existing').length} 张，
              跳过 {results.filter(row => row.status === 'skipped').length} 张，失败 {results.filter(row => row.status === 'failed').length} 张
            </p>
            <ul className="max-h-80 divide-y overflow-auto rounded-md border">
              {results.map(row => (
                <li key={row.table_id} className="grid gap-1 px-3 py-2 sm:grid-cols-[minmax(160px,1fr)_minmax(230px,2fr)]">
                  <a href={row.url} target="_blank" rel="noreferrer" className="w-fit break-all text-blue-700 underline">
                    {row.table_name}
                  </a>
                  <span className={row.status === 'failed' ? 'text-red-700' : 'text-slate-700'}>
                    {statusLabels[row.status]}{row.message && ` · ${row.message}`}
                  </span>
                </li>
              ))}
            </ul>
          </div>
        )}
      </CardContent>
    </Card>
  )
}
