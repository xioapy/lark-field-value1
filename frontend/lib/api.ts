/**
 * API 调用封装
 */
import axios from 'axios'

function resolveDefaultApiBase(): string {
  if (process.env.NEXT_PUBLIC_DESIGN_SERVER === 'true') return ''
  if (typeof window === 'undefined') return 'http://localhost:8000'

  // 局域网访问时 localhost 指向访问者自己的电脑。使用当前页面的协议和主机名，
  // 让 3000/3001/3002/3003 前端分别请求同一台服务器的 8000/8001/8002/8003 后端。
  const backendPort = window.location.port === '3003' ? '8003' : window.location.port === '3002' ? '8002' : window.location.port === '3001' ? '8001' : '8000'
  return `${window.location.protocol}//${window.location.hostname}:${backendPort}`
}

export function getApiBase(): string {
  return API_BASE
}

const API_BASE = process.env.NEXT_PUBLIC_API_URL || resolveDefaultApiBase()

const api = axios.create({
  baseURL: API_BASE,
  timeout: 60000,
})

// 重新基线化会按任务中的全部原路径重新计算映射，明显长于普通 API 请求。
const REBASE_MAPPING_REVIEW_TIMEOUT_MS = 5 * 60 * 1000

// ============ 任务相关 ============

export interface TaskStep {
  step: string
  status: string
  progress: number
  message: string
  error?: string
}

export interface ModelStageSettings {
  model: string
  thinking_enabled: boolean
  temperature: number
}

export interface ModelSettings {
  image_extraction: ModelStageSettings
  field_mapping: ModelStageSettings
  schema_classification: ModelStageSettings
  merge: ModelStageSettings
}

export interface Task {
  id: string
  name: string
  status: 'pending' | 'running' | 'awaiting_review' | 'completed' | 'failed' | 'cancelled'
  sku_file?: string
  add_field_file?: string
  lark_url?: string
  result_file?: string
  review_file?: string
  created_at: string
  updated_at: string
  model: string
  schema_model: string
  extraction_method: 'direct-json' | 'markdown'
  image_extraction_engine: 'ai' | 'ocr'
  ocr_failure_policy: 'strict' | 'ai_fallback'
  sku_image_mode: 'sku' | 'long-image'
  lark_image_mode: 'sku' | 'long-image'
  image_concurrency: number
  locator_ocr_concurrency: number
  task_type: 'extract_review' | 'sku_field_review' | 'additional_field_review' | 'fill_parameters' | 'product_detail_generation' | 'product_detail_visual_sync' | 'product_detail_batch'
  fill_config?: FillTaskConfig
  fill_summary?: FillSummary
  mapping_review?: {
    required?: boolean
    pending_count: number
    conflict_count: number
    mapping_file_available: boolean
    conflict_file_available?: boolean
    phase?: 'extract_premerge' | 'fill_prewrite'
    base_version?: number
    status?: string
  }
  markdown_resume?: {
    available: boolean
    reason: string
    source_task_id: string
    start_sku: string
    markdown_count: number
  }
  sku_rerun?: {
    artifact_update?: {updated:Array<{record_id:string;sku:string}>;errors:Record<string,string>}
    parameter_chart_task_id?: string
    source_task_id: string
    source_task_name: string
    sku_count: number
    skus: string[]
    mode?: 'automatic' | 'manual_image_selection'
    manual_image_count?: number
  }
  value_review?: {
    status: 'pending' | 'completed'; revision: number; sku_count: number
    field_count: number; dash_count: number; failure_count: number
  }
  fill_log_available: boolean
  source_task_id?: string | null
  import_file_available?: boolean
  order_review?: { status: 'pending' | 'completed'; field_count: number } | null
  next_action?: TaskNextAction
  fill_import_available?: boolean
  steps: TaskStep[]
  pipeline_version?: number
  baseline_by_category?: Record<string, string>
  merge_model?: string
  merge_thinking_enabled?: boolean
  merge_reasoning_effort?: 'low' | 'medium' | 'high'
  model_settings: ModelSettings
}

export interface FillTableSelection {
  table_id: string
  view_id: string
}

export interface FillTaskConfig {
  tables: FillTableSelection[]
  sku_field: string
  path_field: string
  overwrite_existing_values: boolean
}

export type TaskNextAction =
  | 'start'
  | 'running'
  | 'mapping_review'
  | 'order_review'
  | 'value_review'
  | 'awaiting_review'
  | 'completed'
  | 'failed'
  | 'cancelled'

export interface FillSummary {
  category_fields?: {status:'completed'|'failed';eligible_fields?:number;added:Array<{major:string;minor:string;target_path:string}>;preserved_fields?:number;protected_fields?:number;error?:string}
  records_total: number
  records_processed: number
  exact_writes: number
  global_mapping_writes?: number
  llm_writes: number
  empty_fallback_writes: number
  empty_fallback_skus: number
  low_confidence: number
  skipped: number
  errors: number
  has_warnings: boolean
}

export interface TaskCreate {
  name: string
  sku_file?: string
  add_field_file?: string
  lark_url?: string
  sku_image_mode?: 'sku' | 'long-image'
  lark_image_mode?: 'sku' | 'long-image'
  model?: string
  schema_model?: string
  extraction_method?: 'direct-json' | 'markdown'
  image_extraction_engine?: 'ai' | 'ocr'
  ocr_failure_policy?: 'strict' | 'ai_fallback'
  image_concurrency?: number
  locator_ocr_concurrency?: number
  task_type?: 'extract_review' | 'sku_field_review' | 'additional_field_review' | 'fill_parameters' | 'product_detail_generation' | 'product_detail_visual_sync' | 'product_detail_batch'
  import_file?: string
  source_task_id?: string
  manual_image_skus?: string[]
  fill_config?: FillTaskConfig
  pipeline_version?: number
  baseline_by_category?: Record<string, string>
  merge_model?: string
  merge_thinking_enabled?: boolean
  merge_reasoning_effort?: 'low' | 'medium' | 'high'
  model_settings?: ModelSettings
}

export interface TaskListResponse {
  items: Task[]
  total: number
  page: number
  page_size: number
}

export interface TaskImage {
  id: string
  kind: 'detail' | 'parameter'
  category: string
  sku?: string | null
  label: string
  filename: string
  width: number
  height: number
}

export interface TaskParameter {
  一级?: string | null
  二级?: string | null
  三级?: string | null
  参数名称?: string | null
  参数值?: unknown
  是否新增?: boolean | null
  人工保留?: boolean | null
  [key: string]: unknown
}

export interface TaskResult {
  parameters?: TaskParameter[]
  images?: TaskImage[]
  fill_summary?: FillSummary
  review_artifact_type?: 'xlsx' | 'zip'
  review_files?: string[]
  markdown_artifact_available?: boolean
  stage_one_markdown_available?: boolean
  stage_two_markdown_available?: boolean
  merged_markdown_available?: boolean
  stage_one_markdown_artifact_type?: 'md' | 'zip'
  stage_two_markdown_artifact_type?: 'md' | 'zip'
  mapping_count?: number
  traceability_artifact_available?: boolean
  mapping_review_required?: boolean
  fill_import_available?: boolean
  summary?: Record<string, unknown>
}

export interface BaselineCandidate {
  row_index: number
  category: string
  sku: string
  image_path: string
  image_name: string
  auto_baseline: boolean
}

export interface PreflightCategory {
  category: string
  candidates: BaselineCandidate[]
  auto_selected_sku?: string | null
  requires_selection: boolean
  error?: string | null
}

export interface TaskPreflightResponse {
  categories: PreflightCategory[]
  errors: string[]
  warnings: string[]
  ready: boolean
}

// 创建任务
export async function createTask(data: TaskCreate): Promise<Task> {
  const response = await api.post('/api/tasks', data)
  return response.data
}

// 获取任务列表
export async function getTaskList(params?: {
  page?: number
  page_size?: number
  status?: string
  search?: string
  date_from?: string
  date_to?: string
}): Promise<TaskListResponse> {
  const response = await api.get('/api/tasks', { params })
  return response.data
}

// 获取任务详情
export async function getTask(taskId: string): Promise<Task> {
  const response = await api.get(`/api/tasks/${taskId}`)
  return response.data
}

// 删除任务
export async function deleteTask(taskId: string): Promise<void> {
  await api.delete(`/api/tasks/${taskId}`)
}

// 启动任务
export async function runTask(taskId: string): Promise<void> {
  await api.post(`/api/tasks/${taskId}/run`)
}

// 从检查点重新发送失败任务
export async function retryTask(taskId: string): Promise<void> {
  await api.post(`/api/tasks/${taskId}/retry`)
}

export async function reopenMappingReviewAfterFailure(taskId: string): Promise<void> {
  await api.post(`/api/tasks/${taskId}/mapping-review/reopen-after-failure`)
}

// 取消执行中的任务
export async function cancelTask(taskId: string): Promise<void> {
  await api.post(`/api/tasks/${taskId}/cancel`)
}

// 获取任务结果
export async function getTaskResult(taskId: string): Promise<TaskResult> {
  const response = await api.get(`/api/tasks/${taskId}/result`)
  return {
    parameters: response.data.parameters || [],
    images: response.data.images || [],
    fill_summary: response.data.fill_summary,
    review_artifact_type: response.data.review_artifact_type,
    review_files: response.data.review_files || [],
    markdown_artifact_available: Boolean(response.data.markdown_artifact_available),
    stage_one_markdown_available: Boolean(response.data.stage_one_markdown_available),
    stage_two_markdown_available: Boolean(response.data.stage_two_markdown_available),
    merged_markdown_available: Boolean(response.data.merged_markdown_available),
    stage_one_markdown_artifact_type: response.data.stage_one_markdown_artifact_type,
    stage_two_markdown_artifact_type: response.data.stage_two_markdown_artifact_type,
    mapping_count: response.data.mapping_count,
    traceability_artifact_available: Boolean(response.data.traceability_artifact_available),
    mapping_review_required: Boolean(response.data.mapping_review_required),
  }
}

export async function preflightTask(
  skuFile: string,
  addFieldFile?: string,
): Promise<TaskPreflightResponse> {
  const response = await api.post('/api/tasks/preflight', {
    sku_file: skuFile,
    add_field_file: addFieldFile || null,
  })
  return response.data
}

async function downloadTaskArtifact(endpoint: string, fallbackName: string): Promise<void> {
  const response = await api.get(endpoint, { responseType: 'blob' })
  const disposition = String(response.headers['content-disposition'] || '')
  const encodedName = disposition.match(/filename\*=UTF-8''([^;]+)/i)?.[1]
  const filename = encodedName ? decodeURIComponent(encodedName) : fallbackName
  const url = URL.createObjectURL(response.data)
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = filename
  document.body.appendChild(anchor)
  anchor.click()
  anchor.remove()
  URL.revokeObjectURL(url)
}

export async function downloadStageMarkdown(taskId: string, stage: 1 | 2): Promise<void> {
  await downloadTaskArtifact(
    `/api/tasks/${taskId}/${stage === 1 ? 'stage-one' : 'stage-two'}-markdown`,
    stage === 1 ? '识图合并.md' : '新增参数合并.md',
  )
}

export async function resumeFromMarkdown(taskId: string): Promise<Task> {
  const response = await api.post(`/api/tasks/${taskId}/resume-from-markdown`)
  return response.data
}

export async function rerunBySkus(taskId: string, skus: string[]): Promise<Task> {
  const response = await api.post(`/api/tasks/${taskId}/rerun-by-skus`, { skus })
  return response.data
}

export interface SkuRerunPreflightItem {
  sku: string
  status: 'valid' | 'not_found' | 'ambiguous' | 'missing_path' | 'invalid_path'
  can_create: boolean
  table_id: string
  table_name: string
  view_id: string
  view_name: string
  record_id: string
  image_path: string
  reason: string
  matches: number
}

export interface SkuRerunPreflight {
  normalized_skus: string[]
  items: SkuRerunPreflightItem[]
  can_create: boolean
  warnings: string[]
}

export async function preflightRerunBySkus(taskId: string, skus: string[]): Promise<SkuRerunPreflight> {
  const response = await api.post(`/api/tasks/${taskId}/rerun-by-skus/preflight`, { skus })
  return response.data
}

export interface ManualSkuRerunImage {
  id: string
  filename: string
  width: number
  height: number
}

export interface ManualSkuRerunPreflight {
  preview_token?: string
  sku: string
  table_name: string
  view_name: string
  record_id: string
  image_path: string
  images: ManualSkuRerunImage[]
}

export async function preflightManualSkuRerun(taskId: string, sku: string, recordId?:string): Promise<ManualSkuRerunPreflight> {
  const response = await api.post(`/api/tasks/${taskId}/manual-rerun/preflight`, { sku, record_id:recordId })
  return response.data
}

export async function createManualSkuRerun(taskId: string, sku: string, imageIds: string[]): Promise<Task> {
  const response = await api.post(`/api/tasks/${taskId}/manual-rerun`, { sku, image_ids: imageIds })
  return response.data
}

export function getManualSkuRerunImageUrl(taskId: string, sku: string, imageId: string, recordId?:string): string {
  return `${getApiBase()}/api/tasks/${encodeURIComponent(taskId)}/manual-rerun/images/${encodeURIComponent(sku)}/${encodeURIComponent(imageId)}${recordId?`?record_id=${encodeURIComponent(recordId)}`:''}`
}

export async function createManualBatchRerun(taskId:string, selections:Array<{sku:string;record_id:string;image_ids:string[]}>):Promise<Task> {
  return (await api.post(`/api/tasks/${taskId}/manual-rerun/batch`,{selections},{timeout:180000})).data
}

export async function prepareManualPreviews(taskId:string, selections:Array<{sku:string;record_id:string;image_ids:string[]}>):Promise<{items:Record<string,{preview?:ManualSkuRerunPreflight;error?:string}>}> {
  return (await api.post(`/api/tasks/${taskId}/manual-rerun/previews`,{selections},{timeout:600000})).data
}

export function getCachedManualPreviewUrl(taskId:string, token:string, imageId:string, original=false):string {
  return `${getApiBase()}/api/tasks/${encodeURIComponent(taskId)}/manual-rerun/previews/${encodeURIComponent(token)}/${encodeURIComponent(imageId)}${original?'?original=true':''}`
}

export async function getFieldImageScan(taskId: string): Promise<{ missing_skus: string[]; unavailable_skus: string[]; ignored_skus: string[]; fallback_skus: string[]; processed_skus: string[]; manual_image_skus: string[]; selected_manual_skus: string[]; review_required: boolean; ready_for_review: boolean }> {
  return (await api.get(`/api/tasks/${taskId}/image-scan`)).data
}

export async function setFieldImageSkuIgnored(taskId: string, sku: string, ignored: boolean) {
  return (await api.post(`/api/tasks/${taskId}/image-scan/ignore`, { sku, ignored })).data
}

export function getFieldProcessedImageUrl(taskId: string, sku: string): string {
  return `${getApiBase()}/api/tasks/${encodeURIComponent(taskId)}/image-scan/processed/${encodeURIComponent(sku)}`
}

export async function rescanFieldImages(taskId: string, mode: 'missing' | 'all' = 'missing') {
  return (await api.post(`/api/tasks/${taskId}/image-scan/rescan`, { mode })).data
}

export async function confirmFieldImages(taskId: string) {
  return (await api.post(`/api/tasks/${taskId}/image-scan/confirm`)).data
}

export async function previewFieldManualImages(taskId: string, sku: string): Promise<ManualSkuRerunPreflight> {
  return (await api.post(`/api/tasks/${taskId}/image-scan/manual/preflight`, { sku })).data
}

export async function saveFieldManualImages(taskId: string, sku: string, imageIds: string[]) {
  return (await api.post(`/api/tasks/${taskId}/image-scan/manual`, { sku, image_ids: imageIds })).data
}

export async function previewMappingReviewManualRerun(taskId: string, sku: string): Promise<ManualSkuRerunPreflight> {
  return (await api.post(`/api/tasks/${taskId}/mapping-review/manual-rerun/preflight`, { sku })).data
}

export async function rerunMappingReviewSku(taskId: string, sku: string, imageIds: string[]) {
  return (await api.post(`/api/tasks/${taskId}/mapping-review/manual-rerun`, { sku, image_ids: imageIds })).data as { message: string; sku: string }
}

export function getMappingReviewManualRerunImageUrl(taskId: string, sku: string, imageId: string): string {
  return `${getApiBase()}/api/tasks/${encodeURIComponent(taskId)}/mapping-review/manual-rerun/images/${encodeURIComponent(sku)}/${encodeURIComponent(imageId)}`
}

export interface ValueReviewRow {
  id: string; kind: 'extracted' | 'same' | 'dash'; sku: string
  table_name: string; view_name: string; record_id: string
  source_image_path: string; parameter_image_path: string; source_path: string
  target_field: string; review_old_value: string; proposed_value: string
  method: string; reason: string; action: 'apply' | 'keep' | 'noop'; editable: boolean
}

export interface ValueReviewResponse {
  task_id: string; status: 'pending' | 'completed'; revision: number
  skus: Array<{ sku: string; failed: boolean; failure_reason: string; row_count: number; change_count: number; new_count: number; dash_count: number }>
  selected_sku?: string; rows: ValueReviewRow[]
  summary: { sku_count: number; field_count: number; dash_count: number; failure_count: number }
}

export async function getValueReview(taskId: string, sku?: string, signal?: AbortSignal): Promise<ValueReviewResponse> {
  const response = await api.get(`/api/tasks/${taskId}/value-review`, { params: sku ? { sku } : undefined, signal })
  return response.data
}

export async function saveValueReview(taskId: string, payload: { expected_revision: number; actions?: Record<string, 'apply' | 'keep'>; bulk_action?: 'apply' | 'keep'; bulk_sku?: string }): Promise<ValueReviewResponse> {
  const response = await api.put(`/api/tasks/${taskId}/value-review/draft`, payload)
  return response.data
}

export async function completeValueReview(taskId: string, expectedRevision: number): Promise<void> {
  await api.post(`/api/tasks/${taskId}/value-review/complete`, { expected_revision: expectedRevision })
}

export async function downloadTraceabilityExcel(taskId: string): Promise<void> {
  await downloadTaskArtifact(`/api/tasks/${taskId}/traceability-excel`, '字段对比表.xlsx')
}

export async function downloadMergedMarkdown(taskId: string): Promise<void> {
  await downloadTaskArtifact(`/api/tasks/${taskId}/merged-markdown`, '统一参数合并.md')
}

export interface MappingImportResult {
  created: number
  updated: number
  deleted: number
  disabled: number
  conflicted: number
  skipped?: number
  total?: number
  version: number
}

export interface GlobalMappingSummary {
  enabled: number
  disabled: number
  conflict: number
  version: number
}

export interface GlobalMappingPreview extends MappingImportResult {
  file_hash: string
  source_format: number
  groups: number
  members: number
  archived_prefixes: number
  changes: number
}

export async function getGlobalMappingSummary(): Promise<GlobalMappingSummary> {
  const response = await api.get('/api/field-mappings/summary')
  return response.data
}

export async function downloadGlobalMappings(): Promise<void> {
  await downloadTaskArtifact('/api/field-mappings/export', '全局字段映射.xlsx')
}

export async function previewGlobalMappingReplacement(file: File): Promise<GlobalMappingPreview> {
  const formData = new FormData()
  formData.append('file', file)
  const response = await api.post('/api/field-mappings/replace-preview', formData)
  return response.data
}

export async function replaceGlobalMappings(
  file: File,
  preview: GlobalMappingPreview,
): Promise<MappingImportResult> {
  const formData = new FormData()
  formData.append('file', file)
  formData.append('expected_hash', preview.file_hash)
  formData.append('expected_version', String(preview.version))
  const response = await api.post('/api/field-mappings/replace', formData)
  return response.data
}

export async function downloadExtractionMarkdown(taskId: string): Promise<void> {
  let response
  try {
    response = await api.get(`/api/tasks/${taskId}/extraction-markdown`, {
      responseType: 'blob',
    })
  } catch (error: any) {
    const blob = error.response?.data
    if (blob instanceof Blob && blob.type.includes('application/json')) {
      try {
        const payload = JSON.parse(await blob.text())
        error.response.data = payload
      } catch {
        // 保留原始下载异常，由页面展示通用恢复提示。
      }
    }
    throw error
  }
  const disposition = String(response.headers['content-disposition'] || '')
  const encodedName = disposition.match(/filename\*=UTF-8''([^;]+)/i)?.[1]
  const filename = encodedName ? decodeURIComponent(encodedName) : '提取Markdown.zip'
  const url = URL.createObjectURL(response.data)
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = filename
  document.body.appendChild(anchor)
  anchor.click()
  anchor.remove()
  URL.revokeObjectURL(url)
}

export function getTaskImageUrl(taskId: string, imageId: string, download = false): string {
  const suffix = download ? '?download=true' : ''
  return `${getApiBase()}/api/tasks/${encodeURIComponent(taskId)}/images/${encodeURIComponent(imageId)}${suffix}`
}

// ============ 文件相关 ============

export interface FileUploadResponse {
  filename: string
  saved_as: string
  path: string
  size: number
  kind?: 'file' | 'directory'
  file_count?: number
  files?: string[]
}

export async function uploadFile(file: File, category: string = 'general'): Promise<FileUploadResponse> {
  const formData = new FormData()
  formData.append('file', file)
  
  const response = await api.post(`/api/files/upload?category=${category}`, formData)
  return response.data
}

export async function uploadDirectory(
  files: File[],
  directoryName: string,
  category: string = 'add-fields'
): Promise<FileUploadResponse> {
  const formData = new FormData()
  files.forEach((file) => formData.append('files', file, file.name))
  const response = await api.post(
    `/api/files/upload-directory?category=${encodeURIComponent(category)}&directory_name=${encodeURIComponent(directoryName)}`,
    formData
  )
  return response.data
}

// ============ 配置相关 ============

export interface ModelOption {
  id: string
  name: string
  description: string
  provider?: 'dashscope' | 'deepseek'
  vision: boolean
  recommended: boolean
  supports_thinking?: boolean
}

export interface MappingReviewDefaults {
  inherit_global_mapping: boolean
  inherit_persistent_mapping: boolean
  apply_major_rules: boolean
  apply_category_rules: boolean
  apply_group_rules: boolean
}

export interface GroupRuleSource {
  minor: string; target_path: string; action: 'map' | 'delete'; priority: number | null
  groups: Array<{id: string; name: string}>
}

export interface Config {
  sku_image_mode: 'sku' | 'long-image'
  lark_image_mode: 'sku' | 'long-image'
  max_candidates: number
  confidence_threshold: number
  model: string
  models: ModelOption[]
  schema_model: string
  schema_models: ModelOption[]
  merge_model: string
  merge_models: ModelOption[]
  deepseek_configured: boolean
  ocr_available: boolean
  ocr_message: string
  llm_default_concurrency: number
  llm_max_concurrency: number
  lark: {
    app_id: string
    app_secret: string
    default_color: string
    tables_cache: any[]
  }
  model_defaults: ModelSettings
  mapping_review_defaults: MappingReviewDefaults
  parameter_image_defaults: {
    image_extraction_engine: 'ai' | 'ocr'
    ocr_failure_policy: 'strict' | 'ai_fallback'
    image_concurrency: number
    locator_ocr_concurrency: number
  }
}

export async function getConfig(): Promise<Config> {
  const response = await api.get('/api/config')
  return response.data
}

export async function updateConfig(data: Partial<Config>): Promise<void> {
  await api.put('/api/config', data)
}

// ============ SSE 相关 ============

export type SSECallback = (event: { type: string; data: any }) => void

export function createSSEConnection(taskId: string, onMessage: SSECallback): () => void {
  const eventSource = new EventSource(`${API_BASE}/api/tasks/${taskId}/stream`)
  
  eventSource.onmessage = (event) => {
    try {
      const data = JSON.parse(event.data)
      onMessage({ type: 'message', data })
    } catch (e) {
      console.error('SSE parse error:', e)
    }
  }
  
  eventSource.addEventListener('step_start', (event) => {
    const data = JSON.parse((event as MessageEvent).data)
    onMessage({ type: 'step_start', data })
  })
  
  eventSource.addEventListener('step_progress', (event) => {
    const data = JSON.parse((event as MessageEvent).data)
    onMessage({ type: 'step_progress', data })
  })
  
  eventSource.addEventListener('step_complete', (event) => {
    const data = JSON.parse((event as MessageEvent).data)
    onMessage({ type: 'step_complete', data })
  })
  
  eventSource.addEventListener('step_error', (event) => {
    const data = JSON.parse((event as MessageEvent).data)
    onMessage({ type: 'step_error', data })
  })
  
  eventSource.addEventListener('task_complete', (event) => {
    const data = JSON.parse((event as MessageEvent).data)
    onMessage({ type: 'task_complete', data })
  })
  
  eventSource.addEventListener('task_error', (event) => {
    const data = JSON.parse((event as MessageEvent).data)
    onMessage({ type: 'task_error', data })
  })

  eventSource.addEventListener('task_awaiting_review', (event) => {
    const data = JSON.parse((event as MessageEvent).data)
    onMessage({ type: 'task_awaiting_review', data })
  })

  eventSource.addEventListener('task_resumed', (event) => {
    const data = JSON.parse((event as MessageEvent).data)
    onMessage({ type: 'task_resumed', data })
  })

  eventSource.addEventListener('task_cancelled', (event) => {
    const data = JSON.parse((event as MessageEvent).data)
    onMessage({ type: 'task_cancelled', data })
  })

  eventSource.addEventListener('sync_complete', (event) => {
    const data = JSON.parse((event as MessageEvent).data)
    onMessage({ type: 'sync_complete', data })
  })

  eventSource.addEventListener('sync_error', (event) => {
    const data = JSON.parse((event as MessageEvent).data)
    onMessage({ type: 'sync_error', data })
  })
  
  eventSource.addEventListener('log', (event) => {
    const data = JSON.parse((event as MessageEvent).data)
    onMessage({ type: 'log', data })
  })

  eventSource.addEventListener('activity', (event) => {
    const data = JSON.parse((event as MessageEvent).data)
    onMessage({ type: 'activity', data })
  })
  
  // 返回清理函数
  return () => {
    eventSource.close()
  }
}

export default api

// ============ 同步相关 ============

export interface SyncResult {
  success: boolean
  message: string
  total: number
  categories: Record<string, {
    fields_created: string[]
    fields_skipped: string[]
    colors_applied: { field: string; status: string }[]
    colors_removed?: { field: string; status: string }[]
    values_filled: { field: string; value: unknown; status: string }[]
    records_updated: number
    value_errors?: string[]
    errors?: string[]
  }>
  errors: { category: string; error: string }[]
}

export interface SyncRequest {
  color_token?: string
  wait_for_field_visibility?: boolean
  overwrite_existing_values?: boolean
}

export async function downloadFillImport(taskId: string): Promise<void> {
  await downloadTaskArtifact(`/api/tasks/${taskId}/fill-import-excel`, '方便填写参数.xlsx')
}

export interface FieldOrderItem {
  path: string
  sample_value: string
  coverage: number
  weighted_coverage?: number
  new_version_coverage?: number
  pair_evidence?: Array<{ other: string; source: 'new' | 'old'; before: number; after: number }>
  median_position: number
  confidence: number
  conflict_evidence: string[]
  order_origin?: 'anchor' | 'voted'
  anchor_sku?: string
  insertion_gap?: number | null
  gap_scores?: number[] | number[][]
}

export interface FieldOrderGroup {
  primary: string
  secondary: string
  anchor_sku?: string
  anchor_source_index?: number | null
  anchor_paths?: string[]
  anchor_source?: 'task' | 'global'
  anchor_is_new_version?: boolean
  fields: FieldOrderItem[]
}

export interface FieldOrderReview {
  group_orders?: MappingReviewV5['group_orders']
  version: number
  ordering_strategy?: string
  ordering_mode?: 'global' | 'task'
  global_order_version?: number | null
  global_mapping_version?: number
  global_draft_revision?: number
  global_anchor_paths?: string[]
  new_version_sku_count?: number
  new_version_vote_weight?: number
  evidence_policy?: 'new_first'
  task_id: string
  status: 'pending' | 'completed'
  primary_anchor?: { sku: string; sequence: string[] }
  secondary_anchors?: Record<string, { sku: string; sequence: string[] }>
  groups: FieldOrderGroup[]
  suggested_paths: string[]
  final_paths: string[]
  manual_override_groups?: Array<{ primary: string; secondary: string }>
  global_save_paths?: string[]
  category_orders?: Array<{ major: string; minor: string; version: number; paths: string[] }>
}

export async function getFieldOrderReview(taskId: string): Promise<FieldOrderReview> {
  const response = await api.get(`/api/tasks/${taskId}/order-review`)
  return response.data
}

export async function remapFieldOrderReview(taskId: string): Promise<FieldOrderReview> {
  return (await api.post(`/api/tasks/${taskId}/order-review/remap`, {}, { timeout: 300000 })).data
}

export async function completeFieldOrderReview(taskId: string, review: FieldOrderReview, finalPaths: string[]): Promise<void> {
  await api.post(`/api/tasks/${taskId}/order-review/complete`, {
    final_paths: finalPaths,
    global_order_version: review.global_order_version,
    global_mapping_version: review.global_mapping_version,
    global_draft_revision: review.global_draft_revision,
    category_order_versions: Object.fromEntries((review.category_orders || []).map((item) => [`${item.major}\u001f${item.minor}`, item.version])),
  })
}

export async function returnFieldOrderReviewToMapping(taskId: string) {
  const response = await api.post(`/api/tasks/${taskId}/order-review/return-to-mapping`)
  return response.data as { message: string; base_version: number; order_review_backup: string }
}

export async function returnFieldReviewToOrder(taskId: string) {
  const response = await api.post(`/api/tasks/${taskId}/field-review/return-to-order`)
  return response.data as {
    message: string
    task_status: 'awaiting_review'
    order_review: { status: 'pending'; field_count: number }
  }
}

export interface SyncColor {
  token: string
  name: string
  hex: string
}

export interface ReviewUploadResponse {
  filename: string
  path: string
  size: number
  row_count: number
  file_count?: number
  files?: { filename: string; row_count: number; size?: number }[]
  kind?: 'xlsx' | 'zip' | 'directory'
  mapping_update?: {
    review_rule_count: number
    llm_rules_cleared: boolean
    categories: string[]
  }
}

export async function uploadReviewFiles(
  taskId: string,
  files: File[]
): Promise<ReviewUploadResponse> {
  const formData = new FormData()
  files.forEach((file) => formData.append('files', file, file.name))
  const response = await api.post(`/api/tasks/${taskId}/review-excels`, formData)
  return response.data
}

export async function uploadReviewFile(
  taskId: string,
  file: File
): Promise<ReviewUploadResponse> {
  const formData = new FormData()
  formData.append('file', file)
  const response = await api.post(`/api/tasks/${taskId}/review-excel`, formData)
  return response.data
}

// 启动同步
export async function startSync(taskId: string, data?: SyncRequest): Promise<void> {
  await api.post(`/api/tasks/${taskId}/sync`, data || {})
}

export async function startColorBrowserLogin(taskId: string): Promise<{ started: boolean; message: string }> {
  const response = await api.post(`/api/tasks/${taskId}/sync/browser-login`)
  return response.data
}

export interface ReviewSyncStartResponse {
  task_id: string
  message: string
}

export async function startReviewSync(data: {
  file: File
  larkUrl: string
  colorToken: string
  waitForFieldVisibility: boolean
  overwriteExistingValues: boolean
  name?: string
}): Promise<ReviewSyncStartResponse> {
  const formData = new FormData()
  formData.append('file', data.file)
  formData.append('lark_url', data.larkUrl)
  formData.append('color_token', data.colorToken)
  formData.append('wait_for_field_visibility', String(data.waitForFieldVisibility))
  formData.append('overwrite_existing_values', String(data.overwriteExistingValues))
  if (data.name?.trim()) formData.append('name', data.name.trim())
  const response = await api.post('/api/tasks/review-sync', formData)
  return response.data
}

export async function startReviewSyncBrowserLogin(
  larkUrl: string
): Promise<{ started: boolean; message: string }> {
  const response = await api.post('/api/tasks/review-sync/browser-login', {
    lark_url: larkUrl,
  })
  return response.data
}

export async function getSyncColors(): Promise<{ items: SyncColor[]; default: string }> {
  const response = await api.get('/api/tasks/sync/colors')
  return response.data
}

// 获取飞书表格列表
export async function getLarkTables(taskId: string): Promise<{ tables: { name: string; table_id: string }[] }> {
  const response = await api.get(`/api/tasks/${taskId}/lark-tables`)
  return response.data
}

// 获取飞书表格字段列表
export async function getLarkTableFields(taskId: string, tableId: string): Promise<{ fields: any[] }> {
  const response = await api.get(`/api/tasks/${taskId}/lark-tables/${tableId}/fields`)
  return response.data
}

// 检查同步认证状态
export interface LarkCliUserSummary {
  identity?: string
  verified?: boolean
  status?: string | null
  token_status?: string | null
  name?: string | null
  open_id?: string | null
  scopes: string[]
}

export interface SyncAuthStatus {
  authenticated: boolean
  cli_available: boolean
  browser_login_state: boolean
  status?: any
  error?: string
  user?: LarkCliUserSummary | null
}

export interface LarkCliAuthLogin {
  login_id: string
  status: 'pending' | 'authenticated' | 'expired' | 'failed'
  expires_at: string
  qr_code_data_url?: string
  verification_url?: string
  error?: string
}

export async function checkSyncAuth(): Promise<SyncAuthStatus> {
  const response = await api.get('/api/tasks/sync/auth-status')
  return response.data
}

export async function startLarkCliAuthLogin(): Promise<LarkCliAuthLogin> {
  const response = await api.post('/api/tasks/sync/auth-login')
  return response.data
}

export async function getLarkCliAuthLogin(loginId: string): Promise<LarkCliAuthLogin> {
  const response = await api.get(`/api/tasks/sync/auth-login/${loginId}`)
  return response.data
}

// ============ 飞书结构检查与填写参数 ============

export interface LarkFieldMetadata {
  field_id: string
  name: string
  type: string
  primary: boolean
  writable: boolean
  target_eligible: boolean
  sku_eligible: boolean
  path_eligible: boolean
}

export interface LarkViewMetadata {
  view_id: string
  name: string
  type: string
}

export interface LarkTableMetadata {
  table_id: string
  name: string
  views: LarkViewMetadata[]
  fields: LarkFieldMetadata[]
}

export interface LarkInspectResponse {
  tables: LarkTableMetadata[]
  default_table_id?: string
  default_view_id?: string
}

export async function inspectLarkBase(larkUrl: string): Promise<LarkInspectResponse> {
  const response = await api.post('/api/lark/inspect', { lark_url: larkUrl })
  return response.data
}

export type DesignScope = 'global' | 'category' | 'sku'
export type DesignRole = 'canvas' | 'title' | 'section' | 'row' | 'label' | 'content' | 'image' | 'caption' | 'divider'
export type DesignContent = 'all' | 'image' | 'mixed' | 'text'
export type DesignPosition = 'any' | 'before' | 'after'
export type DesignSelector = { role: DesignRole; path: string; content: DesignContent; position: DesignPosition }
export type DesignRule = DesignSelector & { values: Record<string, string | number> }
export type DesignSource = {
  lark_url: string; table_id: string; view_id: string; sku_field: string; name_field: string; model_field: string
  record_scope?: 'table' | 'view'
}
export type DesignRecord = { record_id: string; sku: string; product_name: string; product_model: string }
export type DesignGalleryScope = 'table' | 'base'
export type DesignGalleryRecord = DesignRecord & {
  key: string; source: string; category: string[]; jpg: number | null; error: string | null
  batch_id?: string; review_status?: string; image_version?: string | null
  thumb: { width: number; pages: number[]; anchors: Record<string, number>; warnings: string[] } | null
  draft?: { thumb: NonNullable<DesignGalleryRecord['thumb']>; version: string }
}
export type DesignGalleryStatus = {
  scope: DesignGalleryScope; scanned: number; targets: number; ready: boolean; running: boolean
  error: string | null; total: number; thumbnails: number; jpgs: number; failed: number; version: number
  image_source_mode?: 'extract'
  automatic_writeback?: boolean
  publications?: { key: string; status: 'queued' | 'published' | 'failed'; error: string | null }[]
  tables: { id: string; name: string; view: string; warning: string | null; batch_id?: string; fields_available?: boolean }[]; records: DesignGalleryRecord[]
}
const designGalleryPath = '/api/product-detail/design/galleries'
export async function startDesignGallery(larkUrl: string, scope: DesignGalleryScope, extractSkus?: string[]): Promise<{ task_id: string }> {
  return (await api.post(designGalleryPath, { lark_url: larkUrl, scope, extract_skus: extractSkus })).data
}
export async function normalizeDesignGallerySkus(skus: string[], signal: AbortSignal): Promise<{ skus: string[] }> {
  return (await api.post(`${designGalleryPath}/sku-filter`, { skus }, { signal })).data
}
export async function getDesignGallery(taskId: string, since: number, signal: AbortSignal): Promise<DesignGalleryStatus> {
  return (await api.get(`${designGalleryPath}/${encodeURIComponent(taskId)}`, { params: { since }, signal })).data
}
export async function retryDesignGallery(taskId: string, key: string) {
  await api.post(`${designGalleryPath}/${encodeURIComponent(taskId)}/retry`, null, { params: { key } })
}
export async function regenerateDesignGallery(taskId: string, key: string) {
  await api.post(`${designGalleryPath}/${encodeURIComponent(taskId)}/regenerate`, null, { params: { key } })
}
export type DesignPreviewEdit = { kind: 'value' | 'name'; path: string; value: string }
export async function updateDesignGalleryDraft(taskId: string, request: {
  key: string; token: string; revision: number; enabled: boolean; rules: DesignRule[] | null; edit?: DesignPreviewEdit
}, signal?: AbortSignal): Promise<{ updated: boolean }> {
  return (await api.put(`${designGalleryPath}/${encodeURIComponent(taskId)}/draft`, request, { signal })).data
}
export type DesignGalleryFieldPlan = {
  paths: Record<string, string[]>; names: Record<string, string>; signature: string; partial: boolean
  changes: { before: string; after: string; type: string }[]
}
export async function getDesignGalleryFields(taskId: string, source: string, signal?: AbortSignal): Promise<DesignGalleryFieldPlan> {
  return (await api.get(`${designGalleryPath}/${encodeURIComponent(taskId)}/fields`, { params: { source }, signal })).data
}
export async function previewDesignFieldRename(taskId: string, source: string, path: string, name: string): Promise<DesignGalleryFieldPlan> {
  return (await api.post(`${designGalleryPath}/${encodeURIComponent(taskId)}/fields/rename-preview`, { source, path, name })).data
}
export async function publishDesignFieldRename(taskId: string, source: string, signature: string) {
  return (await api.post(`${designGalleryPath}/${encodeURIComponent(taskId)}/fields/rename`, { source, signature }, { timeout: 240_000 })).data
}
export async function createDesignGalleryField(taskId: string, source: string, path: string, kind: 'text' | 'number' | 'attachment'): Promise<{ name: string }> {
  return (await api.post(`${designGalleryPath}/${encodeURIComponent(taskId)}/fields`, { source, path, kind })).data
}
export async function publishDesignGallery(taskId: string, keys: string[]) {
  await api.post(`${designGalleryPath}/${encodeURIComponent(taskId)}/publish`, { keys })
}
export async function openDesignGalleryWorkbench(taskId: string, table: string, record: string | null, signal?: AbortSignal): Promise<{
  source: DesignSource; table_name: string; records: DesignRecord[]; sample: DesignSample | null
}> {
  return (await api.post(`${designGalleryPath}/${encodeURIComponent(taskId)}/workbench`, { table, record }, { signal })).data
}
export function designGalleryImage(taskId: string, key: string, kind: 'thumb' | 'draft' | 'jpg', page: number, download = false, version?: string | null) {
  const query = new URLSearchParams({ key, kind, page: String(page), ...(download ? { download: 'true' } : {}) })
  if (version) query.set('version', version)
  return `${API_BASE}${designGalleryPath}/${encodeURIComponent(taskId)}/image?${query}`
}
export type DesignContentChange = { field: string; before: string; after: string }
export type DesignSampleContent = {
  values: Record<string, { value: string; kind: 'text' | 'number' }>
  images: Record<string, { count: number; draft: boolean }>
  image_keys: Record<string, { field: string; index: number }>
  names: Record<string, string>
  cell_changes: DesignContentChange[]
  name_changes: Pick<DesignContentChange, 'before' | 'after'>[]
  cell_signature: string
  name_signature: string
}
export type DesignSample = { token: string; category: string[]; warnings: string[]; content: DesignSampleContent }
export type DesignContentEdit =
  | DesignPreviewEdit
  | { kind: 'image'; field: string; index: number; file: File; width: number }
export async function saveDesignContent(token: string, change: DesignContentEdit): Promise<DesignSampleContent> {
  if (change.kind === 'image') {
    const data = new FormData()
    data.append('token', token)
    data.append('field', change.field)
    data.append('index', String(change.index))
    data.append('width', String(change.width))
    data.append('file', change.file)
    return (await api.put('/api/product-detail/design/content/image', data)).data
  }
  return (await api.put('/api/product-detail/design/content', { token, ...change })).data
}
export async function publishDesignContent(token: string, scope: 'names' | 'sku', signature: string) {
  await api.post('/api/product-detail/design/content/publish', { token, scope, signature }, { timeout: 240_000 })
}
export type DesignTemplateContext = {
  version: number; global_version: number | null; inherits: boolean; rules: DesignRule[]; global_rules: DesignRule[]
  background: string; page_height: number; template_id?: string; sku_override?: boolean
  effective_template?: { name: string; version: number; scope: 'category' | 'major' | 'global' }
}
type DesignRender = { token: string; scope: DesignScope; rules: DesignRule[] | null; template_id?: string; edit?: DesignPreviewEdit }
type DesignSave = DesignRender & { version: number; global_version: number | null }
export type NamedDesignTemplate = { id: string; name: string; version: number }
export type DesignTemplateTarget = { scope: 'major' | 'category'; major: string; minor: string }
export type DesignTemplateBinding = DesignTemplateTarget & { template_id: string | null; name: string; version: number }
export type DesignTemplateCatalog = { templates: NamedDesignTemplate[]; bindings: DesignTemplateBinding[] }
export type DesignActivationPreview = {
  signature: string; changes: (DesignTemplateTarget & { current: DesignTemplateBinding | null })[]
}

export async function getDesignTemplateCatalog(token?: string): Promise<DesignTemplateCatalog> {
  return (await api.get('/api/product-detail/design/templates', { params: { token } })).data
}
export async function listDesignTemplateCategories(token: string): Promise<{ categories: { major: string; minors: string[] }[] }> {
  return (await api.get('/api/product-detail/design/templates/categories', { params: { token }, timeout: 240_000 })).data
}
export async function copyDesignTemplate(request: DesignSave & { name: string }): Promise<DesignTemplateContext> {
  return (await api.post('/api/product-detail/design/templates', request)).data
}
export async function previewDesignTemplateActivation(token: string, id: string, version: number, targets: DesignTemplateTarget[]): Promise<DesignActivationPreview> {
  return (await api.post(`/api/product-detail/design/templates/${encodeURIComponent(id)}/activation-preview`, { token, version, targets })).data
}
export async function activateDesignTemplate(token: string, id: string, version: number, targets: DesignTemplateTarget[], signature: string): Promise<DesignTemplateCatalog> {
  return (await api.put(`/api/product-detail/design/templates/${encodeURIComponent(id)}/activation`, { token, version, targets, signature })).data
}

export async function listDesignRecords(source: DesignSource, signal?: AbortSignal): Promise<{ records: DesignRecord[] }> {
  return (await api.post('/api/product-detail/design/records', source, { signal })).data
}

export async function openDesignSample(source: DesignSource, recordId: string, signal?: AbortSignal): Promise<DesignSample> {
  return (await api.post('/api/product-detail/design/sample', { ...source, record_id: recordId }, { signal })).data
}

export async function previewDesignTemplate(request: DesignRender, signal?: AbortSignal): Promise<{
  html: string; template: DesignTemplateContext; image_ocr_pending: boolean
}> {
  return (await api.post('/api/product-detail/design/preview', { ...request, use_browser_fonts: true }, { signal })).data
}

export async function getDesignPreviewImageOcr(token: string, signal: AbortSignal): Promise<{ pending: boolean }> {
  return (await api.get('/api/product-detail/design/preview/image-ocr', { params: { token }, signal })).data
}

export async function saveDesignTemplate(request: DesignSave): Promise<DesignTemplateContext> {
  return (await api.put('/api/product-detail/design/template', request)).data
}

export async function exportDesignSample(request: DesignRender) {
  return api.post<Blob>('/api/product-detail/design/export', request, { responseType: 'blob' })
}

// ============ V5 全局相似组 ============

export interface SimilarityMember {
  id: string
  group_id: string
  source_path: string
  source_key: string
  priority: number | null
  is_canonical: boolean
  status: string
  first_category: string
  first_sku: string
  hit_count: number
  source_file: string
  first_parameter_value: string
  origin_group_id?: string
  note: string
  is_draft?: boolean
}

export interface SimilarityGroupSummary {
  id: string
  target_path: string
  target_key: string
  action: 'map' | 'delete'
  is_persistent: boolean
  is_locked: boolean
  delete_reason: string
  status: string
  note: string
  member_count: number
  ranked_count: number
}

export interface SimilarityGroupDetail extends Omit<SimilarityGroupSummary, 'member_count' | 'ranked_count'> {
  members: SimilarityMember[]
  canonical_sample: SimilarityMember | null
  version: number
}

export interface SimilaritySuggestion {
  group_id: string
  target_path: string
  action: 'map' | 'delete'
  delete_reason: string
  matched_member_path: string
  score: number
  levels: Array<{ ngram: number; rapidfuzz: number; token: number; score: number }>
  is_draft?: boolean
  is_current?: boolean
  member_count?: number
  recommendation_scope?: { type: 'persistent' | 'global' | 'major' | 'category'; major?: string; minor?: string }
  recommendation_scopes?: Array<{ type: 'major' | 'category'; major: string; minor?: string }>
  standard_scopes?: Array<{ type: 'persistent' | 'global' | 'major' | 'category'; major?: string; minor?: string }>
}

export interface MappingReviewV5 {
  ai_path_order_strategy?: 'ai_ids_v1'
  ai_path_order_status?: 'ready' | 'stale'
  calculation_seconds?: number
  version: number
  task_id: string
  phase: 'extract_premerge' | 'fill_prewrite'
  base_version: number
  status: string
  task_resumed?: boolean
  new_paths: Array<{
    source_path: string
    assignment_key?: string
    category_scope?: { major: string; minor: string } | null
    available_category_scopes?: Array<{ major: string; minor: string }>
    requires_category_confirmation?: boolean
    major_rule_hit?: boolean
    minor_rule_hit?: boolean
    current_target_path?: string
    inherited_target_path?: string
    inherited_action?: 'map' | 'delete'
    inherited_scope?: 'persistent' | 'global' | ''
    current_action?: 'map' | 'delete' | ''
    group_sources?: GroupRuleSource[]
    group_conflict?: boolean
    occurrences: Array<{
      category: string
      sku: string
      sku_key?: string
      record_id?: string
      source_file: string
      image_path?: string
      original_path?: string
      long_image_path?: string
      processing_mode?: 'sku' | 'long-image' | string
      parameter_value?: string
      original_parameter_value?: string
      value_editable?: boolean
      table_id?: string
      table_name?: string
      major_category?: string
      minor_category?: string
      source_type?: 'additional' | 'base_sku' | 'reference_sku' | string
      allowed_primary?: string[]
    }>
    suggestions: SimilaritySuggestion[]
  }>
  group_orders?: Array<{major: string; minor: string; conflict: boolean; paths: string[]; sources: Array<{minor: string; paths: string[]}>}>
  source_values?: Record<string, Array<{ sku: string; sku_key: string; record_id?:string; parameter_value: string; original_parameter_value: string; value_editable: boolean }>>
  collisions: Array<{
    category_scope?: {major: string; minor: string} | null
    context_count?: number
    group_id: string
    target_path: string
    context: string
    reason: string
    sources: Array<{ source_path: string; value: string; member_id: string; priority: number | null }>
    ranking_members: Array<{ source_path: string; member_id: string; priority: number | null }>
  }>
  missing_targets: Array<{ target_path: string; categories: string[]; table_id?: string; key?: string; status?: string }>
  field_plan: Array<{
    key: string
    table_id: string
    table_name: string
    target_path: string
    status: 'existing' | 'missing' | 'blocked'
    existing_field_type: string
    default_action: 'reuse_field' | 'create_field' | 'pending' | 'blocked'
  }>
  target_fields_by_category: Record<string, string[]>
  target_fields_by_table: Record<string, string[]>
  pre_replace_options?: PreReplaceOptions
  contexts?: Array<{ category?: string; table_name?: string; major_category?: string; minor_category?: string }>
  removals: Array<Record<string, unknown>>
  decisions: Array<Record<string, unknown>>
  draft: {
    assignments: Record<string, {
      action?: 'map' | 'delete' | 'discard' | 'inherit'
      group_id?: string
      new_target_path?: string
      target_path?: string
      delete_reason?: string
      first_category?: string
      first_sku?: string
      source_file?: string
      first_parameter_value?: string
      mapping_scope?: 'persistent' | 'global' | 'major' | 'category'
      category_scope?: { major: string; minor?: string }
    }>
    priorities: Record<string, Record<string, number | null>>
    field_actions: Record<string, 'create_field' | 'disabled'>
    path_corrections: Record<string, string>
    value_splits?: Record<string, { primary: string; secondary: string; type?: 'table'; skip_rows?: number; skip_columns?: number; name_column?: number; value_column?: number; names?: Record<string, string> }>
    value_overrides?: Record<string, Record<string, string>>
    pre_replace: PreReplaceRule | null
    default_mapping_scope: 'global' | 'category'
    inherit_global_mapping?: boolean
    inherit_persistent_mapping?: boolean
    apply_major_rules?: boolean
    apply_category_rules?: boolean
    apply_group_rules?: boolean
  }
}

export type PreReplaceMode = 'level1' | 'level1_level2' | 'level2' | 'level3' | 'regex'

export interface PreReplaceRule {
  mode: PreReplaceMode
  sku?: string
  processing_scope?: 'pending' | 'processed' | 'all'
  source_level1: string
  target_level1: string
  source_level2: string
  target_level2: string
  source_parameter_name?: string
  target_parameter_name?: string
  target_choices?: Record<string,string>
  source_pattern?: string
  replacement_template?: string
  excluded_source_paths: string[]
  standard_scope?: 'global' | 'major' | 'category' | 'feishu'
  standard_category_scope?: { major: string; minor?: string } | null
}

export interface PreReplaceOptions {
  source_level1: string[]
  source_level2: string[]
  source_level1_level2: string[]
  target_level1: string[]
  target_level2: string[]
  target_level1_level2: string[]
}

export interface PreReplacePreviewRow {
  source_path: string
  assignment_key?: string
  effective_source_path: string
  preview_path: string
  matched: boolean
  match_kind: 'target' | 'member' | ''
  group_source: 'global' | 'draft' | 'feishu' | ''
  matched_member_path: string
  group_id: string
  target_path: string
  action: 'map' | 'delete' | ''
  delete_reason: string
  excluded: boolean
  selected_by_default: boolean
  reason: string
  candidates?: string[]
  requires_choice?: boolean
}

export interface FocusedMappingSuggestions {
  task_id: string
  base_version: number
  source_path: string
  effective_source_path: string
  mode: 'source' | 'draft_group'
  subject_path: string
  current_group_id: string
  affected_source_paths: string[]
  suggestions: SimilaritySuggestion[]
  feishu_fields?: Array<{ target_path: string; score: number }>
  draft_groups: Array<{
    group_id: string
    selectable_group_id?: string
    target_path: string
    action: 'map' | 'delete'
    delete_reason: string
    member_count: number
    members: SimilarityMember[]
    draft_member_sources?: string[]
    recommendation_scope?: { type: 'persistent' | 'global' | 'major' | 'category'; major?: string; minor?: string }
    recommendation_scopes?: Array<{ type: 'major' | 'category'; major: string; minor?: string }>
  }>
}

export async function getSimilarityGroups(params?: { query?: string; status?: 'active' | 'archived' | ''; page?: number; page_size?: number; is_persistent?: boolean }) {
  const response = await api.get('/api/field-mapping-groups', { params })
  return response.data as { items: SimilarityGroupSummary[]; total: number; page: number; page_size: number; version: number }
}

export interface GlobalFieldOrder {
  version: number
  selected_paths: string[]
  candidates: string[]
}

export async function getGlobalFieldOrder(): Promise<GlobalFieldOrder> {
  const response = await api.get('/api/field-ordering/global')
  return response.data
}

export interface GlobalFieldOrderDraft {
  status: 'none' | 'ready' | 'stale' | 'failed'
  revision?: number
  base_order_version?: number
  mapping_version?: number
  selected_paths?: string[]
  review?: FieldOrderReview
  source_sku_count?: number
  skipped_skus?: Array<{ sku: string; reason: string }>
  trigger_task_id?: string
  error?: string
  created_at?: string
  updated_at?: string
}

export async function getGlobalFieldOrderDraft(): Promise<GlobalFieldOrderDraft> {
  return (await api.get('/api/field-ordering/global/draft')).data
}

export interface GlobalFieldOrderSuggestion extends GlobalFieldOrder {
  review: FieldOrderReview
  source_sku_count: number
  skipped_skus: Array<{ sku: string; reason: string }>
  mapping_version: number
  draft: GlobalFieldOrderDraft
}

export async function suggestGlobalFieldOrder(): Promise<GlobalFieldOrderSuggestion> {
  return (await api.post('/api/field-ordering/global/suggest', {}, { timeout: 300000 })).data
}

export async function saveGlobalFieldOrder(expectedVersion: number, selectedPaths: string[], draftRevision?: number): Promise<GlobalFieldOrder> {
  const response = await api.put('/api/field-ordering/global', {
    expected_version: expectedVersion,
    selected_paths: selectedPaths,
    draft_revision: draftRevision,
  })
  return response.data
}

export async function getSimilarityGroup(groupId: string): Promise<SimilarityGroupDetail> {
  const response = await api.get(`/api/field-mapping-groups/${groupId}`)
  return response.data
}

export async function openSimilarityGroupMemberPath(groupId: string, memberId: string, reveal = false) {
  const response = await api.post(`/api/field-mapping-groups/${groupId}/members/${memberId}/open-path`, { reveal })
  return response.data as { opened: boolean; path: string; kind: 'image' | 'file' | 'directory' }
}

export async function getSimilaritySuggestions(sourcePath: string, excludeGroupId?: string) {
  const response = await api.get('/api/field-mapping-groups/suggestions', {
    params: { source_path: sourcePath, exclude_group_id: excludeGroupId || '' },
  })
  return response.data as { items: SimilaritySuggestion[]; version: number }
}

export interface FieldEvidenceItem {
  evidence_id: string
  source_path: string
  sku: string
  major: string
  minor: string
  parameter_value: string
  source_task_id: string
  source_table_name: string
  source_file: string
  historical_standard_path_override: string
  markdown_available: boolean
  markdown_url: string
  image_available: boolean
  image_url: string
}

export interface FieldEffectiveLayer {
  scope: string
  mode: string
  target_path: string
  action: string
  group_id: string | null
  member_id: string | null
  rule_id: string | null
  active: boolean
}

export interface FieldInspection {
  version: number
  inventory: {total: number; items: Array<{source_path: string; source_key: string; scope: string; major: string; minor: string; target_path: string; action: string; group_id: string | null; member_id: string | null; rule_id: string | null; is_persistent: boolean; hit_count: number}>; next_cursor: string | null} | null
  evidence: {source_path: string; total: number; items: FieldEvidenceItem[]; next_cursor: string | null} | null
  effective: {source_path: string; major: string; minor: string; layers: FieldEffectiveLayer[]; effective: {scope: string; target_path: string; action: string; mode: string}} | null
}

export async function getFieldInspectionInventory(query: string, cursor = ''): Promise<FieldInspection> {
  return (await api.get('/api/field-mapping-groups/inspection', {params: {query, inventory_cursor: cursor, limit: 20}})).data
}

export async function getFieldInspectionDetail(sourcePath: string, major = '', minor = '', cursor = ''): Promise<FieldInspection> {
  return (await api.get('/api/field-mapping-groups/inspection', {params: {source_path: sourcePath, major, minor, evidence_cursor: cursor, limit: 10}})).data
}

export async function commitSimilarityChanges(expectedVersion: number, changes: Array<Record<string, unknown>>, sourceTaskId = '') {
  const response = await api.post('/api/field-mapping-groups/commit', {
    expected_version: expectedVersion,
    changes,
    source_task_id: sourceTaskId,
  })
  return response.data as { version: number; changes: number }
}

export async function getMappingVersions() {
  const response = await api.get('/api/field-mapping-versions')
  return response.data as { current_version: number; items: Array<{ version: number; action: string; summary: Record<string, unknown>; created_at: string }> }
}

export interface SubmittedPathHistoryItem {
  version: number
  created_at: string
  source_task_id: string
  source_path: string
  target_path: string
  mapping_scope: 'persistent' | 'global' | 'major' | 'category'
  category_scope: { major: string; minor?: string } | null
}

export async function getSubmittedPathHistory(sourcePath: string, major = '', minor = '') {
  const response = await api.get('/api/field-mapping-versions/path-history', { params: { source_path: sourcePath, major, minor } })
  return response.data as { items: SubmittedPathHistoryItem[] }
}

export async function getMappingVersionDiff(version: number) {
  const response = await api.get(`/api/field-mapping-versions/${version}/diff`)
  return response.data as { target_version: number; current_version: number; group: Record<string, number>; member: Record<string, number>; category_rule?: Record<string, number> }
}

export async function restoreMappingVersion(version: number, expectedVersion: number) {
  const response = await api.post(`/api/field-mapping-versions/${version}/restore`, {
    expected_version: expectedVersion,
    confirm: true,
  })
  return response.data
}

export async function getMappingReviewV5(taskId: string): Promise<MappingReviewV5> {
  const response = await api.get(`/api/tasks/${taskId}/mapping-review`, {timeout: REBASE_MAPPING_REVIEW_TIMEOUT_MS})
  return response.data
}

export async function sortMappingReviewV5Paths(taskId: string, expectedBaseVersion: number): Promise<MappingReviewV5> {
  const response = await api.post(`/api/tasks/${taskId}/mapping-review/ai-sort-paths`,
    { expected_base_version: expectedBaseVersion }, { timeout: 600000 })
  return response.data
}

export interface MappingAiRecommendation {
  assignment_key: string
  source_path: string
  scope: 'persistent' | 'global' | 'major' | 'category'
  action: 'map' | 'delete' | 'discard'
  target_path: string
  group_id?: string | null
  new_target_path?: string | null
  category_scope?: { major: string; minor?: string } | null
  reason: string
  evidence_refs: string[]
  confidence?: number | null
}

export interface MappingAiRecommendationSheet {
  status: 'missing' | 'ready' | 'stale' | 'applied'
  recommendation_id: string | null
  base_version: number | null
  draft_sha256: string | null
  items: MappingAiRecommendation[]
  pending_path_count?: number
  considered_path_count?: number
  skipped_path_count?: number
  rejected_item_count?: number
  batch_count?: number
  evidence_catalog?: Record<string, {
    type?: 'task_path' | 'candidate_group' | 'category_rule'
    assignment_key?: string
    group_id?: string
    source_path?: string
    target_path?: string
    matched_member_path?: string
    recommendation_scopes?: Array<{ type: string; major?: string; minor?: string }>
    evidence_id?: string
    sku?: string
    major?: string
    minor?: string
    parameter_value?: string
    source_table_name?: string
    source_file?: string
    markdown_available?: boolean
    image_available?: boolean
  }>
}

export async function getMappingAiRecommendations(taskId: string): Promise<MappingAiRecommendationSheet> {
  return (await api.get(`/api/tasks/${taskId}/mapping-review/ai-recommendations`)).data
}

export async function generateMappingAiRecommendations(taskId: string): Promise<MappingAiRecommendationSheet> {
  return (await api.post(`/api/tasks/${taskId}/mapping-review/ai-recommendations/generate`, {}, { timeout: 300000 })).data
}

export async function applyMappingAiRecommendations(
  taskId: string,
  sheet: MappingAiRecommendationSheet,
  selectedAssignmentKeys: string[],
): Promise<{ review: MappingReviewV5; recommendations: MappingAiRecommendationSheet }> {
  return (await api.post(`/api/tasks/${taskId}/mapping-review/ai-recommendations/apply`, {
    recommendation_id: sheet.recommendation_id,
    selected_assignment_keys: selectedAssignmentKeys,
    expected_base_version: sheet.base_version,
    expected_draft_sha256: sheet.draft_sha256,
  })).data
}

export async function previewMappingCollisions(taskId: string, draft: MappingReviewV5['draft'], signal?: AbortSignal): Promise<{ field_plan?: MappingReviewV5['field_plan']; collisions: MappingReviewV5['collisions']; ranking_groups: MappingReviewV5['collisions']; target_conflicts?: Array<{ assignment_key: string; source_path: string; target_path: string; group_id: string; group_target_path: string }>; scoped_draft_conflicts: Array<{ scope: { major: string; minor: string }; effective_source_path: string; decisions: Array<{ assignment_key: string; source_path: string; mode: string; action: string; target_path: string }> }> }> {
  return (await api.post(`/api/tasks/${taskId}/mapping-review/collisions`, draft, { signal })).data
}

export async function saveMappingReviewV5Draft(taskId: string, draft: MappingReviewV5['draft'], baseVersion?: number): Promise<MappingReviewV5> {
  const response = await api.put(`/api/tasks/${taskId}/mapping-review/draft`, { ...draft, _base_version: baseVersion }, {timeout: REBASE_MAPPING_REVIEW_TIMEOUT_MS})
  return response.data
}

export async function recalculateMappingReviewV5(taskId: string, draft: MappingReviewV5['draft']) {
  const response = await api.post(`/api/tasks/${taskId}/mapping-review/recalculate`, draft)
  return response.data as {
    task_id: string
    base_version: number
    new_paths: MappingReviewV5['new_paths']
    draft_groups: Array<{
      group_id: string
      target_path: string
      action: 'map' | 'delete'
      delete_reason: string
      member_count: number
      members: SimilarityMember[]
    }>
  }
}

export async function getFeishuFieldSuggestions(taskId: string, draft: MappingReviewV5['draft'], sourcePath: string, signal?: AbortSignal) {
  const response = await api.post(`/api/tasks/${taskId}/mapping-review/feishu-field-suggestions`, {draft, source_path: sourcePath}, {signal})
  return response.data as {source_path: string; feishu_fields: Array<{target_path: string; score: number}>}
}

export async function getFocusedMappingReviewSuggestions(
  taskId: string,
  draft: MappingReviewV5['draft'],
  sourcePath: string,
  search = '',
  limit = 5,
  stage: 'category' | 'all' = 'all',
  signal?: AbortSignal,
  categoryGroupId = '',
): Promise<FocusedMappingSuggestions> {
  const response = await api.post(
    `/api/tasks/${taskId}/mapping-review/suggestions`,
    { draft, source_path: sourcePath, search, limit, stage, category_group_id: categoryGroupId },
    { signal },
  )
  return response.data
}

export interface RecommendationCategoryGroup { id: string; major: string; name: string; minors: string[] }
export async function getRecommendationCategoryGroups(): Promise<{items: RecommendationCategoryGroup[]}> {
  return (await api.get('/api/field-mapping-groups/recommendation-category-groups')).data
}
export async function saveRecommendationCategoryGroup(group: RecommendationCategoryGroup): Promise<RecommendationCategoryGroup> {
  return (await api.put('/api/field-mapping-groups/recommendation-category-groups', group)).data
}

export async function previewMappingReviewPreReplace(
  taskId: string,
  draft: MappingReviewV5['draft'],
  signal?: AbortSignal,
) {
  const response = await api.post(
    `/api/tasks/${taskId}/mapping-review/pre-replace-preview`,
    { draft },
    { signal },
  )
  return response.data as {
    task_id: string
    mode: PreReplaceMode
    rows: PreReplacePreviewRow[]
    matched: number
    selected: number
    options: PreReplaceOptions
  }
}

export async function openMappingReviewPath(
  taskId: string,
  sourcePath: string,
  occurrenceIndex: number,
  reveal = false,
) {
  const response = await api.post(`/api/tasks/${taskId}/mapping-review/open-path`, {
    source_path: sourcePath,
    occurrence_index: occurrenceIndex,
    reveal,
  })
  return response.data as { opened: boolean; path: string; kind: 'image' | 'directory' }
}

export async function completeMappingReviewV5(taskId: string, expectedVersion: number) {
  const response = await api.post(`/api/tasks/${taskId}/mapping-review/complete`, { expected_version: expectedVersion })
  return response.data
}

export async function rebaseMappingReviewV5(taskId: string, resetPathDecisions = false): Promise<MappingReviewV5> {
  const response = await api.post(
    `/api/tasks/${taskId}/mapping-review/rebase`,
    undefined,
    { params: { reset_path_decisions: resetPathDecisions }, timeout: REBASE_MAPPING_REVIEW_TIMEOUT_MS },
  )
  return response.data
}

// ============ 详情页字段查询目录 ============

export interface DetailCategoryImportStatus {
  version: number
  source_file: string
  sheet_name: string
  major_column: string
  minor_column: string
  sku_column: string
  row_count: number
  updated_at: string | null
}

export interface DetailCategoryWorkbookInspection {
  file_hash: string
  sheets: Array<{
    name: string
    headers: string[]
    samples: Array<Record<string, unknown>>
  }>
}

export interface DetailCategoryImportPreview {
  valid: boolean
  file_hash: string
  expected_version: number
  row_count: number
  duplicate_count: number
  skipped_without_sku_count: number
  unclassified_sku_count: number
  major_count: number
  minor_count: number
  errors: string[]
  sample: Array<{ sku: string; major_category: string; minor_category: string; source_row: number }>
}

export interface DetailCategoryReviewCandidate {
  major: string
  minor: string
  sku_count: number
  examples: string[]
}

export interface DetailCategoryReviewGroup {
  root_task_id: string
  task_name: string
  conflict_type: 'multiple' | 'no_evidence' | 'manual_required'
  candidates: DetailCategoryReviewCandidate[]
  skus: string[]
}

export interface DetailCategoryReviews {
  items: DetailCategoryReviewGroup[]
  pending_skus: number
  pending_tasks: number
}

export interface DetailLegacyMigrationConflict {
  id: string
  source_path: string
  legacy_target_path: string
  current_action: string
  current_target_path: string
  sku_count: number
  field_count: number
}

export interface DetailLegacyMigrationConflictGroup {
  major: string
  minor: string
  items: DetailLegacyMigrationConflict[]
}

export interface DetailLegacyMigrationConflicts {
  items: DetailLegacyMigrationConflictGroup[]
  pending_categories: number
  pending_fields: number
}

export interface DetailPathIndexStatus {
  status: 'empty' | 'stale' | 'building' | 'ready' | 'failed'
  stale: boolean
  active_generation: number
  last_mode: '' | 'full' | 'incremental'
  last_duration_ms: number | null
  built_at: string
  error: string
}

export interface DetailSkuSummary {
  sku: string
  major: string
  minor: string
  classified: boolean
}

export interface DetailSkuParameterItem {
  position: number
  source_path: string
  source_names: string[]
  standard_path: string
  primary: string
  secondary: string
  name: string
  value: string
  source_task_id: string
  source_table_name: string
  source_file: string
  updated_at: string
}

export interface DetailSkuDetail extends DetailSkuSummary {
  source_task_id: string
  updated_at: string
  items: DetailSkuParameterItem[]
}

export interface DetailCategoryColumnMapping {
  sheet_name: string
  major_column: string
  minor_column: string
  sku_column: string
}

function categoryImportForm(file: File, mapping: DetailCategoryColumnMapping) {
  const form = new FormData()
  form.append('file', file)
  form.append('sheet_name', mapping.sheet_name)
  form.append('major_column', mapping.major_column)
  form.append('minor_column', mapping.minor_column)
  form.append('sku_column', mapping.sku_column)
  return form
}

export async function getDetailCategoryImportStatus(): Promise<DetailCategoryImportStatus> {
  const response = await api.get('/api/detail-catalog/category-import/status')
  return response.data
}

export async function inspectDetailCategoryWorkbook(file: File): Promise<DetailCategoryWorkbookInspection> {
  const form = new FormData()
  form.append('file', file)
  const response = await api.post('/api/detail-catalog/category-import/inspect', form)
  return response.data
}

export async function previewDetailCategoryImport(file: File, mapping: DetailCategoryColumnMapping): Promise<DetailCategoryImportPreview> {
  const response = await api.post('/api/detail-catalog/category-import/preview', categoryImportForm(file, mapping))
  return response.data
}

export async function replaceDetailCategoryImport(
  file: File,
  mapping: DetailCategoryColumnMapping,
  preview: DetailCategoryImportPreview,
  overwriteManual = false,
): Promise<DetailCategoryImportStatus & { duplicate_count: number }> {
  const form = categoryImportForm(file, mapping)
  form.append('expected_hash', preview.file_hash)
  form.append('expected_version', String(preview.expected_version))
  form.append('overwrite_manual', String(overwriteManual))
  const response = await api.post('/api/detail-catalog/category-import/replace', form)
  return response.data
}

export async function getDetailCategories() {
  const response = await api.get('/api/detail-catalog/categories')
  return response.data as {
    version: number
    items: Array<{ major: string; minors: string[] }>
    index: DetailPathIndexStatus
  }
}

export async function getDetailPathOptions(params: {
  major: string
  minor: string
  level: 'primary' | 'secondary' | 'name'
  primary?: string
  secondary?: string
  query?: string
}) {
  const response = await api.get('/api/detail-catalog/paths', { params })
  return response.data as {
    items: string[]
    paths: Array<{ standard_path: string; primary: string; secondary: string; name: string; source_names: string[] }>
    total_paths: number
    index: DetailPathIndexStatus
  }
}

export async function searchDetailSkus(query = '') {
  const response = await api.get('/api/detail-catalog/skus', { params: { query } })
  return response.data as { items: DetailSkuSummary[] }
}

export async function getDetailSku(sku: string): Promise<DetailSkuDetail> {
  const response = await api.get(`/api/detail-catalog/skus/${encodeURIComponent(sku)}`)
  return response.data
}

export async function getOriginalParameterSources(standard_path: string, source_name: string) {
  const response = await api.get('/api/detail-catalog/original-parameter-sources', {
    params: { standard_path, source_name },
  })
  return response.data as {
    items: Array<{ sku: string; category: string; directories: string[]; historical: boolean; is_new_version: boolean }>
    total: number
    provenance: string[]
    message: string
  }
}

export async function getDesignSyncStatus() {
  const response = await api.get('/api/detail-catalog/sync-status')
  return response.data as { ready: boolean; data_time: string | null; checked_at: string | null; delayed: boolean }
}

export async function getDetailCategoryReviews(): Promise<DetailCategoryReviews> {
  const response = await api.get('/api/detail-catalog/category-reviews')
  return response.data
}

export async function resolveDetailCategoryReviews(input: {
  skus: string[]
  major: string
  minor: string
}): Promise<DetailCategoryReviews & { updated: number }> {
  const response = await api.post('/api/detail-catalog/category-reviews/resolve', input)
  return response.data
}

export async function getDetailLegacyMigrationConflicts(): Promise<DetailLegacyMigrationConflicts> {
  const response = await api.get('/api/detail-catalog/legacy-migration/conflicts')
  return response.data
}

export async function resolveDetailLegacyMigrationConflict(
  conflictId: string,
  decision: 'current' | 'legacy' | 'skip',
): Promise<DetailLegacyMigrationConflicts & { inserted_parameters: number }> {
  const response = await api.post(`/api/detail-catalog/legacy-migration/conflicts/${encodeURIComponent(conflictId)}/resolve`, { decision })
  return response.data
}

// ============ 参数图生成 ============

export interface ProductDetailSource {
  table_name?: string
  name?: string
  lark_url: string
  table_id: string
  view_id: string
  sku_field: string
  name_field?: string
  model_field?: string
  template_mode: 'global' | 'category'
  field_decisions?: Record<string, string>
  field_signature?: string
}

export interface ProductDetailRecord {
  record_id: string
  sku: string
  product_name: string
  product_model: string
  category: string[]
  source_values: Record<string, string>
  values: Record<string, string>
  attachments?: Record<string, string[]>
  image_captions?: Record<string, (string | {text:string; color?:string | null})[]>
  image_field_aliases?: Record<string, string[]>
  source_structure?: Record<string, boolean>
  leading_image_headings?: string[]
  structure_warnings?: string[]
  ordered_paths?: string[]
  ordering_ready?: boolean
}

export interface ProductDetailPreflight {
  valid: boolean
  records: ProductDetailRecord[]
  record_count: number
  ignored_fields: string[]
  invalid_fields: string[]
  unmapped_fields: Array<{ source_path: string; workbench_url: string }>
  errors: Array<Record<string, unknown>>
  mapping_version: number
  global_order_version: number
  global_order: string[]
  category_orders?: Array<{ category: string[]; version: number; global_order_version: number; paths: string[] }>
  field_signature?: string
  field_differences?: Array<{
    key: string; category: string[]; kind: 'field' | 'image'; source_path: string; previous_target: string
    target_path: string | null; status: 'pending' | 'mapped' | 'excluded' | 'image_covered'; candidates: string[]
    image_evidence?: { image_path: string; recognized_note: string; recognized_name: string }
    samples: Array<{ sku: string; value: string }>; images?: string[]
  }>
}

export interface ProductDetailDraftPayload {
  source: ProductDetailSource
  selected_sku: string
  selected_field: string
  template: any | null
  template_scope: 'global' | 'category'
  template_version: number
}

export interface ProductDetailDraft {
  exists: boolean
  task_id: string
  task_status: Task['status']
  revision: number
  updated_at: string | null
  payload: ProductDetailDraftPayload | null
  preflight_cache: {
    source: ProductDetailSource
    result: ProductDetailPreflight
    updated_at: string | null
  } | null
}

export async function getProductDetailDraft(taskId = ''): Promise<ProductDetailDraft> {
  return (await api.get(taskId ? `/api/product-detail/draft/${encodeURIComponent(taskId)}` : '/api/product-detail/draft')).data
}

export async function saveProductDetailDraft(payload: ProductDetailDraftPayload, taskId = ''): Promise<ProductDetailDraft> {
  return (await api.put('/api/product-detail/draft', { payload, task_id: taskId })).data
}

export async function preflightProductDetail(source: ProductDetailSource, taskId = ''): Promise<ProductDetailPreflight> {
  return (await api.post('/api/product-detail/preflight', { ...source, task_id: taskId })).data
}

export async function getProductDetailTemplate(scope: 'global' | 'category', major = '', minor = '') {
  return (await api.get(`/api/product-detail/templates/${scope}`, { params: { major, minor } })).data as {
    scope: string; major: string; minor: string; version: number; template: any
  }
}

export async function saveProductDetailTemplate(scope: 'global' | 'category', template: any, expectedVersion: number, major = '', minor = '') {
  return (await api.put(`/api/product-detail/templates/${scope}`, { template, expected_version: expectedVersion }, { params: { major, minor } })).data
}

export async function saveProductDetailCategoryOrder(major: string, minor: string, orderedPaths: string[], expectedVersion: number, expectedGlobalOrderVersion: number) {
  return (await api.put('/api/product-detail/category-order', {
    ordered_paths: orderedPaths, expected_version: expectedVersion, expected_global_order_version: expectedGlobalOrderVersion,
  }, { params: { major, minor } })).data as { category: string[]; version: number; global_order_version: number; paths: string[] }
}

export async function resetProductDetailTemplate(scope: 'global' | 'category', template: any, expectedVersion: number, major = '', minor = '') {
  return (await api.post(`/api/product-detail/templates/${scope}/reset`, { template, expected_version: expectedVersion }, { params: { major, minor } })).data
}

export async function previewProductDetail(record: ProductDetailRecord, template: any, globalOrder: string[]) {
  return (await api.post('/api/product-detail/preview', { record, template, global_order: globalOrder }, { responseType: 'text' })).data as string
}

export async function exportProductDetailPreview(record: ProductDetailRecord, template: any, globalOrder: string[]) {
  const response = await api.post('/api/product-detail/preview/export', {
    record, template, global_order: globalOrder,
  }, { responseType: 'blob', timeout: 120000 })
  const disposition = String(response.headers['content-disposition'] || '')
  const encodedName = disposition.match(/filename\*=UTF-8''([^;]+)/i)?.[1]
  const extension = String(response.headers['content-type']).includes('zip')
    ? 'zip'
    : template?.canvas?.export_format === 'png' ? 'png' : 'jpg'
  const stem = [record.sku, record.product_model].filter(Boolean).join('_') || '参数图'
  return { blob: response.data as Blob, filename: encodedName ? decodeURIComponent(encodedName) : `${stem}.${extension}` }
}

export async function createProductDetailTask(source: ProductDetailSource, taskId = '') {
  return (await api.post('/api/product-detail/tasks', { ...source, task_id: taskId })).data as { id: string; name: string; status: string }
}

export async function createProductDetailVisualSyncTask(source: ProductDetailSource) {
  return (await api.post('/api/product-detail/visual-sync/tasks', source)).data as { id: string; name: string; status: string }
}

export interface ProductDetailVisualCrop {
  field_path: string
  crop_path: string
  source_box: number[]
  score: number
  start_text: string
  stop_text: string
  mapping_status: 'resolved' | 'unresolved'
  mapping_source: 'sku_mapping' | 'field_path' | 'visual_placeholder' | 'title_hierarchy'
  mapping_candidates: string[]
}

export interface ProductDetailVisualReviewItem {
  detection_status?: 'detected' | 'needs_review'
  detection_message?: string
  sku: string
  record_id: string
  long_image_path: string
  annotated_path: string
  crops: ProductDetailVisualCrop[]
  field_options?: string[]
}

export async function getProductDetailVisualReview(taskId: string) {
  return (await api.get(`/api/product-detail/visual-sync/tasks/${taskId}/review`)).data as {
    phase: string; feishu_write_count: number; items: ProductDetailVisualReviewItem[]
  }
}

export async function approveProductDetailVisualReview(taskId: string, decisions: Array<{sku: string; crop_path: string; action: 'keep' | 'exclude'; field_path?: string}>) {
  return (await api.post(`/api/product-detail/visual-sync/tasks/${taskId}/approve`, { decisions })).data
}

export function productDetailVisualFileUrl(taskId: string, path: string) {
  return `${getApiBase()}/api/product-detail/visual-sync/tasks/${taskId}/file?path=${encodeURIComponent(path)}`
}

export interface ProductBatchSource {
  data_source?: 'main' | 'test'
  lark_url: string; table_id: string; view_id: string; record_scope: 'table' | 'view'
  image_source_mode: 'extract' | 'existing'; sku_field: string; name_field: string; model_field: string
  record_ids: string[]; all_records: boolean; name?: string
}

export interface ProductBatchAsset {
  id: string; path: string; origin: 'existing' | 'extracted'; field_name: string; anchor: string; title: string
  source_kind?: 'main_png'; source_name?: string
  original_crop?: string; caption_image?: string
  device_bounds_only?: boolean
    interval_screenshot?: boolean
  technical_image_excluded?: boolean
  device_crop?: string; device_box?: number[] | null; free_width?: boolean
  decision: 'keep' | 'exclude' | 'pending'; score: number | null; source_box?: number[] | null
  captions?: {text:string; bbox?:number[]; color?:string | null}[]
  decision_before_source_exclusion?: 'keep' | 'exclude' | 'pending'
  reextract_conflict?: boolean
}

export interface ProductSourceExclusion {
  box: number[]; source_paths: string[]
}

export type ProductImagePathRule = {
  kind: 'primary' | 'secondary' | 'section' | 'parameter'
  source: string
  target: string
}

export type TechnicalImageMode = 'auto' | 'png' | 'screenshot' | 'none'

export type ProductCaptionReplacements = {version: number; rules: {source: string; target: string; applies_to: ('caption' | 'secondary')[]}[]}

export interface ProductBatchRecord {
  caption_replacements?: ProductCaptionReplacements
  field_mapping_sources?: Array<{source_path:string;target_path:string;source_position:number;value:string}>
  field_mapping_targets?: string[]
  image_path_rules?: { version: number; rules: ProductImagePathRule[] }
  global_image_path_rules?: { version: number; rules: ProductImagePathRule[] }
  technical_image_mode?: TechnicalImageMode
  technical_image_override?: TechnicalImageMode | null
  rendered_technical_image?: {asset_id: string; path: string; mode: 'png' | 'screenshot'}
  editable?: boolean
  image_editable?: boolean
  last_published_revision?: number | null
  obsolete_image_fields?: string[]
  template_editable?: boolean
  main_png_sizing?: {reference_height: number | null; display_height: number; rendered_height?: number; issue: string; editable: boolean} | null
  screenshot_sizing?: {display_height: number; editable: boolean} | null
  main_png_confirmed_issues?: string[]
  image_placement?: Record<string, ProductImagePlacementInfo>
  record_id: string; sku: string; product_name: string; product_model: string; status: string; revision: number
  issues: string[]; warnings: string[]; original: string; annotated: string; generated: string; pages: string[]
  assets: ProductBatchAsset[]; field_options: string[]; image_count: number; crop_count: number
  publish_stage?: string; timings?: Record<string,{seconds:number;calls:number;last_seconds?:number}> | null
  category: string[]; existing_paths: string[]; new_parameters: Record<string,string>
  image_source_mode?: 'extract' | 'existing'
  extraction_outdated?: boolean
  source_groups?: Record<string, string[]>
  source_exclusions?: ProductSourceExclusion[]
  field_differences: NonNullable<ProductDetailPreflight['field_differences']>
}

export interface ProductImagePlacementInfo {
  reason: string; title: string; level: string; source_parent: string; case_key: string
  recommended_anchor: string; evidence: string
  parameter_candidates?: string[]
}

export interface ProductImagePlacementPlan {
  asset_id: string; anchor: string; scope: 'current' | 'batch'; signature: string
  matches: Array<{record_id:string;sku:string;asset_id:string;revision:number}>
}

export interface ProductBatchReview {
  source_task_id?: string | null
  technical_image_default?: TechnicalImageMode
  technical_image_enabled?: boolean
  id: string; name: string; operation: string | null; error: string; request: ProductBatchSource
  output_fields?: string[]
  records: ProductBatchRecord[]; counts: Record<string, number>
  total: number; filtered_total: number; page: number; page_size: number
  mapping_version: number
  original_matches: Array<{filename: string; status: string; message?: string; sku?: string}>
  fill_source_task_id?: string
  fill_reruns?: Array<{id:string;name:string;task_status:string;status:string;error?:string;artifact_errors?:Record<string,string>;generated_task_ids?:string[]}>
}

export async function getProductBatchFillTasks(taskId: string): Promise<{tasks:Array<{id:string;name:string;status:string;root_task_id:string;created_at:string}>}> {
  return (await api.get(`/api/product-detail/batch/tasks/${taskId}/fill-tasks`, {timeout:180000})).data
}

export async function productBatchPost<T = any>(path: string, body: unknown): Promise<T> {
  return (await api.post(`/api/product-detail/batch/${path}`, body, { timeout: 180000 })).data
}

export interface LarkButtonSetupResult {
  base_token: string
  tables: Array<{
    table_id: string
    table_name: string
    url: string
    status: 'configured' | 'existing' | 'skipped' | 'failed'
    message?: string
    workflow_id?: string
  }>
}

export async function setupLarkImageButtons(larkUrl: string): Promise<LarkButtonSetupResult> {
  return (await api.post('/api/product-detail/lark-button-setup', { lark_url: larkUrl }, { timeout: 900000 })).data
}

export async function getProductBatchRecordTemplate(taskId: string, recordId: string, revision: number) {
  return (await api.get<{template: any; template_version: number; html: string}>(
    '/api/product-detail/batch/tasks/' + taskId + '/records/' + recordId + '/template',
    { params: {revision}, timeout: 60000 },
  )).data
}

export async function previewProductBatchRecordTemplate(taskId: string, recordId: string, revision: number, template: unknown, signal: AbortSignal) {
  return (await api.post<{html: string}>(
    '/api/product-detail/batch/tasks/' + taskId + '/records/' + recordId + '/template/preview',
    { revision, template }, { signal, timeout: 60000 },
  )).data
}

export async function getProductBatchMainPngPreview(taskId: string, recordId: string, revision: number, signal?:AbortSignal, screenshot=false) {
  return (await api.get<{html:string; image_key:string; max_height:number; crop:{path:string; width:number; height:number; bounds:[number,number]; suggested:[number,number]} | null}>(
    `/api/product-detail/batch/tasks/${taskId}/records/${recordId}/main-png-height`,
    {params: {revision, screenshot}, timeout: 60000, signal},
  )).data
}

export async function getProductBatch(taskId: string, params: {page?:number;page_size?:number;search?:string;status?:string;record_id?:string;selection_only?:boolean} = {}, signal?:AbortSignal): Promise<ProductBatchReview> {
  return (await api.get(`/api/product-detail/batch/tasks/${taskId}`, {params, signal, timeout: params.record_id ? 15000 : undefined})).data
}

export type ProductOrderScope = 'global' | 'minor' | 'sku'
export type ProductOrderKind = 'primary' | 'secondary' | 'field' | 'image'
export interface ProductOrderRule {
  kind: ProductOrderKind
  path: string
  target: string
  placement: 'before' | 'after' | 'start' | 'end'
  asset_id?: string
  target_asset_id?: string
  enabled?: boolean
}
export interface ProductOrderLayer {
  version: number
  rules: ProductOrderRule[]
  image_paths: string[]
  apply_global: boolean | null
}
export interface ProductOrderPreview {
  settings: Record<ProductOrderScope, ProductOrderLayer>
  versions: Record<ProductOrderScope, number>
  nodes: {kind: ProductOrderKind; path: string}[]
  assets: {id: string; anchor: string; title: string}[]
  html: string
  issues: string[]
  ordered_paths: string[]
  view_before: string[]
  view_after: string[]
  signature: string
  category: string[]
  revision: number
}
export async function getProductOrder(taskId: string, recordId: string, revision: number, signal?: AbortSignal) {
  return (await api.get<ProductOrderPreview>(`/api/product-detail/batch/tasks/${taskId}/records/${recordId}/order`, {
    params: {revision}, signal, timeout: 180000,
  })).data
}

export async function uploadProductBatchOriginals(taskId: string, files: File[], recordId = '') {
  const form = new FormData()
  files.forEach(file => form.append('files', file))
  form.append('record_id', recordId)
  return (await api.post(`/api/product-detail/batch/tasks/${taskId}/originals`, form, { timeout: 180000 })).data
}

export function productBatchFile(taskId: string, path: string, revision = 0) {
  return `${getApiBase()}/api/product-detail/batch/tasks/${taskId}/file?path=${encodeURIComponent(path)}&revision=${revision}`
}

export type ProductDetailAsset = { id: string; kind: 'image' | 'font'; name: string; metadata: Record<string, any> }

export async function getProductDetailAssets() {
  return (await api.get('/api/product-detail/assets')).data as { items: ProductDetailAsset[] }
}

export async function uploadProductDetailAsset(kind: 'image' | 'font', file: File): Promise<ProductDetailAsset> {
  const form = new FormData()
  form.append('file', file)
  return (await api.post(`/api/product-detail/assets/${kind}`, form)).data
}

export async function renameProductDetailAsset(assetId: string, name: string) {
  return (await api.patch(`/api/product-detail/assets/${encodeURIComponent(assetId)}`, undefined, { params: { name } })).data
}

export async function deleteProductDetailAsset(assetId: string) {
  return (await api.delete(`/api/product-detail/assets/${encodeURIComponent(assetId)}`)).data
}

export async function getProductDetailTaskImages(taskId: string) {
  return (await api.get(`/api/product-detail/tasks/${taskId}/images`)).data as { items: string[] }
}


export interface CategoryRuleRow {
  present_in_catalog?: boolean;
  mixed?: boolean; member_rules?: Array<CategoryRuleRow & {minor: string}>;
  source_path: string; global_target_path: string; global_action: string;
  target_path: string; action: 'map' | 'delete'; priority: number | null; mode: 'inherit' | 'override' | 'disabled';
  global_priority?: number | null;
  inherited_target_path?: string; inherited_action?: 'map' | 'delete'; inherited_priority?: number | null;
  first_sku?: string; hit_count?: number; source_file?: string; first_parameter_value?: string;
  scope_level?: 'major' | 'minor'; origin?: 'manual' | 'auto' | 'migrated' | 'inherited'; inherited_scope?: 'major' | 'persistent' | 'global' | '';
}
export async function getFieldRuleCategories(): Promise<{ items: Array<{major: string; minor: string; sku_count: number}>; majors: Array<{major: string; sku_count: number; minor_count: number}> }> {
  return (await api.get('/api/field-mapping-groups/categories')).data
}
export async function getCategoryFieldRules(major: string, minor: string, level: 'major' | 'minor' = 'minor'): Promise<{
  version: number; items: CategoryRuleRow[]; global_order_version: number;
  order: {version: number; paths: string[]} | null;
}> {
  return (await api.get('/api/field-mapping-groups/categories/rules', {params: {major, minor, level}})).data
}
export async function saveCategoryFieldOrder(payload: {major: string; minor: string; paths?: string[]; reset?: boolean; expected_version: number; expected_global_order_version: number}) {
  return (await api.post('/api/field-mapping-groups/categories/order', payload)).data
}


export type CategoryFieldRulesData = Awaited<ReturnType<typeof getCategoryFieldRules>> & {
  group_baseline?: string; order_versions?: Record<string, number>;
  order_mixed?: boolean; member_orders?: Array<{minor: string; paths: string[]}>;
}
export interface GroupRulesBody {
  expected_version: number; group_baseline: string; minors: string[];
  changes: Array<Pick<CategoryRuleRow, 'source_path' | 'target_path' | 'mode' | 'action' | 'priority'>>;
  order_versions: Record<string, number>; expected_global_order_version: number;
  paths?: string[]; reset_order?: boolean;
}
export interface GroupRulesPreview {
  differences: Array<{minor: string; source_path: string; before: Partial<CategoryRuleRow> | null; after: Partial<CategoryRuleRow>}>;
  order_differences: Array<{minor: string; before: string[]; after: string[]}>;
}
export async function getGroupFieldRules(id: string): Promise<CategoryFieldRulesData> {
  return (await api.get(`/api/field-mapping-groups/recommendation-category-groups/${encodeURIComponent(id)}/rules`, {timeout: REBASE_MAPPING_REVIEW_TIMEOUT_MS})).data
}
export async function saveGroupFieldRules(id: string, body: GroupRulesBody, operation: 'preview' | 'commit'): Promise<GroupRulesPreview> {
  return (await api.post(`/api/field-mapping-groups/recommendation-category-groups/${encodeURIComponent(id)}/rules/${operation}`, body, {timeout: REBASE_MAPPING_REVIEW_TIMEOUT_MS})).data
}
