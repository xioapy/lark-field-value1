import axios from 'axios'
import { getApiBase } from '@/lib/api'

export type ReviewScope = 'global' | 'persistent' | 'major' | 'minor'
export interface GlobalReviewItem {
  id: string
  source_id: string
  source_scope: ReviewScope
  source_path: string
  source_paths: string[]
  target_path: string
  target_id?: string
  mapping_action: 'map' | 'delete'
  action: 'migrate' | 'merge' | 'split' | 'insufficient'
  target_scope: ReviewScope | 'none'
  major_category?: string
  minor_category?: string
  reason: string
  confidence: number
  evidence_refs: string[]
  status: 'pending' | 'needs_evidence' | 'approved_pending_execution'
  destinations?: Array<{source_paths: string[]; target_scope: ReviewScope; target_path: string; major_category?: string; minor_category?: string; evidence_refs: string[]}>
  unresolved?: Array<{source_path: string; major_category?: string; minor_category?: string; reason: string}>
  fixed?: boolean
  evidence_summary: {
    sku_count: number
    unclassified_sku_count: number
    categories: Array<{major: string; minor: string; sku_count: number}>
    examples: Array<{evidence_id: string; source_path: string; sku: string; value: string; major: string; minor: string}>
  }
}
export interface GlobalReviewScan {
  id: string
  status: 'queued' | 'running' | 'completed' | 'failed'
  base_version: number
  created_at: string
  updated_at: string
  trigger: string
  source_ip: string
  progress: {total_subjects: number; processed_subjects: number; total_batches: number; completed_batches: number}
  error?: string
  item_count: number
  approved_count: number
  model?: string
  effort?: string
  actual_model?: string
  actual_effort?: string
  history_revision?: string
  history_coverage?: Record<string, unknown>
}
export interface ImpactPreview {
  valid: boolean
  conflicts: unknown[]
  selected_count: number
  affected_sku_count: number
  affected_skus: string[]
  affected_categories: Array<{major: string; minor: string; sku_count?: number}>
  execution_state: 'preview_only'
}
const client = axios.create({baseURL: getApiBase(), timeout: 60000})
const base = '/api/global-ai-review/scans'
export async function listGlobalReviewScans(cursor = '') {
  return (await client.get<{items: GlobalReviewScan[]; total: number; next_cursor?: string}>(base, {params: {cursor, limit: 20}})).data
}
export async function startGlobalReviewScan(config: {model: string; effort: string}) {
  return (await client.post<GlobalReviewScan>(base, config)).data
}
export async function getGlobalReviewScan(id: string, cursor = '', scope = 'all', view = 'all', action = 'all', q = '') {
  return (await client.get<GlobalReviewScan & {items: GlobalReviewItem[]; total: number; next_cursor?: string; counts: {pending: number; approved: number; insufficient: number; migrate: number; merge: number}}>(`${base}/${encodeURIComponent(id)}`, {params: {cursor, scope, view, action, q, limit: 50}})).data
}
export async function retryGlobalReviewScan(id: string) {
  return (await client.post<GlobalReviewScan>(`${base}/${encodeURIComponent(id)}/retry`, {})).data
}
export async function previewGlobalReview(id: string, expected_version: number, item_ids: string[]) {
  return (await client.post<ImpactPreview>(`${base}/${encodeURIComponent(id)}/preview`, {expected_version, item_ids})).data
}
export async function approveGlobalReview(id: string, expected_version: number, item_ids: string[]) {
  return (await client.post<{scan: GlobalReviewScan; approved_count: number; execution_state: 'approved_pending_execution'; rules_updated: false; feishu_updated: false}>(`${base}/${encodeURIComponent(id)}/approve`, {expected_version, item_ids})).data
}
export async function getGlobalReviewImpactSkus(id: string, expected_version: number, item_ids: string[], cursor = '') {
  const params = new URLSearchParams({expected_version: String(expected_version), cursor, limit: '50'})
  item_ids.forEach((item) => params.append('item_ids', item))
  return (await client.get<{items: Array<{sku: string; major: string; minor: string}>; total: number; next_cursor?: string}>(`${base}/${encodeURIComponent(id)}/impact-skus`, {params})).data
}
export async function getGlobalReviewSchedule() {
  return (await client.get<{enabled: boolean; timezone: string; weekday: number; hour: number; minute: number; next_run: string; catch_up_due: boolean; last_week_key?: string}>('/api/global-ai-review/schedule')).data
}

export async function getGlobalReviewModels() {
  return (await client.get<{models: Array<{model: string; display_name: string; supported_efforts: string[]; default_effort: string}>; default_model: string; default_effort: string}>('/api/global-ai-review/models')).data
}

export type HistorySection = 'categories' | 'tasks' | 'differences' | 'gaps' | 'delete_exceptions' | 'rows'
export interface HistoryCoverageRow {
  id?: string
  task_id?: string
  task_name?: string
  task_status?: string
  major?: string
  minor?: string
  task_ids?: string[]
  sku_count?: number
  row_count?: number
  source_path_count?: number
  ordinary_global_path_count?: number
  proposed_path_count?: number
  approved_intent_path_count?: number
  unresolved_path_count?: number
  coverage_state?: 'intent_only'
  scan_id?: string
  issue_count?: number
  status?: string
  approval_state?: string
  approved_at?: string
  artifact_file?: string
  artifact_files?: string[]
  issues?: string[]
  deleted_task?: boolean
  sku?: string
  source_path?: string
  source_paths?: string[]
  source_type?: 'group' | 'category_rule'
  source_id?: string
  scope?: 'global' | 'persistent' | 'major' | 'minor'
  member_count?: number
  delete_reason?: string
  suggestion_status?: 'pending' | 'needs_evidence' | 'approved_pending_execution' | 'not_scanned'
  suggestion_action?: 'migrate' | 'merge' | 'split' | 'insufficient' | ''
  suggestion_id?: string
  is_locked?: boolean
  mapping_action?: string
  historical_scope?: string
  historical_target_path?: string
  historical_major?: string
  historical_minor?: string
  current_major?: string
  current_minor?: string
  current_category_basis?: 'excel_sku' | 'task_sku' | 'historical_minor' | 'excel_minor'
  current_category_status?: 'matched' | 'conflict' | 'missing_sku' | 'excel_missing'
  sku_evidence?: Array<{sku: string; major: string; minor: string; source: string; artifact_file?: string}>
  sku_evidence_status?: 'matched' | 'conflict' | 'missing_sku' | 'excel_missing'
  reason?: string
  message?: string
  row_ids?: string[]
  difference_id?: string
  category_pending?: boolean
  evidence_id?: string
  value?: unknown
  source_file?: string
  markdown_available?: boolean
  image_available?: boolean
  decision?: {choice: 'historical' | 'current'; time: string; source_ip: string; carried_forward?: boolean}
}
export async function getHistoryCoverage(section: HistorySection, cursor = '', q = '', fresh = false) {
  return (await client.get<{revision: string; summary: Record<string, number>; section: HistorySection; items: HistoryCoverageRow[]; total: number; next_cursor?: string}>('/api/global-ai-review/history/coverage', {params: {section, cursor, q, limit: section === 'gaps' ? 200 : 50, fresh, unresolved_only: section === 'gaps'}})).data
}
export async function decideHistoryCategories(expected_revision: string, decisions: Array<{difference_id: string; choice: 'historical' | 'current'}>) {
  return (await client.post('/api/global-ai-review/history/category-decisions', {expected_revision, decisions})).data
}
export async function excludeHistoryGapTasks(expected_revision: string, task_ids: string[]) {
  return (await client.post('/api/global-ai-review/history/gap-task-decisions', {expected_revision, task_ids})).data
}
