'use client'

import { useEffect, useRef, useState } from 'react'
import { useMutation, useQuery } from '@tanstack/react-query'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { parseParameterPath, serializeParameterPath } from '@/lib/parameter-path'
import { getProductOrder, productBatchPost } from '@/lib/api'
import type { ProductBatchRecord, ProductOrderKind, ProductOrderLayer, ProductOrderPreview, ProductOrderRule, ProductOrderScope } from '@/lib/api'

const scopes: Record<ProductOrderScope, string> = {sku: '仅此 SKU（优先级最高）', minor: '本小类（后续任务复用）', global: '全局持久图片排序'}
const kinds: Record<ProductOrderKind, string> = {primary: '一级区块', secondary: '二级区块（图片及文字整体）', field: '文字参数', image: '图片'}
const placements = {before: '之前', after: '之后', start: '开头／标题之后', end: '末尾'}
const message = (error: any): string => error?.response?.data?.detail || error?.message || '操作失败'

export default function OrderEditor({taskId, record, busy, onClose, onSaved}: {
  taskId: string; record: ProductBatchRecord; busy: boolean; onClose: () => void; onSaved: () => Promise<void>
}) {
  const [scope, setScope] = useState<ProductOrderScope>('sku')
  const [layer, setLayer] = useState<ProductOrderLayer>()
  const [kind, setKind] = useState<ProductOrderKind>('secondary')
  const [path, setPath] = useState(''), [target, setTarget] = useState(''), [assetId, setAssetId] = useState('')
  const [targetAssetId, setTargetAssetId] = useState('')
  const [placement, setPlacement] = useState<ProductOrderRule['placement']>('before')
  const [newPath, setNewPath] = useState(''), [error, setError] = useState('')
  const [checked, setChecked] = useState<{key: string; result: ProductOrderPreview}>()
  const [scale, setScale] = useState(.5)
  const viewport = useRef<HTMLDivElement>(null)
  const initial = useQuery({queryKey: ['product-order', taskId, record.record_id, record.revision],
    queryFn: ({signal}) => getProductOrder(taskId, record.record_id, record.revision, signal),
    retry: false, gcTime: 0, refetchOnWindowFocus: false})
  useEffect(() => {if (initial.data) setLayer(initial.data.settings[scope])}, [initial.data, scope])
  useEffect(() => {
    if (!viewport.current) return
    const observer = new ResizeObserver(([entry]) => setScale(Math.min(1, entry.contentRect.width / 800)))
    observer.observe(viewport.current)
    return () => observer.disconnect()
  }, [Boolean(initial.data)])
  const body = layer && initial.data ? {revision: record.revision, scope, versions: initial.data.versions,
    rules: layer.rules, image_paths: layer.image_paths, apply_global: layer.apply_global} : null
  const bodyKey = JSON.stringify(body)
  const preview = useMutation({mutationFn: () => productBatchPost<ProductOrderPreview>(
    `tasks/${taskId}/records/${record.record_id}/order/preview`, body!),
    onSuccess: result => {setChecked({key: bodyKey, result}); setError('')}, onError: failure => setError(message(failure))})
  const save = useMutation({mutationFn: (sync: boolean) => productBatchPost(
    `tasks/${taskId}/records/${record.record_id}/order${sync ? '/sync-view' : ''}`,
    {...body, signature: checked?.result.signature}), onSuccess: onSaved, onError: failure => setError(message(failure))})
  const current = checked?.key === bodyKey ? checked.result : null
  const display = current || initial.data
  const locked = busy || preview.isPending || save.isPending
  const nodes = [...(display?.nodes || [])]
  for (const image of layer?.image_paths || []) {
    if (!nodes.some(node => node.kind === 'image' && node.path === image)) nodes.push({kind:'image',path:image})
    const parts = parseParameterPath(image)
    for (const [size,nodeKind] of [[1,'primary'],[2,'secondary']] as const) {
      if (parts.length < size) continue
      const heading = serializeParameterPath(parts.slice(0,size))
      if (!nodes.some(node => node.kind === nodeKind && node.path === heading)) nodes.push({kind:nodeKind,path:heading})
    }
  }
  const sourceNodes = nodes.filter(node => node.kind === kind && (scope !== 'global' || kind === 'image' ||
    nodes.some(image => image.kind === 'image' && (image.path === node.path || image.path.startsWith(node.path + '.')))))
  const selectedParts = path ? parseParameterPath(path) : []
  const targetNodes = nodes.filter(node => {
    const parts = parseParameterPath(node.path)
    if (kind === 'image') {
      if (parts[0] !== selectedParts[0]) return false
      if (placement === 'start' || placement === 'end') return ['primary','secondary'].includes(node.kind)
      return node.kind === 'field' || (placement === 'after' && node.kind === 'primary')
    }
    return node.kind === kind && node.path !== path && parts.slice(0,-1).join('\0') === selectedParts.slice(0,-1).join('\0')
  })
  function addRule() {
    if (!layer || !path || ((kind === 'image' || ['before','after'].includes(placement)) && !target)) return
    const rule: ProductOrderRule = {kind, path, target, placement, asset_id: assetId, target_asset_id:targetAssetId, enabled: true}
    setLayer({...layer, rules: [...layer.rules.filter(old => !(old.kind === kind && old.path === path && (old.asset_id || '') === assetId)), rule]})
    setError('')
  }
  function addImagePath() {
    try {
      const parts = parseParameterPath(newPath)
      if (!parts.length || parts.length > 3 || parts.some(part => !part.trim())) throw new Error('请填写有效的一至三级标准路径')
      const normalized = serializeParameterPath(parts)
      if (layer) setLayer({...layer, image_paths: Array.from(new Set([...layer.image_paths, normalized]))})
      setKind('image'); setPath(normalized); setTarget('');setTargetAssetId(''); setNewPath(''); setError('')
    } catch (failure) {setError(message(failure))}
  }
  if (initial.isPending) return <p role="status">正在读取飞书视图和排序设置…</p>
  if (initial.isError) return <div role="alert">{message(initial.error)} <Button onClick={() => initial.refetch()}>重新读取</Button><Button onClick={onClose}>关闭排序</Button></div>
  return <section className="my-3 space-y-3 rounded-lg border border-blue-300 bg-blue-50/30 p-3" aria-label="参数图字段与图片排序">
    <div className="flex flex-wrap items-center gap-3"><h3 className="mr-auto font-semibold">字段与图片排序 · {record.sku}</h3><Button variant="outline" disabled={save.isPending} onClick={onClose}>关闭排序</Button></div>
    <p className="text-xs text-slate-600">单 SKU ＞ 小类 ＞ 已启用的全局图片规则 ＞ 飞书视图。只覆盖明确调整的对象；保存只生成当前 SKU，同范围其他记录下次生成时应用。</p>
    <div className="grid gap-4 lg:grid-cols-2">
      <div className="space-y-3">
        <fieldset className="space-y-3" disabled={locked}>
          <label className="block">保存范围 <select aria-label="排序保存范围" className="rounded border p-2" value={scope} onChange={event => {setScope(event.target.value as ProductOrderScope); setChecked(undefined); setKind('secondary'); setPath(''); setTarget('');setTargetAssetId(''); setAssetId('')}}>
            {Object.entries(scopes).map(([key,label]) => <option key={key} value={key} disabled={key === 'minor' && record.category?.length !== 2}>{label}</option>)}
          </select></label>
          {scope === 'minor' && <p className="text-sm">小类：{record.category?.join(' / ')}</p>}
          {scope !== 'global' && layer && <div className="flex flex-wrap items-center gap-2"><label><input type="checkbox" aria-label="启用全局持久图片排序"
            checked={layer.apply_global ?? (scope === 'sku' ? initial.data?.settings.minor.apply_global ?? true : true)}
            onChange={event => setLayer({...layer, apply_global: event.target.checked})}/> 启用全局持久图片排序</label>
            <Button size="sm" variant="outline" onClick={() => setLayer({...layer, apply_global: null})}>跟随上层</Button>
            <span className="text-xs">{layer.apply_global === null ? '跟随上层设置' : '本范围已单独设置'}；关闭只停用位置规则，保留图片。</span></div>}
          <div className="space-y-2 rounded border bg-white p-2"><label>新增图片字段（标准路径）<Input aria-label="新增图片字段标准路径" value={newPath} onChange={event => setNewPath(event.target.value)} placeholder="例如：技术参数.线缆内部结构"/></label>
            <Button variant="outline" size="sm" disabled={!newPath.trim()} onClick={addImagePath}>加入图片字段</Button>
            <p className="text-xs text-slate-500">保存后可在图片所属层级中选择；有图片才显示，确认写回时才创建附件列。</p>
            {layer?.image_paths.map(image => <div key={image} className="flex items-center justify-between gap-2 text-xs"><span>{image}</span><Button size="sm" variant="ghost" onClick={() => setLayer({...layer, image_paths:layer.image_paths.filter(value => value !== image)})}>撤销新增</Button></div>)}
          </div>
          <div className="grid gap-2 rounded border bg-white p-2">
            <label>调整对象 <select aria-label="排序对象类型" value={kind} className="w-full rounded border p-2" onChange={event => {setKind(event.target.value as ProductOrderKind); setPath(''); setTarget('');setTargetAssetId(''); setAssetId('')}}>
              {Object.entries(kinds).map(([key,label]) => <option key={key} value={key} disabled={scope === 'global' && key === 'field'}>{label}</option>)}
            </select></label>
            <select aria-label="待排序标准路径" className="w-full rounded border p-2" value={path} onChange={event => {setPath(event.target.value); setTarget('');setTargetAssetId(''); setAssetId('')}}><option value="">选择标准路径</option>{sourceNodes.map(node => <option key={node.path}>{node.path}</option>)}</select>
            {kind === 'image' && scope === 'sku' && <label>图片范围<select aria-label="排序图片范围" className="w-full rounded border p-2" value={assetId} onChange={event => {setAssetId(event.target.value);setTargetAssetId('');setTarget('')}}><option value="">本字段全部图片</option>{initial.data?.assets.filter(asset => asset.anchor === path).map((asset,index) => <option value={asset.id} key={asset.id}>第{index+1}张 · {asset.title || asset.id}</option>)}</select></label>}
            <label>放置位置<select aria-label="排序放置方式" className="w-full rounded border p-2" value={placement} onChange={event => {setPlacement(event.target.value as ProductOrderRule['placement']); setTarget('');setTargetAssetId('')}}>{Object.entries(placements).map(([key,label]) => <option value={key} key={key}>{label}</option>)}</select></label>
            {(kind === 'image' || ['before','after'].includes(placement)) && <label>参照字段／标题<select aria-label="排序参照路径" className="w-full rounded border p-2" value={targetAssetId ? `@image:${targetAssetId}` : target} onChange={event => {
              const selected=event.target.value
              setTargetAssetId(selected.startsWith('@image:') ? selected.slice(7) : '')
              setTarget(selected.startsWith('@image:') ? path : selected)
            }}><option value="">选择参照位置</option>{targetNodes.map(node => <option value={node.path} key={node.path}>{node.path}</option>)}
              {kind === 'image' && assetId && ['before','after'].includes(placement) && initial.data?.assets.filter(asset => asset.anchor === path && asset.id !== assetId).map((asset,index) => <option key={asset.id} value={`@image:${asset.id}`}>同字段图片{index+1} · {asset.title || asset.id}</option>)}
            </select></label>}
            <Button variant="outline" disabled={!path || ((kind === 'image' || ['before','after'].includes(placement)) && !target)} onClick={addRule}>加入／更新位置规则</Button>
          </div>
          <ul className="space-y-2">{layer?.rules.map((rule,index) => <li key={`${rule.kind}-${rule.path}-${rule.asset_id}`} className="rounded border bg-white p-2 text-xs">
            <label className="flex gap-2"><input type="checkbox" aria-label={`启用排序规则 ${rule.path}`} checked={rule.enabled !== false} onChange={event => setLayer({...layer, rules:layer.rules.map((item,i) => i === index ? {...item,enabled:event.target.checked} : item)})}/><span>{kinds[rule.kind]} · {rule.path}{rule.asset_id ? '（单张图片）' : ''} → {rule.target} {placements[rule.placement]}</span></label>
            <Button size="sm" variant="ghost" onClick={() => {setKind(rule.kind); setPath(rule.path); setPlacement(rule.placement); setTarget(rule.target); setAssetId(rule.asset_id || '');setTargetAssetId(rule.target_asset_id || '')}}>编辑</Button><Button size="sm" variant="ghost" onClick={() => setLayer({...layer, rules:layer.rules.filter((_,i) => i !== index)})}>删除并继承</Button>
          </li>)}</ul>
          <Button disabled={!body} onClick={() => preview.mutate()}>{preview.isPending ? '正在预览…' : '预览当前排序'}</Button>
        </fieldset>
        {Boolean(display?.issues.length) && <ul role="alert" className="rounded bg-amber-50 p-2 text-sm text-amber-900">{display?.issues.map(issue => <li key={issue}>{issue}</li>)}</ul>}
        {error && <p role="alert" className="text-sm text-red-700">{error}</p>}
        <div className="flex flex-wrap gap-2"><Button disabled={locked || !current || Boolean(current.issues.length)} onClick={() => save.mutate(false)}>保存排序并生成此 SKU</Button></div>
        {!current && <p className="text-xs text-slate-500">修改后先预览，确认图片位置后再保存。</p>}
        <details className="rounded border p-2 text-xs"><summary>查看生效字段顺序与继承来源</summary>
          {Object.entries(initial.data?.settings || {}).map(([name,value]) => <p key={name}>{scopes[name as ProductOrderScope]}：V{value.version}，{value.rules.length}条规则</p>)}
          <ol className="max-h-72 list-inside list-decimal overflow-auto">{display?.ordered_paths.map(item => <li key={item}>{item}</li>)}</ol>
        </details>
        <details className="rounded border border-amber-300 p-2 text-xs"><summary>同步到飞书视图（影响该视图全部 SKU）</summary>
          <p className="my-2">只调整已有参数列和图片列顺序，其他列与隐藏状态保持。未创建的图片列须先完成附件写回；单张图片位置无法表示为列顺序。</p>
          <div className="grid max-h-60 grid-cols-2 gap-2 overflow-auto"><div>当前列顺序<ol>{current?.view_before.map((name,i) => <li key={name}>{i+1}. {name}</li>)}</ol></div><div>同步后列顺序<ol>{current?.view_after.map((name,i) => <li key={name}>{i+1}. {name}</li>)}</ol></div></div>
          <Button className="mt-2" variant="outline" disabled={locked || !current || Boolean(current.issues.length) || JSON.stringify(current.view_before) === JSON.stringify(current.view_after)} onClick={() => save.mutate(true)}>同步预览中的列顺序并生成</Button>
        </details>
      </div>
      <div ref={viewport} className="min-w-0"><p className="mb-2 text-sm">{current ? '当前排序预览（尚未保存）' : '已保存规则预览'}</p>{display?.html && <iframe title="参数图排序预览" sandbox="allow-scripts" srcDoc={display.html} className="block border-0" style={{width:800,height:`${65 / scale}vh`,zoom:scale}}/>}</div>
    </div>
  </section>
}
