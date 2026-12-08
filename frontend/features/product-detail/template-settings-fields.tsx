'use client'

import { Input } from '@/components/ui/input'
import MainPngSpacingFields from './main-png-spacing-fields'
import TechnicalImageHeadingFields from './technical-image-heading-fields'

type Asset = { id: string; kind: 'image' | 'font'; name: string }
type Props = { template: any; selectedPath: string; mutate: (change: (value: any) => void) => void; assets: Asset[] }

export default function TemplateSettingsFields({ template, selectedPath, mutate, assets }: Props) {
  const currentField = template.sections.flatMap((section: any) => section.fields).find((field: any) => field.key === selectedPath)
  return <div className="space-y-3">
    <fieldset className="space-y-2 rounded border p-2 text-xs"><legend>画布设置</legend>
      {([['页面宽度','width'],['分页参考高度（0表示不分页）','page_height'],['页面左边距','margin_left'],['页面右边距','margin_right'],['页面上边距','margin_top'],['页面下边距','margin_bottom'],['导出倍率','export_scale']] as const).map(([label,key]) =>
        <label key={key} className="block space-y-1"><span>{label}</span><Input type="number" min={0} value={template.canvas[key]} onChange={event => mutate(draft => { draft.canvas[key] = Math.max(0, Number(event.target.value)) })} /></label>)}
      <p className="text-slate-500">参数图统一按 800 像素宽、1 倍输出。分页高度用于选择二级块之间的切口。</p>
      <label className="block space-y-1"><span>背景色</span><Input type="color" value={template.canvas.background} onChange={event => mutate(draft => { draft.canvas.background = event.target.value })} /></label>
      <label className="block space-y-1"><span>导出格式</span><select className="w-full rounded border p-2" value={template.canvas.export_format || 'jpg'} onChange={event => mutate(draft => { draft.canvas.export_format = event.target.value })}><option value="jpg">jpg</option><option value="png">png</option></select></label>
    </fieldset>
    <MainPngSpacingFields spacing={template.main_png_spacing} onChange={spacing => mutate(draft => { draft.main_png_spacing = spacing })} />
    <TechnicalImageHeadingFields value={template.technical_image_heading} onChange={value => mutate(draft => { draft.technical_image_heading = value })} />
    <label className="block space-y-1 text-xs"><span>自定义 CSS</span><textarea className="min-h-24 w-full rounded border p-2 font-mono" value={template.custom_css} onChange={event => mutate(draft => { draft.custom_css = event.target.value })} /></label>
    {currentField ? <fieldset className="space-y-2 rounded border p-2 text-xs"><legend>字段内容 · {currentField.label}</legend>
      <label className="block space-y-1"><span>内容模式</span><select className="w-full rounded border p-2" value={currentField.content.mode} onChange={event => mutate(draft => { draft.sections.flatMap((s: any) => s.fields).find((f: any) => f.key === selectedPath).content.mode = event.target.value })}><option value="text">飞书文本</option><option value="image">固定图片</option></select></label>
      {currentField.content.mode === 'image' ? <>
        <label className="block space-y-1"><span>图片素材</span><select className="w-full rounded border p-2" value={currentField.content.asset_id || ''} onChange={event => mutate(draft => { draft.sections.flatMap((s: any) => s.fields).find((f: any) => f.key === selectedPath).content.asset_id = event.target.value })}><option value="">请选择</option>{assets.filter(asset => asset.kind === 'image').map(asset => <option key={asset.id} value={asset.id}>{asset.name}</option>)}</select></label>
        <label className="block space-y-1"><span>图片宽度</span><Input type="number" min={20} value={currentField.content.image_width} onChange={event => mutate(draft => { draft.sections.flatMap((s: any) => s.fields).find((f: any) => f.key === selectedPath).content.image_width = Math.max(20, Number(event.target.value)) })} /></label>
      </> : null}
    </fieldset> : null}
  </div>
}
