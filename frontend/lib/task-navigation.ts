import type { TaskNextAction } from '@/lib/api'

export type ReviewNextAction = 'mapping_review' | 'order_review' | 'value_review'

export function reviewPathForNextAction(taskId: string, nextAction?: TaskNextAction): string | null {
  if (nextAction === 'mapping_review') return `/run/${taskId}/mapping-review`
  if (nextAction === 'order_review') return `/run/${taskId}/order-review`
  if (nextAction === 'value_review') return `/run/${taskId}/value-review`
  return null
}

export function destinationOutsideReview(
  taskId: string,
  currentAction: ReviewNextAction,
  nextAction?: TaskNextAction,
): string | null {
  if (!nextAction || nextAction === currentAction) return null
  return reviewPathForNextAction(taskId, nextAction) || `/run/${taskId}`
}
