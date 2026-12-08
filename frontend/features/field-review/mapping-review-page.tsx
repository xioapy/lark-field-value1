'use client'

import { useEffect, useMemo, useRef, useState } from 'react'
import Link from 'next/link'
import { useParams, useRouter } from 'next/navigation'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import axios from 'axios'
import * as Dialog from '@radix-ui/react-dialog'
import { ArrowLeft, ArrowRight, Ban, Check, Copy, Download, ExternalLink, FolderOpen, FolderTree, Image as Images, Loader2, Plus, RefreshCw, Save, Search, Trash2, Undo2, Upload, Wand2, X } from 'lucide-react'

import { Button } from '@/components/ui/button'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { Textarea } from '@/components/ui/textarea'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import { SearchCombobox } from '@/components/search-combobox'
import {
  updateConfig,
  applyMappingAiRecommendations,
  completeMappingReviewV5,
  downloadGlobalMappings,
  getSimilarityGroup,
  getFieldRuleCategories,
  getTask,
  getMappingReviewV5,
  getSubmittedPathHistory,
  getMappingAiRecommendations,
  getApiBase,
  generateMappingAiRecommendations,
  openMappingReviewPath,
  openSimilarityGroupMemberPath,
  getFocusedMappingReviewSuggestions,
  getFeishuFieldSuggestions,
  rebaseMappingReviewV5,
  previewGlobalMappingReplacement,
  replaceGlobalMappings,
  saveMappingReviewV5Draft,
  sortMappingReviewV5Paths,
  previewMappingReviewPreReplace,
  previewMappingCollisions,
  type MappingReviewV5,
  type MappingAiRecommendationSheet,
  type PreReplacePreviewRow,
  type PreReplaceRule,
  type SimilarityMember,
  type SimilaritySuggestion,
  type SubmittedPathHistoryItem,
} from '@/lib/api'
import { cn, copyText } from '@/lib/utils'
import { destinationOutsideReview } from '@/lib/task-navigation'
import { firstPrimaryMappingViolation } from '@/lib/mapping-review-validation'
import { normalizeParameterPath, parseParameterPath } from '@/lib/parameter-path'
import { RecommendationCategoryGroups } from '@/features/field-review/recommendation-category-groups'
import type { RecommendationCategoryGroup } from '@/lib/api'
import { ManualSkuRerunDialog } from '@/features/workflow/manual-sku-rerun-dialog'


function rebaseErrorMessage(error: unknown): string {
  if (axios.isAxiosError(error)) {
    if (error.code === 'ECONNABORTED' || error.code === 'ETIMEDOUT') {
      return '请求超时。服务器可能仍在处理，请稍候刷新本页确认结果。'
    }
    return String(error.response?.data?.detail || error.message)
  }
  return String(error)
}

const reviewItemKey = (item: MappingReviewV5['new_paths'][number]) => item.assignment_key || item.source_path
const isPathProcessed = (item: MappingReviewV5['new_paths'][number], draft: MappingReviewV5['draft']) =>
  Boolean(draft.assignments[reviewItemKey(item)])
const categoryScopeKey = (scope: { major: string; minor?: string }) => `${scope.major}\u001f${scope.minor || ''}`
type MappingScope = 'persistent' | 'global' | 'major' | 'category'
const mappingScopeLabel = (scope: MappingScope) => scope === 'persistent' ? '持久' : scope === 'global' ? '全局' : scope === 'major' ? '大类' : '小类'
const allMappingScopes: MappingScope[] = ['persistent', 'global', 'major', 'category']

function comparableDraft(value: MappingReviewV5['draft']) {
  return JSON.stringify({
    assignments: value.assignments || {}, priorities: value.priorities || {},
    field_actions: value.field_actions || {}, path_corrections: value.path_corrections || {}, value_splits: value.value_splits || {}, value_overrides: value.value_overrides || {},
    pre_replace: value.pre_replace || null, default_mapping_scope: value.default_mapping_scope || 'global',
    inherit_global_mapping: value.inherit_global_mapping ?? false,
    inherit_persistent_mapping: value.inherit_persistent_mapping ?? true,
    apply_major_rules: value.apply_major_rules ?? true,
    apply_category_rules: value.apply_category_rules ?? true,
    apply_group_rules: value.apply_group_rules ?? false,
  })
}

function previewNamedValues(value: string): Array<[string, string]> {
  return value.trim().split(/[,，;；\n]\s*(?=[^,，;；\n:：]{1,40}[:：])/).map((part) => {
    const match = /[:：]/.exec(part)
    if (!match) return ['', '']
    return [part.slice(0, match.index).trim(), part.slice(match.index + 1).trim()]
  })
}

type TableSplitOptions = { skip_rows: number; skip_columns: number; name_column: number; value_column: number; names: Record<string, string> }

function tableRows(value: string): string[][] | null {
  try {
    const parsed = JSON.parse(value)
    const rows = parsed?.type === 'table' ? parsed.rows : null
    return Array.isArray(rows) && rows.length && Array.isArray(rows[0]) && rows[0].length
      && rows.every((row: unknown) => Array.isArray(row) && row.length === rows[0].length && row.every((cell: unknown) => typeof cell === 'string')) ? rows : null
  } catch { return null }
}

function AiEvidencePreview({ evidenceId, detail, onClose }: {
  evidenceId: string
  detail?: NonNullable<MappingAiRecommendationSheet['evidence_catalog']>[string]
  onClose: () => void
}) {
  const [view, setView] = useState<'markdown' | 'image'>('markdown')
  const [markdown, setMarkdown] = useState('')
  const [markdownStatus, setMarkdownStatus] = useState<'loading' | 'ready' | 'error'>('loading')
  const [imageStatus, setImageStatus] = useState<'loading' | 'ready' | 'error'>('loading')
  const markdownAllowed = detail?.markdown_available !== false
  const imageAllowed = detail?.image_available !== false
  useEffect(() => {
    if (view !== 'markdown' || !markdownAllowed) return
    const controller = new AbortController()
    setMarkdownStatus('loading')
    axios.get<string>(`/api/field-evidence/${encodeURIComponent(evidenceId)}/markdown`, { signal: controller.signal, responseType: 'text', timeout: 60000 })
      .then((response) => { setMarkdown(response.data); setMarkdownStatus('ready') })
      .catch(() => { if (!controller.signal.aborted) setMarkdownStatus('error') })
    return () => controller.abort()
  }, [evidenceId, view, markdownAllowed])
  const imageUrl = `${getApiBase().replace(/\/$/, '')}/api/field-mapping-groups/evidence/${encodeURIComponent(evidenceId)}/image`
  return <Dialog.Root open onOpenChange={(open) => { if (!open) onClose() }}>
    <Dialog.Portal>
      <Dialog.Overlay className="fixed inset-0 z-50 bg-slate-950/60" />
      <Dialog.Content className="fixed left-1/2 top-1/2 z-50 flex max-h-[calc(100dvh-2rem)] w-[calc(100%-2rem)] max-w-6xl -translate-x-1/2 -translate-y-1/2 flex-col overflow-hidden rounded-xl border bg-white shadow-xl focus:outline-none">
        <div className="flex flex-wrap items-start justify-between gap-3 border-b p-4">
          <div className="min-w-0"><Dialog.Title className="text-base font-semibold">AI 建议证据 · SKU {detail?.sku || '未记录'}</Dialog.Title><Dialog.Description className="break-all text-xs text-slate-500">{detail?.source_path || evidenceId}{detail?.parameter_value ? ` · 参数值 ${detail.parameter_value}` : ''}</Dialog.Description></div>
          <div className="flex gap-2"><Button type="button" size="sm" variant={view === 'markdown' ? 'default' : 'outline'} disabled={!markdownAllowed} onClick={() => setView('markdown')}>逐图 MD</Button><Button type="button" size="sm" variant={view === 'image' ? 'default' : 'outline'} disabled={!imageAllowed} onClick={() => { setImageStatus('loading'); setView('image') }}>参数长图</Button><Dialog.Close asChild><Button type="button" size="sm" variant="outline">关闭</Button></Dialog.Close></div>
        </div>
        <div className="min-h-0 flex-1 overflow-auto p-4">
          {view === 'markdown' ? markdownAllowed ? <>{markdownStatus === 'loading' ? <p role="status">正在加载 Markdown…</p> : null}{markdownStatus === 'error' ? <p role="alert" className="text-red-700">Markdown 无法读取。可尝试查看参数长图。</p> : null}{markdownStatus === 'ready' ? <pre className="whitespace-pre-wrap break-words font-mono text-sm leading-6">{markdown}</pre> : null}</> : <p>此证据没有可用 Markdown。</p> : imageAllowed ? <>{imageStatus === 'loading' ? <p role="status">正在加载图片…</p> : null}{imageStatus === 'error' ? <p role="alert" className="text-red-700">参数长图无法读取。</p> : null}<img src={imageUrl} alt={`SKU ${detail?.sku || '未记录'} 的参数长图`} className={cn('mx-auto h-auto max-w-full object-contain', imageStatus === 'error' && 'hidden')} onLoad={() => setImageStatus('ready')} onError={() => setImageStatus('error')} /></> : <p>此证据没有可用图片。</p>}
        </div>
      </Dialog.Content>
    </Dialog.Portal>
  </Dialog.Root>
}


export default function TaskMappingReviewPage() {
  const params = useParams<{ taskId: string }>()
  const router = useRouter()
  const taskId = params.taskId
  const queryClient = useQueryClient()
  const reviewQuery = useQuery({ queryKey: ['mapping-review-v5', taskId], queryFn: () => getMappingReviewV5(taskId) })
  const aiQuery = useQuery({
    queryKey: ['mapping-ai-recommendations', taskId],
    queryFn: () => getMappingAiRecommendations(taskId),
    enabled: Boolean(reviewQuery.data && reviewQuery.data.status !== 'completed'),
    retry: false,
  })
  const taskNavigationQuery = useQuery({ queryKey: ['task-navigation', taskId], queryFn: () => getTask(taskId) })
  const [draft, setDraft] = useState<MappingReviewV5['draft']>({ assignments: {}, priorities: {}, field_actions: {}, path_corrections: {}, value_overrides: {}, pre_replace: null, default_mapping_scope: 'global', inherit_global_mapping: false, inherit_persistent_mapping: true, apply_major_rules: true, apply_category_rules: true, apply_group_rules: false })
  const [debouncedDraft, setDebouncedDraft] = useState<MappingReviewV5['draft']>(draft)
  const [selectedPath, setSelectedPath] = useState('')
  const [rebaseConfirmOpen, setRebaseConfirmOpen] = useState(false)
  const [newTargets, setNewTargets] = useState<Record<string, string>>({})
  const [showSubmittedHistory, setShowSubmittedHistory] = useState(false)
  const [submittedHistorySearch, setSubmittedHistorySearch] = useState('')
  const [categoryScopeSelections, setCategoryScopeSelections] = useState<Record<string, string>>({})
  const [correctionInputs, setCorrectionInputs] = useState<Record<string, string>>({})
  const [splitPrimary, setSplitPrimary] = useState('')
  const [splitSecondary, setSplitSecondary] = useState('')
  const [tableSplitInputs, setTableSplitInputs] = useState<Record<string, TableSplitOptions>>({})
  const [valueInputs, setValueInputs] = useState<Record<string, string>>({})
  const [commonValueInputs, setCommonValueInputs] = useState<Record<string, string>>({})
  const [pathSearch, setPathSearch] = useState('')
  const [suggestionSearch, setSuggestionSearch] = useState('')
  const [feishuFieldSearch, setFeishuFieldSearch] = useState('')
  const [showAllFeishuFields, setShowAllFeishuFields] = useState(false)
  const [debouncedSuggestionSearch, setDebouncedSuggestionSearch] = useState('')
  const [suggestionScope, setSuggestionScope] = useState<'mixed' | 'major' | 'category' | 'group'>('mixed')
  const [recommendationGroup, setRecommendationGroup] = useState<RecommendationCategoryGroup | null>(null)
  const [pathSort, setPathSort] = useState<'source' | 'major'>('source')
  const [pathStatus, setPathStatus] = useState<'all' | 'pending' | 'processed'>('all')
  const [showAllSuggestions, setShowAllSuggestions] = useState(false)
  const [showAllOccurrences, setShowAllOccurrences] = useState(false)
  const [sourceDrawer, setSourceDrawer] = useState<SimilaritySuggestion | null>(null)
  const [groupSourceSearch, setGroupSourceSearch] = useState('')
  const [drawerError, setDrawerError] = useState('')
  const [message, setMessage] = useState('')
  const [error, setError] = useState('')
  const [selectedAiKeys, setSelectedAiKeys] = useState<string[]>([])
  const [activeAiEvidence, setActiveAiEvidence] = useState<{ id: string; detail?: NonNullable<MappingAiRecommendationSheet['evidence_catalog']>[string] } | null>(null)
  const [mappingRerunOpen, setMappingRerunOpen] = useState(false)
  const [preReplaceRows, setPreReplaceRows] = useState<PreReplacePreviewRow[]>([])
  const [preReplaceMappingScope, setPreReplaceMappingScope] = useState<MappingScope | ''>('')
  const [selectedSku, setSelectedSku] = useState('')
  const [selectedSkuPathKeys, setSelectedSkuPathKeys] = useState<string[]>([])
  const [skuPathSearch, setSkuPathSearch] = useState('')
  const [standardScopeSearch, setStandardScopeSearch] = useState('')
  const [preReplaceSkuSearch, setPreReplaceSkuSearch] = useState('')
  const preReplaceCategories = useQuery({ queryKey: ['field-rule-categories'], queryFn: getFieldRuleCategories })
  const preReplaceSkuOptions = useMemo(() => ['全部 SKU', ...Array.from(new Set(
    (reviewQuery.data?.new_paths || []).flatMap((item) => item.occurrences.map((occurrence) => String(occurrence.sku || '').trim())).filter(Boolean),
  )).sort((left, right) => left.localeCompare(right, 'zh-CN'))], [reviewQuery.data?.new_paths])
  const selectedPreReplaceSkuLabel = selectedSku || '全部 SKU'
  const skuSelectionConfirmed = preReplaceSkuSearch === selectedPreReplaceSkuLabel
  const visiblePreReplaceSkuOptions = preReplaceSkuSearch === selectedPreReplaceSkuLabel
    ? preReplaceSkuOptions
    : preReplaceSkuOptions.filter((value) => value.toLocaleLowerCase().includes(preReplaceSkuSearch.trim().toLocaleLowerCase()))
  useEffect(() => { setPreReplaceSkuSearch(selectedPreReplaceSkuLabel) }, [selectedPreReplaceSkuLabel])
  const standardScopeOptions = useMemo(() => [
    { key: 'global', label: '全局标准路径', scope: 'global' as const, category: null },
    ...(taskNavigationQuery.data?.sku_rerun ? [{key:'feishu',label:'当前飞书字段（重跑继承重写）',scope:'feishu' as const,category:null}] : []),
    ...(preReplaceCategories.data?.majors || []).map((item) => ({ key: `major:${categoryScopeKey(item)}`, label: `${item.major} · 大类标准路径`, scope: 'major' as const, category: { major: item.major } })),
    ...(preReplaceCategories.data?.items || []).map((item) => ({ key: `category:${categoryScopeKey(item)}`, label: `${item.major} / ${item.minor} · 小类标准路径`, scope: 'category' as const, category: { major: item.major, minor: item.minor } })),
  ], [preReplaceCategories.data, taskNavigationQuery.data?.sku_rerun])
  const selectedStandardKey = draft.pre_replace?.standard_scope === 'major' && draft.pre_replace.standard_category_scope
    ? `major:${categoryScopeKey(draft.pre_replace.standard_category_scope)}`
    : draft.pre_replace?.standard_scope === 'category' && draft.pre_replace.standard_category_scope
      ? `category:${categoryScopeKey(draft.pre_replace.standard_category_scope)}` : draft.pre_replace?.standard_scope === 'feishu' ? 'feishu' : 'global'
  const selectedStandardScope = standardScopeOptions.find((item) => item.key === selectedStandardKey)
    || standardScopeOptions[0]
  const visibleStandardScopeOptions = standardScopeSearch === selectedStandardScope.label
    ? standardScopeOptions.map((item) => item.label)
    : standardScopeOptions.map((item) => item.label).filter((label) => label.toLocaleLowerCase().includes(standardScopeSearch.trim().toLocaleLowerCase()))
  useEffect(() => { setStandardScopeSearch(selectedStandardScope.label) }, [selectedStandardScope.label])
  const initializedTaskId = useRef<string | null>(null)
  const drawerCloseRef = useRef<HTMLButtonElement | null>(null)
  const saveDefaultsMutation = useMutation({
    mutationFn: () => updateConfig({mapping_review_defaults: {
      inherit_global_mapping: draft.inherit_global_mapping ?? false,
      inherit_persistent_mapping: draft.inherit_persistent_mapping ?? true,
      apply_major_rules: draft.apply_major_rules ?? true,
      apply_category_rules: draft.apply_category_rules ?? true,
      apply_group_rules: draft.apply_group_rules ?? false,
    }}),
    onSuccess: () => { setError(''); setMessage('五项规则开关已保存为全站默认；以后首次生成审核草稿时使用，已有任务保持自己的设置。') },
    onError: (caught: any) => { setMessage(''); setError(caught.response?.data?.detail || '全站默认配置保存失败') },
  })
  const policyMutation = useMutation({
    mutationFn: (nextDraft: MappingReviewV5['draft']) => saveMappingReviewV5Draft(taskId, nextDraft, reviewQuery.data?.base_version),
    onSuccess: (payload) => {
      setDraft(payload.draft)
      setDebouncedDraft(payload.draft)
      queryClient.setQueryData(['mapping-review-v5', taskId], payload)
      void queryClient.invalidateQueries({ queryKey: ['mapping-ai-recommendations', taskId] })
      setPreReplaceRows([])
      setSelectedPath(payload.new_paths[0] ? reviewItemKey(payload.new_paths[0]) : '')
      setError('')
      setMessage('任务规则已保存并重新计算；人工映射已保留，请检查待审核字段')
    },
    onError: (caught: any) => { setMessage(''); setError(rebaseErrorMessage(caught)) },
  })

  useEffect(() => {
    if (reviewQuery.data?.task_id === taskId && initializedTaskId.current !== taskId) {
      initializedTaskId.current = taskId
      const restoredDraft = {
        ...reviewQuery.data.draft,
        path_corrections: reviewQuery.data.draft.path_corrections || {},
        value_overrides: reviewQuery.data.draft.value_overrides || {},
        pre_replace: reviewQuery.data.draft.pre_replace || null,
        default_mapping_scope: reviewQuery.data.draft.default_mapping_scope || 'global',
        inherit_global_mapping: reviewQuery.data.draft.inherit_global_mapping ?? false,
        inherit_persistent_mapping: reviewQuery.data.draft.inherit_persistent_mapping ?? true,
        apply_major_rules: reviewQuery.data.draft.apply_major_rules ?? true,
        apply_category_rules: reviewQuery.data.draft.apply_category_rules ?? true,
        apply_group_rules: reviewQuery.data.draft.apply_group_rules ?? false,
      }
      setDraft(restoredDraft)
      setDebouncedDraft(restoredDraft)
      setSelectedSku(restoredDraft.pre_replace?.sku || '')
      setSelectedSkuPathKeys([])
      setSkuPathSearch('')
      setSelectedPath(reviewQuery.data.new_paths[0] ? reviewItemKey(reviewQuery.data.new_paths[0]) : '')
      setNewTargets({})
      setCategoryScopeSelections({})
      if (reviewQuery.data.status !== 'completed' && (reviewQuery.data.draft.inherit_global_mapping === undefined || reviewQuery.data.draft.inherit_persistent_mapping === undefined || reviewQuery.data.draft.apply_major_rules === undefined)) {
        policyMutation.mutate(restoredDraft)
      }
    }
  }, [reviewQuery.data, taskId])

  useEffect(() => {
    const destination = destinationOutsideReview(taskId, 'mapping_review', taskNavigationQuery.data?.next_action)
    if (destination) router.replace(destination)
  }, [router, taskId, taskNavigationQuery.data?.next_action])

  useEffect(() => {
    const timeout = window.setTimeout(() => setDebouncedDraft(draft), 300)
    return () => window.clearTimeout(timeout)
  }, [draft])

  useEffect(() => {
    const timeout = window.setTimeout(() => setDebouncedSuggestionSearch(suggestionSearch.trim()), 200)
    return () => window.clearTimeout(timeout)
  }, [suggestionSearch])

  const calculationDraft = useMemo<MappingReviewV5['draft']>(() => ({
    ...debouncedDraft,
    default_mapping_scope: 'global',
  }), [debouncedDraft])

  useEffect(() => {
    setShowAllSuggestions(false)
    setShowAllOccurrences(false)
    setSourceDrawer(null)
    setSuggestionSearch('')
    setFeishuFieldSearch('')
    setShowAllFeishuFields(false)
    setDebouncedSuggestionSearch('')
    setShowSubmittedHistory(false)
    setSubmittedHistorySearch('')
  }, [selectedPath])

  useEffect(() => {
    const item = reviewQuery.data?.new_paths.find((path) => reviewItemKey(path) === selectedPath)
    if (!item) return
    const [primary] = parseParameterPath(item.source_path)
    setSplitPrimary(primary || '')
    setSplitSecondary('')
  }, [selectedPath, reviewQuery.data?.new_paths])

  useEffect(() => {
    if (!sourceDrawer) return
    const previousOverflow = document.body.style.overflow
    const closeOnEscape = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setSourceDrawer(null)
    }
    document.body.style.overflow = 'hidden'
    document.addEventListener('keydown', closeOnEscape)
    window.requestAnimationFrame(() => drawerCloseRef.current?.focus())
    return () => {
      document.body.style.overflow = previousOverflow
      document.removeEventListener('keydown', closeOnEscape)
    }
  }, [sourceDrawer])

  const suggestionStage = suggestionScope === 'mixed' ? 'all' : 'category'
  const activeRecommendationGroup = suggestionScope === 'group' ? recommendationGroup : null
  const allSuggestionQuery = useQuery({
    queryKey: ['mapping-review-v5-suggestions', activeRecommendationGroup?.id, activeRecommendationGroup?.minors, suggestionStage, taskId, reviewQuery.data?.base_version, selectedPath, calculationDraft, debouncedSuggestionSearch, showAllSuggestions ? 50 : 5],
    queryFn: ({ signal }) => getFocusedMappingReviewSuggestions(
      taskId, calculationDraft, selectedPath, debouncedSuggestionSearch,
      showAllSuggestions ? 50 : 5, suggestionStage, signal, activeRecommendationGroup?.id,
    ),
    enabled: Boolean(reviewQuery.data && reviewQuery.data.status !== 'completed' && selectedPath && initializedTaskId.current === taskId),
    staleTime: 5 * 60 * 1000,
  })
  const focusedSuggestionQuery = {
    data: allSuggestionQuery.data,
    isFetching: allSuggestionQuery.isFetching,
    isError: allSuggestionQuery.isError,
  }
  const feishuSource = reviewQuery.data?.new_paths.find((item) => reviewItemKey(item) === selectedPath)?.source_path || ''
  const feishuSuggestionQuery = useQuery({
    queryKey: ['mapping-review-feishu-fields', taskId, reviewQuery.data?.base_version, reviewQuery.dataUpdatedAt, selectedPath,
      calculationDraft.path_corrections[feishuSource]],
    queryFn: ({ signal }) => getFeishuFieldSuggestions(taskId, calculationDraft, selectedPath, signal),
    enabled: Boolean(reviewQuery.data?.phase === 'fill_prewrite' && reviewQuery.data.status !== 'completed' && selectedPath && initializedTaskId.current === taskId),
    staleTime: 5 * 60 * 1000,
  })
  useEffect(() => {
    if (!focusedSuggestionQuery.data || focusedSuggestionQuery.isFetching || debouncedSuggestionSearch || showAllSuggestions) return
    const paths = reviewQuery.data?.new_paths || []
    const next = paths[paths.findIndex((item) => reviewItemKey(item) === selectedPath) + 1]
    if (!next) return
    void queryClient.prefetchQuery({
      queryKey: ['mapping-review-v5-suggestions', activeRecommendationGroup?.id, activeRecommendationGroup?.minors, suggestionStage, taskId, reviewQuery.data?.base_version, reviewItemKey(next), calculationDraft, '', 5],
      queryFn: ({ signal }) => getFocusedMappingReviewSuggestions(taskId, calculationDraft, reviewItemKey(next), '', 5, suggestionStage, signal, activeRecommendationGroup?.id),
      staleTime: 5 * 60 * 1000,
    })
  }, [focusedSuggestionQuery.data, focusedSuggestionQuery.isFetching, debouncedSuggestionSearch, showAllSuggestions, reviewQuery.data, selectedPath, calculationDraft, queryClient, taskId, suggestionStage, activeRecommendationGroup])
  const reviewPaths = reviewQuery.data?.new_paths ?? []
  const skuPaths = selectedSku ? reviewPaths.filter((item) => item.occurrences.some((occurrence) => String(occurrence.sku || '').trim() === selectedSku)) : []
  const visibleSkuPaths = skuPathSearch.trim()
    ? skuPaths.filter((item) => item.source_path.toLocaleLowerCase().includes(skuPathSearch.trim().toLocaleLowerCase()))
    : skuPaths
  const selectableSkuPaths = skuPaths.filter((item) => !isPathProcessed(item, draft))
  const visibleSelectableSkuPaths = visibleSkuPaths.filter((item) => !isPathProcessed(item, draft))
  const selectedSkuPaths = selectableSkuPaths.filter((item) => selectedSkuPathKeys.includes(reviewItemKey(item)))
  const draftDirty = Boolean(reviewQuery.data && comparableDraft(draft) !== comparableDraft(reviewQuery.data.draft))
  const aiSheet = aiQuery.data
  const aiReady = aiSheet?.status === 'ready' && Boolean(aiSheet.recommendation_id)
    && aiSheet.base_version === reviewQuery.data?.base_version
  useEffect(() => {
    setSelectedAiKeys(aiSheet?.status === 'ready' ? aiSheet.items.map((item) => item.assignment_key) : [])
  }, [aiSheet?.recommendation_id, aiSheet?.status])
  const collisionQuery = useQuery({
    queryKey: ['mapping-review-collisions', taskId, reviewQuery.data?.base_version, calculationDraft],
    queryFn: ({ signal }) => previewMappingCollisions(taskId, calculationDraft, signal),
    enabled: Boolean(reviewQuery.data && reviewQuery.data.status !== 'completed' && initializedTaskId.current === taskId),
    retry: false,
  })
  const [lastCollisionPreview, setLastCollisionPreview] = useState<{ taskId: string; collisions: MappingReviewV5['collisions'] } | null>(null)
  useEffect(() => {
    if (collisionQuery.data) setLastCollisionPreview({ taskId, collisions: collisionQuery.data.collisions })
  }, [collisionQuery.data, taskId])
  // 输入非法优先级时保留上一次冲突卡片，用户仍可在原位置修正。
  const actualCollisions = collisionQuery.data?.collisions ?? (lastCollisionPreview?.taskId === taskId ? lastCollisionPreview.collisions : reviewQuery.data?.collisions) ?? []
  const collisionSources = new Set(actualCollisions.flatMap((collision) => collision.sources.map((source) => source.source_path.toLocaleLowerCase())))
  const resolvedRankingGroups = (collisionQuery.data?.ranking_groups ?? []).filter(
    (group) => !actualCollisions.some((collision) => collision.group_id === group.group_id),
  )
  const targetConflicts = collisionQuery.data?.target_conflicts ?? []
  const scopedDraftConflicts = collisionQuery.data?.scoped_draft_conflicts ?? []
  const checkingCollisions = reviewQuery.data?.status !== 'completed' && (draft !== debouncedDraft || collisionQuery.isPending || collisionQuery.isFetching)
  const selectedBase = useMemo(() => reviewPaths.find((item) => reviewItemKey(item) === selectedPath), [reviewPaths, selectedPath])
  const selected = useMemo(() => selectedBase ? {
    ...selectedBase,
    suggestions: focusedSuggestionQuery.data?.source_path === selectedBase.source_path
      ? focusedSuggestionQuery.data.suggestions : [],
  } : undefined, [focusedSuggestionQuery.data, selectedBase, selectedPath])
  const selectedKey = selected ? reviewItemKey(selected) : ''
  const feishuFields = (feishuSuggestionQuery.data?.source_path === selected?.source_path
    ? feishuSuggestionQuery.data?.feishu_fields || [] : []).filter((field) =>
    field.target_path.toLocaleLowerCase().includes(feishuFieldSearch.trim().toLocaleLowerCase()))
  const sourceOccurrences = selected ? reviewQuery.data?.source_values?.[selected.source_path] || [] : []
  const existingTableRule = selected?.source_path ? draft.value_splits?.[selected.source_path] : undefined
  const tableSplit = selected?.source_path ? tableSplitInputs[selected.source_path] || {
    skip_rows: existingTableRule?.type === 'table' ? existingTableRule.skip_rows ?? 0 : ((tableRows(sourceOccurrences[0]?.parameter_value || '')?.length || 0) > 1 ? 1 : 0),
    skip_columns: existingTableRule?.type === 'table' ? existingTableRule.skip_columns ?? 0 : 0,
    name_column: existingTableRule?.type === 'table' ? existingTableRule.name_column ?? 0 : 0,
    value_column: existingTableRule?.type === 'table' ? existingTableRule.value_column ?? 1 : 1,
    names: existingTableRule?.type === 'table' ? existingTableRule.names || {} : {},
  } : null
  const tableOccurrences = sourceOccurrences.filter((occurrence) => (occurrence.parameter_value || '').trim().startsWith('{'))
  const tableWidth = tableOccurrences.length ? tableRows(tableOccurrences[0].parameter_value || '')?.[0]?.length || 0 : 0
  const tableNames = Array.from(new Set(tableOccurrences.flatMap((occurrence) =>
    (tableRows(occurrence.parameter_value || '') || []).slice(tableSplit?.skip_rows ?? 0)
      .map((row) => row[tableSplit?.name_column ?? 0]?.trim()).filter((name): name is string => Boolean(name)))))
  const updateTableSplit = (change: Partial<TableSplitOptions>) => {
    if (!selected || !tableSplit) return
    setTableSplitInputs((current) => ({ ...current, [selected.source_path]: { ...tableSplit, ...change } }))
  }
  useEffect(() => {
    if (!selected) return
    setSplitPrimary(draft.value_splits?.[selected.source_path]?.primary || parseParameterPath(selected.source_path)[0])
    setSplitSecondary(draft.value_splits?.[selected.source_path]?.secondary || '')
  }, [selected?.source_path])
  const availableCategoryScopes = useMemo(() => {
    if (!selected) return []
    const scopes = [...(selected.available_category_scopes || [])]
    const fixedScope = selected.category_scope
    if (fixedScope && !scopes.some((scope) => categoryScopeKey(scope) === categoryScopeKey(fixedScope))) {
      scopes.unshift(fixedScope)
    }
    return scopes
  }, [selected])
  const selectedSkuOccurrence = selected?.occurrences.find((occurrence) => String(occurrence.sku || '').trim() === selectedSku)
  const selectedSkuCategoryScope = selectedSkuOccurrence?.major_category && selectedSkuOccurrence.minor_category
    ? { major: selectedSkuOccurrence.major_category, minor: selectedSkuOccurrence.minor_category } : null
  const selectedCategoryScopeKey = selected
    ? categoryScopeSelections[selectedKey]
      ?? (draft.assignments[selectedKey]?.category_scope ? categoryScopeKey(draft.assignments[selectedKey].category_scope!) : selectedSkuCategoryScope ? categoryScopeKey(selectedSkuCategoryScope) : '')
    : ''
  const selectedCategoryScope = availableCategoryScopes.find(
    (scope) => categoryScopeKey(scope) === selectedCategoryScopeKey,
  ) || availableCategoryScopes[0]
  const historySourcePath = selected ? draft.path_corrections[selected.source_path] || selected.source_path : ''
  const historyMajor = selectedCategoryScope?.major || ''
  const historyMinor = selectedCategoryScope?.minor || ''
  const submittedHistoryQuery = useQuery({
    queryKey: ['submitted-path-history', historySourcePath, historyMajor, historyMinor],
    queryFn: () => getSubmittedPathHistory(historySourcePath, historyMajor, historyMinor),
    enabled: showSubmittedHistory && Boolean(historySourcePath),
  })
  const suggestionMappingScopes: MappingScope[] = selected
    ? [
      ...(!selected.major_rule_hit ? ['persistent', 'global'] as const : []),
      ...(selectedCategoryScope ? ['major', 'category'] as const : []),
    ]
    : []
  const draftGroups = focusedSuggestionQuery.data?.draft_groups ?? []
  const drawerVirtualGroup = useMemo(() => draftGroups.find(
    (group) => group.group_id === sourceDrawer?.group_id,
  ), [draftGroups, sourceDrawer?.group_id])
  const groupDetailQuery = useQuery({
    queryKey: ['similarity-group-detail', sourceDrawer?.group_id],
    queryFn: () => getSimilarityGroup(sourceDrawer?.group_id || ''),
    enabled: Boolean(sourceDrawer && !drawerVirtualGroup && !sourceDrawer.group_id.startsWith('draft:')),
  })
  const drawerMembers = useMemo(() => {
    const members = drawerVirtualGroup?.members ?? groupDetailQuery.data?.members ?? []
    const query = groupSourceSearch.trim().toLocaleLowerCase()
    if (!query) return members
    return members.filter((member) =>
      member.source_path.toLocaleLowerCase().includes(query)
      || String(member.first_category || '').toLocaleLowerCase().includes(query)
      || member.first_sku.toLocaleLowerCase().includes(query)
      || member.first_parameter_value.toLocaleLowerCase().includes(query)
      || member.source_file.toLocaleLowerCase().includes(query),
    )
  }, [drawerVirtualGroup?.members, groupDetailQuery.data?.members, groupSourceSearch])
  const newTarget = selected
    ? newTargets[selectedKey] ?? draft.assignments[selectedKey]?.new_target_path ?? draft.path_corrections[selected.source_path] ?? selected.source_path
    : ''
  const correctedPath = selected ? draft.path_corrections[selected.source_path] || selected.source_path : ''
  const correctionInput = selected ? correctionInputs[selected.source_path] ?? correctedPath : ''
  const suggestionBuckets = useMemo(() => {
    const query = suggestionSearch.trim() === debouncedSuggestionSearch && !focusedSuggestionQuery.isFetching
      ? '' : suggestionSearch.trim().toLocaleLowerCase()
    const mixed: NonNullable<typeof selected>['suggestions'] = []
    const major: NonNullable<typeof selected>['suggestions'] = []
    const category: NonNullable<typeof selected>['suggestions'] = []
    for (const suggestion of selected?.suggestions || []) {
      if (query && !suggestion.is_current && !(
        suggestion.target_path.toLocaleLowerCase().includes(query)
        || suggestion.matched_member_path.toLocaleLowerCase().includes(query)
      )) continue
      mixed.push(suggestion)
      const scopes = suggestion.recommendation_scopes || []
      if (scopes.some((scope) => scope.type === 'major' && scope.major === selectedCategoryScope?.major)) major.push(suggestion)
      if (scopes.some((scope) => scope.type === 'category' && scope.major === selectedCategoryScope?.major && scope.minor === selectedCategoryScope?.minor)) category.push(suggestion)
    }
    const group = mixed.filter(suggestion => (suggestion.recommendation_scopes || []).some(scope => scope.type === 'category' && scope.major === recommendationGroup?.major && recommendationGroup.minors.includes(scope.minor || '')))
    return { mixed, major, category, group }
  }, [selected, selectedCategoryScope?.major, selectedCategoryScope?.minor, suggestionSearch, debouncedSuggestionSearch, focusedSuggestionQuery.isFetching, recommendationGroup])
  const visibleSuggestions = suggestionBuckets[suggestionScope]
  const suggestionSections = useMemo(() => {
    if (suggestionScope !== 'mixed') return [{ title: suggestionScope === 'group' ? `分组推荐 · ${recommendationGroup?.name || '请选择分组'}` : suggestionScope === 'major' ? `当前大类标准组 · ${selectedCategoryScope?.major || '未识别'}` : `当前小类标准组 · ${selectedCategoryScope ? `${selectedCategoryScope.major} / ${selectedCategoryScope.minor}` : '未识别'}`, items: visibleSuggestions }]
    const ranked = [...visibleSuggestions].sort((left, right) =>
      Number(Boolean(right.is_current)) - Number(Boolean(left.is_current))
      || right.score - left.score
      || left.target_path.localeCompare(right.target_path, 'zh-CN'),
    )
    return [{ title: '全部标准组 · 按相似度排序', items: ranked }]
  }, [selectedCategoryScope, suggestionScope, visibleSuggestions, recommendationGroup])
  const assignedCount = reviewPaths.filter((item) => isPathProcessed(item, draft)).length
  const visiblePaths = useMemo(() => {
    const query = pathSearch.trim().toLocaleLowerCase()
    const filtered = reviewPaths.filter((item) =>
      (pathStatus === 'all' || isPathProcessed(item, draft) === (pathStatus === 'processed'))
      && (!query || item.source_path.toLocaleLowerCase().includes(query)),
    )
    if (pathSort === 'major') {
      const major = (item: MappingReviewV5['new_paths'][number]) => item.category_scope?.major
        || item.available_category_scopes?.[0]?.major || item.occurrences[0]?.major_category || ''
      filtered.sort((left, right) => major(left).localeCompare(major(right), 'zh-CN'))
    }
    return filtered
  }, [reviewPaths, draft, pathSearch, pathSort, pathStatus])
  useEffect(() => {
    if (initializedTaskId.current !== taskId) return
    if (!visiblePaths.some((item) => reviewItemKey(item) === selectedPath)) {
      setSelectedPath(visiblePaths[0] ? reviewItemKey(visiblePaths[0]) : '')
    }
  }, [taskId, selectedPath, visiblePaths])
  const fieldRequirements = reviewQuery.data?.phase === 'fill_prewrite'
    ? collisionQuery.data?.field_plan ?? reviewQuery.data?.field_plan ?? [] : []
  const fieldAction = (item: {key:string;target_path:string}) => draft.field_actions[item.key]
    || draft.field_actions[item.target_path] || draft.field_actions[item.target_path.toLocaleLowerCase()]
  const unconfirmedFields = fieldRequirements.filter(item=>item.status==='missing' && !fieldAction(item))
  const targetForItem = (item: MappingReviewV5['new_paths'][number]) => {
    const assignment=draft.assignments[reviewItemKey(item)]
    if (assignment?.action==='delete'||assignment?.action==='discard')return ''
    return assignment?.action==='inherit' ? item.inherited_target_path || item.current_target_path || item.source_path
      : assignment?.target_path || assignment?.new_target_path || item.current_target_path || item.source_path
  }
  const selectedMissingFields=selected ? fieldRequirements.filter(entry=>
    entry.target_path.toLocaleLowerCase()===targetForItem(selected).toLocaleLowerCase()
    && selected.occurrences.some(row=>row.table_id===entry.table_id)) : []
  const showFieldPlan=()=>document.getElementById('feishu-field-plan')?.scrollIntoView({behavior:'smooth',block:'start'})
  const sourceForField=(item:{target_path:string;table_id:string})=>reviewPaths.find(row=>
    targetForItem(row).toLocaleLowerCase()===item.target_path.toLocaleLowerCase()
    && row.occurrences.some(occurrence=>occurrence.table_id===item.table_id))
  const editFieldMapping=(item:{target_path:string;table_id:string})=>{
    const source=sourceForField(item)
    if(source){setPathStatus('all');setPathSearch('');setSelectedPath(reviewItemKey(source));
      window.setTimeout(()=>document.getElementById('mapping-source-review')?.scrollIntoView({behavior:'smooth',block:'start'}),0)}
  }
  const clearFieldAction=(item:{key:string;target_path:string})=>setDraft(current=>{
    const actions={...current.field_actions}
    for(const key of [item.key,item.target_path,item.target_path.toLocaleLowerCase()])delete actions[key]
    return {...current,field_actions:actions}
  })

  const saveMutation = useMutation({
    mutationFn: () => saveMappingReviewV5Draft(taskId, draft, reviewQuery.data?.base_version),
    onSuccess: (payload) => { setDraft(payload.draft); queryClient.setQueryData(['mapping-review-v5', taskId], payload); void queryClient.invalidateQueries({ queryKey: ['mapping-ai-recommendations', taskId] }); setError(''); setMessage('草稿已保存，尚未修改全局映射') },
    onError: (caught: any) => { setMessage(''); setError(caught.response?.data?.detail || String(caught)) },
  })
  const splitMutation = useMutation({
    mutationFn: (valueSplits: NonNullable<MappingReviewV5['draft']['value_splits']>) =>
      saveMappingReviewV5Draft(taskId, { ...draft, value_splits: valueSplits }, reviewQuery.data?.base_version),
    onSuccess: (payload) => {
      setDraft(payload.draft)
      setDebouncedDraft(payload.draft)
      queryClient.setQueryData(['mapping-review-v5', taskId], payload)
      void queryClient.invalidateQueries({ queryKey: ['mapping-ai-recommendations', taskId] })
      setSelectedPath(payload.new_paths[0] ? reviewItemKey(payload.new_paths[0]) : '')
      setError('')
      setMessage('拆分已保存；请审核生成的每个参数字段。下载 Markdown 时会使用拆分结果。')
    },
    onError: (caught: unknown) => { setMessage(''); setError(rebaseErrorMessage(caught)) },
  })
  const valueMutation = useMutation({
    mutationFn: (changes: Array<{ sku: string; source: string; value: string; original: string }>) => {
      const next = Object.fromEntries(Object.entries(draft.value_overrides || {}).map(([sku, values]) => [sku, { ...values }]))
      for (const { sku, source, value, original } of changes) {
        const values = { ...(next[sku] || {}) }
        if (value === original) delete values[source]
        else values[source] = value
        if (Object.keys(values).length) next[sku] = values
        else delete next[sku]
      }
      return saveMappingReviewV5Draft(taskId, { ...draft, value_overrides: next }, reviewQuery.data?.base_version)
    },
    onSuccess: (payload, changes) => {
      setDraft(payload.draft)
      setDebouncedDraft(payload.draft)
      queryClient.setQueryData(['mapping-review-v5', taskId], payload)
      setValueInputs({})
      setCommonValueInputs({})
      setError('')
      setMessage(`已保存 ${changes.length} 个 SKU 的参数值修改；后续导出与填写会使用审核值`)
    },
    onError: (caught: unknown) => { setMessage(''); setError(rebaseErrorMessage(caught)) },
  })
  const aiGenerateMutation = useMutation({
    mutationFn: () => generateMappingAiRecommendations(taskId),
    onMutate: () => queryClient.cancelQueries({ queryKey: ['mapping-ai-recommendations', taskId] }),
    onSuccess: (sheet) => {
      queryClient.setQueryData(['mapping-ai-recommendations', taskId], sheet)
      setSelectedAiKeys(sheet.items.map((item) => item.assignment_key))
      setError('')
      setMessage(sheet.items.length ? `AI 已生成 ${sheet.items.length} 条建议，请核对后勾选填入草稿。` : 'AI 没有生成可用建议；请继续人工审核。')
    },
    onError: (caught: unknown) => { setMessage(''); setError(`生成 AI 建议失败：${rebaseErrorMessage(caught)}`) },
  })
  const aiApplyMutation = useMutation({
    mutationFn: (sheet: MappingAiRecommendationSheet) => applyMappingAiRecommendations(taskId, sheet, selectedAiKeys),
    onMutate: () => queryClient.cancelQueries({ queryKey: ['mapping-ai-recommendations', taskId] }),
    onSuccess: (payload) => {
      setDraft(payload.review.draft)
      setDebouncedDraft(payload.review.draft)
      queryClient.setQueryData(['mapping-review-v5', taskId], payload.review)
      queryClient.setQueryData(['mapping-ai-recommendations', taskId], payload.recommendations)
      setSelectedAiKeys([])
      setError('')
      setMessage('已将所选建议保存到审核草稿；请逐条检查，例外可继续修改。正式规则尚未提交。')
    },
    onError: (caught: unknown) => {
      setMessage('')
      if (axios.isAxiosError(caught) && caught.response?.status === 409) {
        setError('建议已过期或草稿已变化。请刷新审核数据后重新生成 AI 建议。')
        setSelectedAiKeys([])
        void queryClient.invalidateQueries({ queryKey: ['mapping-review-v5', taskId] })
        void queryClient.invalidateQueries({ queryKey: ['mapping-ai-recommendations', taskId] })
      } else setError(`填入建议失败：${rebaseErrorMessage(caught)}`)
    },
  })
  const preReplaceMutation = useMutation({
    mutationFn: () => previewMappingReviewPreReplace(taskId, draft),
    onSuccess: (payload) => {
      setPreReplaceRows(payload.rows)
      setError('')
      setMessage(`预替换得到 ${payload.rows.length} 条路径；其中 ${payload.matched} 条命中标准字段，请逐条核对后加入草稿`)
    },
    onError: (caught: any) => {
      setMessage('')
      setError(caught.response?.data?.detail || String(caught))
    },
  })
  const completeMutation = useMutation({
    mutationFn: async () => {
      let finalFields=fieldRequirements
      if (reviewQuery.data?.status !== 'completed') {
        const checked = await previewMappingCollisions(taskId, draft)
        finalFields=checked.field_plan || fieldRequirements
        if (checked.scoped_draft_conflicts.length) {
          throw new Error('同一大类或小类中的原路径有不同草稿决定，请查看右侧问题详情并修改。')
        }
        if (checked.target_conflicts?.length) {
          setSelectedPath(checked.target_conflicts[0].assignment_key)
          setPathSearch('')
          throw new Error('存在目标归属冲突，请查看右侧问题详情并调整对应映射。')
        }
        if (checked.collisions.length) throw new Error('草稿应用后仍有目标冲突，请先调整映射、舍弃来源或设置优先级。')
      }
      const primaryViolation = firstPrimaryMappingViolation(reviewPaths, draft.assignments)
      if (primaryViolation) {
        setSelectedPath(primaryViolation.sourcePath)
        setPathSearch('')
        setMessage('')
        setError(
          `映射项“${primaryViolation.sourcePath}”的目标一级“${primaryViolation.targetPrimary}”不在基准中。` +
          `请改为：${primaryViolation.allowedPrimary.join('、')}。删除项不受此限制。`,
        )
        return null
      }
      const undecided=finalFields.filter(item=>item.status==='missing'&&!fieldAction(item))
      if(undecided.length){showFieldPlan();throw Error(`还有${undecided.length}个缺失字段未确认处理方式，请选择创建、跳过或修改映射`)}
      if(finalFields.some(item=>item.status==='blocked')){showFieldPlan();throw Error('目标字段类型不可写，请先修改映射或修复飞书字段结构')}
      const createCount = finalFields.filter(item=>fieldAction(item)==='create_field').length
      const skipCount = finalFields.filter(item=>fieldAction(item)==='disabled').length
      if (reviewPaths.length || createCount || skipCount) {
        const confirmed = window.confirm(
          `确认提交映射与字段方案？\n` +
          `新原路径：${reviewPaths.length} 个\n` +
          `待创建字段：${createCount} 个\n` +
          `本次跳过字段：${skipCount} 个\n\n` +
          `确认后才会提交映射、创建字段；全部字段准备成功后才会填写参数。`,
        )
        if (!confirmed) return null
      }
      if (reviewQuery.data?.status !== 'completed') {
        setError('')
        setMessage('映射审核已确认，正在恢复任务…')
        await saveMappingReviewV5Draft(taskId, draft, reviewQuery.data?.base_version)
      }
      return completeMappingReviewV5(taskId, reviewQuery.data?.base_version || 0)
    },
    onSuccess: async (result) => {
      if (!result) return
      setMessage('审核已提交，正在返回任务页查看后续进度…')
      await queryClient.invalidateQueries({ queryKey: ['task', taskId] })
      router.replace(`/run/${taskId}`)
      router.refresh()
    },
    onError: (caught: any) => { setMessage(''); setError(caught.response?.data?.detail || String(caught)) },
  })
  const rebaseMutation = useMutation({
    mutationFn: async (resetPathDecisions: boolean) => {
      setError('')
      setMessage(resetPathDecisions ? '正在重新基线化：按最新规则重置路径决定并更新待审核路径…' : '正在保留人工选择并更新基线…')
      await saveMappingReviewV5Draft(taskId, draft, reviewQuery.data?.base_version)
      return rebaseMappingReviewV5(taskId, resetPathDecisions)
    },
    onSuccess: (payload, resetPathDecisions) => {
      if (payload.task_resumed) {
        router.replace(`/run/${taskId}`)
        router.refresh()
        return
      }
      setDraft(payload.draft)
      setDebouncedDraft(payload.draft)
      queryClient.setQueryData(['mapping-review-v5', taskId], payload)
      void queryClient.invalidateQueries({ queryKey: ['mapping-ai-recommendations', taskId] })
      const nextSelectedPath = payload.new_paths.some((item) => reviewItemKey(item) === selectedPath)
        ? selectedPath
        : payload.new_paths[0] ? reviewItemKey(payload.new_paths[0]) : ''
      setSelectedPath(nextSelectedPath)
      setNewTargets({})
      setCategoryScopeSelections({})
      setCorrectionInputs({})
      setError('')
      setMessage(`已重新基线化到 V${payload.base_version}，${resetPathDecisions ? '路径决定草稿已按当前规则重置' : '已保留人工选择并更新版本基线'}${payload.calculation_seconds !== undefined ? `；计算耗时 ${payload.calculation_seconds} 秒` : ''}。请逐条核对后再确认。`)
    },
    onError: (caught: unknown) => { setMessage(''); setError(rebaseErrorMessage(caught)) },
  })
  const aiSortPathsMutation = useMutation({
    mutationFn: () => sortMappingReviewV5Paths(taskId, reviewQuery.data!.base_version),
    onMutate: () => { setError(''); setMessage('AI 正在排列待审核原字段…') },
    onSuccess: (payload) => {
      queryClient.setQueryData(['mapping-review-v5', taskId], payload)
      setMessage('待审核原字段已按 AI 建议排列；原字段和值未修改。')
    },
    onError: (caught: unknown) => { setMessage(''); setError(rebaseErrorMessage(caught)) },
  })
  const importMutation = useMutation({
    mutationFn: async (file: File) => {
      const preview = await previewGlobalMappingReplacement(file)
      const confirmed = window.confirm(
        `导入预览：V${preview.version}，${preview.groups} 个组、${preview.members} 个成员，` +
        `${preview.changes} 项变更，归档 ${preview.archived_prefixes} 条前缀规则。确认原子替换吗？`,
      )
      if (!confirmed) return null
      return replaceGlobalMappings(file, preview)
    },
    onSuccess: async (result) => {
      if (!result) return
      setMessage(`Excel 已提交为全局 V${result.version}，正在重新计算当前任务`)
      const payload = await rebaseMappingReviewV5(taskId)
      if (payload.task_resumed) {
        router.replace(`/run/${taskId}`)
        router.refresh()
        return
      }
      setDraft(payload.draft)
      setDebouncedDraft(payload.draft)
      queryClient.setQueryData(['mapping-review-v5', taskId], payload)
      void queryClient.invalidateQueries({ queryKey: ['mapping-ai-recommendations', taskId] })
      setSelectedPath((current) => payload.new_paths.some((item) => reviewItemKey(item) === current)
        ? current
        : payload.new_paths[0] ? reviewItemKey(payload.new_paths[0]) : '')
      setNewTargets({})
      setCategoryScopeSelections({})
      setCorrectionInputs({})
      setError('')
      setMessage(`Excel 已提交并重新基线化到 V${payload.base_version}`)
    },
    onError: (caught: any) => setError(caught.response?.data?.detail || String(caught)),
  })
  const pathMutation = useMutation({
    mutationFn: ({ sourcePath, occurrenceIndex, reveal }: { sourcePath: string; occurrenceIndex: number; reveal: boolean }) =>
      openMappingReviewPath(taskId, sourcePath, occurrenceIndex, reveal),
    onSuccess: (result) => {
      setError('')
      setMessage(result.kind === 'directory' ? '已打开目录' : '已打开图片')
    },
    onError: (caught: any) => {
      setMessage('')
      setError(caught.response?.data?.detail || '无法打开该路径，请确认当前电脑可以访问')
    },
  })
  const groupMemberPathMutation = useMutation({
    mutationFn: ({ member, reveal }: { member: SimilarityMember; reveal: boolean }) => {
      if (member.is_draft || member.id.startsWith('draft:')) {
        return openMappingReviewPath(taskId, member.source_path, 0, reveal)
      }
      if (!sourceDrawer) throw new Error('未选择标准组')
      return openSimilarityGroupMemberPath(member.origin_group_id || sourceDrawer.group_id, member.id, reveal)
    },
    onSuccess: (result) => {
      setDrawerError('')
      setMessage(result.kind === 'directory' ? '已打开目录' : result.kind === 'file' ? '已打开文件' : '已打开图片')
    },
    onError: (caught: any) => setDrawerError(caught.response?.data?.detail || String(caught)),
  })

  const buildAssignment = (
    path: string,
    groupId: string,
    targetPath: string,
    action: 'map' | 'delete',
    isDraft = false,
    mappingScope: MappingScope = 'global',
    categoryScope = selectedCategoryScope,
  ) => {
    const item = reviewPaths.find((candidate) => reviewItemKey(candidate) === path)
    const occurrence = item?.occurrences[0]
    const draftGroup = isDraft || groupId.startsWith('draft:')
    return {
      action,
      ...(draftGroup ? { new_target_path: targetPath } : { group_id: groupId }),
      target_path: targetPath,
      ...(action === 'delete' ? { delete_reason: `${mappingScopeLabel(mappingScope)}删除` } : {}),
      first_category: occurrence?.category || '',
      first_sku: occurrence?.sku || '',
      source_file: occurrence?.image_path || occurrence?.source_file || '',
      first_parameter_value: occurrence?.parameter_value || '',
      mapping_scope: mappingScope,
      ...((mappingScope === 'major' || mappingScope === 'category') && categoryScope ? { category_scope: mappingScope === 'major' ? {major: categoryScope.major} : categoryScope } : {}),
    }
  }
  const assignGroup = (path: string, groupId: string, targetPath: string, action: 'map' | 'delete', isDraft = false, mappingScope: MappingScope = 'global', categoryScope = selectedCategoryScope) => {
    setDraft((current) => {
      const assignments = { ...current.assignments }
      assignments[path] = buildAssignment(path, groupId, targetPath, action, isDraft, mappingScope, categoryScope)
      return { ...current, assignments }
    })
    setError('')
  }
  const assignNew = (mappingScope: MappingScope) => {
    if (!selected || (selected.major_rule_hit && (mappingScope === 'persistent' || mappingScope === 'global')) || ((mappingScope === 'major' || mappingScope === 'category') && !selectedCategoryScope)) return
    if (mappingScope === 'persistent' && !window.confirm('加入持久会创建持久组；若目标已存在，则会把整个现有组提升为持久字段。确认继续？')) return
    assignGroup(selectedKey, '', newTarget.trim() || selected.source_path, 'map', true, mappingScope)
    setMessage(`已将自建目标加入${mappingScopeLabel(mappingScope)}映射草稿，提交审核后生效`)
  }
  const historyApplicable = (item: SubmittedPathHistoryItem) => {
    if (!selected || (selected.major_rule_hit && (item.mapping_scope === 'persistent' || item.mapping_scope === 'global'))) return false
    if (item.mapping_scope === 'persistent' || item.mapping_scope === 'global') return true
    return availableCategoryScopes.some((scope) => scope.major === item.category_scope?.major
      && (item.mapping_scope === 'major' || scope.minor === item.category_scope?.minor))
  }
  const restoreSubmittedHistory = (item: SubmittedPathHistoryItem) => {
    if (!selected || !historyApplicable(item)) return
    if (item.mapping_scope === 'persistent' && !window.confirm('恢复到持久草稿可能创建持久组，或把现有目标组提升为持久字段。确认继续？')) return
    const category = item.mapping_scope === 'major' || item.mapping_scope === 'category'
      ? availableCategoryScopes.find((scope) => scope.major === item.category_scope?.major
        && (item.mapping_scope === 'major' || scope.minor === item.category_scope?.minor))
      : undefined
    if (category) setCategoryScopeSelections((current) => ({ ...current, [selectedKey]: categoryScopeKey(category) }))
    setNewTargets((current) => ({ ...current, [selectedKey]: item.target_path }))
    assignGroup(selectedKey, '', item.target_path, 'map', true, item.mapping_scope, category)
    setMessage(`已将 V${item.version} 的${mappingScopeLabel(item.mapping_scope)}映射恢复到当前草稿；保存草稿并确认审核后生效`)
  }
  const newTargetApplied = (scope: MappingScope) => {
    const assignment = draft.assignments[selectedKey]
    return assignment?.action === 'map' && assignment.mapping_scope === scope
      && assignment.new_target_path === (newTarget.trim() || selected?.source_path)
      && ((scope !== 'major' && scope !== 'category') || (assignment.category_scope && selectedCategoryScope
        && assignment.category_scope.major === selectedCategoryScope.major
        && (scope === 'major' || assignment.category_scope.minor === selectedCategoryScope.minor)))
  }
  const assignDelete = (mappingScope: MappingScope) => {
    if (!selected || (selected.major_rule_hit && (mappingScope === 'persistent' || mappingScope === 'global')) || ((mappingScope === 'major' || mappingScope === 'category') && !selectedCategoryScope)) return
    if (!window.confirm(mappingScope === 'persistent' ? '确认加入持久删除规则吗？若目标组已存在，会把整个组提升为持久字段。' : `确认将这个字段加入${mappingScopeLabel(mappingScope)}删除规则吗？`)) return
    const target = draft.path_corrections[selected.source_path] || selected.source_path
    assignGroup(selectedKey, '', target, 'delete', true, mappingScope)
  }
  const assignDiscard = () => {
    if (!selected) return
    setDraft((current) => ({ ...current, assignments: {
      ...current.assignments, [selectedKey]: { action: 'discard' },
    } }))
    setError('')
    setMessage(`已将此完整路径的 ${selected.occurrences.length} 次出现设为本任务舍弃；保存草稿后保留，可撤销，不影响其他任务。`)
  }
  const cancelAssignment = (item: MappingReviewV5['new_paths'][number]) => {
    const itemKey = reviewItemKey(item)
    const assignment = draft.assignments[itemKey]
    if (!assignment || assignment.action === 'inherit') return
    setDraft((current) => {
      const assignments = { ...current.assignments }
      if (item.category_scope && !item.major_rule_hit) assignments[itemKey] = { action: 'inherit', target_path: item.inherited_target_path || item.current_target_path, mapping_scope: 'global', category_scope: item.category_scope }
      else delete assignments[itemKey]
      return { ...current, assignments }
    })
    setNewTargets((current) => {
      const targets = { ...current }
      delete targets[itemKey]
      return targets
    })
    setMessage(`已取消“${item.source_path}”的${assignment.action === 'discard' ? '本任务舍弃' : `${mappingScopeLabel(assignment.mapping_scope || 'global')}${assignment.action === 'delete' ? '删除' : '映射'}`}草稿；请保存草稿。`)
    setError('')
  }
  const applyCorrection = (value: string) => {
    if (!selected) return
    let parts: string[]
    try {
      parts = parseParameterPath(value)
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : String(caught))
      return
    }
    if (parts.length !== 3) {
      setError('纠正路径必须是完整且非空的“一级.二级.参数名”；名称中的点号请写成 \\.')
      return
    }
    const normalized = normalizeParameterPath(value)
    setDraft((current) => {
      const pathCorrections = { ...current.path_corrections }
      const assignments = { ...current.assignments }
      if (normalized.toLocaleLowerCase() === selected.source_path.trim().toLocaleLowerCase()) delete pathCorrections[selected.source_path]
      else pathCorrections[selected.source_path] = normalized
      delete assignments[selectedKey]
      return { ...current, path_corrections: pathCorrections, assignments }
    })
    setNewTargets((current) => ({ ...current, [selectedKey]: normalized }))
    setError('')
    setMessage(normalized === selected.source_path ? '已撤销原路径纠正' : '已纠正当前任务原路径；原错误路径不会写入全局映射')
  }
  const defaultPreReplaceRule = (): PreReplaceRule => {
    const parts = parseParameterPath(correctedPath)
    return {
      mode: 'level1',
      sku: selectedSku,
      processing_scope: 'pending',
      source_level1: parts[0] || '',
      target_level1: '',
      source_level2: parts[1] || '',
      target_level2: '',
      source_pattern: '',
      replacement_template: '',
      excluded_source_paths: [],
    }
  }
  const updatePreReplace = (changes: Partial<PreReplaceRule>) => {
    setPreReplaceRows([])
    setDraft((current) => ({
      ...current,
      pre_replace: { ...(current.pre_replace || defaultPreReplaceRule()), target_choices: {}, ...changes },
    }))
  }
  const selectSku = (value: string) => {
    const sku = value === '全部 SKU' ? '' : value
    setSelectedSku(sku)
    setPreReplaceMappingScope(sku ? 'category' : '')
    setSelectedSkuPathKeys([])
    setSkuPathSearch('')
    setPreReplaceSkuSearch(value)
    if (draft.pre_replace) updatePreReplace({ sku })
  }
  const addSelectedSkuPaths = () => {
    if (!preReplaceMappingScope) { setError('请先选择映射草稿写入范围'); return }
    if (!skuSelectionConfirmed) { setError('请先从搜索结果中选定 SKU'); return }
    if (!selectedSkuPaths.length) { setError('请先勾选该 SKU 的待处理原路径'); return }
    try {
      const assignments = Object.fromEntries(selectedSkuPaths.map((item) => {
        const key = reviewItemKey(item)
        const occurrence = item.occurrences.find((candidate) => String(candidate.sku || '').trim() === selectedSku) || item.occurrences[0]
        const occurrenceScope = occurrence?.major_category
          ? { major: occurrence.major_category, minor: occurrence.minor_category || '' } : null
        const fallbackScope = item.category_scope || (item.available_category_scopes?.length === 1 ? item.available_category_scopes[0] : null)
        const category = preReplaceMappingScope === 'category' && !occurrenceScope?.minor
          ? fallbackScope : occurrenceScope || fallbackScope
        if ((preReplaceMappingScope === 'major' || preReplaceMappingScope === 'category') && (!category?.major || (preReplaceMappingScope === 'category' && !category.minor))) {
          throw new Error(`“${item.source_path}”缺少明确的${mappingScopeLabel(preReplaceMappingScope)}，请在原路径审核区处理`)
        }
        return [key, {
          ...buildAssignment(key, '', draft.path_corrections[item.source_path] || item.source_path, 'map', true, preReplaceMappingScope, category || undefined),
          first_category: occurrence?.category || '',
          first_sku: occurrence?.sku || '',
          source_file: occurrence?.image_path || occurrence?.source_file || '',
          first_parameter_value: occurrence?.parameter_value || '',
        }]
      }))
      setDraft((current) => ({ ...current, assignments: { ...current.assignments, ...assignments } }))
      setSelectedPath(reviewItemKey(selectedSkuPaths[0]))
      setPathSearch('')
      setSelectedSkuPathKeys([])
      setError('')
    setMessage(`已将 ${selectedSkuPaths.length} 条原路径按纠正后路径加入${mappingScopeLabel(preReplaceMappingScope)}映射草稿；请在下方逐条核对，再确认映射与字段方案`)
    } catch (caught) { setMessage(''); setError(caught instanceof Error ? caught.message : String(caught)) }
  }
  const togglePreReplaceExclusion = (sourcePath: string) => {
    setDraft((current) => {
      if (!current.pre_replace) return current
      const excluded = new Set(current.pre_replace.excluded_source_paths)
      if (excluded.has(sourcePath)) excluded.delete(sourcePath)
      else excluded.add(sourcePath)
      return { ...current, pre_replace: { ...current.pre_replace, excluded_source_paths: Array.from(excluded) } }
    })
  }
  const preReplaceCategory = (row: PreReplacePreviewRow) => {
    const key = row.assignment_key || row.source_path
    const item = reviewPaths.find((candidate) => reviewItemKey(candidate) === key)
    const scopes = item?.available_category_scopes || []
    const skuOccurrence = item?.occurrences.find((occurrence) => String(occurrence.sku || '').trim() === selectedSku)
    const skuScope = skuOccurrence?.major_category && skuOccurrence.minor_category
      ? { major: skuOccurrence.major_category, minor: skuOccurrence.minor_category } : undefined
    const selected = scopes.find((scope) => categoryScopeKey(
      preReplaceMappingScope === 'major' ? { major: scope.major } : scope,
    ) === categoryScopeSelections[key])
    if (selected || skuScope || item?.category_scope) return selected || skuScope || item?.category_scope || undefined
    if (preReplaceMappingScope === 'major') {
      return new Set(scopes.map((scope) => scope.major)).size === 1 ? scopes[0] : undefined
    }
    return scopes.length === 1 ? scopes[0] : undefined
  }
  const preReplaceAssignment = (row: PreReplacePreviewRow, mode: 'matched' | 'new' | 'delete') => {
    if (!preReplaceMappingScope) throw new Error('请先选择映射草稿写入范围')
    if (row.requires_choice) throw new Error('请先选择完整目标路径并重新预览')
    if (mode !== 'delete' && draft.pre_replace?.standard_scope === 'feishu' && !row.matched) throw new Error('未命中当前飞书字段，不能自动新建目标')
    const key = row.assignment_key || row.source_path
    const category = preReplaceCategory(row)
    if ((preReplaceMappingScope === 'major' || preReplaceMappingScope === 'category') && !category) throw new Error(`请为“${row.effective_source_path}”选择明确的${mappingScopeLabel(preReplaceMappingScope)}`)
    return buildAssignment(key, mode === 'matched' ? row.group_id : '', mode === 'matched' ? row.target_path : row.preview_path,
      mode === 'delete' || (mode === 'matched' && row.action === 'delete') ? 'delete' : 'map',
      mode !== 'matched' || row.group_source === 'draft' || row.group_source === 'feishu', preReplaceMappingScope, category)
  }
  const preReplaceRowApplied = (row: PreReplacePreviewRow) => {
    const assignment = draft.assignments[row.assignment_key || row.source_path]
    const category = preReplaceCategory(row)
    return assignment?.action === (row.matched ? row.action : 'map')
      && assignment.mapping_scope === preReplaceMappingScope
      && assignment.target_path === (row.matched ? row.target_path : row.preview_path)
      && (preReplaceMappingScope === 'global' || preReplaceMappingScope === 'persistent' || (assignment.category_scope && category
        && (preReplaceMappingScope === 'major'
          ? assignment.category_scope.major === category.major
          : categoryScopeKey(assignment.category_scope) === categoryScopeKey(category))))
  }
  const applyPreReplaceRows = (mode: 'map' | 'delete' | 'auto') => {
    if (!preReplaceMappingScope) { setError('请先选择映射草稿写入范围'); return }
    const excluded = new Set(draft.pre_replace?.excluded_source_paths || [])
    const rows = preReplaceRows.filter((row) => !excluded.has(row.source_path) && !row.requires_choice
      && (mode === 'delete' || draft.pre_replace?.standard_scope !== 'feishu' || row.matched)
      && (mode !== 'map' || (row.matched && row.action === 'map')))
    if (!rows.length) {
      setError(mode === 'map' ? '没有已选且命中映射组的行' : '没有已选行')
      return
    }
    if (mode === 'auto' && rows.some((row) => row.matched && row.action === 'delete')) {
      setError('已选行中存在删除组，请取消勾选这些行或单独采用删除组'); return
    }
    if (mode === 'delete' && !window.confirm(`确认将 ${rows.length} 条原路径加入${mappingScopeLabel(preReplaceMappingScope)}删除草稿？`)) return
    try {
      const assignments = Object.fromEntries(rows.map((row) => [row.assignment_key || row.source_path,
        preReplaceAssignment(row, mode === 'delete' ? 'delete' : row.matched ? 'matched' : 'new')]))
      setDraft((current) => ({ ...current, assignments: { ...current.assignments, ...assignments } }))
    } catch (caught) { setError(String(caught)); return }
    setError('')
    setMessage(`已将 ${rows.length} 行加入${mappingScopeLabel(preReplaceMappingScope)}${mode === 'delete' ? '删除' : '映射'}草稿，提交审核后生效`)
  }
  const applyPreReplaceRow = (row: PreReplacePreviewRow, mode: 'matched' | 'new' | 'delete') => {
    if (!preReplaceMappingScope) { setError('请先选择映射草稿写入范围'); return }
    if (mode === 'delete' && !window.confirm(`确认将“${row.effective_source_path}”加入${mappingScopeLabel(preReplaceMappingScope)}删除草稿？`)) return
    try {
      const assignment = preReplaceAssignment(row, mode)
      setDraft((current) => ({ ...current, assignments: { ...current.assignments, [row.assignment_key || row.source_path]: assignment } }))
      setError('')
      setMessage(`已加入${mappingScopeLabel(preReplaceMappingScope)}草稿，提交审核后生效`)
    } catch (caught) { setError(String(caught)) }
  }
  const updatePriority = (groupId: string, memberId: string, value: string) => {
    setDraft((current) => ({
      ...current,
      priorities: {
        ...current.priorities,
        [groupId]: { ...(current.priorities[groupId] || {}), [memberId]: value ? Number(value) : null },
      },
    }))
  }
  const copyPath = async (path: string) => {
    try {
      await copyText(path)
      setError('')
      setMessage(`已复制路径：${path}`)
    } catch (caught) {
      setMessage('')
      setError(String(caught))
    }
  }
  const copyablePath = (path: string, className = '') => <button type="button" className={cn('inline-flex max-w-full items-start gap-1 break-all text-left underline-offset-2 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500', className)} title="点击复制路径" onClick={() => void copyPath(path)}><span>{path}</span><Copy className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" /><span className="sr-only">复制路径</span></button>
  const renderAiEvidenceRef = (ref: string) => {
    const detail = aiSheet?.evidence_catalog?.[ref]
    if (ref.startsWith('path:')) return <button key={ref} type="button" className="rounded bg-blue-50 px-1.5 py-0.5 text-blue-700 hover:underline" onClick={() => { setSelectedPath(detail?.assignment_key || ref.slice(5)); setPathSearch('') }} title={detail?.source_path || ref}>查看任务原路径</button>
    if (ref.startsWith('group:')) {
      const groupId = detail?.group_id || ref.slice(6)
      const scope = detail?.recommendation_scopes?.find((item) => item.major)
      const query = groupId.includes('-suggestion:')
        ? { source: detail?.matched_member_path || detail?.source_path || detail?.target_path || '', major: scope?.major || '', minor: scope?.minor || '' }
        : { group: groupId }
      return <Link key={ref} className="rounded bg-blue-50 px-1.5 py-0.5 text-blue-700 hover:underline" href={{ pathname: '/field-mappings', query: { ...query, returnTo: `/run/${taskId}/mapping-review` } }} title={detail?.target_path || ref}>查看候选组</Link>
    }
    if (ref.startsWith('rule:') && detail?.source_path) return <Link key={ref} className="rounded bg-blue-50 px-1.5 py-0.5 text-blue-700 hover:underline" href={{ pathname: '/field-mappings', query: { source: detail.source_path, major: detail.major || '', minor: detail.minor || '', returnTo: `/run/${taskId}/mapping-review` } }} title={detail.target_path || ref}>查看分类规则</Link>
    if (ref.startsWith('evidence:')) return <button key={ref} type="button" className="rounded bg-blue-50 px-1.5 py-0.5 text-blue-700 hover:underline" onClick={() => setActiveAiEvidence({ id: detail?.evidence_id || ref.slice(9), detail })} title={detail?.source_path || ref}>查看逐图证据{detail?.sku ? ` · ${detail.sku}` : ''}</button>
    return <span key={ref} className="break-all rounded bg-slate-100 px-1.5 py-0.5">{ref}</span>
  }
  const renderOccurrence = (
    occurrence: MappingReviewV5['new_paths'][number]['occurrences'][number],
    index: number,
  ) => {
    const path = occurrence.image_path || occurrence.source_file || ''
    return <div key={`${occurrence.sku}-${path}-${index}`} className="rounded-md bg-slate-50 p-3"><div className="flex flex-wrap items-center gap-2 text-xs text-slate-600"><span className="font-medium text-slate-800">SKU {occurrence.sku || '未知'}</span><span>{occurrence.category}</span><span className="rounded bg-white px-2 py-0.5">{occurrence.processing_mode === 'sku' ? 'SKU 路径' : '长图路径'}</span></div>{occurrence.parameter_value ? <p className="mt-2 break-all rounded border bg-white px-2 py-1 text-xs text-slate-700">首次参数值：{occurrence.parameter_value}</p> : null}<div className="mt-2 flex items-start gap-2"><button type="button" className="min-h-10 flex-1 break-all rounded border border-transparent px-2 py-1 text-left font-mono text-xs leading-5 text-blue-700 underline-offset-2 transition-colors hover:border-blue-200 hover:bg-blue-50 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500" disabled={!path || pathMutation.isPending} onClick={() => pathMutation.mutate({ sourcePath: selectedPath, occurrenceIndex: index, reveal: false })} title="打开图片或目录">{path || '未记录图片路径'}<ExternalLink className="ml-1 inline h-3.5 w-3.5" /></button><Button type="button" size="icon" variant="outline" className="h-10 w-10 shrink-0" aria-label={`复制 SKU ${occurrence.sku || '未知'} 路径`} title="复制路径" disabled={!path} onClick={() => void copyPath(path)}><Copy className="h-4 w-4" /></Button><Button type="button" size="icon" variant="outline" className="h-10 w-10 shrink-0" aria-label={`打开 SKU ${occurrence.sku || '未知'} 所在目录`} title="打开所在目录" disabled={!path || pathMutation.isPending} onClick={() => pathMutation.mutate({ sourcePath: selectedPath, occurrenceIndex: index, reveal: true })}><FolderOpen className="h-4 w-4" /></Button></div></div>
  }
  const renderSuggestion = (suggestion: NonNullable<typeof selected>['suggestions'][number]) => {
    const virtualGroup = draftGroups.find((group) => group.group_id === suggestion.group_id)
    const memberCount = virtualGroup?.member_count ?? suggestion.member_count ?? 0
    const isSelected = selected && (suggestion.is_current || draft.assignments[selectedKey]?.group_id === suggestion.group_id || (suggestion.is_draft && draft.assignments[selectedKey]?.target_path === suggestion.target_path))
    const recommendationScope = suggestion.recommendation_scope
    const recommendationScopes = suggestion.recommendation_scopes || []
    const sharedScopes = (suggestion.standard_scopes || []).filter((scope) => scope.type === 'global' || scope.type === 'persistent')
    const majorScopes = recommendationScopes.filter((scope) => scope.type === 'major')
    const categoryScopes = recommendationScopes.filter((scope) => scope.type === 'category')
    const scopeLabel = recommendationScope?.type === 'category'
      ? `${recommendationScope.major} / ${recommendationScope.minor}`
      : recommendationScope?.type === 'major' ? `${recommendationScope.major} 大类`
      : `${mappingScopeLabel(recommendationScope?.type === 'persistent' ? 'persistent' : 'global')}标准组`
    return <article key={suggestion.group_id} className={cn('rounded-lg border bg-white p-3 transition-colors', suggestion.action === 'delete' && 'border-red-200', isSelected && (suggestion.action === 'delete' ? 'border-red-400 ring-2 ring-red-100' : 'border-blue-400 ring-2 ring-blue-100'))}><div className="flex items-start justify-between gap-3"><div className="flex-1"><div className="mb-1 flex flex-wrap items-center gap-1.5"><span className={cn('inline-flex rounded px-2 py-0.5 text-xs font-semibold', suggestion.action === 'delete' ? 'bg-red-50 text-red-700' : 'bg-blue-50 text-blue-700')}>{suggestion.group_id.startsWith('draft:') ? '草稿标准组' : recommendationScopes.length ? '分类标准组' : recommendationScope ? `${mappingScopeLabel(recommendationScope.type)}标准组` : suggestion.is_draft ? '草稿标准组' : suggestion.action === 'delete' ? '建议删除' : '建议映射'}</span>{!recommendationScopes.length && !sharedScopes.length ? <span className="inline-flex rounded bg-slate-100 px-2 py-0.5 text-xs font-semibold text-slate-700">{scopeLabel}</span> : null}{sharedScopes.map((scope) => <span key={scope.type} className="inline-flex rounded bg-slate-100 px-2 py-0.5 text-xs font-semibold text-slate-700">{mappingScopeLabel(scope.type)}标准组</span>)}{suggestion.is_current ? <span className="inline-flex rounded bg-emerald-50 px-2 py-0.5 text-xs font-semibold text-emerald-700">当前已选 · 固定首项</span> : null}</div>{copyablePath(suggestion.target_path, 'text-sm font-medium text-slate-900')}{majorScopes.length ? <p className="mt-1 text-xs text-slate-600"><span className="font-semibold">{suggestion.group_id.startsWith('draft:') ? '大类草稿：' : '大类标准组：'}</span>{majorScopes.map((scope) => scope.major).join('、')}</p> : null}{categoryScopes.length ? <p className="mt-1 text-xs text-slate-600"><span className="font-semibold">{suggestion.group_id.startsWith('draft:') ? '小类草稿：' : '小类标准组：'}</span>{categoryScopes.map((scope) => `${scope.major} / ${scope.minor}`).join('、')}</p> : null}</div>{suggestion.is_current ? <span className="rounded bg-emerald-50 px-2 py-0.5 text-xs font-medium text-emerald-700">已选择</span> : <span className="rounded bg-slate-100 px-2 py-0.5 font-mono text-xs text-slate-800">{suggestion.score}</span>}</div>{suggestion.action === 'delete' && suggestion.delete_reason ? <p className="mt-1 text-xs text-red-700">删除原因：{suggestion.delete_reason}</p> : null}<div className="mt-1 text-xs text-slate-500">{suggestion.is_current ? '当前比较基准' : '最佳成员'}：{copyablePath(suggestion.matched_member_path, 'text-xs text-slate-600')}</div>{!suggestion.is_current ? <p className="mt-1 text-xs text-slate-500">一级 {suggestion.levels[0]?.score} · 二级 {suggestion.levels[1]?.score} · 参数名 {suggestion.levels[2]?.score}</p> : null}<div className="mt-3 grid grid-cols-2 gap-2">{suggestionMappingScopes.map((scope) => { const assignment = draft.assignments[selectedKey]; const applied = isSelected && assignment?.mapping_scope === scope; const canUseGlobalScope = scope !== 'global' || !sharedScopes.some((item) => item.type === 'persistent') || sharedScopes.some((item) => item.type === 'global'); return <Button key={scope} type="button" size="sm" variant={applied ? 'default' : suggestion.action === 'delete' ? 'destructive' : 'outline'} disabled={Boolean(applied) || !canUseGlobalScope} title={scope === 'global' && !canUseGlobalScope ? '持久标准组不能加入普通全局草稿' : (scope === 'major' || scope === 'category') && selectedCategoryScope ? `${selectedCategoryScope.major}${scope === 'category' ? ` / ${selectedCategoryScope.minor}` : ''}` : undefined} onClick={() => { if (!selected) return; if (scope === 'persistent' && recommendationScope?.type !== 'persistent' && !suggestion.is_draft && !window.confirm('这会把整个现有组提升为持久字段，确认继续？')) return; assignGroup(selectedKey, suggestion.group_id, suggestion.target_path, suggestion.action || 'map', suggestion.is_draft, scope); setMessage(`已加入${mappingScopeLabel(scope)}${suggestion.action === 'delete' ? '删除' : '映射'}草稿，提交审核后生效`) }}>{applied ? <><Check className="mr-2 h-4 w-4" />已加入{mappingScopeLabel(scope)}草稿</> : suggestion.action === 'delete' ? `${mappingScopeLabel(scope)}删除` : `加入${mappingScopeLabel(scope)}`}</Button> })}<Button type="button" size="sm" variant="outline" className="col-span-2" onClick={() => { setSourceDrawer(suggestion); setGroupSourceSearch(''); setDrawerError('') }}><FolderTree className="mr-2 h-4 w-4" />原路径 {memberCount} 种</Button></div></article>
  }

  if (reviewQuery.isLoading) return <main className="flex min-h-dvh items-center justify-center bg-slate-50"><Loader2 className="h-6 w-6 animate-spin text-blue-600" /></main>
  if (reviewQuery.error || !reviewQuery.data) return <main className="p-8"><p role="alert" className="text-red-700">无法读取映射审核：{String(reviewQuery.error)}</p></main>
  const review = reviewQuery.data
  const currentTaskCategories = Array.from(new Set([
    ...review.new_paths.flatMap((item) => item.occurrences.map((occurrence) => occurrence.category.trim())),
    ...(review.contexts || []).map((context) => (context.table_name || context.category || '').trim()),
  ].filter(Boolean)))
  const pathListTitle = currentTaskCategories.length
    ? `${currentTaskCategories.join('、')}原路径`
    : '原路径'
  const selectedPreReplaceRows = preReplaceRows.filter((row) => !draft.pre_replace?.excluded_source_paths.includes(row.source_path))
  const autoPreReplaceApplied = Boolean(selectedPreReplaceRows.length)
    && !selectedPreReplaceRows.some((row) => row.matched && row.action === 'delete')
    && selectedPreReplaceRows.every(preReplaceRowApplied)
  const matchedPreReplaceRows = selectedPreReplaceRows.filter((row) => row.matched && row.action === 'map')
  const matchedPreReplaceApplied = Boolean(matchedPreReplaceRows.length) && matchedPreReplaceRows.every(preReplaceRowApplied)

  return (
    <main className="min-h-dvh bg-slate-50 text-slate-950">
      <fieldset disabled={policyMutation.isPending || rebaseMutation.isPending || completeMutation.isPending || aiApplyMutation.isPending || aiSortPathsMutation.isPending} className="min-w-0">
      <header className="border-b bg-white">
        <div className="mx-auto flex max-w-[1600px] flex-wrap items-center justify-between gap-3 px-4 py-4 lg:px-6">
          <div className="flex items-center gap-3"><Button asChild variant="ghost" size="icon"><Link href={`/run/${taskId}`} aria-label="返回任务"><ArrowLeft className="h-4 w-4" /></Link></Button><div><h1 className="text-xl font-bold">任务字段映射审核</h1><p className="text-sm text-slate-500">{review.phase === 'extract_premerge' ? '合并前统一原路径' : '写入飞书前统一原路径'} · 基于 V{review.base_version}</p></div></div>
          <div className="flex flex-wrap items-center gap-2"><Button asChild variant="outline"><Link href="/field-mappings"><FolderTree className="mr-2 h-4 w-4" />标准组浏览</Link></Button><Button variant="outline" onClick={() => downloadGlobalMappings()}><Download className="mr-2 h-4 w-4" />下载全局 V5</Button><Button asChild variant="outline"><label className="cursor-pointer"><Upload className="mr-2 h-4 w-4" />上传并预览<input type="file" accept=".xlsx" className="sr-only" disabled={importMutation.isPending || review.status === 'completed'} onChange={(event) => { const file = event.target.files?.[0]; if (file) importMutation.mutate(file); event.currentTarget.value = '' }} /></label></Button><Button variant="outline" onClick={() => setRebaseConfirmOpen(true)} disabled={rebaseMutation.isPending || saveMutation.isPending || completeMutation.isPending || review.status === 'completed'}><RefreshCw className={cn('mr-2 h-4 w-4', rebaseMutation.isPending && 'animate-spin')} />重新基线化</Button><Button variant="outline" onClick={() => setMappingRerunOpen(true)} disabled={draftDirty || review.status === 'completed'} title={draftDirty ? '请先保存当前映射草稿，再重跑 SKU' : '输入 SKU 后手动选择参数图并重跑'}><RefreshCw className="mr-2 h-4 w-4" />手动选图重跑 SKU</Button><Button variant="outline" onClick={() => saveMutation.mutate()} disabled={rebaseMutation.isPending || completeMutation.isPending || saveMutation.isPending || review.status === 'completed'}><Save className="mr-2 h-4 w-4" />保存草稿</Button><Button onClick={() => completeMutation.mutate()} disabled={checkingCollisions || collisionQuery.isError || actualCollisions.length > 0 || targetConflicts.length > 0 || scopedDraftConflicts.length > 0 || rebaseMutation.isPending || saveMutation.isPending || completeMutation.isPending || assignedCount < review.new_paths.length || unconfirmedFields.length > 0 || fieldRequirements.some((item) => item.status === 'blocked')}><Check className="mr-2 h-4 w-4" />{review.status === 'completed' ? '继续任务' : '确认映射与字段方案'}</Button></div>
        </div>
      </header>

      <div className="mx-auto max-w-[1600px] space-y-4 px-4 pt-4 lg:px-6">
        {unconfirmedFields.length>0?<div role="alert" className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-amber-300 bg-amber-50 p-3 text-sm text-amber-950"><span>还有{unconfirmedFields.length}个缺失字段未选择处理方式，暂不能提交审核。</span><Button type="button" size="sm" variant="outline" onClick={showFieldPlan}>查看缺失字段</Button></div>:null}
        {taskNavigationQuery.data?.task_type === 'sku_field_review' && review.phase === 'extract_premerge' && <Card>
          <CardHeader className="p-4"><CardTitle className="text-base">会议 Excel 审核</CardTitle><CardDescription>导出参数原图和字段清单，会议填写后导入；AI拆值、排序，统一保存小类。</CardDescription></CardHeader>
          <CardContent className="px-4 pb-4"><Button asChild variant="outline"><Link href={`/run/${taskId}/meeting-review`}>进入会议审核</Link></Button></CardContent>
        </Card>}
        <Card>
          <CardHeader className="p-4">
            <div className="flex flex-wrap items-start justify-between gap-3">
              <div>
                <CardTitle className="flex items-center gap-2 text-base"><Wand2 className="h-4 w-4 text-violet-600" />AI 映射建议</CardTitle>
                <CardDescription>AI 查询只读证据并提出建议；勾选后仅填入本任务审核草稿。正式规则须另行确认提交。</CardDescription>
              </div>
              <div className="flex flex-wrap gap-2">
                <Button type="button" variant="outline" size="sm" onClick={() => void aiQuery.refetch()} disabled={aiQuery.isFetching || aiGenerateMutation.isPending}>
                  <RefreshCw className={cn('mr-2 h-4 w-4', aiQuery.isFetching && 'animate-spin')} />刷新建议
                </Button>
                <Button type="button" size="sm" onClick={() => aiGenerateMutation.mutate()} disabled={draftDirty || saveMutation.isPending || aiGenerateMutation.isPending || aiApplyMutation.isPending || review.status === 'completed'}>
                  {aiGenerateMutation.isPending ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <Wand2 className="mr-2 h-4 w-4" />}
                  {aiGenerateMutation.isPending ? '正在生成建议…' : aiSheet?.status === 'missing' ? '生成 AI 建议' : '重新生成 AI 建议'}
                </Button>
              </div>
            </div>
          </CardHeader>
          <CardContent className="space-y-3 p-4 pt-0">
            {draftDirty ? <p role="status" className="rounded-md bg-amber-50 p-2 text-sm text-amber-800">当前有未保存的人工修改。请先保存草稿，再生成或应用 AI 建议。</p> : null}
            {aiQuery.isLoading ? <p role="status" className="text-sm text-slate-500">正在读取已有建议…</p> : null}
            {aiQuery.isError ? <p role="alert" className="text-sm text-red-700">建议读取失败：{rebaseErrorMessage(aiQuery.error)}</p> : null}
            {aiSheet?.status === 'stale' ? <p role="alert" className="rounded-md bg-amber-50 p-2 text-sm text-amber-800">建议对应的映射版本或草稿已变化，请重新生成。</p> : null}
            {aiSheet?.status === 'missing' ? <p className="text-sm text-slate-500">尚无 AI 建议。点击“生成 AI 建议”后可逐条核对。</p> : null}
            {aiSheet?.status === 'applied' ? <p role="status" className="text-sm text-green-700">所选建议已保存到草稿。可在下方修改例外；其余待审核字段可重新生成建议。</p> : null}
            {aiSheet?.considered_path_count !== undefined ? <p className="text-xs text-slate-500">本次查看 {aiSheet.considered_path_count} 条待审核字段；{aiSheet.skipped_path_count || 0} 条未形成可用建议，继续人工审核。{aiSheet.rejected_item_count ? ` ${aiSheet.rejected_item_count} 条输出未通过校验。` : ''}</p> : null}
            {aiReady && !aiSheet?.items.length ? <p className="text-sm text-slate-500">本次没有可用建议，请继续人工审核。</p> : null}
            {aiReady && Boolean(aiSheet?.items.length) ? <>
              <div className="flex flex-wrap items-center justify-between gap-2 border-b pb-2 text-sm">
                <label className="flex items-center gap-2 font-medium"><input type="checkbox" aria-label="全选 AI 建议" checked={selectedAiKeys.length === aiSheet!.items.length} onChange={(event) => setSelectedAiKeys(event.target.checked ? aiSheet!.items.map((item) => item.assignment_key) : [])} />全选建议（{selectedAiKeys.length}/{aiSheet!.items.length}）</label>
                <Button type="button" size="sm" onClick={() => aiApplyMutation.mutate(aiSheet!)} disabled={draftDirty || saveMutation.isPending || !selectedAiKeys.length || aiApplyMutation.isPending || aiGenerateMutation.isPending || review.status === 'completed'}>
                  {aiApplyMutation.isPending ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <Check className="mr-2 h-4 w-4" />}填入所选草稿
                </Button>
              </div>
              <div className="max-h-[440px] space-y-2 overflow-y-auto pr-1">
                {aiSheet!.items.map((item) => <article key={item.assignment_key} className="flex items-start gap-3 rounded-lg border bg-white p-3">
                  <input type="checkbox" className="mt-1 h-4 w-4 shrink-0" aria-label={`选择 AI 建议 ${item.source_path}`} checked={selectedAiKeys.includes(item.assignment_key)} onChange={(event) => setSelectedAiKeys((current) => event.target.checked ? [...current, item.assignment_key] : current.filter((key) => key !== item.assignment_key))} />
                  <div className="min-w-0 flex-1 space-y-1">
                    <div className="flex flex-wrap items-center gap-2"><button type="button" className="break-all text-left text-sm font-medium text-blue-700 hover:underline" onClick={() => { setSelectedPath(item.assignment_key); setPathSearch('') }}>{item.source_path}</button><span className="rounded bg-violet-50 px-2 py-0.5 text-xs text-violet-700">{mappingScopeLabel(item.scope)}{item.action === 'delete' ? '删除' : item.action === 'discard' ? '舍弃' : '映射'}</span>{item.category_scope ? <span className="text-xs text-slate-500">{item.category_scope.major}{item.category_scope.minor ? ` / ${item.category_scope.minor}` : ''}</span> : null}</div>
                    <p className="break-all text-sm text-slate-900">→ {item.action === 'discard' ? '本任务舍弃' : item.target_path || item.new_target_path || '未指定目标'}</p>
                    <p className="text-xs leading-5 text-slate-600">理由：{item.reason}</p>
                    <div className="flex flex-wrap items-center gap-1 text-xs text-slate-500"><span>证据引用：</span>{item.evidence_refs.length ? item.evidence_refs.map(renderAiEvidenceRef) : '无'}</div>
                  </div>
                </article>)}
              </div>
              <p className="text-xs text-slate-500">填入后可在下方逐条修改例外；本操作不会确认映射，也不会写入飞书。</p>
            </> : null}
          </CardContent>
        </Card>
        <div className="space-y-2 rounded-lg border bg-white p-4 text-sm" aria-busy={policyMutation.isPending}>
          <div className="flex flex-wrap gap-4">
            <label className="flex items-center gap-2"><input type="checkbox" checked={draft.inherit_global_mapping ?? false} disabled={policyMutation.isPending || saveMutation.isPending || rebaseMutation.isPending || completeMutation.isPending || review.status === 'completed'} onChange={(event) => policyMutation.mutate({ ...draft, inherit_global_mapping: event.target.checked })} />继承普通全局</label>
            <label className="flex items-center gap-2"><input type="checkbox" checked={draft.inherit_persistent_mapping ?? true} disabled={policyMutation.isPending || saveMutation.isPending || rebaseMutation.isPending || completeMutation.isPending || review.status === 'completed'} onChange={(event) => policyMutation.mutate({ ...draft, inherit_persistent_mapping: event.target.checked })} />继承持久字段</label>
            <label className="flex items-center gap-2"><input type="checkbox" checked={draft.apply_major_rules ?? true} disabled={policyMutation.isPending || saveMutation.isPending || rebaseMutation.isPending || completeMutation.isPending || review.status === 'completed'} onChange={(event) => policyMutation.mutate({ ...draft, apply_major_rules: event.target.checked })} />应用大类规则</label>
            <label className="flex items-center gap-2"><input type="checkbox" checked={draft.apply_category_rules ?? true} disabled={policyMutation.isPending || saveMutation.isPending || rebaseMutation.isPending || completeMutation.isPending || review.status === 'completed'} onChange={(event) => policyMutation.mutate({ ...draft, apply_category_rules: event.target.checked })} />应用小类规则</label>
            <label className="flex items-center gap-2"><input type="checkbox" checked={draft.apply_group_rules ?? false} disabled={policyMutation.isPending || saveMutation.isPending || rebaseMutation.isPending || completeMutation.isPending || review.status === 'completed'} onChange={(event) => policyMutation.mutate({ ...draft, apply_group_rules: event.target.checked })} />应用分组规则</label>
          </div>
          <Button type="button" size="sm" variant="outline" disabled={saveDefaultsMutation.isPending || policyMutation.isPending || saveMutation.isPending || rebaseMutation.isPending} onClick={() => saveDefaultsMutation.mutate()}>{saveDefaultsMutation.isPending ? '正在保存默认…' : '保存为全站默认'}</Button>
          <p className="text-xs text-slate-500">五项开关互相独立；任务人工选择始终优先。小类明确决定优先于分组，分组优先于大类；组内冲突须人工核对。{policyMutation.isPending ? '正在重新计算…' : ''}</p>
          {review.group_orders?.filter(item => item.sources.length > 0).map(item => <p key={`${item.major}/${item.minor}`} className={item.conflict ? 'text-sm text-amber-800' : 'text-xs text-slate-600'}>{item.major} / {item.minor}：{item.conflict ? '组内字段顺序不一致，请在排序审核中人工调整' : '组内一致字段顺序将带入排序审核'}（来源：{item.sources.map(source => source.minor).join('、')}）</p>)}
        </div>
        <Card>
          <CardHeader className="p-4">
            <CardTitle className="text-base">按 SKU 原路径快速建草稿</CardTitle>
            <CardDescription>选择一个 SKU，勾选其待处理原路径，直接以原路径作为统一目标；加入后仍在下方原路径审核区逐条核对。</CardDescription>
          </CardHeader>
          <CardContent className="space-y-4 p-4 pt-0">
            <div className="grid gap-4 md:grid-cols-2">
              <SearchCombobox label="选择 SKU" value={selectedPreReplaceSkuLabel} query={preReplaceSkuSearch} options={visiblePreReplaceSkuOptions} placeholder="搜索 SKU" onQueryChange={setPreReplaceSkuSearch} onSelect={selectSku} />
              <label className="space-y-2 text-sm font-medium">映射草稿写入范围<select aria-label="普通映射草稿写入范围" className="flex min-h-11 w-full rounded-md border bg-white px-3 text-sm font-normal" value={preReplaceMappingScope} onChange={(event) => setPreReplaceMappingScope(event.target.value as MappingScope | '')}><option value="">请先选择 SKU 或写入范围</option><option value="persistent">持久映射草稿</option><option value="global">全局映射草稿</option><option value="major">来源大类映射草稿</option><option value="category">来源小类映射草稿</option></select><span className="block text-xs font-normal text-slate-500">选定 SKU 后默认写入该 SKU 的来源小类；此范围用于快捷加入和预替换。标准组建议、自建相似组可单独选范围。</span></label>
            </div>
            {selectedSku && skuSelectionConfirmed ? <>
              <p className="text-xs text-slate-600">SKU {selectedSku} 有 {skuPaths.length} 条待审核原路径，其中 {selectableSkuPaths.length} 条尚未处理。同名路径加入草稿后会按现有规则作用于任务内所有 SKU。</p>
              <div className="flex flex-wrap items-center gap-2"><Input aria-label="搜索此 SKU 原路径" value={skuPathSearch} onChange={(event) => setSkuPathSearch(event.target.value)} placeholder="搜索此 SKU 原路径" className="min-w-[220px] flex-1" /><Button type="button" size="sm" variant="outline" disabled={!visibleSelectableSkuPaths.length} onClick={() => setSelectedSkuPathKeys((current) => Array.from(new Set([...current, ...visibleSelectableSkuPaths.map(reviewItemKey)])))}>全选当前筛选未处理</Button><Button type="button" size="sm" variant="ghost" disabled={!selectedSkuPathKeys.length} onClick={() => setSelectedSkuPathKeys([])}>清空选择</Button></div>
              <div className="max-h-72 space-y-1 overflow-y-auto rounded-lg border p-2">{visibleSkuPaths.map((item) => { const key = reviewItemKey(item); const processed = isPathProcessed(item, draft); return <label key={key} className={cn('flex min-h-10 items-center gap-3 rounded px-2 py-1 text-sm', processed ? 'text-slate-400' : 'cursor-pointer hover:bg-blue-50')}><input type="checkbox" aria-label={`选择原路径 ${item.source_path}`} disabled={processed} checked={selectedSkuPathKeys.includes(key) && !processed} onChange={(event) => setSelectedSkuPathKeys((current) => event.target.checked ? [...current, key] : current.filter((value) => value !== key))} /><span className="min-w-0 flex-1 break-all">{item.source_path}</span>{processed ? <span className="shrink-0 text-xs">已处理</span> : null}</label> })}{!visibleSkuPaths.length ? <p className="p-3 text-sm text-slate-500">此 SKU 没有匹配的待审核原路径。</p> : null}</div>
              <div className="flex flex-wrap items-center gap-3"><Button type="button" onClick={addSelectedSkuPaths} disabled={!selectedSkuPaths.length || !preReplaceMappingScope}>将所选 {selectedSkuPaths.length} 条加入映射草稿</Button><p className="text-xs text-slate-500">目标路径无需手填；已处理的路径可在下方逐条修改。</p></div>
            </> : <p className="rounded-lg border border-dashed p-4 text-sm text-slate-500">请从搜索结果中选定一个 SKU，再勾选它的原路径。</p>}
          </CardContent>
        </Card>
        <Card>
          <CardHeader className="p-4">
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div><CardTitle className="flex items-center gap-2 text-base"><Wand2 className="h-4 w-4 text-blue-600" />预替换</CardTitle><CardDescription>当前任务仅保留一条规则；支持层级替换和完整路径正则，预览后再加入所选范围的映射草稿</CardDescription></div>
              {draft.pre_replace ? <Button type="button" variant="ghost" size="sm" onClick={() => { setDraft((current) => ({ ...current, pre_replace: null })); setPreReplaceRows([]) }}><X className="mr-2 h-4 w-4" />清除规则</Button> : <Button type="button" variant="outline" size="sm" onClick={() => updatePreReplace(defaultPreReplaceRule())}><Plus className="mr-2 h-4 w-4" />设置规则</Button>}
            </div>
          </CardHeader>
          {draft.pre_replace ? <CardContent className="space-y-4 p-4 pt-0">
            <p className="text-xs text-slate-500">预览字段来源：{selectedPreReplaceSkuLabel}。可在上方搜索并更换 SKU；该选择只筛选预览中的原字段。</p>
            <label className="block max-w-xs space-y-1 text-sm font-medium">作用范围<Select value={draft.pre_replace.processing_scope || 'pending'} onValueChange={(value) => updatePreReplace({ processing_scope: value as NonNullable<PreReplaceRule['processing_scope']> })}><SelectTrigger aria-label="预替换作用范围"><SelectValue /></SelectTrigger><SelectContent><SelectItem value="pending">未处理</SelectItem><SelectItem value="processed">已处理</SelectItem><SelectItem value="all">全部</SelectItem></SelectContent></Select></label>
            <div className="grid gap-3 md:grid-cols-[180px_minmax(0,1fr)_auto_minmax(0,1fr)] md:items-end">
              <label className="space-y-1 text-sm font-medium">替换范围<Select value={draft.pre_replace.mode} onValueChange={(value) => updatePreReplace({ mode: value as PreReplaceRule['mode'] })}><SelectTrigger aria-label="预替换范围"><SelectValue /></SelectTrigger><SelectContent><SelectItem value="level1">仅一级</SelectItem><SelectItem value="level1_level2">一级 + 二级</SelectItem><SelectItem value="level2">仅二级（跨一级）</SelectItem><SelectItem value="level3">仅参数名称（三级）</SelectItem><SelectItem value="regex">完整路径正则</SelectItem></SelectContent></Select></label>
              {draft.pre_replace.mode === 'level3' ? <><label className="space-y-1 text-sm font-medium">来源参数名称<Input aria-label="预替换来源参数名称" placeholder="留空匹配全部参数名称" value={draft.pre_replace.source_parameter_name || ''} onChange={event=>updatePreReplace({source_parameter_name:event.target.value,target_choices:{}})} /></label><ArrowRight className="mb-3 hidden h-5 w-5 text-slate-400 md:block" /><label className="space-y-1 text-sm font-medium">匹配的目标参数名称<Input aria-label="预替换目标参数名称" placeholder="留空沿用原参数名称" value={draft.pre_replace.target_parameter_name || ''} onChange={event=>updatePreReplace({target_parameter_name:event.target.value,target_choices:{}})} /></label></> : draft.pre_replace.mode === 'regex' ? <><label className="space-y-1 text-sm font-medium">匹配原路径<Input className="font-mono" placeholder={'^产品规格信息\\.(?:射频连接器参数--)?(?P<组合>[^.]+)\\.(?P<字段>[^.]+)$'} value={draft.pre_replace.source_pattern || ''} onChange={(event) => updatePreReplace({ source_pattern: event.target.value })} /></label><ArrowRight className="mb-3 hidden h-5 w-5 text-slate-400 md:block" /><label className="space-y-1 text-sm font-medium">替换为<Input className="font-mono" placeholder={'技术参数.射频连接器参数--\\g<组合>.\\g<字段>'} value={draft.pre_replace.replacement_template || ''} onChange={(event) => updatePreReplace({ replacement_template: event.target.value })} /></label></> : <>
              <div className="grid gap-2 sm:grid-cols-2">
                {draft.pre_replace.mode !== 'level2' ? <label className="space-y-1 text-sm font-medium">来源一级<Input list="pre-replace-source-level1" placeholder="留空匹配全部一级" value={draft.pre_replace.source_level1} onChange={(event) => updatePreReplace({ source_level1: event.target.value })} /></label> : null}
                {draft.pre_replace.mode !== 'level1' ? <label className="space-y-1 text-sm font-medium">来源二级<Input list="pre-replace-source-level2" placeholder="留空匹配全部二级" value={draft.pre_replace.source_level2} onChange={(event) => updatePreReplace({ source_level2: event.target.value })} /></label> : null}
              </div>
              <ArrowRight className="mb-3 hidden h-5 w-5 text-slate-400 md:block" />
              <div className="grid gap-2 sm:grid-cols-2">
                {draft.pre_replace.mode !== 'level2' ? <label className="space-y-1 text-sm font-medium">目标一级<Input list="pre-replace-target-level1" value={draft.pre_replace.target_level1} onChange={(event) => updatePreReplace({ target_level1: event.target.value })} /></label> : null}
                {draft.pre_replace.mode !== 'level1' ? <label className="space-y-1 text-sm font-medium">目标二级<Input list="pre-replace-target-level2" value={draft.pre_replace.target_level2} onChange={(event) => updatePreReplace({ target_level2: event.target.value })} /></label> : null}
              </div></>}
            </div>
            {draft.pre_replace.mode === 'regex' ? <p className="text-xs text-slate-500">对完整三级原路径匹配；用 (?P&lt;名称&gt;...) 捕获变量，在替换模板中用 \g&lt;名称&gt; 引用。仅预览命中的路径，替换结果必须是完整三级路径。</p> : null}
            {draft.pre_replace.mode === 'level3' ? <p className="text-xs text-slate-500">只按三级名称匹配所选范围中的目标，命中后采用完整路径；优先同二级，仍有多个候选时人工选择后重新预览。不会自动猜选。</p> : null}
            <div className="rounded-lg border bg-slate-50 p-4">
              <div className="space-y-1">
                <SearchCombobox label="目标标准路径范围" value={selectedStandardScope.label} query={standardScopeSearch} options={visibleStandardScopeOptions} placeholder="搜索全局、大类或小类" loading={preReplaceCategories.isLoading} error={preReplaceCategories.isError} onQueryChange={setStandardScopeSearch} onSelect={(label) => { const option = standardScopeOptions.find((item) => item.label === label); if (option) { setStandardScopeSearch(label); updatePreReplace({ standard_scope: option.scope, standard_category_scope: option.category }) } }} />
                <p className="text-xs text-slate-500">只在所选范围内查找目标。飞书字段仅重跑可选，可覆盖本次继承映射；加入草稿并确认审核后生效，此处不创建字段或写值。</p>
              </div>
            </div>
            <div className="flex flex-wrap items-center gap-3"><Button type="button" onClick={() => preReplaceMutation.mutate()} disabled={preReplaceMutation.isPending || preReplaceSkuSearch !== selectedPreReplaceSkuLabel || standardScopeSearch !== selectedStandardScope.label}><Search className="mr-2 h-4 w-4" />预览命中</Button><p className="text-xs text-slate-500">先从搜索结果选定 SKU 和目标范围，再预览原路径与标准字段的命中情况。</p></div>
            <datalist id="pre-replace-source-level1">{review.pre_replace_options?.source_level1.map((value) => <option key={value} value={value} />)}</datalist><datalist id="pre-replace-source-level2">{review.pre_replace_options?.source_level2.map((value) => <option key={value} value={value} />)}</datalist><datalist id="pre-replace-target-level1">{review.pre_replace_options?.target_level1.map((value) => <option key={value} value={value} />)}</datalist><datalist id="pre-replace-target-level2">{review.pre_replace_options?.target_level2.map((value) => <option key={value} value={value} />)}</datalist>
            {preReplaceRows.length ? <div className="space-y-3">
              {preReplaceRows.filter(row=>row.requires_choice).map(row=><div key={row.assignment_key||row.source_path} className="rounded border border-amber-200 bg-amber-50 p-3 text-sm"><p>{row.effective_source_path}：请选择完整路径，再点击“预览命中”</p><select aria-label={`选择 ${row.effective_source_path} 的完整目标路径`} className="mt-2 w-full rounded border p-2" value={draft.pre_replace?.target_choices?.[row.assignment_key||row.source_path]||''} onChange={event=>{const target=event.target.value;setDraft(current=>({...current,pre_replace:{...current.pre_replace!,target_choices:{...current.pre_replace?.target_choices,[row.assignment_key||row.source_path]:target}}}))}}><option value="">待人工选择</option>{row.candidates?.map(path=><option key={path} value={path}>{path}</option>)}</select></div>)}
              <div className="flex flex-wrap items-center justify-between gap-2"><p className="text-sm text-slate-600">原路径 → 替换后路径 → 命中标准字段；操作只写入所选范围的映射草稿，确认审核后生效</p><div className="flex flex-wrap gap-2"><Button type="button" size="sm" onClick={() => applyPreReplaceRows('auto')} disabled={!preReplaceMappingScope || autoPreReplaceApplied}>{autoPreReplaceApplied ? <><Check className="mr-2 h-4 w-4" />已全部加入映射草稿</> : draft.pre_replace?.standard_scope === 'feishu' ? '一键映射已选飞书字段' : '一键自建 + 映射已选'}</Button><Button type="button" size="sm" variant="outline" onClick={() => applyPreReplaceRows('map')} disabled={!preReplaceMappingScope || matchedPreReplaceApplied}>{matchedPreReplaceApplied ? <><Check className="mr-2 h-4 w-4" />命中项已加入草稿</> : '一键映射已选命中'}</Button><Button type="button" size="sm" variant="destructive" onClick={() => applyPreReplaceRows('delete')} disabled={!preReplaceMappingScope}><Trash2 className="mr-2 h-4 w-4" />一键删除已选</Button></div></div>
              <div className="max-h-[360px] space-y-2 overflow-y-auto pr-1">{preReplaceRows.map((row) => { const excluded = draft.pre_replace?.excluded_source_paths.includes(row.source_path) || false; const key = row.assignment_key || row.source_path; const assignment = draft.assignments[key]; const item = reviewPaths.find((candidate) => reviewItemKey(candidate) === key); const scopes = item?.available_category_scopes || []; const scopeOptions = preReplaceMappingScope === 'major' ? Array.from(new Map(scopes.map((scope) => [scope.major, { major: scope.major, minor: '' }])).values()) : scopes; const applied = preReplaceRowApplied(row); return <article key={key} className={cn('grid gap-3 rounded-lg border p-3 lg:grid-cols-[32px_minmax(0,1fr)_auto_minmax(0,1fr)_auto_minmax(0,1fr)_auto] lg:items-center', excluded && 'bg-slate-50 opacity-65')}><input type="checkbox" checked={!excluded} onChange={() => togglePreReplaceExclusion(row.source_path)} aria-label={`选择 ${row.source_path} 参与批量操作`} className="h-4 w-4" />{copyablePath(row.effective_source_path, 'text-xs')}<ArrowRight className="hidden h-4 w-4 text-slate-400 lg:block" />{copyablePath(row.preview_path, 'text-xs font-medium text-blue-800')}<ArrowRight className="hidden h-4 w-4 text-slate-400 lg:block" /><div className="text-xs">{row.matched ? <><div className="flex flex-wrap items-center gap-1.5"><span className={cn('rounded px-2 py-0.5 text-xs font-semibold', row.group_source === 'draft' ? 'bg-blue-50 text-blue-800' : 'bg-emerald-50 text-emerald-800')}>{row.group_source === 'feishu' ? '命中飞书字段' : row.group_source === 'draft' ? (row.group_id.startsWith('minor-suggestion:') ? '命中小类组' : row.group_id.startsWith('major-suggestion:') ? '命中大类组' : '命中任务已选组') : '命中全局组'}</span>{copyablePath(row.target_path, cn('font-medium', row.action === 'delete' ? 'text-red-700' : 'text-emerald-700'))}</div><div className="mt-1 text-slate-500">命中{row.match_kind === 'target' ? '统一目标' : <>成员 {copyablePath(row.matched_member_path, 'text-xs')}</>}</div></> : <p className="text-amber-700">未命中：{row.reason}</p>}</div><div className="flex flex-wrap gap-1">{(preReplaceMappingScope === 'major' || preReplaceMappingScope === 'category') && scopeOptions.length > 1 ? <select aria-label={`选择 ${row.effective_source_path} 的${mappingScopeLabel(preReplaceMappingScope)}`} className="rounded border p-1 text-xs" value={categoryScopeSelections[key] || ''} onChange={(event) => setCategoryScopeSelections((current) => ({ ...current, [key]: event.target.value }))}><option value="">选择{mappingScopeLabel(preReplaceMappingScope)}</option>{scopeOptions.map((scope) => <option key={categoryScopeKey(scope)} value={categoryScopeKey(scope)}>{preReplaceMappingScope === 'major' ? scope.major : `${scope.major} / ${scope.minor}`}</option>)}</select> : null}{applied ? <span role="status" className="w-full text-xs font-medium text-emerald-700"><Check className="mr-1 inline h-3 w-3" />已加入{assignment?.mapping_scope ? mappingScopeLabel(assignment.mapping_scope) : ''}{assignment?.action === 'delete' ? '删除' : '映射'}草稿</span> : null}{row.matched ? <Button type="button" size="sm" variant="outline" disabled={!preReplaceMappingScope || applied} onClick={() => applyPreReplaceRow(row, 'matched')}>{applied ? '已加入映射草稿' : row.action === 'delete' ? '采用删除组' : '映射'}</Button> : <Button type="button" size="sm" variant="outline" disabled={!preReplaceMappingScope || applied || row.requires_choice || draft.pre_replace?.standard_scope === 'feishu'} onClick={() => applyPreReplaceRow(row, 'new')}>{applied ? '已建组并加入草稿' : row.requires_choice ? '待选择完整路径' : draft.pre_replace?.standard_scope === 'feishu' ? '未命中飞书字段' : '建组并映射'}</Button>}<Button type="button" size="sm" variant="ghost" onClick={() => setSelectedPath(key)}>更多组</Button><Button type="button" size="sm" variant="ghost" className="text-red-700" onClick={() => applyPreReplaceRow(row, 'delete')} disabled={!preReplaceMappingScope}>删除</Button></div></article> })}</div>
            </div> : null}
          </CardContent> : null}
        </Card>
      </div>

      <div className="mx-auto grid max-w-[1600px] gap-4 p-4 lg:grid-cols-[320px_minmax(0,1fr)_380px] lg:p-6">
          <Card className="h-fit lg:sticky lg:top-4">
            <CardHeader className="p-4">
              <CardTitle className="text-base">{pathListTitle}</CardTitle>
              <CardDescription>{assignedCount}/{review.new_paths.length} 已处理；{pathSort === 'major' ? '按大类名称排序' : review.ai_path_order_status === 'ready' ? '按 AI 建议排列，相似字段尽量相邻' : review.ai_path_order_status === 'stale' ? '审核清单已变化，可重新 AI 排列' : '按基准 SKU 字段出现顺序'}</CardDescription>
              {collisionSources.size > 0 ? <p className="text-xs text-amber-800">冲突来源保留在“待处理”，不会自动加入映射草稿；选择原路径可查看提示。</p> : null}
            </CardHeader>
            <CardContent className="space-y-3 p-4 pt-0">
              <div role="group" aria-label="原路径处理状态筛选" className="grid grid-cols-3 gap-1">
                {([['all', '全部', reviewPaths.length], ['pending', '待处理', reviewPaths.length - assignedCount], ['processed', '已处理', assignedCount]] as const).map(([value, label, count]) => <Button key={value} type="button" size="sm" variant={pathStatus === value ? 'default' : 'outline'} aria-pressed={pathStatus === value} className="min-w-0 px-1 text-xs" onClick={() => setPathStatus(value)}>{label} {count}</Button>)}
              </div>
              <Select value={pathSort} onValueChange={(value) => setPathSort(value as 'source' | 'major')}><SelectTrigger aria-label="原路径排序"><SelectValue /></SelectTrigger><SelectContent><SelectItem value="source">{review.ai_path_order_strategy ? 'AI 字段顺序' : '基准字段顺序'}</SelectItem><SelectItem value="major">大类顺序</SelectItem></SelectContent></Select>
              {taskNavigationQuery.data?.task_type === 'sku_field_review' && review.new_paths.length > 0 && <Button type="button" variant="outline" size="sm" disabled={draftDirty || aiSortPathsMutation.isPending || saveMutation.isPending || rebaseMutation.isPending || review.status === 'completed'} onClick={() => aiSortPathsMutation.mutate()}>{aiSortPathsMutation.isPending ? <Loader2 className="mr-2 h-4 w-4 animate-spin" /> : <Wand2 className="mr-2 h-4 w-4" />}重新 AI 排列原字段</Button>}
              <div className="relative"><Search className="pointer-events-none absolute left-3 top-3 h-4 w-4 text-slate-400" /><Input aria-label="搜索原路径" value={pathSearch} onChange={(event) => setPathSearch(event.target.value)} className="pl-9" placeholder="搜索原路径" /></div>
              <div className="max-h-[62vh] space-y-2 overflow-y-auto pr-1">
                {visiblePaths.map((item) => { const itemKey = reviewItemKey(item); const assignment = draft.assignments[itemKey]; const correction = draft.path_corrections[item.source_path]; const assignmentScope = assignment?.mapping_scope || 'global'; const status = assignment?.action === 'inherit' ? item.inherited_scope === 'persistent' ? '继承持久字段' : item.inherited_scope === 'global' ? '继承普通全局' : '沿用原字段' : assignment?.action === 'discard' ? '本任务舍弃' : assignment?.action === 'delete' ? `${mappingScopeLabel(assignmentScope)}删除` : assignment ? `${mappingScopeLabel(assignmentScope)}映射` : correction ? '已纠正·待处理' : '待处理'; const categories = Array.from(new Set(item.occurrences.map((occurrence) => occurrence.category).filter(Boolean))); return <article key={itemKey} className={cn('rounded-lg border p-3 transition-colors', selectedPath === itemKey ? 'border-blue-300 bg-blue-50' : 'bg-white hover:bg-slate-50')}><button type="button" onClick={() => setSelectedPath(itemKey)} className="w-full text-left"><div className="flex items-start gap-2"><span className="mt-0.5 min-w-6 rounded bg-slate-100 px-1.5 py-0.5 text-center font-mono text-xs text-slate-500">{reviewPaths.indexOf(item) + 1}</span><div className="min-w-0 flex-1"><p className={cn('break-all text-sm font-medium', correction && 'text-slate-500 line-through')}>{item.source_path}</p>{item.category_scope ? <p className="mt-1 text-xs font-medium text-violet-700">{item.category_scope.major} / {item.category_scope.minor}</p> : null}{correction ? <p className="mt-1 break-all text-xs font-medium text-blue-700">→ {correction}</p> : null}</div></div>{categories.length ? <p className="mt-1 pl-8 text-xs text-slate-600">品类：{categories.join('、')}</p> : null}<div className="mt-2 flex items-center justify-between pl-8 text-xs text-slate-500"><span>{item.occurrences.length} 次出现</span><span className={assignment ? (assignment.action === 'delete' ? 'text-red-700' : 'text-emerald-700') : correction ? 'text-blue-700' : 'text-amber-700'}>{status}</span></div></button><div className="mt-2 flex flex-wrap justify-end gap-1 border-t pt-2"><Button type="button" size="sm" variant="ghost" className="h-7 px-2 text-xs" onClick={() => void copyPath(item.source_path)}><Copy className="mr-1 h-3 w-3" />复制原路径</Button>{correction ? <Button type="button" size="sm" variant="ghost" className="h-7 px-2 text-xs text-blue-700" onClick={() => void copyPath(correction)}><Copy className="mr-1 h-3 w-3" />复制纠正路径</Button> : null}{(assignment?.action === 'map' || assignment?.action === 'delete') ? <Button type="button" size="sm" variant="ghost" className="h-7 px-2 text-xs text-red-700" aria-label={`取消${mappingScopeLabel(assignmentScope)}${assignment.action === 'delete' ? '删除' : '映射'}草稿 ${item.source_path}`} onClick={() => cancelAssignment(item)}><Undo2 className="mr-1 h-3 w-3" />取消{mappingScopeLabel(assignmentScope)}{assignment.action === 'delete' ? '删除' : '映射'}草稿</Button> : null}</div></article> })}
                {!review.new_paths.length ? <p className="rounded-lg border border-dashed p-4 text-sm text-slate-500">没有新路径；请处理右侧优先级冲突或缺失字段。</p> : null}
                {review.new_paths.length && !visiblePaths.length ? <p className="rounded-lg border border-dashed p-4 text-sm text-slate-500">{pathSearch ? '没有匹配的原路径，请缩短搜索词或检查完整路径。' : pathStatus === 'pending' ? '没有待处理原路径。' : pathStatus === 'processed' ? '还没有已处理原路径。' : '没有原路径。'}</p> : null}
              </div>
            </CardContent>
          </Card>

        <section id="mapping-source-review" className="space-y-4 scroll-mt-4">
          <Card>
            <CardHeader className="p-4">
              <CardTitle className="flex items-center gap-2 text-base"><Search className="h-4 w-4" />标准组建议{focusedSuggestionQuery.isFetching ? <Loader2 className="h-3.5 w-3.5 animate-spin text-blue-600" aria-label="正在更新当前建议" /> : null}</CardTitle>
              <CardDescription>{focusedSuggestionQuery.data?.mode === 'draft_group' ? `当前路径已有待提交选择；采用建议只修改当前路径${focusedSuggestionQuery.data.affected_source_paths.length > 1 ? `，其余 ${focusedSuggestionQuery.data.affected_source_paths.length - 1} 条同目标路径保持原选择` : ''}` : '大类、小类与全局标准组使用相同算法评分；同层级同目标只占一个推荐位'}</CardDescription>
            </CardHeader>
            <CardContent className="space-y-3 p-4 pt-0">
              {selected ? <>
                {collisionSources.has(selected.source_path.toLocaleLowerCase()) && !draft.assignments[selectedKey] ? <p role="alert" className="rounded-lg border border-amber-300 bg-amber-50 p-3 text-sm text-amber-900">此原路径与其他来源映射到同一目标，但参数值不同，因此未自动加入映射草稿。请查看右侧冲突来源，并选择本路径的处理方式。</p> : null}
                {availableCategoryScopes.length > 1 ? <Select value={selectedCategoryScope ? categoryScopeKey(selectedCategoryScope) : ''} onValueChange={(value) => setCategoryScopeSelections((current) => ({ ...current, [selectedKey]: value }))}><SelectTrigger aria-label="选择写入小类"><SelectValue placeholder="选择大类 / 小类" /></SelectTrigger><SelectContent>{availableCategoryScopes.map((scope) => <SelectItem key={categoryScopeKey(scope)} value={categoryScopeKey(scope)}>{scope.major} / {scope.minor}</SelectItem>)}</SelectContent></Select> : null}
                {selectedCategoryScope ? <p className="rounded-lg border border-violet-200 bg-violet-50 px-3 py-2 text-sm font-medium text-violet-900">当前 SKU：{selectedCategoryScope.major} / {selectedCategoryScope.minor}</p> : null}
                {selected.group_sources?.length ? <div className={cn('space-y-1 rounded border p-3 text-xs', selected.group_conflict ? 'border-amber-300 bg-amber-50 text-amber-900' : 'bg-blue-50 text-blue-900')}><p className="font-semibold">{selected.group_conflict ? '分组规则存在差异，请人工选择' : '分组规则来源'}</p>{selected.group_sources.map((source, index) => <p key={index}>{source.groups.map(group => group.name).join('、')} / {source.minor}：{source.action === 'delete' ? '删除' : source.target_path} · 优先级 {source.priority ?? '未设置'}</p>)}</div> : null}
                {draft.assignments[selectedKey]?.action === 'inherit' ? <p className="rounded border bg-emerald-50 p-3 text-sm text-emerald-800">{selected.inherited_scope === 'persistent' ? '继承持久字段' : selected.inherited_scope === 'global' ? '继承普通全局' : '沿用原字段'} → {selected.inherited_target_path || selected.current_target_path || selected.source_path}</p> : null}
                {selected.category_scope ? <div className="rounded-lg border border-violet-200 bg-violet-50 p-3 text-sm text-violet-950"><p className="font-semibold">{selected.major_rule_hit ? draft.assignments[selectedKey]?.mapping_scope === 'category' ? '命中大类规则，已改选小类草稿' : draft.assignments[selectedKey]?.mapping_scope === 'major' ? '命中大类规则，已选入大类草稿' : '命中大类规则，请选择草稿' : selected.minor_rule_hit ? (selected.group_sources?.length ? '组内一致规则，确认后保存到本小类' : '命中小类规则，已选入小类草稿') : '首次确认小类映射'}：{selected.category_scope.major} / {selected.category_scope.minor}</p><div className="mt-1 text-xs">{selected.group_sources?.length ? '组内一致目标' : `当前${selected.major_rule_hit ? '大类' : selected.minor_rule_hit ? '小类' : '全局'}规则`}：{selected.current_action === 'delete' ? '删除' : copyablePath(selected.current_target_path || '', 'text-xs')}</div></div> : <div className="space-y-2 rounded-lg border border-blue-100 bg-blue-50/40 p-3"><div className="text-xs text-slate-500">AI 原路径：{copyablePath(selected.source_path, 'text-xs')}</div><label htmlFor="mapping-review-correction" className="text-sm font-medium">当前任务纠正路径</label><div className="flex gap-2"><Input id="mapping-review-correction" value={correctionInput} onChange={(event) => setCorrectionInputs((current) => ({ ...current, [selected.source_path]: event.target.value }))} placeholder="一级.二级.参数名" /><Button type="button" variant="outline" onClick={() => applyCorrection(correctionInput)}>应用纠正</Button>{draft.path_corrections[selected.source_path] ? <Button type="button" variant="ghost" onClick={() => applyCorrection(selected.source_path)}>撤销</Button> : null}</div><p className="text-xs text-slate-500">纠正仅影响本任务；错误旧路径不会加入全局标准组。</p></div>}
                {tableOccurrences.length && tableSplit ? <div className="space-y-3 rounded-lg border border-amber-200 bg-amber-50 p-3">
                  <p className="text-sm font-semibold">拆分表格</p>
                  <p className="text-xs text-amber-900">按当前原路径应用于全部 SKU。先跳过指定的行和列，再选择名称列与值列；其他列不会进入拆分结果。</p>
                  <div className="grid gap-2 sm:grid-cols-2"><label className="text-xs">一级标题<Input aria-label="表格拆分后一级标题" value={splitPrimary} onChange={(event) => setSplitPrimary(event.target.value)} placeholder="技术参数" /></label><label className="text-xs">二级标题<Input aria-label="表格拆分后二级标题" value={splitSecondary} onChange={(event) => setSplitSecondary(event.target.value)} placeholder="发射天线PA要求" /></label></div>
                  <div className="grid gap-2 sm:grid-cols-2">
                    <label className="text-xs">跳过前几行<Input aria-label="表格跳过行数" type="number" min={0} max={Math.max(0, (tableRows(tableOccurrences[0].parameter_value || '')?.length || 1) - 1)} value={tableSplit.skip_rows} onChange={(event) => updateTableSplit({ skip_rows: Number(event.target.value) })} /></label>
                    <label className="text-xs">跳过前几列<Input aria-label="表格跳过列数" type="number" min={0} max={Math.max(0, tableWidth - 2)} value={tableSplit.skip_columns} onChange={(event) => updateTableSplit({ skip_columns: Number(event.target.value) })} /></label>
                    <label className="text-xs">参数名称列<select aria-label="表格参数名称列" className="mt-1 w-full rounded-md border bg-white p-2 text-sm" value={tableSplit.name_column} onChange={(event) => updateTableSplit({ name_column: Number(event.target.value) })}>{Array.from({ length: tableWidth }, (_, index) => index).filter((index) => index >= tableSplit.skip_columns).map((index) => <option key={index} value={index}>第 {index + 1} 列 · {tableRows(tableOccurrences[0].parameter_value || '')?.[0]?.[index] || '无表头'}</option>)}</select></label>
                    <label className="text-xs">参数值列<select aria-label="表格参数值列" className="mt-1 w-full rounded-md border bg-white p-2 text-sm" value={tableSplit.value_column} onChange={(event) => updateTableSplit({ value_column: Number(event.target.value) })}>{Array.from({ length: tableWidth }, (_, index) => index).filter((index) => index >= tableSplit.skip_columns).map((index) => <option key={index} value={index}>第 {index + 1} 列 · {tableRows(tableOccurrences[0].parameter_value || '')?.[0]?.[index] || '无表头'}</option>)}</select></label>
                  </div>
                  {tableNames.length ? <div className="max-h-40 space-y-1 overflow-auto rounded border bg-white p-2"><p className="text-xs font-medium">参数名称（同名行应用于全部 SKU）</p>{tableNames.map((name) => <label key={name} className="flex items-center gap-2 text-xs"><span className="w-1/2 break-all">{name}</span><Input aria-label={`表格参数名称 ${name}`} value={tableSplit.names[name] ?? name} onChange={(event) => updateTableSplit({ names: { ...tableSplit.names, [name]: event.target.value } })} /></label>)}</div> : null}
                  <div className="max-h-56 space-y-2 overflow-auto text-xs">{sourceOccurrences.map((occurrence, index) => { const rows = tableRows(occurrence.parameter_value || ''); return <div key={index} className="space-y-1 rounded bg-white p-2"><strong>SKU {occurrence.sku || '未知'}</strong>{rows ? rows.map((row, rowIndex) => <div key={rowIndex} className={rowIndex < tableSplit.skip_rows ? 'text-slate-400' : ''}>{rowIndex < tableSplit.skip_rows ? '跳过整行：' : `${splitPrimary || '一级'}.${splitSecondary || '二级'}.${tableSplit.names[row[tableSplit.name_column]?.trim()] ?? row[tableSplit.name_column] ?? '⚠ 缺名称'} → ${row[tableSplit.value_column] || '⚠ 缺值'}`} <span className="text-slate-500">舍弃：{row.map((cell, column) => column).filter((column) => rowIndex < tableSplit.skip_rows || column !== tableSplit.name_column && column !== tableSplit.value_column).map((column) => `第${column + 1}列 ${row[column]}`).join('；') || '无'}</span></div>) : <p className="text-red-700">此 SKU 的表格无法解析，保存时会被拒绝。</p>}</div> })}</div>
                  {tableOccurrences.length !== sourceOccurrences.length ? <p role="alert" className="text-xs text-red-700">部分 SKU 的值不是表格，无法按同一规则拆分。</p> : null}
                  <Button type="button" size="sm" disabled={!splitPrimary.trim() || !splitSecondary.trim() || !tableWidth || tableSplit.skip_rows < 0 || tableSplit.skip_columns < 0 || tableSplit.name_column < tableSplit.skip_columns || tableSplit.value_column < tableSplit.skip_columns || tableSplit.name_column >= tableWidth || tableSplit.value_column >= tableWidth || tableSplit.name_column === tableSplit.value_column || tableOccurrences.length !== sourceOccurrences.length || splitMutation.isPending || review.status === 'completed'} onClick={() => splitMutation.mutate({ ...(draft.value_splits || {}), [selected.source_path]: { primary: splitPrimary.trim(), secondary: splitSecondary.trim(), type: 'table', ...tableSplit } })}>{splitMutation.isPending ? '正在拆分…' : '确认拆分并重新计算'}</Button>
                </div> : null}
                {!tableOccurrences.length && selected.occurrences.some((occurrence) => /[:：]/.test(occurrence.parameter_value || '')) ? <div className="space-y-3 rounded-lg border border-amber-200 bg-amber-50 p-3">
                  <p className="text-sm font-semibold">拆分参数值</p>
                  <p className="text-xs text-amber-900">每组“名称:值”生成独立参数，替代当前原字段，并应用于本任务该原路径的全部 SKU。请重新填写二级标题，一级标题也可修改。</p>
                  <div className="grid gap-2 sm:grid-cols-2"><label className="text-xs">一级标题<Input aria-label="拆分后一级标题" value={splitPrimary} onChange={(event) => setSplitPrimary(event.target.value)} placeholder="一级标题" /></label><label className="text-xs">二级标题<Input aria-label="拆分后二级标题" value={splitSecondary} onChange={(event) => setSplitSecondary(event.target.value)} placeholder="必须重新填写二级标题" /></label></div>
                  <div className="max-h-36 space-y-2 overflow-auto text-xs">{selected.occurrences.map((occurrence, index) => <div key={index} className="rounded bg-white p-2"><span className="font-medium">SKU {occurrence.sku || '未知'}：</span>{previewNamedValues(occurrence.parameter_value || '').map(([name, value], pairIndex) => <span key={pairIndex} className="ml-2">{name || '⚠ 缺名称'} → {value || '⚠ 缺值'}</span>)}</div>)}</div>
                  <Button type="button" size="sm" disabled={!splitPrimary.trim() || !splitSecondary.trim() || splitMutation.isPending || review.status === 'completed'} onClick={() => splitMutation.mutate({ ...(draft.value_splits || {}), [selected.source_path]: { primary: splitPrimary.trim(), secondary: splitSecondary.trim() } })}>{splitMutation.isPending ? '正在拆分…' : '确认拆分并重新计算'}</Button>
                </div> : null}
                {Object.keys(draft.value_splits || {}).length ? <div className="space-y-2 rounded-lg border bg-white p-3"><p className="text-sm font-semibold">本任务已拆分的原字段</p>{Object.entries(draft.value_splits || {}).map(([source, rule]) => <div key={source} className="flex items-center justify-between gap-2 text-xs"><span className="min-w-0 break-all">{source} → {rule.primary}.{rule.secondary}.* {rule.type === 'table' ? '（表格）' : ''}</span><Button type="button" size="sm" variant="outline" disabled={splitMutation.isPending || review.status === 'completed'} onClick={() => { const next = { ...(draft.value_splits || {}) }; delete next[source]; splitMutation.mutate(next) }}>撤销拆分</Button></div>)}</div> : null}
                {sourceOccurrences.length ? <div className="space-y-3 rounded-lg border border-blue-200 bg-blue-50/40 p-3">
                  <div><p className="text-sm font-semibold">修改此原路径的参数值</p><p className="text-xs text-slate-600">按 SKU 单独保存，或填写共有值后覆盖此原路径下的全部 {sourceOccurrences.length} 个 SKU；原始提取值保留作核对。</p></div>
                  <label className="block space-y-1 text-xs font-medium">共有参数值<Textarea aria-label="共有参数值" value={commonValueInputs[selected.source_path] ?? ''} onChange={(event) => setCommonValueInputs((current) => ({ ...current, [selected.source_path]: event.target.value }))} rows={2} /></label>
                  <Button type="button" size="sm" disabled={commonValueInputs[selected.source_path] === undefined || valueMutation.isPending || review.status === 'completed'} onClick={() => { const value = commonValueInputs[selected.source_path]; if (!window.confirm(`确认以“${value || '空值'}”覆盖此原路径下 ${sourceOccurrences.length} 个 SKU 的参数值？`)) return; valueMutation.mutate(sourceOccurrences.map((occurrence) => ({ sku: occurrence.sku_key || occurrence.sku, source: selected.source_path, value, original: occurrence.original_parameter_value ?? occurrence.parameter_value ?? '' }))) }}>一键覆盖全部 SKU</Button>
                  <div className="max-h-72 space-y-2 overflow-y-auto">{sourceOccurrences.map((occurrence) => { const sku = occurrence.sku_key || occurrence.sku; const key = JSON.stringify([sku, selected.source_path]); const original = occurrence.original_parameter_value ?? occurrence.parameter_value ?? ''; const current = valueInputs[key] ?? occurrence.parameter_value ?? ''; const modified = draft.value_overrides?.[sku]?.[selected.source_path] !== undefined; return <div key={key} className="space-y-2 rounded border bg-white p-2"><div className="text-xs"><strong>SKU {occurrence.sku}</strong>{occurrence.sku_key?.startsWith('record:')?<span className="ml-2">记录 {occurrence.record_id}</span>:null} · 原始值：<span className="break-all">{original || '（空）'}</span>{modified ? <span className="ml-2 text-blue-700">已人工修改</span> : null}</div><Textarea aria-label={`SKU ${occurrence.sku} 参数值`} value={current} onChange={(event) => setValueInputs((values) => ({ ...values, [key]: event.target.value }))} rows={2} /><div className="flex gap-2"><Button type="button" size="sm" variant="outline" disabled={current === (occurrence.parameter_value ?? '') || valueMutation.isPending || review.status === 'completed'} onClick={() => valueMutation.mutate([{ sku, source: selected.source_path, value: current, original }])}>保存此 SKU</Button>{modified ? <Button type="button" size="sm" variant="ghost" disabled={valueMutation.isPending || review.status === 'completed'} onClick={() => valueMutation.mutate([{ sku, source: selected.source_path, value: original, original }])}>撤销修改</Button> : null}</div></div> })}</div>
                </div> : null}
                <div className="space-y-2 rounded-lg border bg-white p-3">
                  <div className="flex min-h-10 items-center gap-2 text-sm font-medium"><Images className="h-4 w-4 text-blue-600" />出现的图片路径（{selected.occurrences.length}）{selected.occurrences.length > 1 ? <Button type="button" size="sm" variant="ghost" className="ml-auto text-blue-700" aria-expanded={showAllOccurrences} onClick={() => setShowAllOccurrences((current) => !current)}>{showAllOccurrences ? '收起' : `展开其余 ${selected.occurrences.length - 1} 条`}</Button> : null}</div>
                  {selected.occurrences[0] ? renderOccurrence(selected.occurrences[0], 0) : <p className="text-sm text-slate-500">未记录图片路径</p>}
                  {showAllOccurrences ? selected.occurrences.slice(1).map((occurrence, index) => renderOccurrence(occurrence, index + 1)) : null}
                </div>
                {selectedMissingFields.length>0?<div role="alert" className="rounded-lg border border-amber-300 bg-amber-50 p-3 text-sm text-amber-950"><p>当前映射目标在部分飞书表中缺失或类型不兼容，需要明确处理。</p>{selectedMissingFields.map(entry=><p key={entry.key} className="mt-1 break-all text-xs">{entry.table_name} / {entry.target_path}：{entry.status==='blocked'?'字段类型不可写':fieldAction(entry)==='create_field'?'已选创建字段':fieldAction(entry)==='disabled'?'已选本次跳过':'尚未选择处理方式'}</p>)}<Button type="button" size="sm" variant="outline" className="mt-2" onClick={showFieldPlan}>处理当前字段方案</Button></div>:null}
                {review.phase === 'fill_prewrite' ? <section aria-label="当前飞书字段推荐" className="space-y-3 rounded-lg border border-blue-200 bg-blue-50/40 p-3">
                  <div className="flex items-center justify-between gap-2"><h3 className="text-sm font-semibold">当前飞书字段 · 按相似度排序</h3><span className="text-xs text-slate-600">{feishuFields.length} 个</span></div>
                  <p className="text-xs text-slate-600">只推荐当前原字段涉及数据表中共有的可写参数字段。选择后加入映射草稿，仍需保存并确认审核。</p>
                  <Input aria-label="搜索当前飞书字段" value={feishuFieldSearch} onChange={(event) => setFeishuFieldSearch(event.target.value)} placeholder="搜索当前飞书参数字段" />
                  {feishuFields.slice(0, feishuFieldSearch.trim() || showAllFeishuFields ? undefined : 5).map((field) => <article key={field.target_path} className="space-y-2 rounded border bg-white p-3">
                    <div className="flex items-start justify-between gap-2">{copyablePath(field.target_path, 'text-sm font-medium')}<span className="shrink-0 text-xs text-slate-600">相似度 {field.score}</span></div>
                    <div className="flex flex-wrap gap-2">{suggestionMappingScopes.map((scope) => <Button key={scope} size="sm" variant={draft.assignments[selectedKey]?.target_path === field.target_path && draft.assignments[selectedKey]?.mapping_scope === scope ? 'default' : 'outline'} onClick={() => {
                      if (scope === 'persistent' && !window.confirm('加入持久会创建持久组；若目标已存在，则会把整个现有组提升为持久字段。确认继续？')) return
                      setNewTargets((current) => ({ ...current, [selectedKey]: field.target_path }))
                      assignGroup(selectedKey, '', field.target_path, 'map', true, scope)
                      setMessage(`已将飞书字段加入${mappingScopeLabel(scope)}映射草稿，保存并确认审核后生效`)
                    }}>{draft.assignments[selectedKey]?.target_path === field.target_path && draft.assignments[selectedKey]?.mapping_scope === scope ? '已加入' : '加入'}{mappingScopeLabel(scope)}</Button>)}</div>
                  </article>)}
                  {!feishuFieldSearch.trim() && feishuFields.length > 5 ? <Button size="sm" variant="ghost" onClick={() => setShowAllFeishuFields((value) => !value)}>{showAllFeishuFields ? '收起飞书字段' : '查看更多飞书字段'}</Button> : null}
                  {feishuSuggestionQuery.isError ? <p role="alert" className="text-sm text-red-700">飞书字段推荐加载失败，请刷新重试。</p> : feishuSuggestionQuery.isFetching ? <p className="text-xs text-slate-600">正在加载字段推荐…</p> : !feishuFields.length ? <p className="text-sm text-slate-600">没有匹配的可写参数字段；请缩短搜索词，或检查任务读取的字段范围。</p> : null}
                </section> : null}
                <div className="space-y-3 rounded-lg border bg-white p-3">
                  <div className="flex min-h-10 items-center gap-2"><p className="text-sm font-semibold">标准组建议</p><span className="ml-auto text-xs text-slate-500">{focusedSuggestionQuery.isFetching ? '正在计算推荐…' : '可直接选择或搜索全部标准组'}</span>{showAllSuggestions || visibleSuggestions.length >= 5 ? <Button type="button" size="sm" variant="ghost" className="text-blue-700" aria-expanded={showAllSuggestions} onClick={() => setShowAllSuggestions((current) => !current)}>{showAllSuggestions ? '收起' : '查看更多'}</Button> : null}</div>
                  <div className="grid grid-cols-2 gap-2" role="group" aria-label="标准组建议范围">{([['mixed', '混合推荐'], ['major', '大类字段'], ['category', '小类字段'], ['group', '分组推荐']] as const).map(([value, label]) => <Button key={value} type="button" size="sm" variant={suggestionScope === value ? 'default' : 'outline'} aria-pressed={suggestionScope === value} disabled={value === 'group' && !recommendationGroup} onClick={() => { setSuggestionScope(value); setShowAllSuggestions(false) }}>{label} {suggestionBuckets[value].length}</Button>)}</div>
                  {selectedCategoryScope ? <RecommendationCategoryGroups major={selectedCategoryScope.major} minor={selectedCategoryScope.minor} value={recommendationGroup} onChange={(group) => { setRecommendationGroup(group); setSuggestionScope(group ? 'group' : 'mixed'); setShowAllSuggestions(false) }} /> : null}
                  <div className="relative"><Search className="pointer-events-none absolute left-3 top-3 h-4 w-4 text-slate-400" /><Input aria-label="搜索标准组建议" value={suggestionSearch} onChange={(event) => setSuggestionSearch(event.target.value)} className="pl-9" placeholder="搜索全部标准目标或原路径" /></div>
                  {suggestionSections.map((section) => <section key={section.title} className="space-y-2" aria-label={section.title}><div className="flex items-center gap-2 border-b pb-1"><h3 className="text-sm font-semibold text-slate-800">{section.title}</h3><span className="rounded bg-slate-100 px-1.5 py-0.5 text-xs text-slate-600">{section.items.length}</span></div>{section.items.slice(0, suggestionSearch.trim() || showAllSuggestions ? undefined : 5).map(renderSuggestion)}</section>)}
                  {focusedSuggestionQuery.isError ? <p role="alert" className="rounded-md border border-red-200 p-3 text-sm text-red-700">推荐加载失败，请重试或刷新页面。</p> : null}
                  {!visibleSuggestions.length && !focusedSuggestionQuery.isFetching && !focusedSuggestionQuery.isError ? <p className="rounded-md border border-dashed p-3 text-sm text-slate-500">没有匹配的标准组建议，请尝试缩短搜索词。</p> : null}
                </div>
              </> : <p className="text-sm text-slate-500">请选择待处理路径</p>}
            </CardContent>
          </Card>
          <Card>
            <CardHeader className="p-4">
              <CardTitle className="flex items-center gap-2 text-base"><Plus className="h-4 w-4" />自建相似组</CardTitle>
              <CardDescription>填写统一目标，直接选择持久、全局、大类或小类；与上方推荐页签和快捷写入范围无关。</CardDescription>
            </CardHeader>
            <CardContent className="space-y-3 p-4 pt-0">
              <label htmlFor="mapping-review-target" className="text-sm font-medium text-slate-700">统一目标</label>
              <Input id="mapping-review-target" value={newTarget} onChange={(event) => selected && setNewTargets((current) => ({ ...current, [selectedKey]: event.target.value }))} placeholder="一级.二级.参数名" />
              {selected?.major_rule_hit ? <p className="text-xs text-amber-700">当前路径已命中大类固定规则，只能写入大类或小类草稿。</p> : null}
              <div className="grid grid-cols-2 gap-2">
                {allMappingScopes.map((scope) => <Button key={`map-${scope}`} type="button" variant={newTargetApplied(scope) ? 'default' : 'outline'} onClick={() => assignNew(scope)} disabled={!selected || (selected.major_rule_hit && (scope === 'persistent' || scope === 'global')) || ((scope === 'major' || scope === 'category') && !selectedCategoryScope) || !!newTargetApplied(scope)} title={(scope === 'major' || scope === 'category') && selectedCategoryScope ? `${selectedCategoryScope.major}${scope === 'category' ? ` / ${selectedCategoryScope.minor}` : ''}` : undefined}>{newTargetApplied(scope) ? `已加入${mappingScopeLabel(scope)}草稿` : `加入${mappingScopeLabel(scope)}`}</Button>)}
                {allMappingScopes.map((scope) => <Button key={`delete-${scope}`} type="button" variant="destructive" onClick={() => assignDelete(scope)} disabled={!selected || (selected.major_rule_hit && (scope === 'persistent' || scope === 'global')) || ((scope === 'major' || scope === 'category') && !selectedCategoryScope)}><Ban className="mr-2 h-4 w-4" />{mappingScopeLabel(scope)}删除</Button>)}
                {!selected?.category_scope ? <Button type="button" variant="secondary" onClick={assignDiscard} disabled={!selected} className="col-span-2">本任务一键舍弃</Button> : null}
              </div>
              <div className="space-y-2 border-t pt-3">
                <Button type="button" size="sm" variant="outline" className="w-full" aria-expanded={showSubmittedHistory} onClick={() => setShowSubmittedHistory((current) => !current)} disabled={!selected}><Undo2 className="mr-2 h-4 w-4" />查找以前提交并恢复</Button>
                {showSubmittedHistory ? <div className="space-y-2 rounded-md border bg-slate-50 p-3">
                  <p className="text-xs text-slate-600">只查当前原路径的历史提交；恢复到本任务草稿，不会回滚其他规则。</p>
                  <Input aria-label="搜索历史提交" value={submittedHistorySearch} onChange={(event) => setSubmittedHistorySearch(event.target.value)} placeholder="搜索版本、范围或统一目标" />
                  {submittedHistoryQuery.isLoading ? <p className="text-xs text-slate-500">正在查找历史提交…</p> : null}
                  {submittedHistoryQuery.isError ? <p role="alert" className="text-xs text-red-700">历史提交加载失败，请重试。</p> : null}
                  {submittedHistoryQuery.data?.items.filter((item) => `${item.version} ${mappingScopeLabel(item.mapping_scope)} ${item.target_path} ${item.category_scope?.major || ''} ${item.category_scope?.minor || ''}`.toLocaleLowerCase().includes(submittedHistorySearch.trim().toLocaleLowerCase())).map((item) => <div key={`${item.version}-${item.mapping_scope}-${item.target_path}`} className="flex items-center gap-2 rounded border bg-white p-2 text-xs"><div className="min-w-0 flex-1"><p className="font-medium">V{item.version} · {mappingScopeLabel(item.mapping_scope)}{item.category_scope ? ` · ${item.category_scope.major}${item.category_scope.minor ? ` / ${item.category_scope.minor}` : ''}` : ''}</p><p className="break-all text-slate-700">{item.target_path}</p><p className="text-slate-500">{item.created_at ? new Date(item.created_at).toLocaleString('zh-CN') : ''}</p></div><Button type="button" size="sm" variant="outline" disabled={!historyApplicable(item)} title={!historyApplicable(item) ? '该历史范围不适用于当前原路径' : undefined} onClick={() => restoreSubmittedHistory(item)}>恢复到草稿</Button></div>)}
                  {submittedHistoryQuery.data && !submittedHistoryQuery.data.items.length ? <p className="text-xs text-slate-500">当前原路径没有历史映射提交。</p> : null}
                  {submittedHistoryQuery.data && submittedHistoryQuery.data.items.length > 0 && !submittedHistoryQuery.data.items.some((item) => `${item.version} ${mappingScopeLabel(item.mapping_scope)} ${item.target_path} ${item.category_scope?.major || ''} ${item.category_scope?.minor || ''}`.toLocaleLowerCase().includes(submittedHistorySearch.trim().toLocaleLowerCase())) ? <p className="text-xs text-slate-500">没有匹配的历史提交。</p> : null}
                </div> : null}
              </div>
            </CardContent>
          </Card>          {selected && draft.assignments[selectedKey] && draft.assignments[selectedKey].action !== 'inherit' ? <Button type="button" variant="outline" className="w-full border-slate-300 text-slate-700" onClick={() => cancelAssignment(selected)}><Undo2 className="mr-2 h-4 w-4" />取消{draft.assignments[selectedKey].action === 'discard' ? '本任务舍弃' : `${mappingScopeLabel(draft.assignments[selectedKey].mapping_scope || 'global')}${draft.assignments[selectedKey].action === 'delete' ? '删除' : '映射'}`}草稿</Button> : null}
        </section>

        <aside className="space-y-4 lg:sticky lg:top-4 lg:h-fit">
          {scopedDraftConflicts.length ? <Card className="border-red-300"><CardHeader className="p-4"><CardTitle className="text-base text-red-900">同一原路径的草稿决定冲突（{scopedDraftConflicts.length}）</CardTitle><CardDescription>路径纠正后，同一大类或小类的原路径只能有一个决定。请核对下列两条记录，统一映射决定或调整路径纠正。</CardDescription></CardHeader><CardContent className="space-y-3 p-4 pt-0">{scopedDraftConflicts.map((conflict, index) => <div key={`${conflict.effective_source_path}-${index}`} role="alert" className="space-y-2 rounded-lg border border-red-200 bg-red-50 p-3 text-sm text-red-900"><p className="font-medium">{conflict.scope.major}{conflict.scope.minor ? ` / ${conflict.scope.minor}` : '（大类）'} · {conflict.effective_source_path}</p>{conflict.decisions.map((decision) => <div key={decision.assignment_key} className="rounded border border-red-100 bg-white p-2"><p className="break-all">审核项：{decision.source_path}{decision.source_path !== conflict.effective_source_path ? '（已纠正路径）' : ''}</p><p className="break-all">决定：{decision.mode === 'inherit' ? '沿用现有规则' : decision.action === 'delete' ? '删除' : '映射'} → {decision.target_path || '无目标'}</p><Button type="button" size="sm" variant="outline" className="mt-2" onClick={() => { setPathStatus('all'); setPathSearch(''); setSelectedPath(decision.assignment_key); setError('') }}>定位修改</Button></div>)}</div>)}</CardContent></Card> : null}
          <Card><CardHeader className="p-4"><CardTitle className="text-base">优先级冲突</CardTitle><CardDescription>按当前草稿检查实际冲突；数字越小越优先，组内不可并列。修改映射、舍弃或优先级后自动重新检查。</CardDescription></CardHeader><CardContent className="space-y-3 p-4 pt-0">{checkingCollisions ? <p role="status" className="text-sm text-slate-500">正在检查草稿应用后的冲突…</p> : null}{collisionQuery.isError ? <p role="alert" className="text-sm text-red-700">冲突检查失败：{axios.isAxiosError(collisionQuery.error) ? String(collisionQuery.error.response?.data?.detail || collisionQuery.error.message) : String(collisionQuery.error)}</p> : null}{actualCollisions.map((collision) => { const present = new Set(collision.sources.map((source) => source.member_id)); return <div key={`${collision.context}-${collision.target_path}`} className="rounded-lg border border-amber-200 bg-amber-50 p-3">{copyablePath(collision.target_path, 'text-sm font-semibold text-amber-950')}<p className="mt-1 text-xs text-amber-800">{collision.context_count ? `${collision.context_count} 个 SKU/图片受影响；示例：` : ""}{collision.context}</p><div className="mt-3 space-y-2">{collision.ranking_members.map((source) => { const appearsInCurrentImage = present.has(source.member_id); return <div key={source.member_id} className="grid grid-cols-[minmax(0,1fr)_76px] items-center gap-2 text-xs"><div className="min-w-0"><div>{copyablePath(source.source_path, 'text-xs')}{appearsInCurrentImage ? <em className="ml-1 not-italic text-amber-800">当前任务出现</em> : null}</div>{appearsInCurrentImage ? <p className="mt-1 break-all text-slate-600">示例值：{collision.sources.find((item) => item.member_id === source.member_id)?.value}</p> : null}{appearsInCurrentImage && reviewPaths.some((item) => (draft.path_corrections[item.source_path] || item.source_path).toLocaleLowerCase() === source.source_path.toLocaleLowerCase()) ? <Button type="button" size="sm" variant="link" className="mt-1 h-auto min-h-8 px-0 text-blue-700" onClick={() => { const row = reviewPaths.find((item) => (draft.path_corrections[item.source_path] || item.source_path).toLocaleLowerCase() === source.source_path.toLocaleLowerCase()); if (row) { setPathStatus('all'); setSelectedPath(reviewItemKey(row)); setPathSearch('') } }}>修改本任务映射或舍弃</Button> : appearsInCurrentImage && !collision.group_id.startsWith('draft:') ? <Button asChild size="sm" variant="link" className="mt-1 h-auto min-h-8 px-0 text-blue-700"><Link href={{ pathname: '/field-mappings', query: { ...(collision.category_scope ? {scope: collision.group_id.startsWith('major:') ? 'major' : 'category', major: collision.category_scope.major, minor: collision.category_scope.minor} : {group: collision.group_id}), source: source.source_path, returnTo: `/run/${taskId}/mapping-review` } }}><Undo2 className="mr-1.5 h-3.5 w-3.5" />重新设置映射</Link></Button> : null}</div><Input type="number" min={1} aria-label={`${source.source_path} 优先级`} value={draft.priorities[collision.group_id]?.[source.member_id] ?? source.priority ?? ''} onChange={(event) => updatePriority(collision.group_id, source.member_id, event.target.value)} /></div> })}</div></div> })}{!checkingCollisions && !collisionQuery.isError && !actualCollisions.length ? <p className="text-sm text-slate-500">当前草稿应用后没有待处理冲突</p> : null}</CardContent></Card>
          {resolvedRankingGroups.length ? <Card><CardHeader className="p-4"><CardTitle className="text-base">已设置的分类组优先级</CardTitle><CardDescription>冲突已解决，仍可查看并调整本组全部来源；修改后会重新检查。</CardDescription></CardHeader><CardContent className="space-y-3 p-4 pt-0">{resolvedRankingGroups.map((group) => <div key={group.group_id} className="rounded-lg border p-3">{copyablePath(group.target_path, 'text-sm font-semibold')}<p className="mt-1 text-xs text-slate-500">{group.category_scope ? `${group.category_scope.major}${group.category_scope.minor ? ` / ${group.category_scope.minor}` : ''}` : ''} · {group.ranking_members.length} 个来源</p><div className="mt-3 space-y-2">{group.ranking_members.map((member) => <label key={member.member_id} className="grid grid-cols-[minmax(0,1fr)_76px] items-center gap-2 text-xs"><span className="min-w-0 break-all">{member.source_path}</span><Input type="number" min={1} aria-label={`${member.source_path} 优先级`} placeholder="未设置" value={draft.priorities[group.group_id]?.[member.member_id] ?? member.priority ?? ''} onChange={(event) => updatePriority(group.group_id, member.member_id, event.target.value)} /></label>)}</div></div>)}</CardContent></Card> : null}
          {review.phase === 'fill_prewrite' ? <Card id="feishu-field-plan" role="region" aria-label="飞书字段方案" className="scroll-mt-4">
            <CardHeader className="p-4"><CardTitle className="text-base">飞书字段方案 · 待确认{unconfirmedFields.length}项</CardTitle>
              <CardDescription>缺失字段必须明确选择创建或本次跳过，也可返回改映射；全部处理后才能提交。选择本身不会创建飞书字段。</CardDescription></CardHeader>
            <CardContent className="space-y-3 p-4 pt-0">
              {fieldRequirements.map(item=>{const action=fieldAction(item);return <div key={item.key} role="group" aria-label={`${item.table_name} / ${item.target_path}`} className={cn('rounded-lg border p-3',item.status==='blocked'?'border-red-200 bg-red-50':!action?'border-amber-300 bg-amber-50':'bg-white')}>
                {copyablePath(item.target_path,'text-sm font-medium')}<p className="mt-1 text-xs text-slate-500">{item.table_name||item.table_id}</p>
                {item.status==='blocked'?<p className="mt-2 text-xs text-red-700">同名字段存在，但不是可写文本字段，请改映射或修复飞书结构。</p>:<>
                  {!action?<p className="mt-2 text-xs font-medium text-amber-800">尚未选择处理方式</p>:<p className="mt-2 text-xs text-emerald-700">{action==='create_field'?'已选：创建字段':'已选：本次跳过'}</p>}
                  <div className="mt-3 grid grid-cols-2 gap-2">
                    <Button size="sm" variant={action==='create_field'?'default':'outline'} disabled={review.status==='completed'} onClick={()=>setDraft(current=>({...current,field_actions:{...current.field_actions,[item.key]:'create_field'}}))}>创建字段</Button>
                    <Button size="sm" variant={action==='disabled'?'destructive':'outline'} disabled={review.status==='completed'} onClick={()=>setDraft(current=>({...current,field_actions:{...current.field_actions,[item.key]:'disabled'}}))}>本次跳过</Button>
                  </div></>}
                <div className="mt-2 flex flex-wrap gap-2">
                  {sourceForField(item)?<Button size="sm" variant="link" onClick={()=>editFieldMapping(item)}>返回改映射</Button>:<Button asChild size="sm" variant="link"><Link href={{pathname:'/field-mappings',query:{source:item.target_path,returnTo:`/run/${taskId}/mapping-review`}}}>查看标准组映射</Link></Button>}
                  {action?<Button size="sm" variant="ghost" disabled={review.status==='completed'} onClick={()=>clearFieldAction(item)}>撤销选择</Button>:null}
                </div>
              </div>})}
              {!fieldRequirements.length?<p className="text-sm text-slate-500">最终映射目标字段均已存在。</p>:null}
            </CardContent>
          </Card>:null}
          {targetConflicts.map((conflict) => <div key={conflict.assignment_key} role="alert" className="space-y-2 rounded-lg border border-red-200 bg-red-50 p-3 text-sm text-red-900"><p className="font-semibold">目标路径已属于其他标准组</p><div>原路径：{copyablePath(conflict.source_path, 'text-sm')}</div><div>所选目标：{copyablePath(conflict.target_path, 'text-sm')}</div><div>所属标准组：{copyablePath(conflict.group_target_path, 'text-sm')}</div><p className="text-xs">请选择加入现有标准组、加入小类，或更换目标路径。</p><div className="flex flex-wrap gap-2"><Button type="button" size="sm" variant="outline" onClick={() => { setSelectedPath(conflict.assignment_key); setPathSearch(''); setSuggestionSearch(''); setError('') }}>定位并修改映射</Button><Button asChild size="sm" variant="outline"><Link href={{ pathname: '/field-mappings', query: { group: conflict.group_id, source: conflict.target_path, returnTo: `/run/${taskId}/mapping-review` } }}>查看占用标准组</Link></Button></div></div>)}
          {message ? <p role="status" aria-live="polite" className="rounded-lg border border-emerald-200 bg-emerald-50 p-3 text-sm text-emerald-800">{message}</p> : null}{error ? <p role="alert" className="rounded-lg border border-red-200 bg-red-50 p-3 text-sm text-red-800">{error}</p> : null}
        </aside>
      </div>
      {sourceDrawer ? <div className="fixed inset-0 z-50 flex justify-end bg-slate-950/45" onMouseDown={() => setSourceDrawer(null)}><section role="dialog" aria-modal="true" aria-labelledby="group-source-drawer-title" className="flex h-dvh w-full flex-col bg-white shadow-2xl sm:max-w-[480px]" onMouseDown={(event) => event.stopPropagation()}><header className="border-b p-4"><div className="flex items-start gap-3"><div className="min-w-0 flex-1"><p className="text-xs font-medium text-slate-500">标准组原路径</p><h2 id="group-source-drawer-title" className="mt-1 text-base font-semibold">{copyablePath(sourceDrawer.target_path, 'text-base font-semibold')}</h2><p className="mt-1 text-xs text-slate-500">共 {drawerVirtualGroup?.member_count ?? groupDetailQuery.data?.members.length ?? sourceDrawer.member_count ?? 0} 种；点击原路径打开首次记录的电脑地址，复制按钮可直接复制路径</p>{groupDetailQuery.data?.canonical_sample?.first_parameter_value ? <p className="mt-2 break-all rounded bg-slate-50 px-2 py-1 text-xs text-slate-700">当前展示样例：{groupDetailQuery.data.canonical_sample.first_parameter_value}</p> : null}</div><Button ref={drawerCloseRef} type="button" size="icon" variant="ghost" aria-label="关闭原路径详情" onClick={() => setSourceDrawer(null)}><X className="h-4 w-4" /></Button></div><div className="relative mt-4"><Search className="pointer-events-none absolute left-3 top-3 h-4 w-4 text-slate-400" /><Input aria-label="搜索标准组原路径" value={groupSourceSearch} onChange={(event) => setGroupSourceSearch(event.target.value)} className="pl-9" placeholder="搜索原路径、品类、SKU、参数值或电脑地址" /></div></header><div className="flex-1 space-y-2 overflow-y-auto p-4">{groupDetailQuery.isLoading && !drawerVirtualGroup ? <p className="flex items-center gap-2 text-sm text-slate-500"><Loader2 className="h-4 w-4 animate-spin" />正在加载原路径…</p> : null}{groupDetailQuery.isError && !drawerVirtualGroup ? <p role="alert" className="rounded-lg border border-red-200 bg-red-50 p-3 text-sm text-red-800">无法读取标准组原路径</p> : null}{drawerMembers.map((member) => <article key={member.id} className="rounded-lg border bg-white p-3"><div className="flex items-start gap-2"><button type="button" className="min-h-11 min-w-0 flex-1 text-left disabled:cursor-not-allowed disabled:opacity-60" disabled={!member.source_file || groupMemberPathMutation.isPending} onClick={() => groupMemberPathMutation.mutate({ member, reveal: false })}><div className="flex flex-wrap items-center gap-2"><p className="break-all text-sm font-medium text-slate-900">{member.source_path}</p>{member.is_canonical ? <span className="rounded bg-slate-100 px-2 py-0.5 text-xs text-slate-600">标准路径</span> : null}{member.is_draft ? <span className="rounded bg-blue-50 px-2 py-0.5 text-xs text-blue-700">草稿</span> : null}</div><p className="mt-1 text-xs text-slate-500">命中 {member.hit_count} 次{member.first_category ? ` · 品类 ${member.first_category}` : ''}{member.first_sku ? ` · 首次 SKU ${member.first_sku}` : ''}</p>{member.first_parameter_value ? <p className="mt-1 break-all rounded bg-slate-50 px-2 py-1 text-xs text-slate-700">首次参数值：{member.first_parameter_value}</p> : null}<p className={cn('mt-1 break-all font-mono text-xs', member.source_file ? 'text-blue-700' : 'text-slate-400')}>{member.source_file || '未记录首次电脑地址'}{member.source_file ? <ExternalLink className="ml-1 inline h-3.5 w-3.5" /> : null}</p></button><Button type="button" size="icon" variant="outline" className="h-11 w-11 shrink-0" aria-label={`复制原路径 ${member.source_path}`} title="复制原路径" onClick={() => void copyPath(member.source_path)}><Copy className="h-4 w-4" /></Button><Button type="button" size="icon" variant="outline" className="h-11 w-11 shrink-0" aria-label={`复制 ${member.source_path} 的电脑地址`} title="复制电脑地址" disabled={!member.source_file} onClick={() => void copyPath(member.source_file)}><Copy className="h-4 w-4 text-blue-700" /></Button><Button type="button" size="icon" variant="outline" className="h-11 w-11 shrink-0" aria-label={`打开 ${member.source_path} 所在目录`} disabled={!member.source_file || groupMemberPathMutation.isPending} onClick={() => groupMemberPathMutation.mutate({ member, reveal: true })}><FolderOpen className="h-4 w-4" /></Button></div></article>)}{!groupDetailQuery.isLoading && !drawerMembers.length ? <p className="rounded-lg border border-dashed p-4 text-sm text-slate-500">没有匹配的原路径。</p> : null}{drawerError ? <p role="alert" className="rounded-lg border border-red-200 bg-red-50 p-3 text-sm text-red-800">{drawerError}</p> : null}</div></section></div> : null}
      {activeAiEvidence ? <AiEvidencePreview evidenceId={activeAiEvidence.id} detail={activeAiEvidence.detail} onClose={() => setActiveAiEvidence(null)} /> : null}
      <ManualSkuRerunDialog taskId={taskId} open={mappingRerunOpen} onOpenChange={setMappingRerunOpen} mappingReview onCreated={() => { setMappingRerunOpen(false); router.replace(`/run/${taskId}`); router.refresh() }} />
      <Dialog.Root open={rebaseConfirmOpen} onOpenChange={setRebaseConfirmOpen}>
        <Dialog.Portal>
          <Dialog.Overlay className="fixed inset-0 z-50 bg-slate-950/60" />
          <Dialog.Content className="fixed left-1/2 top-1/2 z-50 w-[calc(100%-2rem)] max-w-lg -translate-x-1/2 -translate-y-1/2 space-y-4 rounded-xl border bg-white p-6 shadow-xl focus:outline-none">
            <Dialog.Title className="text-lg font-semibold">重新基线化当前草稿？</Dialog.Title>
            <Dialog.Description className="text-sm leading-6 text-slate-600">可保留人工选择，仅刷新版本并重新校验；也可按最新正式规则重置映射、删除、舍弃和映射优先级草稿。两种方式均保留路径纠正、参数值修改和仍适用的字段方案。</Dialog.Description>
            <div className="flex flex-wrap justify-end gap-2"><Button type="button" variant="outline" onClick={() => setRebaseConfirmOpen(false)}>取消</Button><Button type="button" variant="outline" onClick={() => { setRebaseConfirmOpen(false); rebaseMutation.mutate(false) }}>保留选择，仅更新基线</Button><Button type="button" onClick={() => { setRebaseConfirmOpen(false); rebaseMutation.mutate(true) }}>按规则重置并更新基线</Button></div>
          </Dialog.Content>
        </Dialog.Portal>
      </Dialog.Root>
      </fieldset>
    </main>
  )
}
