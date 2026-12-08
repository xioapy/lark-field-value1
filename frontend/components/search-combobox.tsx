'use client'

import { useId, useMemo, useState } from 'react'
import { Check, ChevronDown, Loader2 } from 'lucide-react'

import { Input } from '@/components/ui/input'
import { cn } from '@/lib/utils'


export function SearchCombobox({
  label,
  value,
  query,
  options,
  optionDescriptions,
  placeholder,
  disabled = false,
  loading = false,
  error = false,
  onQueryChange,
  onSelect,
}: {
  label: string
  value: string
  query: string
  options: string[]
  optionDescriptions?: Record<string, string>
  placeholder: string
  disabled?: boolean
  loading?: boolean
  error?: boolean
  onQueryChange: (value: string) => void
  onSelect: (value: string) => void
}) {
  const id = useId()
  const listId = `${id}-listbox`
  const [open, setOpen] = useState(false)
  const [activeIndex, setActiveIndex] = useState(-1)
  const visibleOptions = useMemo(() => options.slice(0, 100), [options])

  const select = (option: string) => {
    onSelect(option)
    setOpen(false)
    setActiveIndex(-1)
  }

  return (
    <div className="relative space-y-2">
      <label htmlFor={id} className="text-sm font-medium text-slate-800">{label}</label>
      <div className="relative">
        <Input
          id={id}
          role="combobox"
          aria-autocomplete="list"
          aria-invalid={error}
          aria-expanded={open}
          aria-controls={listId}
          aria-activedescendant={open && visibleOptions[activeIndex] ? `${id}-option-${activeIndex}` : undefined}
          value={query}
          placeholder={placeholder}
          disabled={disabled}
          className="min-h-11 pr-10"
          onFocus={() => setOpen(true)}
          onClick={(event) => {
            setOpen(true)
            setActiveIndex(-1)
            if (value && query === value) event.currentTarget.select()
          }}
          onBlur={() => window.setTimeout(() => setOpen(false), 120)}
          onChange={(event) => {
            onQueryChange(event.target.value)
            setOpen(true)
            setActiveIndex(-1)
          }}
          onKeyDown={(event) => {
            if (event.key === 'ArrowDown') {
              event.preventDefault()
              setOpen(true)
              setActiveIndex((current) => Math.min(current + 1, visibleOptions.length - 1))
            } else if (event.key === 'ArrowUp') {
              event.preventDefault()
              setActiveIndex((current) => current < 0 ? visibleOptions.length - 1 : Math.max(current - 1, 0))
            } else if (event.key === 'Enter' && open && visibleOptions[activeIndex]) {
              event.preventDefault()
              select(visibleOptions[activeIndex])
            } else if (event.key === 'Escape') {
              setOpen(false)
            }
          }}
        />
        {loading ? (
          <Loader2 className="pointer-events-none absolute right-3 top-3.5 h-4 w-4 animate-spin text-slate-400" aria-hidden="true" />
        ) : (
          <ChevronDown className="pointer-events-none absolute right-3 top-3.5 h-4 w-4 text-slate-400" aria-hidden="true" />
        )}
      </div>
      {open && !disabled ? (
        <div
          id={listId}
          role="listbox"
          aria-label={`${label}候选`}
          className="absolute z-30 mt-1 max-h-64 w-full overflow-y-auto rounded-lg border bg-white p-1 shadow-xl"
        >
          {visibleOptions.map((option, index) => (
            <button
              id={`${id}-option-${index}`}
              key={option}
              type="button"
              role="option"
              aria-selected={option === value}
              className={cn(
                'flex min-h-10 w-full items-center justify-between rounded-md px-3 py-2 text-left text-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500',
                index === activeIndex ? 'bg-blue-50 text-blue-950' : 'hover:bg-slate-50',
              )}
              onMouseDown={(event) => event.preventDefault()}
              onMouseEnter={() => setActiveIndex(index)}
              onClick={() => select(option)}
            >
              <span className="break-all">{option}{optionDescriptions?.[option] ? <span className="mt-1 block text-xs text-slate-500">{optionDescriptions[option]}</span> : null}</span>
              {option === value ? <Check className="h-4 w-4 shrink-0 text-blue-600" aria-hidden="true" /> : null}
            </button>
          ))}
          {error ? (
            <p role="alert" className="px-3 py-4 text-center text-sm text-red-700">候选加载失败，请稍后重试</p>
          ) : !loading && !visibleOptions.length ? (
            <p className="px-3 py-4 text-center text-sm text-slate-500">没有匹配项</p>
          ) : null}
          {loading ? <p className="px-3 py-4 text-center text-sm text-slate-500">正在加载…</p> : null}
        </div>
      ) : null}
    </div>
  )
}
