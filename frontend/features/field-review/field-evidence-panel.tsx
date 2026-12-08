'use client'

import { useEffect, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import * as Dialog from '@radix-ui/react-dialog'
import axios from 'axios'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import {
  getApiBase,
  getFieldInspectionDetail,
  getFieldInspectionInventory,
  getFieldRuleCategories,
  getMappingVersions,
  getSimilaritySuggestions,
  type FieldEvidenceItem,
} from '@/lib/api'
import { isCompleteParameterPath } from '@/lib/parameter-path'

const scopeName: Record<string, string> = {persistent: '持久', global: '普通全局', major: '大类', minor: '小类', category: '小类', source: '原字段', observed: '目录原字段'}

function inspectionHref(url: string): string {
  return /^\/api\/field-mapping-groups\/evidence\/[^/]+\/(image|markdown)$/.test(url) ? `${getApiBase().replace(/\/$/, '')}${url}` : ''
}

export function EvidenceFilePreview({title, description, markdown = '', image = ''}: {title: string; description: string; markdown?: string; image?: string}) {
  const [preview, setPreview] = useState<'markdown' | 'image' | null>(null)
  const [markdownText, setMarkdownText] = useState('')
  const [markdownStatus, setMarkdownStatus] = useState<'loading' | 'ready' | 'error'>('loading')
  const [imageStatus, setImageStatus] = useState<'loading' | 'ready' | 'error'>('loading')

  useEffect(() => {
    if (preview !== 'markdown' || !markdown) return
    const controller = new AbortController()
    setMarkdownStatus('loading')
    axios.get<string>(markdown, {signal: controller.signal, responseType: 'text', timeout: 60000})
      .then((response) => {setMarkdownText(response.data); setMarkdownStatus('ready')})
      .catch(() => {if (!controller.signal.aborted) setMarkdownStatus('error')})
    return () => controller.abort()
  }, [preview, markdown])

  const openMarkdown = () => {setMarkdownStatus('loading'); setMarkdownText(''); setPreview('markdown')}
  const openImage = () => {setImageStatus('loading'); setPreview('image')}
  return <>
    <p className="flex flex-wrap gap-x-3 gap-y-1">{markdown ? <button type="button" className="text-blue-700 underline" onClick={openMarkdown}>查看 MD</button> : <span className="text-slate-500">MD 未留存/不可访问</span>}{image ? <button type="button" className="text-blue-700 underline" onClick={openImage}>查看图片</button> : <span className="text-slate-500">图片未留存/不可访问</span>}</p>
    <Dialog.Root open={preview !== null} onOpenChange={(open) => {if (!open) setPreview(null)}}>
      <Dialog.Portal>
        <Dialog.Overlay className="fixed inset-0 z-50 bg-slate-950/60" />
        <Dialog.Content className="fixed left-1/2 top-1/2 z-50 flex max-h-[calc(100dvh-2rem)] w-[calc(100%-2rem)] max-w-6xl -translate-x-1/2 -translate-y-1/2 flex-col overflow-hidden rounded-xl border bg-white shadow-xl focus:outline-none">
          <div className="flex items-center justify-between gap-3 border-b p-4">
            <div className="min-w-0"><Dialog.Title className="text-base font-semibold">{preview === 'markdown' ? '逐图 Markdown' : '参数长图'} · {title}</Dialog.Title><Dialog.Description className="truncate text-xs text-slate-500">{description}</Dialog.Description></div>
            <Dialog.Close asChild><Button type="button" variant="outline" size="sm" aria-label="关闭证据预览">关闭</Button></Dialog.Close>
          </div>
          <div className="min-h-0 flex-1 overflow-auto p-4">
            {preview === 'markdown' ? <>
              {markdownStatus === 'loading' ? <p role="status">正在加载 Markdown…</p> : null}
              {markdownStatus === 'error' ? <p role="alert" className="text-red-700">Markdown 加载失败，请关闭后重试。</p> : null}
              {markdownStatus === 'ready' ? <pre className="whitespace-pre-wrap break-words font-mono text-sm leading-6">{markdownText}</pre> : null}
            </> : preview === 'image' ? <>
              {imageStatus === 'loading' ? <p role="status">正在加载图片…</p> : null}
              {imageStatus === 'error' ? <p role="alert" className="text-red-700">图片加载失败，请关闭后重试。</p> : null}
              {/* 证据文件由受限接口返回，保持原图尺寸与纵横比以便检查长图。 */}
              {image ? <img src={image} alt={`${title} 的参数长图`} className={`mx-auto h-auto max-w-full object-contain ${imageStatus === 'error' ? 'hidden' : ''}`} onLoad={() => setImageStatus('ready')} onError={() => setImageStatus('error')} /> : null}
            </> : null}
          </div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  </>
}

function EvidenceRow({item, onScope}: {item: FieldEvidenceItem; onScope: () => void}) {
  const markdown = item.markdown_available && item.markdown_url === `/api/field-mapping-groups/evidence/${item.evidence_id}/markdown`
    ? `/api/field-evidence/${encodeURIComponent(item.evidence_id)}/markdown` : ''
  const image = item.image_available ? inspectionHref(item.image_url) : ''

  return <div className="space-y-1 rounded border bg-slate-50 p-2 text-xs">
    <div className="flex flex-wrap items-center justify-between gap-2"><strong>SKU {item.sku || '未记录'}</strong><Button size="sm" variant="ghost" className="h-6 px-2 text-xs" onClick={onScope} disabled={!item.major || !item.minor}>查看此品类映射</Button></div>
    <p className="break-all">原路径：{item.source_path}</p>
    <p>{item.major || '未记录大类'} / {item.minor || '未记录小类'} · 参数值：<span className="break-all font-medium">{item.parameter_value || '空值'}</span></p>
    <p className="break-all text-slate-600">来源：{item.source_table_name || '未记录数据表'}{item.source_task_id ? ` · 任务 ${item.source_task_id}` : ''}{item.source_file ? ` · ${item.source_file}` : ''}</p>
    <EvidenceFilePreview title={`SKU ${item.sku || '未记录'}`} description={item.source_path} markdown={markdown} image={image} />
    {item.historical_standard_path_override ? <p className="break-all text-amber-700">历史单 SKU 覆盖：{item.historical_standard_path_override}（优先于当前规则）</p> : null}

  </div>
}

export function FieldEvidencePanel({sourcePath, initialMajor, initialMinor, onSourceSelect, onOpenGroup}: {
  sourcePath: string
  initialMajor: string
  initialMinor: string
  onSourceSelect: (source: string) => void
  onOpenGroup: (groupId: string) => void
}) {
  const [input, setInput] = useState(sourcePath)
  const [lookupText, setLookupText] = useState(sourcePath)
  const [inventoryCursors, setInventoryCursors] = useState([''])
  const [inventoryPage, setInventoryPage] = useState(0)
  const [major, setMajor] = useState(initialMajor)
  const [minor, setMinor] = useState(initialMinor)
  const [cursors, setCursors] = useState([''])
  const [page, setPage] = useState(0)
  useEffect(() => { setInput(sourcePath); setLookupText(sourcePath); setInventoryCursors(['']); setInventoryPage(0); setCursors(['']); setPage(0) }, [sourcePath])
  useEffect(() => { setMajor(initialMajor); setMinor(initialMinor) }, [initialMajor, initialMinor])

  const categories = useQuery({queryKey: ['field-rule-categories'], queryFn: getFieldRuleCategories})
  const inventory = useQuery({queryKey: ['field-inspection-inventory', lookupText, inventoryCursors[inventoryPage]], queryFn: () => getFieldInspectionInventory(lookupText, inventoryCursors[inventoryPage]), enabled: lookupText.length >= 2})
  const validSource = isCompleteParameterPath(sourcePath)
  const inspection = useQuery({queryKey: ['field-inspection-detail', sourcePath, major, minor, cursors[page]], queryFn: () => getFieldInspectionDetail(sourcePath, major, minor, cursors[page]), enabled: validSource})
  const evidence = inspection.data?.evidence
  const effective = inspection.data?.effective
  const suggestions = useQuery({queryKey: ['field-inspection-suggestions', sourcePath], queryFn: () => getSimilaritySuggestions(sourcePath), enabled: validSource})
  const versions = useQuery({queryKey: ['mapping-versions'], queryFn: getMappingVersions, enabled: validSource})
  const minors = categories.data?.items.filter((item) => item.major === major) || []
  const inspect = () => {
    const value = input.trim()
    setLookupText(value)
    setInventoryCursors([''])
    setInventoryPage(0)
    if (isCompleteParameterPath(value)) onSourceSelect(value)
  }

  return <Card id="field-evidence" className="mx-4 mt-4 max-w-[1568px] lg:mx-auto">
    <CardHeader className="p-4"><CardTitle className="text-base">字段证据</CardTitle><CardDescription>搜索原路径，逐项核对 SKU 来源和当前规则预览</CardDescription></CardHeader>
    <CardContent className="space-y-4 p-4 pt-0">
      <div className="flex flex-wrap gap-2"><Input aria-label="搜索原字段路径" className="min-w-64 flex-1" placeholder="一级.二级.参数名，或输入关键词搜索" value={input} onChange={(event) => setInput(event.target.value)} onKeyDown={(event) => {if (event.key === 'Enter') inspect()}} /><Button onClick={inspect}>查询字段</Button></div>
      {inventory.isLoading ? <p className="text-sm text-slate-500">正在查找字段…</p> : null}
      {inventory.isError ? <p role="alert" className="text-sm text-red-700">字段搜索失败，请重试。</p> : null}
      {inventory.data?.inventory && lookupText ? <div className="space-y-2"><p className="text-xs text-slate-500">匹配 {inventory.data.inventory.total} 条字段记录，点击原路径查看证据。</p><div className="flex flex-wrap gap-2">{Array.from(new Set(inventory.data.inventory.items.map((item) => item.source_path))).map((path) => <Button key={path} size="sm" variant={sourcePath === path ? 'default' : 'outline'} className="h-auto max-w-full whitespace-normal break-all text-left" onClick={() => onSourceSelect(path)}>{path}</Button>)}</div>{!inventory.data.inventory.items.length ? <p className="text-sm text-slate-500">没有匹配的字段记录。完整原路径仍可直接查询历史 SKU 证据。</p> : null}{inventory.data.inventory.total > 20 ? <div className="flex items-center gap-2"><Button size="sm" variant="outline" disabled={inventoryPage === 0} onClick={() => setInventoryPage(inventoryPage - 1)}>上一页</Button><span className="text-xs text-slate-500">第 {inventoryPage + 1} 页</span><Button size="sm" variant="outline" disabled={!inventory.data?.inventory?.next_cursor} onClick={() => {const next = inventory.data?.inventory?.next_cursor; if (next) {setInventoryCursors((old) => [...old.slice(0, inventoryPage + 1), next]); setInventoryPage(inventoryPage + 1)}}}>下一页</Button></div> : null}</div> : null}
      {!sourcePath ? <p className="rounded border border-dashed p-4 text-sm text-slate-500">请选择上方的原路径，或输入完整的“一级.二级.参数名”。</p> : !validSource ? <p role="alert" className="text-sm text-amber-700">原路径需要包含一级、二级和参数名。</p> : <>
        <p className="break-all text-sm font-medium">当前原路径：{sourcePath}</p>
        <div className="grid gap-4 xl:grid-cols-2">
          <section className="space-y-2 rounded-lg border p-3" aria-label="SKU 来源证据">
            <h3 className="text-sm font-semibold">SKU 与来源 {evidence ? `· 共 ${evidence.total} 条 · V${inspection.data?.version}` : ''}</h3>
            {inspection.isLoading ? <p className="text-sm text-slate-500">正在加载 SKU 证据…</p> : null}
            {inspection.isError ? <p role="alert" className="text-sm text-red-700">SKU 证据加载失败，请重试。</p> : null}
            {evidence && !evidence.items.length ? <p className="text-sm text-slate-500">当前没有可追溯的 SKU 记录。</p> : null}
            {evidence?.items.map((item) => <EvidenceRow key={item.evidence_id} item={item} onScope={() => {setMajor(item.major); setMinor(item.minor)}} />)}
            {evidence && evidence.total > 0 ? <div className="flex items-center gap-2"><Button size="sm" variant="outline" disabled={page === 0} onClick={() => setPage(page - 1)}>上一页</Button><span className="text-xs text-slate-500">第 {page + 1} 页</span><Button size="sm" variant="outline" disabled={!evidence.next_cursor} onClick={() => {if (evidence.next_cursor) {setCursors((old) => [...old.slice(0, page + 1), evidence.next_cursor!]); setPage(page + 1)}}}>下一页</Button></div> : null}
          </section>
          <section className="space-y-2 rounded-lg border p-3" aria-label="分类规则生效链">
            <h3 className="text-sm font-semibold">分类规则生效链</h3>
            <div className="flex flex-wrap gap-2"><select aria-label="选择大类" className="h-9 min-w-40 rounded-md border bg-white px-2 text-sm" value={major} onChange={(event) => {setMajor(event.target.value); setMinor('')}}><option value="">选择大类</option>{categories.data?.majors.map((item) => <option key={item.major} value={item.major}>{item.major}</option>)}</select><select aria-label="选择小类" className="h-9 min-w-40 rounded-md border bg-white px-2 text-sm" value={minor} onChange={(event) => setMinor(event.target.value)} disabled={!major}><option value="">选择小类</option>{minors.map((item) => <option key={`${item.major}/${item.minor}`} value={item.minor}>{item.minor}</option>)}</select></div>
            {categories.isError ? <p role="alert" className="text-sm text-red-700">分类列表加载失败。</p> : null}
            {!major || !minor ? <p className="text-sm text-slate-500">选择大类和小类，或点击左侧记录的“查看此品类映射”。</p> : null}
            {inspection.isLoading && major && minor ? <p className="text-sm text-slate-500">正在计算各层规则…</p> : null}
            {inspection.isError && major && minor ? <p role="alert" className="text-sm text-red-700">生效链加载失败，请重试。</p> : null}
            {effective ? <><p className="rounded bg-blue-50 p-2 text-sm font-medium text-blue-900">当前规则预览：{effective.effective.scope === 'unmapped' ? '未匹配／不产生标准字段' : effective.effective.action === 'delete' ? '删除字段' : effective.effective.target_path || sourcePath} · {scopeName[effective.effective.scope] || (effective.effective.scope === 'unmapped' ? '无规则' : effective.effective.scope)} · V{inspection.data?.version}</p><p className="text-xs text-slate-500">历史单 SKU 覆盖如有记录，会优先于当前规则影响详情页显示。</p><ol className="space-y-1">{effective.layers.map((layer, index) => <li key={`${layer.scope}-${index}`} className={`rounded border p-2 text-xs ${layer.active ? 'border-blue-300 bg-blue-50' : 'bg-slate-50 text-slate-600'}`}><span className="font-semibold">{scopeName[layer.scope] || layer.scope}</span> · {layer.mode || '无规则'}{layer.target_path ? ` → ${layer.action === 'delete' ? '删除' : layer.target_path}` : ''}{layer.active ? ' · 当前生效' : ''}{layer.group_id ? <Button size="sm" variant="link" className="h-auto px-1 text-xs" onClick={() => onOpenGroup(layer.group_id!)}>打开组详情</Button> : null}</li>)}</ol></> : null}
          </section>
        </div>
        <details className="rounded-lg border p-3"><summary className="cursor-pointer text-sm font-semibold">候选组与最近版本</summary><div className="mt-3 grid gap-4 md:grid-cols-2"><div className="space-y-1"><h3 className="text-xs font-semibold">文本相似候选</h3>{suggestions.isLoading ? <p className="text-xs text-slate-500">正在查询候选…</p> : null}{suggestions.isError ? <p role="alert" className="text-xs text-red-700">候选组查询失败。</p> : null}{suggestions.data?.items.map((item) => <Button key={item.group_id} size="sm" variant="outline" className="h-auto w-full justify-start whitespace-normal break-all text-left" onClick={() => onOpenGroup(item.group_id)}>{item.target_path} · 相似度 {item.score}</Button>)}{suggestions.data && !suggestions.data.items.length ? <p className="text-xs text-slate-500">没有候选组。</p> : null}</div><div className="space-y-1"><h3 className="text-xs font-semibold">最近版本</h3>{versions.isLoading ? <p className="text-xs text-slate-500">正在加载版本…</p> : null}{versions.isError ? <p role="alert" className="text-xs text-red-700">版本历史加载失败。</p> : null}{versions.data?.items.slice(0, 5).map((version) => <p key={version.version} className="text-xs">V{version.version} · {version.action} · {version.created_at}</p>)}{versions.data && !versions.data.items.length ? <p className="text-xs text-slate-500">暂无历史版本。</p> : null}</div></div></details>
      </>}
    </CardContent>
  </Card>
}
