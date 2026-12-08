'use client'

import { useEffect, useRef, useState } from 'react'
import type { PointerEvent, ReactNode } from 'react'
import { Button } from '@/components/ui/button'
import { normalizeParameterPath, parseParameterPath, serializeParameterPath } from '@/lib/parameter-path'
import { scanTechnicalBlueBox } from './experiments/technical-row-crop/scan'

export type CropDraft = {box:number[]; anchor:string; valid:boolean; device_box?:number[] | null; fixed_width?:boolean}

type Props = {
  source: string; initialBox?: number[] | null; initialAnchor: string; paths: string[]; busy: boolean
  technicalBounds?: boolean
  newCrop?: boolean
  rowCropTrial?: boolean
  initialDeviceBox?: number[] | null
  initialFixedWidth?: boolean
  hasDraft?: boolean
  controls: ReactNode
  discard?: boolean
  details?: ReactNode
  onDraftChange?: (draft: CropDraft) => void
  onSave: (box: number[], anchor: string) => void; onCancel: () => void
}

export default function CropEditor({source, initialBox, initialAnchor, paths, busy, controls, discard=false, details, onSave, onCancel, onDraftChange, technicalBounds=false, newCrop=false, rowCropTrial=false, initialDeviceBox, initialFixedWidth=true, hasDraft=false}: Props) {
  const image = useRef<HTMLImageElement>(null)
  const panel = useRef<HTMLElement>(null)
  const start = useRef<number[] | null>(null)
  const [size, setSize] = useState([0, 0])
  const [blue, setBlue] = useState<number[] | null>(initialBox || null)
  const [green, setGreen] = useState<number[] | null>(initialDeviceBox || null)
  const [editing, setEditing] = useState<'green' | 'blue'>('green')
  const [fixedWidth, setFixedWidth] = useState(initialFixedWidth)
  const [dirty, setDirty] = useState(hasDraft)
  const [scanStatus, setScanStatus] = useState('')
  const [anchor, setAnchor] = useState(initialAnchor)
  let isTechnical = technicalBounds
  try { isTechnical ||= newCrop && parseParameterPath(normalizeParameterPath(anchor))[0] === '技术参数' && parseParameterPath(anchor).length <= 2 } catch {}
  const scanSource = rowCropTrial && isTechnical
  const editGreen = isTechnical && editing === 'green'
  const box = editGreen ? green || blue : blue
  const setBox = (next:number[]) => {
    setScanStatus('')
    setDirty(true)
    if (editGreen) setGreen(next)
    else setBlue(next)
  }
  useEffect(() => { panel.current?.scrollIntoView({block: 'start'}) }, [])
  const options = paths.filter(path => parseParameterPath(path).length <= 2)
  let target = ''
  try {
    const normalized = normalizeParameterPath(anchor)
    const parts = parseParameterPath(normalized)
    if (parts.length === 1 || options.includes(normalized) || (parts.length === 2 && options.includes(serializeParameterPath(parts.slice(0, 1))))) target = normalized
  } catch {}
  const inImage = (bounds:number[]) => bounds.every(Number.isInteger) && bounds[0] >= 0 && bounds[1] >= 0
    && bounds[2] <= size[0] && bounds[3] <= size[1] && bounds[2] > bounds[0] && bounds[3] > bounds[1]
  const contained = !isTechnical || !green || (blue && green[1] >= blue[1] && green[3] <= blue[3] && (fixedWidth || (green[0] >= blue[0] && green[2] <= blue[2])))
  const valid = blue && inImage(blue) && (!isTechnical || ((!newCrop || green) && (!green || inImage(green)))) && contained
    && (!discard || blue[0] > 0 || blue[1] > 0 || blue[2] < size[0] || blue[3] < size[1])
  const scanGreen = () => {
    if (!blue || !inImage(blue) || !image.current) return
    try {
      const result = scanTechnicalBlueBox(image.current, blue)
      if (!result) {
        setScanStatus('蓝框内没有检出主体，保留当前绿框。')
        return
      }
      setBox(result)
      setScanStatus(`试算完成：上边界 ${result[1]}，下边界 ${result[3]}。`)
    } catch {
      setScanStatus('读取原图像素失败，保留当前绿框。')
    }
  }
  const preview = box && editGreen && fixedWidth ? [0, box[1], size[0], box[3]] : box
  const draftChange = useRef(onDraftChange)
  draftChange.current = onDraftChange
  useEffect(() => {
    if (blue && (!isTechnical || dirty)) draftChange.current?.({
      box:blue, anchor, valid:Boolean(valid && (discard || target)),
      fixed_width:fixedWidth,
      ...(isTechnical ? {device_box:green} : {}),
    })
  }, [blue, green, anchor, valid, target, discard, isTechnical, dirty, fixedWidth])
  const point = (e: PointerEvent<HTMLDivElement>) => {
    const rect = image.current!.getBoundingClientRect()
    return [Math.round(Math.max(0, Math.min(size[0], (e.clientX - rect.left) * size[0] / rect.width))),
      Math.round(Math.max(0, Math.min(size[1], (e.clientY - rect.top) * size[1] / rect.height)))]
  }
  const move = (e: PointerEvent<HTMLDivElement>) => {
    if (!start.current || busy) return
    const end = point(e), begin = start.current
    setBox([discard || !fixedWidth ? Math.min(begin[0], end[0]) : editGreen ? box?.[0] ?? 0 : 0, Math.min(begin[1], end[1]),
      discard || !fixedWidth ? Math.max(begin[0], end[0]) : editGreen ? box?.[2] ?? size[0] : size[0], Math.max(begin[1], end[1])])
  }
  return <section ref={panel} aria-label={discard?'舍弃原图区域编辑器':'手动截图编辑器'} className="my-4 scroll-mt-20 rounded-lg border-2 border-blue-400 bg-blue-50 p-3">
    <h3 className="font-semibold">{discard?'圈出误拼的页面或区域':initialBox ? '调整截图范围' : '从原拼接图新增截图'}</h3>
    {controls}
    {isTechnical?<div className="my-2 flex flex-wrap gap-2" role="group" aria-label="选择要修改的范围">
      <Button size="sm" variant={editGreen?'default':'outline'} className={editGreen?'bg-emerald-700 hover:bg-emerald-800':'text-emerald-800'} aria-pressed={editGreen} disabled={busy} onClick={()=>setEditing('green')}>绿框 · 设备范围</Button>
      <Button size="sm" variant={editGreen?'outline':'default'} className={editGreen?'text-blue-800':'bg-blue-700 hover:bg-blue-800'} aria-pressed={!editGreen} disabled={busy} onClick={()=>setEditing('blue')}>蓝框 · 图注识别范围</Button>
      {rowCropTrial && editGreen ? <Button size="sm" variant="outline" disabled={busy || !blue || !inImage(blue)} onClick={scanGreen}>试算绿框（整行像素）</Button> : null}
      {rowCropTrial && editGreen && scanStatus ? <span className="self-center text-xs" role="status">{scanStatus}</span> : null}
    </div>:null}
    {!discard ? <label className="flex items-center gap-2 text-sm"><input type="checkbox" checked={fixedWidth} disabled={busy} onChange={e=>{setFixedWidth(e.target.checked); setDirty(true); if (e.target.checked && blue) setBlue([0, blue[1], size[0], blue[3]])}} />固定宽度（原图全宽）</label> : null}
    <p className="my-2 text-xs text-slate-700">{discard?'在原图上拖框，或填写原图像素坐标。只勾选确认来自该范围的历史字段。':isTechnical?(fixedWidth?'拖动或输入上下边界。绿框决定设备截图和透图参考高度，蓝框用于识别图注。设备截图取原图全宽。':'拖动或输入四边坐标。绿框决定设备截图，蓝框用于识别图注。绿框须在蓝框内。'):(fixedWidth?'在原图上纵向拖选，或填写上下边界。取消固定宽度可调整四边。':'在原图上拖框，或填写四边坐标。')}</p>
    <div className="grid items-start gap-4 md:grid-cols-[minmax(0,2fr)_minmax(240px,1fr)]">
      <div role="region" aria-label="拖选截图范围的原拼接图" tabIndex={0} className="max-h-[65vh] overflow-auto rounded border bg-white">
        <div className="relative touch-none select-none" onPointerDown={e => {
          if (busy || e.button !== 0 || !size[0]) return
          e.preventDefault(); start.current = point(e); e.currentTarget.setPointerCapture(e.pointerId); move(e)
        }} onPointerMove={move} onPointerUp={e => {move(e); start.current = null}} onPointerCancel={() => {start.current = null}}>
          <img ref={image} crossOrigin={scanSource ? 'anonymous' : undefined} src={scanSource ? `${source}&row-crop-trial=1` : source} alt="手动截图原图" draggable={false} className="block w-full" onLoad={e => {
            const {naturalWidth: w, naturalHeight: h} = e.currentTarget
            setSize([w, h]); setBlue(current => {
              if (!current) return [0, 0, w, discard ? h : Math.min(400, h)]
              return discard || !initialFixedWidth ? current : [0, current[1], w, current[3]]
            })
          }}/>
          {([{bounds:blue, color:isTechnical && editGreen?'border-blue-600':'border-blue-600 bg-blue-400/15'},
            ...(isTechnical ? [{bounds:green, color:editGreen?'border-emerald-600 bg-emerald-400/15':'border-emerald-600'}] : [])]).map(({bounds,color},index)=>bounds&&size[0]?
              <div key={index} aria-hidden className={`pointer-events-none absolute border-2 ${color}`} style={{left:`${bounds[0]/size[0]*100}%`,top:`${bounds[1]/size[1]*100}%`,width:`${(bounds[2]-bounds[0])/size[0]*100}%`,height:`${(bounds[3]-bounds[1])/size[1]*100}%`}}/>:null)}
        </div>
      </div>
      <div className="space-y-3">
        {technicalBounds?<p className="text-sm font-medium">所属标题：{initialAnchor}</p>:null}
        {!discard&&!technicalBounds?<label className="block text-sm font-medium">标准标题路径（可搜索）
          <input aria-label="截图标准标题路径" list="manual-crop-paths" value={anchor} disabled={busy} onChange={e => {setAnchor(e.target.value); setDirty(true)}} placeholder="例如：接口说明 或 接口说明.光接口参数" className="mt-1 w-full rounded border bg-white p-2 text-sm"/>
          <datalist id="manual-crop-paths">{options.map(path => <option key={path} value={path}/>)}</datalist>
        </label>:null}
        {!discard && anchor && !target ? <p role="alert" className="text-xs text-amber-800">请输入一级标题，或在已有一级下填写二级图片标题。</p> : null}
        {!discard && target && !options.includes(target) ? <p className="text-xs text-blue-800">将为当前截图新增{parseParameterPath(target).length === 1 ? '一级' : '二级'}图片标题，不会新建文字参数字段。</p> : null}
        <div className="grid grid-cols-2 gap-2">{['左边界','上边界','右边界','下边界'].map((label, i) => (discard || !fixedWidth || i % 2 === 1) && <label key={label} className="text-xs">{label}（像素）<input aria-label={`${isTechnical?(editGreen?'绿框':'蓝框'):'截图'}${label}`} type="number" min={0} max={size[i % 2]} step={1} disabled={busy || !box} value={box?.[i] ?? ''} onChange={e => box && setBox(box.map((v, n) => n === i ? Number(e.target.value) : v))} className="mt-1 w-full rounded border p-2"/></label>)}</div>
        {isTechnical && editGreen && !green ? <p className="text-xs text-slate-600">当前没有设备框，请从蓝框范围开始调整绿框。</p> : null}
        {preview && valid ? <div><p className="mb-1 text-xs">截图预览 · {preview[2]-preview[0]} × {preview[3]-preview[1]}</p><div role="img" aria-label="手动截图预览" className="relative overflow-hidden border bg-white" style={{aspectRatio:`${preview[2]-preview[0]} / ${preview[3]-preview[1]}`}}><img src={source} alt="" className="absolute max-w-none" style={{width:`${size[0]/(preview[2]-preview[0])*100}%`,left:`${-preview[0]/(preview[2]-preview[0])*100}%`,top:`${-preview[1]/(preview[3]-preview[1])*100}%`}}/></div></div> : <p role="alert" className="text-xs text-amber-800">{isTechnical && newCrop && !green?'请先调整绿框设备范围。':contained?'请框选有效范围，坐标不能超出原图。':'绿框必须在蓝框内。请扩大蓝框，或缩小绿框。'}</p>}
        {details}
        <div className="flex gap-2"><Button disabled={busy || !valid || (!discard && !target)} onClick={() => box && onSave(box, target)}>{discard?'暂存舍弃区域':'完成本张调整'}</Button><Button variant="outline" disabled={busy} onClick={onCancel}>收起编辑器</Button></div>
      </div>
    </div>
  </section>
}
