import { Input } from '@/components/ui/input'

const defaults = {
  font_family: 'Source Han Sans CN', font_size: 21.2, font_weight: 700, letter_spacing: 2.1,
  color: '#000000', background: '#F7F7F7', height: 36, inset: 64, text_inset: 22,
  primary_gap: 61, image_gap: 17, section_gap: 23,
}

export default function TechnicalImageHeadingFields({ value, onChange }: {
  value?: Partial<typeof defaults>
  onChange: (value: typeof defaults) => void
}) {
  const current = { ...defaults, ...value }
  return <fieldset className="space-y-3 rounded border bg-white p-3 text-xs">
    <legend className="px-1 font-semibold">技术参数图片二级</legend>
    <p className="text-slate-600">仅用于技术参数下第一个含有效参数值的二级之前的纯图片二级。尺寸和间距单位为像素。</p>
    <label className="block space-y-1"><span>图片二级字体</span><Input value={current.font_family}
      onChange={event => onChange({ ...current, font_family: event.target.value })} /></label>
    <div className="grid grid-cols-2 gap-2">
      {([['font_size', '图片二级字号'], ['font_weight', '图片二级字重'], ['letter_spacing', '图片二级字距'],
        ['height', '灰条高度'], ['inset', '灰条左右缩进'], ['text_inset', '灰条文字缩进'],
        ['primary_gap', '一级标题到图片二级'], ['image_gap', '图片二级到图片'],
        ['section_gap', '图片二级之间间距']] as const).map(([key, label]) =>
        <label key={key} className="space-y-1"><span>{label}</span><Input type="number" min={0}
          step={key === 'font_size' || key === 'letter_spacing' ? .1 : key === 'font_weight' ? 100 : 1}
          value={current[key]} onChange={event => onChange({ ...current, [key]: Math.max(0, Number(event.target.value)) })} /></label>)}
      {([['color', '图片二级文字颜色'], ['background', '图片二级灰条颜色']] as const).map(([key, label]) =>
        <label key={key} className="space-y-1"><span>{label}</span><Input type="color" value={current[key]}
          onChange={event => onChange({ ...current, [key]: event.target.value })} /></label>)}
    </div>
  </fieldset>
}
