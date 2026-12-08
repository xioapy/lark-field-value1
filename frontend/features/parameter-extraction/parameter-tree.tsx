'use client'

import { Dispatch, SetStateAction, useMemo, useState } from 'react'
import { FolderTree, Sparkles } from 'lucide-react'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { TaskParameter } from '@/lib/api'

interface ParameterTreeProps {
  parameters: TaskParameter[]
}

interface SecondaryGroup {
  name: string
  parameters: TaskParameter[]
}

interface PrimaryGroup {
  name: string
  count: number
  children: SecondaryGroup[]
}

function asText(value: unknown, fallback: string): string {
  if (value === null || value === undefined) {
    return fallback
  }

  const text = String(value).trim()
  return text || fallback
}

export function ParameterTree({ parameters }: ParameterTreeProps) {
  const groups = useMemo<PrimaryGroup[]>(() => {
    const primaryGroups = new Map<string, Map<string, TaskParameter[]>>()

    parameters.forEach((parameter) => {
      const primaryName = asText(parameter.一级, '未分类')
      const secondaryName = asText(parameter.二级, '其他参数')
      const secondaryGroups = primaryGroups.get(primaryName) ?? new Map<string, TaskParameter[]>()
      const items = secondaryGroups.get(secondaryName) ?? []

      items.push(parameter)
      secondaryGroups.set(secondaryName, items)
      primaryGroups.set(primaryName, secondaryGroups)
    })

    return Array.from(primaryGroups, ([name, secondaryGroups]) => {
      const children = Array.from(secondaryGroups, ([secondaryName, items]) => ({
        name: secondaryName,
        parameters: items,
      }))

      return {
        name,
        count: children.reduce((total, child) => total + child.parameters.length, 0),
        children,
      }
    })
  }, [parameters])

  const [expandedPrimary, setExpandedPrimary] = useState<Set<string>>(
    () => new Set(groups.length === 1 ? [groups[0].name] : [])
  )
  const [expandedSecondary, setExpandedSecondary] = useState<Set<string>>(
    () => new Set(
      groups.flatMap((group) => group.children.map((child) => `${group.name}\u0000${child.name}`))
    )
  )

  const updateExpanded = (
    setter: Dispatch<SetStateAction<Set<string>>>,
    key: string,
    isOpen: boolean
  ) => {
    setter((current) => {
      if (current.has(key) === isOpen) {
        return current
      }

      const next = new Set(current)
      if (isOpen) {
        next.add(key)
      } else {
        next.delete(key)
      }
      return next
    })
  }

  if (!parameters.length) {
    return null
  }

  return (
    <Card>
      <CardHeader>
        <CardTitle className="flex items-center gap-2 text-xl">
          <FolderTree className="h-5 w-5 text-violet-600" aria-hidden="true" />
          参数结果
        </CardTitle>
        <CardDescription>
          按一级、二级分类浏览，共 {parameters.length} 项；展开分类可核对参数名称和参数值。
        </CardDescription>
      </CardHeader>
      <CardContent>
        <div className="space-y-3">
          {groups.map((primaryGroup) => (
            <details
              key={primaryGroup.name}
              className="overflow-hidden rounded-lg border bg-white open:shadow-sm"
              open={expandedPrimary.has(primaryGroup.name)}
              onToggle={(event) => {
                updateExpanded(setExpandedPrimary, primaryGroup.name, event.currentTarget.open)
              }}
            >
              <summary className="min-h-11 cursor-pointer bg-slate-50 px-4 py-3 font-medium transition-colors hover:bg-slate-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-violet-500">
                <span className="ml-1 inline-flex w-[calc(100%-1rem)] items-center justify-between gap-3 align-middle">
                  <span className="break-words">{primaryGroup.name}</span>
                  <span className="shrink-0 rounded-full bg-violet-100 px-2.5 py-1 text-xs font-medium text-violet-800">
                    {primaryGroup.count} 项
                  </span>
                </span>
              </summary>

              <div className="divide-y border-t">
                {primaryGroup.children.map((secondaryGroup) => (
                  <details
                    key={secondaryGroup.name}
                    open={expandedSecondary.has(`${primaryGroup.name}\u0000${secondaryGroup.name}`)}
                    onToggle={(event) => {
                      updateExpanded(
                        setExpandedSecondary,
                        `${primaryGroup.name}\u0000${secondaryGroup.name}`,
                        event.currentTarget.open
                      )
                    }}
                  >
                    <summary className="min-h-11 cursor-pointer px-4 py-3 text-sm font-medium transition-colors hover:bg-slate-50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-violet-500 sm:px-5">
                      <span className="ml-1 inline-flex w-[calc(100%-1rem)] items-center justify-between gap-3 align-middle">
                        <span className="break-words">{secondaryGroup.name}</span>
                        <span className="shrink-0 text-xs tabular-nums text-muted-foreground">
                          {secondaryGroup.parameters.length} 项
                        </span>
                      </span>
                    </summary>

                    <dl className="divide-y border-t bg-slate-50/50">
                      {secondaryGroup.parameters.map((parameter, index) => {
                        const parameterName = asText(parameter.参数名称, '未命名参数')
                        const parameterValue = asText(parameter.参数值, '未填写')

                        return (
                          <div
                            key={`${parameterName}-${index}`}
                            className="grid gap-1 px-4 py-3 text-sm sm:grid-cols-[minmax(12rem,0.9fr)_minmax(0,1.4fr)_auto] sm:items-start sm:gap-4 sm:px-5"
                          >
                            <dt className="break-words font-medium text-slate-800">
                              {parameterName}
                            </dt>
                            <dd className="break-words text-slate-700 sm:col-start-2">
                              {parameterValue}
                            </dd>
                            {parameter.是否新增 === true && (
                              <dd className="mt-1 flex items-center gap-1 text-xs font-medium text-violet-700 sm:col-start-3 sm:mt-0">
                                <Sparkles className="h-3.5 w-3.5" aria-hidden="true" />
                                新增字段
                              </dd>
                            )}
                          </div>
                        )
                      })}
                    </dl>
                  </details>
                ))}
              </div>
            </details>
          ))}
        </div>
      </CardContent>
    </Card>
  )
}
