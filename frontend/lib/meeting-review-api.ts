import axios from 'axios'
import { getApiBase } from './api'

export interface MeetingField {
  id: number; source: string; major: string; minor: string; processed?: boolean
  sample: { sku: string; value: string; detail_path: string }
}
export interface MergeSetting { mode: 'priority' | 'concat'; order: number[]; labels: Record<string, string> }
export interface MeetingPreview {
  id: string
  counts: Record<string, number>
  decisions: Record<string, { action: string; target: string; note: string }[]>
  merges: { key: string; major: string; minor: string; target: string; sources: number[] }[]
}
export interface MeetingValue {
  key: string; sku: string; source: string; original_value: string; target: string
  value: string; evidence: string; status: 'extracted' | 'not_present' | 'needs_review' | 'manual'; evidence_id: string
}
export interface MeetingState {
  task_id: string; revision: number; status: 'empty' | 'collecting' | 'applied' | 'prepared' | 'completed'; stale?: boolean; inherited?: boolean
  catalog?: Pick<MeetingField, 'id' | 'source' | 'major' | 'minor' | 'processed'>[]
  remaining_count?: number
  questions?: Record<string, { text: string; images: string[]; rendered: string }>
  reviewed_decisions?: Record<string, { action: string; target: string; note: string }[]>
  last_applied_preview_id?: string
  export?: { export_id: string; artifact?: string; fields: MeetingField[]; selected_ids?: number[] }
  preview?: MeetingPreview; applied?: MeetingPreview
  merge_settings?: Record<string, MergeSetting>; values?: Record<string, MeetingValue>
  orders?: Record<string, number[]>; target_inventory?: Record<string, { id: number; path: string }[]>
  results?: Record<string, { sku: string; parameters: { 一级: string; 二级: string; 参数名称: string; 参数值: string }[] }>
  operation?: { id: string; kind: string; status: string; progress: number; error?: string; message?: string }
}

const api = axios.create({ baseURL: getApiBase(), timeout: 60000 })
const url = (taskId: string) => `/api/tasks/${encodeURIComponent(taskId)}/meeting-review`
export const getMeetingReview = async (taskId: string): Promise<MeetingState> => (await api.get(url(taskId))).data
export const startMeetingOperation = async (taskId: string, kind: 'export' | 'prepare' | 'cancel', revision: number, selectedIds?: number[]): Promise<MeetingState> =>
  (await api.post(`${url(taskId)}/${kind}`, { revision, ...(kind === 'export' ? { selected_ids: selectedIds } : {}) })).data
export async function saveMeetingQuestion(taskId: string, fieldId: number, revision: number, text: string, keepImages: string[], files: File[]): Promise<MeetingState> {
  const form = new FormData()
  form.append('revision', String(revision)); form.append('text', text); form.append('keep_images', JSON.stringify(keepImages))
  files.forEach(file => form.append('files', file))
  return (await api.put(`${url(taskId)}/questions/${fieldId}`, form)).data
}
export const meetingQuestionImageUrl = (taskId: string, fieldId: number, imageId: string) =>
  `${getApiBase()}${url(taskId)}/questions/${fieldId}/images/${encodeURIComponent(imageId)}`
export async function previewMeetingWorkbook(taskId: string, file: File): Promise<MeetingState> {
  const form = new FormData(); form.append('file', file)
  return (await api.post(`${url(taskId)}/import-preview`, form)).data
}
export const applyMeetingPreview = async (taskId: string, previewId: string, revision: number): Promise<MeetingState> =>
  (await api.post(`${url(taskId)}/apply`, { preview_id: previewId, revision })).data
export const saveMeetingSettings = async (taskId: string, revision: number, mergeSettings: Record<string, MergeSetting>,
  corrections: { key: string; value: string }[], orders?: Record<string, number[]>): Promise<MeetingState> =>
  (await api.put(`${url(taskId)}/merge-settings`, { revision, merge_settings: mergeSettings, corrections, orders })).data
export const completeMeetingReview = async (taskId: string, revision: number): Promise<MeetingState> =>
  (await api.post(`${url(taskId)}/complete`, { revision })).data
export async function downloadMeetingWorkbook(taskId: string, exportId: string) {
  const response = await api.get(`${url(taskId)}/download/${encodeURIComponent(exportId)}`, { responseType: 'blob' })
  const link = document.createElement('a'); const blobUrl = URL.createObjectURL(response.data)
  link.href = blobUrl; link.download = '会议字段审核.xlsx'; link.click(); URL.revokeObjectURL(blobUrl)
}
export const meetingEvidenceUrl = (taskId: string, evidenceId: string) =>
  `${getApiBase()}${url(taskId)}/evidence/${encodeURIComponent(evidenceId)}`
