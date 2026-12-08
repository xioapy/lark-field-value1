interface FieldVisibilitySwitchProps {
  id: string
  checked: boolean
  onCheckedChange: (checked: boolean) => void
  disabled?: boolean
}

export function FieldVisibilitySwitch({
  id,
  checked,
  onCheckedChange,
  disabled = false,
}: FieldVisibilitySwitchProps) {
  return (
    <label
      htmlFor={id}
      className={`flex items-center justify-between gap-4 rounded-lg border bg-slate-50/70 p-4 ${
        disabled ? 'cursor-not-allowed opacity-60' : 'cursor-pointer'
      }`}
    >
      <span className="space-y-1">
        <span id={`${id}-label`} className="block text-sm font-medium">等待飞书确认字段可见</span>
        <span id={`${id}-description`} className="block text-xs leading-5 text-muted-foreground">
          {checked
            ? '每个字段创建后轮询飞书，确认字段可读取后再创建下一个，速度较慢但更稳妥。'
            : '字段创建 HTTP 请求成功后立即创建下一个，不等待飞书读取接口同步。'}
        </span>
      </span>
      <span className="relative flex min-h-11 min-w-14 shrink-0 items-center justify-center">
        <input
          id={id}
          type="checkbox"
          role="switch"
          checked={checked}
          onChange={(event) => onCheckedChange(event.target.checked)}
          disabled={disabled}
          aria-labelledby={`${id}-label`}
          aria-describedby={`${id}-description`}
          className="peer absolute inset-0 h-full w-full cursor-pointer opacity-0 disabled:cursor-not-allowed"
        />
        <span
          aria-hidden="true"
          className="relative h-6 w-11 rounded-full bg-slate-300 transition-colors duration-200 after:absolute after:left-0.5 after:top-0.5 after:h-5 after:w-5 after:rounded-full after:bg-white after:shadow-sm after:transition-transform after:duration-200 peer-checked:bg-primary peer-checked:after:translate-x-5 peer-focus-visible:ring-2 peer-focus-visible:ring-ring peer-focus-visible:ring-offset-2"
        />
      </span>
    </label>
  )
}
