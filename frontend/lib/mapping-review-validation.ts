import type { MappingReviewV5 } from '@/lib/api'
import { parseParameterPath } from '@/lib/parameter-path'

export type PrimaryMappingViolation = {
  sourcePath: string
  targetPath: string
  targetPrimary: string
  allowedPrimary: string[]
}

export function firstPrimaryMappingViolation(
  reviewPaths: MappingReviewV5['new_paths'],
  assignments: MappingReviewV5['draft']['assignments'],
): PrimaryMappingViolation | null {
  for (const item of reviewPaths) {
    const assignment = assignments[item.source_path]
    // 删除是独立动作，不产生映射目标，因此不受基准一级限制。
    if (!assignment || (assignment.action || 'map') !== 'map') continue
    const targetPath = assignment.target_path || assignment.new_target_path || ''
    if (!targetPath) continue
    const allowedPrimary = Array.from(new Set(
      item.occurrences
        .filter((occurrence) => occurrence.source_type === 'additional')
        .flatMap((occurrence) => occurrence.allowed_primary || [])
        .map((primary) => primary.trim())
        .filter(Boolean),
    )).sort()
    let targetPrimary = ''
    try {
      targetPrimary = parseParameterPath(targetPath)[0]
    } catch {
      continue
    }
    if (allowedPrimary.length && !allowedPrimary.includes(targetPrimary)) {
      return { sourcePath: item.source_path, targetPath, targetPrimary, allowedPrimary }
    }
  }
  return null
}
