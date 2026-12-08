'use client'

import { useMemo, useState } from 'react'
import Link from 'next/link'
import { useQuery } from '@tanstack/react-query'
import { ArrowLeft, Database, FolderTree, Search, Tags } from 'lucide-react'

import { CategoryReviewPanel } from '@/features/field-review/category-review-panel'
import { LegacyMigrationConflictPanel } from '@/features/field-review/legacy-migration-conflict-panel'
import { OriginalParameterButton } from '@/features/parameter-extraction/original-parameter-button'
import { SearchCombobox } from '@/components/search-combobox'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import {
  getDetailCategories,
  getDesignSyncStatus,
  getDetailPathOptions,
  getDetailSku,
  searchDetailSkus,
} from '@/lib/api'
import { cn, formatDate } from '@/lib/utils'


function contains(items: string[], query: string, selected = '') {
  const normalized = (query === selected ? '' : query).replace(/\s+/g, '').toLocaleLowerCase()
  return normalized
    ? items.filter((item) => item.replace(/\s+/g, '').toLocaleLowerCase().includes(normalized))
    : items
}


function OriginalParameterNames({ names, standardName, standardPath, query = '' }: { names: string[]; standardName: string; standardPath: string; query?: string }) {
  const matching = query.trim() ? contains(names, query) : []
  const priority = Array.from(new Set([...names.filter((name) => name === standardName), ...matching]))
  const ordered = [...priority, ...names.filter((name) => !priority.includes(name))]
  const visibleCount = Math.max(5, priority.length)
  const renderName = (name: string) => <OriginalParameterButton key={name} name={name} standardPath={standardPath} sameName={name === standardName} matched={matching.includes(name)} />
  if (!names.length) return <span className="text-slate-400">—</span>
  return <div className="text-sm font-normal text-slate-600">
    <div className="flex flex-wrap gap-1.5 break-all">{ordered.slice(0, visibleCount).map(renderName)}</div>
    {ordered.length > visibleCount ? <details className="group mt-2">
      <summary className="w-fit cursor-pointer rounded text-blue-700 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500"><span className="group-open:hidden">展开其余 {ordered.length - visibleCount} 个</span><span className="hidden group-open:inline">收起</span></summary>
      <div className="mt-2 flex flex-wrap gap-1.5 break-all">{ordered.slice(visibleCount).map(renderName)}</div>
    </details> : null}
  </div>
}


const designViewer = process.env.NEXT_PUBLIC_DESIGN_VIEWER === 'true'

export default function DetailCatalogPage() {
  const syncStatus = useQuery({
    queryKey: ['design-sync-status'], queryFn: getDesignSyncStatus,
    enabled: process.env.NEXT_PUBLIC_DESIGN_SERVER === 'true', refetchInterval: 15_000,
  })
  const [mode, setMode] = useState<'path' | 'sku' | 'review'>('path')
  const [major, setMajor] = useState('')
  const [minor, setMinor] = useState('')
  const [primary, setPrimary] = useState('')
  const [secondary, setSecondary] = useState('')
  const [name, setName] = useState('')
  const [majorQuery, setMajorQuery] = useState('')
  const [minorQuery, setMinorQuery] = useState('')
  const [primaryQuery, setPrimaryQuery] = useState('')
  const [secondaryQuery, setSecondaryQuery] = useState('')
  const [nameQuery, setNameQuery] = useState('')
  const [selectedNameQuery, setSelectedNameQuery] = useState('')
  const [sku, setSku] = useState('')
  const [skuQuery, setSkuQuery] = useState('')

  const categoriesQuery = useQuery({
    queryKey: ['detail-categories'],
    queryFn: getDetailCategories,
    staleTime: 30_000,
    refetchInterval: (query) => query.state.data?.index?.stale ? 1500 : designViewer ? 15_000 : false,
  })
  const majorOptions = useMemo(
    () => contains((categoriesQuery.data?.items || []).map((item) => item.major), majorQuery, major),
    [categoriesQuery.data, majorQuery, major],
  )
  const minorOptions = useMemo(() => {
    const values = categoriesQuery.data?.items.find((item) => item.major === major)?.minors || []
    return contains(values, minorQuery, minor)
  }, [categoriesQuery.data, major, minorQuery, minor])

  const primaryOptionsQuery = useQuery({
    queryKey: ['detail-paths', major, minor, 'primary'],
    queryFn: () => getDetailPathOptions({ major, minor, level: 'primary' }),
    enabled: Boolean(major && minor),
    staleTime: 30_000,
    refetchInterval: (query) => query.state.data?.index?.stale ? 1500 : designViewer ? 15_000 : false,
  })
  const secondaryOptionsQuery = useQuery({
    queryKey: ['detail-paths', major, minor, 'secondary', primary],
    queryFn: () => getDetailPathOptions({ major, minor, level: 'secondary', primary }),
    enabled: Boolean(major && minor && primary),
    staleTime: 30_000,
    refetchInterval: (query) => query.state.data?.index?.stale ? 1500 : designViewer ? 15_000 : false,
  })
  const nameOptionsQuery = useQuery({
    queryKey: ['detail-paths', major, minor, 'name', primary, secondary],
    queryFn: () => getDetailPathOptions({ major, minor, level: 'name', primary, secondary }),
    enabled: Boolean(major && minor && primary),
    staleTime: 30_000,
    refetchInterval: (query) => query.state.data?.index?.stale ? 1500 : designViewer ? 15_000 : false,
  })
  const skuOptionsQuery = useQuery({
    queryKey: ['detail-skus', skuQuery === sku ? '' : skuQuery],
    queryFn: () => searchDetailSkus(skuQuery === sku ? '' : skuQuery),
    refetchInterval: designViewer ? 15_000 : false,
  })
  const skuDetailQuery = useQuery({
    queryKey: ['detail-sku', sku],
    queryFn: () => getDetailSku(sku),
    enabled: Boolean(sku),
    refetchInterval: designViewer ? 15_000 : false,
  })

  const clearBelowMajor = () => {
    setMinor(''); setMinorQuery(''); setPrimary(''); setPrimaryQuery('')
    setSecondary(''); setSecondaryQuery(''); setName(''); setNameQuery(''); setSelectedNameQuery('')
  }
  const clearBelowMinor = () => {
    setPrimary(''); setPrimaryQuery(''); setSecondary(''); setSecondaryQuery(''); setName(''); setNameQuery(''); setSelectedNameQuery('')
  }
  const clearBelowPrimary = () => {
    setSecondary(''); setSecondaryQuery(''); setName(''); setNameQuery(''); setSelectedNameQuery('')
  }
  const clearBelowSecondary = () => { setName(''); setNameQuery(''); setSelectedNameQuery('') }
  const primaryOptions = useMemo(
    () => contains(primaryOptionsQuery.data?.items || [], primaryQuery, primary),
    [primaryOptionsQuery.data, primaryQuery, primary],
  )
  const secondaryOptions = useMemo(
    () => contains(secondaryOptionsQuery.data?.items || [], secondaryQuery, secondary),
    [secondaryOptionsQuery.data, secondaryQuery, secondary],
  )
  const nameSearch = nameQuery === name ? '' : nameQuery
  const candidatePaths = (nameOptionsQuery.data?.paths || []).filter((item) =>
    contains([item.name, ...(item.source_names || [])], nameSearch).length > 0,
  )
  const nameOptions = Array.from(new Set(candidatePaths.map((item) => item.name)))
  // ponytail: 候选按名称重复扫描；单类字段量明显增长时改为一次分组。
  const nameOptionDescriptions = Object.fromEntries(nameOptions.map((option) => {
    const aliases = Array.from(new Set(candidatePaths.filter((item) => item.name === option).flatMap((item) => item.source_names || [])))
    const matching = nameSearch ? contains(aliases, nameSearch) : []
    const preview = [...matching, ...aliases.filter((alias) => !matching.includes(alias))].slice(0, Math.max(5, matching.length))
    return [option, preview.length ? `原：${preview.join('、')}` : '']
  }))
  const resultSearch = name ? selectedNameQuery : nameQuery
  const visiblePaths = (nameOptionsQuery.data?.paths || []).filter((item) =>
    (!name || item.name === name) && contains([item.name, ...(item.source_names || [])], resultSearch).length > 0,
  )
  const indexStatus = nameOptionsQuery.data?.index
    || secondaryOptionsQuery.data?.index
    || primaryOptionsQuery.data?.index
    || categoriesQuery.data?.index

  return (
    <main className="min-h-dvh bg-slate-50 text-slate-950">
      <header className="border-b bg-white">
        <div className="mx-auto flex max-w-7xl items-center gap-3 px-4 py-4 lg:px-6">
          {!designViewer ? <Button asChild variant="ghost" size="icon"><Link href="/" aria-label="返回首页"><ArrowLeft className="h-4 w-4" /></Link></Button> : null}
          <div>
            <h1 className="text-xl font-bold">详情页字段查询</h1>
            <p className="text-sm text-slate-500">按标准路径或 SKU 查看设计可用字段{designViewer ? ' · 已审核数据每 15 秒自动刷新' : ''}</p>
            {process.env.NEXT_PUBLIC_DESIGN_SERVER === 'true' ? <p role="status" className="mt-1 text-sm text-slate-600">
              {syncStatus.isError ? '暂时无法获取同步状态' : !syncStatus.data ? '正在读取同步状态…' : !syncStatus.data.ready ? '尚未收到数据，请在本机运行“立即同步”' : <>
                数据更新至 {formatDate(syncStatus.data.data_time!)} · 最近检查 {syncStatus.data.checked_at ? formatDate(syncStatus.data.checked_at) : '尚未检查'}
                {syncStatus.data.delayed ? ' · 同步延迟，当前展示上次数据' : ''}
              </>}
            </p> : null}
          </div>
        </div>
      </header>

      <div className="mx-auto max-w-7xl space-y-5 p-4 lg:p-6">
        <div className={cn('grid rounded-xl border bg-white p-1', designViewer ? 'grid-cols-2' : 'grid-cols-3')} role="tablist" aria-label="查询方式">
          <button type="button" role="tab" aria-selected={mode === 'path'} onClick={() => setMode('path')} className={cn('flex min-h-11 items-center justify-center gap-2 rounded-lg text-sm font-medium focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500', mode === 'path' ? 'bg-blue-600 text-white' : 'text-slate-600 hover:bg-slate-50')}><FolderTree className="h-4 w-4" />按标准路径</button>
          <button type="button" role="tab" aria-selected={mode === 'sku'} onClick={() => setMode('sku')} className={cn('flex min-h-11 items-center justify-center gap-2 rounded-lg text-sm font-medium focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500', mode === 'sku' ? 'bg-blue-600 text-white' : 'text-slate-600 hover:bg-slate-50')}><Search className="h-4 w-4" />按 SKU</button>
          {!designViewer ? <button type="button" role="tab" aria-selected={mode === 'review'} onClick={() => setMode('review')} className={cn('flex min-h-11 items-center justify-center gap-2 rounded-lg text-sm font-medium focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500', mode === 'review' ? 'bg-blue-600 text-white' : 'text-slate-600 hover:bg-slate-50')}><Tags className="h-4 w-4" />分类处理</button> : null}
        </div>

        {mode === 'path' ? (
          <Card role="tabpanel">
            <CardHeader><CardTitle>标准字段路径</CardTitle><CardDescription>选择一级标题即可查看全部参数，可继续按二级标题和参数名称筛选。候选仅来自该小类已审核 SKU。</CardDescription></CardHeader>
            <CardContent className="space-y-6">
              {indexStatus?.stale ? <div className={`rounded-lg border px-4 py-3 text-sm ${indexStatus.status === 'failed' ? 'border-red-200 bg-red-50 text-red-800' : 'border-amber-200 bg-amber-50 text-amber-900'}`}>{indexStatus.status === 'failed' ? `路径索引更新失败，当前继续使用上一版本。${indexStatus.error ? ` ${indexStatus.error}` : ''}` : indexStatus.active_generation ? '路径索引正在后台更新，当前展示上一版本；完成后会自动刷新。' : '首次路径索引正在构建，完成后会自动显示候选。'}</div> : null}
              <div className="grid gap-4 md:grid-cols-2 xl:grid-cols-5">
                <SearchCombobox label="大类" value={major} query={majorQuery} options={majorOptions} placeholder="搜索大类" loading={categoriesQuery.isLoading} error={categoriesQuery.isError} onQueryChange={(value) => { setMajorQuery(value); if (value !== major) { setMajor(''); clearBelowMajor() } }} onSelect={(value) => { setMajor(value); setMajorQuery(value); clearBelowMajor() }} />
                <SearchCombobox label="小类" value={minor} query={minorQuery} options={minorOptions} placeholder="搜索小类" disabled={!major} onQueryChange={(value) => { setMinorQuery(value); if (value !== minor) { setMinor(''); clearBelowMinor() } }} onSelect={(value) => { setMinor(value); setMinorQuery(value); clearBelowMinor() }} />
                <SearchCombobox label="一级标题" value={primary} query={primaryQuery} options={primaryOptions} placeholder="例如：接口说明" disabled={!minor} loading={primaryOptionsQuery.isLoading} error={primaryOptionsQuery.isError} onQueryChange={(value) => { setPrimaryQuery(value); if (value !== primary) { setPrimary(''); clearBelowPrimary() } }} onSelect={(value) => { setPrimary(value); setPrimaryQuery(value); clearBelowPrimary() }} />
                <SearchCombobox label="二级标题" value={secondary} query={secondaryQuery} options={secondaryOptions} placeholder="例如：接口" disabled={!primary} loading={secondaryOptionsQuery.isLoading} error={secondaryOptionsQuery.isError} onQueryChange={(value) => { setSecondaryQuery(value); if (value !== secondary) { setSecondary(''); clearBelowSecondary() } }} onSelect={(value) => { setSecondary(value); setSecondaryQuery(value); clearBelowSecondary() }} />
                <SearchCombobox label="参数名称" value={name} query={nameQuery} options={nameOptions} optionDescriptions={nameOptionDescriptions} placeholder="搜索标准名或原名称" disabled={!primary} loading={nameOptionsQuery.isLoading} error={nameOptionsQuery.isError} onQueryChange={(value) => { setNameQuery(value); if (value !== name) setName('') }} onSelect={(value) => { setSelectedNameQuery(nameSearch); setName(value); setNameQuery(value) }} />
              </div>
              <div aria-live="polite">
                {primary && nameOptionsQuery.isError ? <p role="alert" className="mb-3 text-sm text-red-700">字段加载失败，请稍后重试。</p> : null}
                {primary ? (
                  <>
                    <div className="hidden overflow-hidden rounded-lg border md:block">
                      <table className="w-full text-sm"><thead className="bg-slate-100 text-left"><tr><th className="px-4 py-3">一级标题</th><th className="px-4 py-3">二级标题</th><th className="px-4 py-3">参数名称</th><th className="w-2/5 px-4 py-3">原参数名称</th></tr></thead><tbody>{visiblePaths.map((item) => <tr key={item.standard_path} className="border-t align-top"><td className="px-4 py-3">{item.primary}</td><td className="px-4 py-3">{item.secondary}</td><td className="px-4 py-3 font-medium">{item.name}</td><td className="px-4 py-3"><OriginalParameterNames standardPath={item.standard_path} standardName={item.name} names={item.source_names || []} query={resultSearch} /></td></tr>)}</tbody></table>
                    </div>
                    <div className="space-y-2 md:hidden">{visiblePaths.map((item) => <article key={item.standard_path} className="rounded-lg border bg-white p-4"><p className="text-xs text-slate-500">{item.primary} / {item.secondary}</p><p className="mt-1 font-medium">{item.name}</p><p className="mb-2 mt-3 text-xs font-medium text-slate-500">原参数名称</p><OriginalParameterNames standardPath={item.standard_path} standardName={item.name} names={item.source_names || []} query={resultSearch} /></article>)}</div>
                    {!nameOptionsQuery.isLoading && !nameOptionsQuery.isError && !visiblePaths.length ? <p className="rounded-lg border border-dashed p-6 text-center text-sm text-slate-500">没有匹配的标准字段</p> : null}
                  </>
                ) : <p className="rounded-lg border border-dashed p-8 text-center text-sm text-slate-500">完成大类、小类和一级选择后，将在这里展示参数字段。</p>}
              </div>
            </CardContent>
          </Card>
        ) : mode === 'sku' ? (
          <Card role="tabpanel">
            <CardHeader><CardTitle>SKU 参数详情</CardTitle><CardDescription>选择 SKU 后，按最近一次完成字段审核时的原始提取顺序展示标准路径和参数值。</CardDescription></CardHeader>
            <CardContent className="space-y-6">
              <div className="max-w-xl"><SearchCombobox label="SKU" value={sku} query={skuQuery} options={(skuOptionsQuery.data?.items || []).map((item) => item.sku)} placeholder="输入完整或部分 SKU" loading={skuOptionsQuery.isLoading} error={skuOptionsQuery.isError} onQueryChange={(value) => { setSkuQuery(value); if (value !== sku) setSku('') }} onSelect={(value) => { setSku(value); setSkuQuery(value) }} /></div>
              {skuDetailQuery.data ? (
                <div className="space-y-4" aria-live="polite">
                  <div className="flex flex-wrap items-center gap-2 rounded-lg border bg-slate-50 p-3 text-sm"><Database className="h-4 w-4 text-blue-600" /><span className="font-semibold">SKU {skuDetailQuery.data.sku}</span><span className="rounded bg-white px-2 py-1 text-slate-600">{skuDetailQuery.data.classified ? `${skuDetailQuery.data.major} / ${skuDetailQuery.data.minor}` : '未分类'}</span><span className="text-slate-500">数据更新于 {formatDate(skuDetailQuery.data.updated_at)}</span></div>
                  <div className="hidden overflow-hidden rounded-lg border md:block"><table className="w-full text-sm"><thead className="bg-slate-100 text-left"><tr><th className="w-16 px-4 py-3">顺序</th><th className="px-4 py-3">一级标题</th><th className="px-4 py-3">二级标题</th><th className="px-4 py-3">参数名称</th><th className="w-2/5 px-4 py-3">原参数名称</th><th className="px-4 py-3">参数值</th></tr></thead><tbody>{skuDetailQuery.data.items.map((item, index) => <tr key={item.standard_path} className="border-t align-top"><td className="px-4 py-3 font-mono text-slate-500">{index + 1}</td><td className="px-4 py-3">{item.primary}</td><td className="px-4 py-3">{item.secondary}</td><td className="px-4 py-3 font-medium">{item.name}</td><td className="px-4 py-3"><OriginalParameterNames standardPath={item.standard_path} standardName={item.name} names={item.source_names || []} /></td><td className="break-all px-4 py-3 text-slate-700">{item.value || '—'}</td></tr>)}</tbody></table></div>
                  <div className="space-y-2 md:hidden">{skuDetailQuery.data.items.map((item, index) => <article key={item.standard_path} className="rounded-lg border bg-white p-4"><p className="text-xs text-slate-500">#{index + 1} · {item.primary} / {item.secondary}</p><p className="mt-1 font-semibold">{item.name}</p><p className="mb-2 mt-3 text-xs font-medium text-slate-500">原参数名称</p><OriginalParameterNames standardPath={item.standard_path} standardName={item.name} names={item.source_names || []} /><p className="mt-2 break-all text-sm text-slate-700">{item.value || '—'}</p></article>)}</div>
                  {!skuDetailQuery.data.items.length ? <p className="rounded-lg border border-dashed p-6 text-center text-sm text-slate-500">该 SKU 没有仍然有效的标准字段</p> : null}
                </div>
              ) : skuDetailQuery.isError ? <p role="alert" className="rounded-lg border border-red-200 bg-red-50 p-4 text-sm text-red-800">无法读取该 SKU，请确认它已经完成字段审核。</p> : <p className="rounded-lg border border-dashed p-8 text-center text-sm text-slate-500">搜索并选择一个 SKU 查看参数详情。</p>}
            </CardContent>
          </Card>
        ) : <div role="tabpanel" className="space-y-5"><CategoryReviewPanel /><LegacyMigrationConflictPanel /></div>}
      </div>
    </main>
  )
}
