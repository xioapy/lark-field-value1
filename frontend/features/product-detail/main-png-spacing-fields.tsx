import { Input } from '@/components/ui/input'

type Spacing = { before: number; after: number }
const defaults: Spacing = { before: 32, after: 38 }

export default function MainPngSpacingFields({ spacing, onChange }: {
  spacing?: Spacing
  onChange: (spacing: Spacing) => void
}) {
  const current = spacing ?? defaults
  return <fieldset className="space-y-2 rounded-lg border bg-white p-3 text-xs sm:col-span-2 xl:col-span-1">
    <legend className="px-1 font-semibold">主图透图间距</legend>
    <div className="grid grid-cols-2 gap-2">
      {([['before', '上方间距（一级标题）'], ['after', '下方间距（后续内容）']] as const).map(([key, label]) =>
        <label key={key} className="space-y-1">
          <span>{label}</span>
          <Input type="number" min={0} step={1} value={current[key]}
            onChange={event => onChange({ ...current, [key]: Math.max(0, Math.round(Number(event.target.value))) })} />
        </label>
      )}
    </div>
    <p className="text-slate-600">单位为像素。若透图下方有图注，图注与二级标题的间距在「图注」样式中设置。</p>
  </fieldset>
}
