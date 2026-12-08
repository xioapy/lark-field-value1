'use client'

import { Button } from '@/components/ui/button'

export default function CaptionEditor({ lines, disabled, label, onChange }: {
  lines: string[]
  disabled: boolean
  label: string
  onChange: (lines: string[]) => void
}) {
  const move = (index: number, offset: number) => {
    const next = [...lines]
    ;[next[index], next[index + offset]] = [next[index + offset], next[index]]
    onChange(next)
  }
  return <fieldset disabled={disabled} className="my-2 space-y-2 rounded bg-slate-50 p-2" aria-label={label}>
    <legend className="font-medium">编辑图注</legend>
    <p>按文字自动分类：尺寸为红色，备注和其他为黑色。保存全部修改后生成。</p>
    {lines.map((text, index) => {
      const prefix = text.split(/[:：]/, 1)[0]
      const dimension = prefix.includes('尺寸') || ['长', '宽', '高'].every(axis => text.includes(axis))
      const kind = /备注|注/.test(prefix) ? '备注' : dimension ? '尺寸' : '其他'
      const color = kind === '尺寸' ? '#b92b29' : '#000000'
      return <div key={index} className="space-y-1 rounded border bg-white p-2">
        <label className="block">图注 {index + 1} · <span style={{color}}>{kind}</span>
          <textarea aria-label={`${label}第${index + 1}条`} className="mt-1 block w-full rounded border p-2" style={{color}}
            rows={2} maxLength={2000} value={text} onChange={event => onChange(lines.map((line, i) => i === index ? event.target.value : line))} />
        </label>
        <div className="flex gap-2">
          <Button type="button" size="sm" variant="outline" disabled={disabled || index === 0} aria-label={`${label}第${index + 1}条上移`} onClick={() => move(index, -1)}>上移</Button>
          <Button type="button" size="sm" variant="outline" disabled={disabled || index === lines.length - 1} aria-label={`${label}第${index + 1}条下移`} onClick={() => move(index, 1)}>下移</Button>
          <Button type="button" size="sm" variant="outline" aria-label={`${label}第${index + 1}条删除`} onClick={() => onChange(lines.filter((_, i) => i !== index))}>删除</Button>
        </div>
      </div>
    })}
    <Button type="button" size="sm" variant="outline" disabled={disabled || lines.length >= 100} onClick={() => onChange([...lines, ''])}>添加图注</Button>
    {lines.some(text => !text.trim()) && <p role="alert" className="text-amber-800">请填写新图注，或删除空白图注后再保存。</p>}
  </fieldset>
}
