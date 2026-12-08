interface OverwriteExistingValuesSwitchProps {
  id: string
  checked: boolean
  onCheckedChange: (checked: boolean) => void
  disabled?: boolean
}

export function OverwriteExistingValuesSwitch({
  id,
  checked,
  onCheckedChange,
  disabled = false,
}: OverwriteExistingValuesSwitchProps) {
  return (
    <label
      htmlFor={id}
      className={`flex items-center justify-between gap-4 rounded-lg border bg-slate-50/70 p-4 ${
        disabled ? 'cursor-not-allowed opacity-60' : 'cursor-pointer'
      }`}
    >
      <span className="space-y-1">
        <span id={`${id}-label`} className="block text-sm font-medium">覆盖飞书已有参数值</span>
        <span id={`${id}-description`} className="block text-xs leading-5 text-muted-foreground">
          {checked
            ? '同步时使用审核表参数值覆盖目标字段中的已有值。'
            : '仅填写空白单元格，目标字段中已有的参数值保持不变。'}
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
