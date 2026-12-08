'use client'

import Link from 'next/link'
import { useParams } from 'next/navigation'
import { useEffect, useRef, useState } from 'react'
import type { CSSProperties } from 'react'
import { useMutation, useQuery } from '@tanstack/react-query'
import { Button } from '@/components/ui/button'
import CropEditor from './crop-editor'
import CaptionEditor from './caption-editor'
import CaptionReplacementsEditor from './caption-replacements-editor'
import type { CropDraft } from './crop-editor'
import { trialBatchId } from './experiments/technical-row-crop/scan'
import SourceDiscardEditor from './source-discard-editor'
import { parseParameterPath } from '@/lib/parameter-path'
import SkuRerun from './sku-rerun'
import FillRerun from './fill-rerun'
import ImagePlacementReview from './image-placement-review'
import MainPngHeightEditor from './main-png-height-editor'
import BatchSkuTemplateEditor from './batch-sku-template-editor'
import BatchFieldMappingEditor from './batch-field-mapping-editor'
import ImagePathRulesEditor from './image-path-rules-editor'
import OrderEditor from './order-editor'
import { updateProductDetailSearch, useProductDetailSearch } from './location-state'
import type { ProductImagePlacementPlan, ProductSourceExclusion, TechnicalImageMode } from '@/lib/api'
import { getProductBatch, ProductBatchRecord, productBatchFile, productBatchPost, uploadProductBatchOriginals } from '@/lib/api'

const statusNames: Record<string,string> = {preparing:'准备中',needs_review:'待审核',blocked:'待处理',approved:'已通过',publishing:'写回中',published:'已写回',publish_failed:'写回失败',prepare_failed:'生成失败',excluded:'已排除'}
const technicalImageNames: Record<TechnicalImageMode, string> = {auto:'自动（缺图时查找透图）',png:'透图',screenshot:'截图',none:'不使用图片'}
const pendingEffectReasons: Record<string, string> = {
  png_shape_mismatch: '原图设备框与透图构图差异较大',
  png_height_out_of_range: '截图高度超出范围',
}
const describeError = (e:any) => e?.response?.data?.detail || e.message || '操作失败'
const hasTechnicalBounds = (asset:ProductBatchRecord['assets'][number]) =>
  !asset.interval_screenshot && (!asset.free_width || Boolean(asset.device_box)) && asset.origin==='extracted' && Boolean(asset.source_box) && Boolean(asset.anchor) && parseParameterPath(asset.anchor)[0]==='技术参数' && parseParameterPath(asset.anchor).length<=2
const canEditCrop = (asset:ProductBatchRecord['assets'][number]) =>
  asset.origin==='extracted' && (asset.source_kind!=='main_png' || hasTechnicalBounds(asset))

type Selection = Pick<ProductBatchRecord, "record_id" | "revision" | "status" | "issues" | "sku" | "product_model" | "image_source_mode">

const timingNames: Record<string,string> = {locate_original:"找原图与拼接",main_png:"查找主图透图",model_init:"模型初始化",layout:"布局识别",ocr:"OCR",ocr_reuse:"复用 OCR 结果",layout_refine:"局部补检与验证",crop:"裁图与标注",extract:"提取合计",render:"生成参数图",upload:"素材上传",writeback:"核对与写回"}

type ComparisonPanel = 'template' | 'height' | 'image-paths' | 'captions' | 'order'
type Choice = {id:string;anchor:string;decision:string}
type ReviewSubmission = {recordId:string;sku:string;session:number;body:object}

function DraftImage({source, draft}: {source:string; draft:CropDraft}) {
  const [size,setSize] = useState([0,0])
  const box = draft.device_box && draft.fixed_width ? [0,draft.device_box[1],size[0],draft.device_box[3]] : draft.device_box || draft.box
  if (!draft.valid) return <p className="text-amber-800">截图草稿尚未完成</p>
  return <div role="img" aria-label="截图草稿预览" className="relative w-full overflow-hidden bg-white" style={{aspectRatio:`${box[2]-box[0]} / ${box[3]-box[1]}`}}>
    <img src={source} alt="" onLoad={e=>setSize([e.currentTarget.naturalWidth,e.currentTarget.naturalHeight])} className="absolute max-w-none" style={{width:box[2]>box[0]?`${size[0]/(box[2]-box[0])*100}%`:'100%',left:box[2]>box[0]?`${-box[0]/(box[2]-box[0])*100}%`:0,top:box[2]>box[0]?`${-box[1]/(box[2]-box[0])*100}%`:0}} />
  </div>
}

export default function BatchReviewPage() {
  const {taskId} = useParams<{taskId:string}>()
  const [search,setSearch] = useState(''), [filter,setFilter] = useState('all'), [columns,setColumns] = useState(4)
  const [page,setPage] = useState(0), [selected,setSelected] = useState<Map<string,Selection>>(new Map()), [error,setError] = useState('')
  const [editNotice,setEditNotice] = useState('')
  const [technicalScope, setTechnicalScope] = useState<'selected' | 'batch'>('selected')
  const [technicalMode, setTechnicalMode] = useState<TechnicalImageMode | 'inherit'>('screenshot')
  const location = new URLSearchParams(useProductDetailSearch())
  const activeId = location.get('record') || ''
  const requestedView = location.get('view')
  const view = requestedView === 'annotated' || requestedView === 'images' ? requestedView : 'original'
  const panel = activeId ? location.get('panel') : null
  const zoom = location.get('zoom') === '1'
  const [choices,setChoices] = useState<Choice[]>([])
  const [captionDrafts,setCaptionDrafts] = useState<Record<string,string[]>>({})
  const [cropId,setCropId] = useState<string|null>(null)
  const [cropDrafts,setCropDrafts] = useState<Record<string,CropDraft>>({})
  const [placementPlans,setPlacementPlans] = useState<ProductImagePlacementPlan[]>([])
  const [sourceExclusions,setSourceExclusions] = useState<ProductSourceExclusion[]|null>(null)
  const [discardOpen,setDiscardOpen] = useState(false)
  const dialog = useRef<HTMLDialogElement>(null)
  const dialogBackdropPress = useRef(false)
  const dialogSession = useRef(0)
  const cropDraftSequence = useRef(0)
  const nextCropDraftId = () => 'new-' + ++cropDraftSequence.current
  function openComparison(recordId:string, editHeight=false) {
    updateProductDetailSearch({record:recordId,panel:editHeight?'height':null,field:null,zoom:null})
  }
  function closeComparison(replace=false) {
    updateProductDetailSearch({record:null,panel:null,field:null,zoom:null}, replace)
  }
  function showPanel(next:ComparisonPanel) {
    updateProductDetailSearch({panel:panel===next?null:next,field:null})
  }
  const query = useQuery({
    queryKey:['product-batch',taskId,page,search,filter],
    queryFn:({signal})=>getProductBatch(taskId,{page:page+1,search,status:filter},signal),
    refetchOnWindowFocus:!activeId,
    refetchInterval:q=>activeId?false:q.state.data?.operation?2000:
      q.state.data?.fill_reruns?.some(r=>!['completed','error'].includes(r.status)&&!['failed','cancelled'].includes(r.task_status))?5000:false,
  })
  const data = query.data
  const activeQuery = useQuery({
    queryKey:['product-batch-record',taskId,activeId],
    queryFn:({signal})=>getProductBatch(taskId,{record_id:activeId,page_size:1},signal),
    enabled:Boolean(activeId),
    staleTime:0,
    retry:false,
    refetchInterval:q=>q.state.data?.operation?2000:false,
  })
  const active = activeQuery.data?.records[0]
  const operation = activeQuery.data ? activeQuery.data.operation : data?.operation
  const refresh = async()=>{await Promise.all([query.refetch(),...(activeId?[activeQuery.refetch()]:[])])}
  useEffect(()=>{setSelected(current=>{
    const next = new Map(current)
    for(const record of data?.records||[])if(next.has(record.record_id))next.set(record.record_id,{record_id:record.record_id,revision:record.revision,status:record.status,issues:record.issues,sku:record.sku,product_model:record.product_model,image_source_mode:record.image_source_mode})
    return next
  })},[data?.records])
  const cropAsset = active?.assets.find(a=>a.id===cropId)
  const technicalBounds = Boolean(cropAsset && hasTechnicalBounds(cropAsset))
  const exclusions = sourceExclusions ?? active?.source_exclusions ?? []
  const canCrop = Boolean(active?.original)&&(active?.image_source_mode||data?.request.image_source_mode)==='extract'&&active?.editable!==false
  useEffect(()=>{dialogSession.current+=1},[activeId])
  useEffect(()=>{setCropId(null);setCropDrafts({});setCaptionDrafts({});setPlacementPlans([]);setSourceExclusions(null);setDiscardOpen(false)},[activeId,active?.revision])
  useEffect(()=>{setChoices(active?.assets.map(a=>({id:a.id,anchor:a.anchor,decision:a.decision}))??[])},[activeId,active?.revision,active?.status])
  useEffect(()=>{
    if(!activeId || !activeQuery.isSuccess) return
    if(!active){
      setError('链接中的 SKU 已不在当前任务中')
      closeComparison(true)
      return
    }
    if(active.status==='preparing' || operation) return
    const available = {
      template:active.template_editable, order:active.template_editable,
      height:active.generated&&(active.main_png_sizing?.editable||active.screenshot_sizing?.editable),
      'image-paths':active.global_image_path_rules, captions:active.caption_replacements,
    }
    if(panel && !available[panel as ComparisonPanel]){
      setError('链接中的编辑面板当前不可用，已打开 SKU 对照')
      updateProductDetailSearch({panel:null,field:null},true)
    }
  },[activeId,active,activeQuery.isSuccess,operation,panel])
  useEffect(()=>{if(activeId&&!dialog.current?.open)dialog.current?.showModal();if(!activeId&&dialog.current?.open)dialog.current?.close()},[activeId])
  const action = useMutation({mutationFn:async({name,records}:{name:string;records:Selection[]})=>{
    setError('')
    return productBatchPost(`tasks/${taskId}/actions`,{action:name,record_ids:records.map(r=>r.record_id),revisions:Object.fromEntries(records.map(r=>[r.record_id,r.revision]))})
  },onSuccess:async()=>{setSelected(new Map());await refresh()},onError:e=>setError(describeError(e))})
  const saveTechnicalImage = useMutation({
    onMutate:()=>{setError('');setEditNotice('')},
    mutationFn:({scope,mode,records}:{scope:typeof technicalScope;mode:typeof technicalMode;records:Selection[]}) =>
      productBatchPost<{generating:number}>(`tasks/${taskId}/technical-image`, {
        scope, mode, revisions:scope==='selected'?Object.fromEntries(records.map(row=>[row.record_id,row.revision])):{},
      }),
    onSuccess: async ({generating}, {scope}) => {
      setEditNotice(`${scope==='batch'?'已保存批次默认':'已保存所选 SKU 的图片方式'}${generating?`，已提交 ${generating} 条重新生成`:''}`)
      await refresh()
    },
    onError:error=>setError(describeError(error)),
  })
  const confirmEffect = useMutation({
    onMutate:()=>setError(''),
    mutationFn:({reason,records}:{reason:string;records:Selection[]})=>
      productBatchPost<{records:Selection[]}>(`tasks/${taskId}/confirm-main-png-effect`,{
        reason, record_ids:records.map(r=>r.record_id), revisions:Object.fromEntries(records.map(r=>[r.record_id,r.revision])),
      }),
    onSuccess:async result=>{
      setSelected(current=>{
        const next=new Map(current)
        for(const row of result.records)if(next.has(row.record_id))next.set(row.record_id,row)
        return next
      })
      await refresh()
    },
    onError:e=>setError(describeError(e)),
  })
  const edit = useMutation({
    onMutate:()=>{setError('');setEditNotice('')},
    mutationFn:({recordId,body}:ReviewSubmission)=>productBatchPost<{queued:boolean}>(`tasks/${taskId}/records/${recordId}`,body),
    onSuccess:({queued},{recordId,sku,session})=>{
      setEditNotice(`${sku} 的修改已保存，${queued?'正在排队生成':'正在生成'}`)
      if (dialogSession.current === session && new URLSearchParams(window.location.search).get('record') === recordId) closeComparison(true)
      void query.refetch()
    },
    onError:(error,{sku})=>setError(`${sku} 保存失败。${describeError(error)}`),
  })
  const draftsToSave = Object.entries(cropDrafts).filter(([id])=>
    !choices.some(choice=>choice.id===id&&choice.decision==='exclude'))
  const invalidCrop = draftsToSave.some(([,draft])=>!draft.valid)
  const invalidCaption = Object.values(captionDrafts).some(lines=>lines.some(text=>!text.trim()))
  const pendingChoice = choices.some(choice=>choice.decision==='pending'&&!active?.assets.find(asset=>asset.id===choice.id)?.technical_image_excluded)
  const saveImageEdits = ()=>{
    if (!active) return
    edit.mutate({recordId:active.record_id,sku:active.sku,session:dialogSession.current,body:{
      revision:active.revision,
      images:choices.map(choice=>({...choice,...(captionDrafts[choice.id]!==undefined?{captions:captionDrafts[choice.id]}:{})})),
      crops:draftsToSave.map(([id,draft])=>({
        box:draft.box,anchor:draft.anchor,asset_id:active.assets.some(a=>a.id===id)?id:'',
        fixed_width:draft.fixed_width,
        ...(draft.device_box !== undefined ? {technical_bounds:true,device_box:draft.device_box} : {}),
      })),
      image_placements:placementPlans.map(({matches,...plan})=>plan),
      source_exclusions:sourceExclusions,
    }})
  }
  const originalUpload = useMutation({mutationFn:({files,id}:{files:File[];id?:string})=>uploadProductBatchOriginals(taskId,files,id),onSuccess:async()=>{await refresh()},onError:e=>setError(describeError(e))})
  const saveHeight = useMutation({
    onMutate:()=>{setError('');setEditNotice('')},
    mutationFn:({recordId,body}:ReviewSubmission)=>
      productBatchPost<{queued:boolean}>(`tasks/${taskId}/records/${recordId}/main-png-height`,body),
    onSuccess:({queued},{recordId,sku,session})=>{
      setEditNotice(`${sku} 的图片高度调整已保存，${queued?'正在排队生成':'正在生成'}`)
      if (dialogSession.current === session && new URLSearchParams(window.location.search).get('record') === recordId) closeComparison(true)
      void query.refetch()
    },
    onError:(error,{sku})=>setError(`${sku} 的透图调整保存失败。${describeError(error)}`),
  })
  const selectAll = useMutation({mutationFn:()=>getProductBatch(taskId,{search,status:filter,selection_only:true}),
    onSuccess:result=>setSelected(new Map(result.records.filter(r=>r.status!=='publishing').map(r=>[r.record_id,r]))),onError:e=>setError(describeError(e))})
  const selectImageOnly = useMutation({mutationFn:()=>getProductBatch(taskId,{status:'interface_image_only',selection_only:true}),
    onSuccess:result=>{setSearch('');setFilter('interface_image_only');setSelected(new Map(result.records.map(r=>[r.record_id,r])))},onError:e=>setError(describeError(e))})
  const initialSelectionApplied=useRef(false)
  useEffect(()=>{
    if(data?.id&&!initialSelectionApplied.current&&new URLSearchParams(window.location.search).get('select')==='interface_image_only'){
      initialSelectionApplied.current=true
      selectImageOnly.mutate()
      updateProductDetailSearch({select:null},true)
    }
  },[data?.id])
  const [selectionLoaded,setSelectionLoaded]=useState('')
  useEffect(()=>{try {const saved=JSON.parse(localStorage.getItem(`batch-selection:${taskId}`)||'[]');setSelected(new Map(saved.map((r:Selection)=>[r.record_id,r])))}catch{}setSelectionLoaded(taskId)},[taskId])
  useEffect(()=>{if(selectionLoaded===taskId)localStorage.setItem(`batch-selection:${taskId}`,JSON.stringify(Array.from(selected.values())))},[selected,taskId,selectionLoaded])
  const effectReason = pendingEffectReasons[filter]
  const effectCandidates = useQuery({
    queryKey:['product-batch-effect-candidates',taskId,filter,data?.operation],
    queryFn:()=>getProductBatch(taskId,{status:filter,selection_only:true}),
    enabled:Boolean(effectReason),
    staleTime:0,
    refetchOnMount:'always',
  })
  const imageBusy = edit.isPending || active?.image_editable === false
  const useTechnicalPng = active?.rendered_technical_image?.mode==='png' && active?.assets.some(asset=>asset.source_kind==='main_png'&&choices.some(choice=>
    choice.id===asset.id&&choice.anchor==='技术参数'&&['keep','replace'].includes(choice.decision)))
  const busy = Boolean(operation)||action.isPending||confirmEffect.isPending||edit.isPending||saveHeight.isPending||saveTechnicalImage.isPending||originalUpload.isPending||selectAll.isPending||selectImageOnly.isPending||Boolean(effectReason&&effectCandidates.isFetching)
  const hasImageEdits = cropId !== null || discardOpen || sourceExclusions !== null || Object.keys(cropDrafts).length > 0
    || Object.keys(captionDrafts).length > 0
    || placementPlans.length > 0 || choices.some(choice=>active?.assets.some(asset=>asset.id===choice.id
      && (asset.anchor!==choice.anchor || asset.decision!==choice.decision)))
  const finished = Boolean(data?.total)&&data!.total===(data!.counts.published||0)+(data!.counts.excluded||0)
  const filtered = data?.records||[]
  const filteredTotal = data?.filtered_total||0
  useEffect(()=>setPage(0),[search,filter])
  const currentPage = data ? data.page-1 : page
  const chosen = Array.from(selected.values())
  const showReextract = data?.request.image_source_mode==='extract'||chosen.some(r=>r.image_source_mode==='extract')
  const hasExistingMode = chosen.some(r=>(r.image_source_mode||data?.request.image_source_mode)==='existing')
  const effectRows = new Map((effectCandidates.data?.records||[]).map(row=>[row.record_id,row]))
  const confirmable = effectReason ? chosen.filter(r=>effectRows.get(r.record_id)?.revision===r.revision)
    .map(r=>effectRows.get(r.record_id)!) : []
  const staleEffectSelection = effectReason ? chosen.filter(r=>r.issues.includes(effectReason)
    && effectRows.get(r.record_id)?.revision!==r.revision).length : 0
  const comparisonView = effectReason ? 'original' : view
  const approvable = chosen.filter(r=>['needs_review','approved'].includes(r.status)&&!r.issues.length)
  const publishable = chosen.filter(r=>['approved','publish_failed'].includes(r.status))
  const changeSource = useMutation({mutationFn:(data_source:string)=>productBatchPost(`tasks/${taskId}/data-source`,{data_source}),onSuccess:async()=>{setSelected(new Map());closeComparison();await refresh()},onError:(e:any)=>setError(describeError(e))})
  const toggle = (record:ProductBatchRecord)=>setSelected(current=>{const next=new Map(current);next.has(record.record_id)?next.delete(record.record_id):next.set(record.record_id,{record_id:record.record_id,revision:record.revision,status:record.status,issues:record.issues,sku:record.sku,product_model:record.product_model,image_source_mode:record.image_source_mode});return next})
  // 准备中可能读到旧文件；完成后切换缓存地址，展示本轮生成结果。
  const image = (path:string,alt:string,height='h-36',revision=active?.revision||0,status=active?.status||'')=>path?<img loading="lazy" decoding="async" src={`${productBatchFile(taskId,path,revision)}&status=${status}`} alt={alt} className={`${height} w-full object-contain bg-white`}/>:<div className={`${height} flex items-center justify-center bg-slate-100 text-xs text-amber-800`}>{alt==='标注图'&&data?.request.image_source_mode==='existing'?'已有附件模式，不重新裁图':status==='preparing'?`正在${alt==='原拼接图'?'查找原拼接图':`准备${alt}`}…`:`缺少${alt}`}</div>
  const cardSource = (record:ProductBatchRecord)=>comparisonView==='annotated'?record.annotated:comparisonView==='images'?(record.assets.find(a=>a.decision==='keep')?.path||''):record.original
  const updateChoice = (id:string,patch:Partial<Choice>)=>{
    setPlacementPlans(current=>current.filter(plan=>!plan.matches.some(row=>row.record_id===activeId&&row.asset_id===id)))
    setChoices(current=>current.map(c=>c.id===id?{...c,...patch}:c))
    if(patch.anchor!==undefined)setCropDrafts(current=>current[id]?{...current,[id]:{...current[id],anchor:patch.anchor!,valid:current[id].valid&&Boolean(patch.anchor)&&parseParameterPath(patch.anchor!).length<=2}}:current)
  }
  const stagePlacement = (plan:ProductImagePlacementPlan)=>{
    const ids = new Set(plan.matches.filter(row=>row.record_id===activeId).map(row=>row.asset_id))
    setChoices(current=>current.map(choice=>ids.has(choice.id)?{...choice,anchor:plan.anchor,decision:'keep'}:choice))
    setCropDrafts(current=>Object.fromEntries(Object.entries(current).map(([id,draft])=>[id,ids.has(id)?{...draft,anchor:plan.anchor}:draft])))
    setPlacementPlans(current=>[...current.filter(old=>old.asset_id!==plan.asset_id),plan])
  }
  const fileInput = (id?:string)=><label className="cursor-pointer rounded border bg-white px-2 py-1 text-xs">{originalUpload.isPending?'补齐中…':id?'补齐此SKU原图':'批量补齐原图（文件名含SKU）'}<input disabled={busy} type="file" multiple={!id} accept="image/png,image/jpeg,image/webp" className="sr-only" onChange={e=>{const files=Array.from(e.target.files||[]);if(files.length)originalUpload.mutate({files,id});e.target.value=''}}/></label>
  return <main className="min-h-dvh bg-slate-100 text-slate-950">
    <header className="sticky top-0 z-20 border-b bg-white/95 px-4 py-3 shadow-sm">
      <label className="block text-sm">审核数据来源<select aria-label="审核数据来源" className="ml-2 rounded border p-2" value={data?.request.data_source||'test'} disabled={!data||Boolean(data.operation)||changeSource.isPending} onChange={e=>changeSource.mutate(e.target.value)}><option value="main">主分支</option><option value="test">测试分支</option></select><span className="ml-2 text-xs text-slate-500">切换后需重新准备生成并审核</span></label>
      <div className="flex flex-wrap items-center justify-between gap-2"><div><Link href="/product-detail-generator" className="text-xs text-blue-700">← 参数图生成</Link><h1 className="text-lg font-bold">{data?.name||'批量参数图审核'}</h1></div><div className="text-xs">{data?.request.image_source_mode==='existing'?'使用已有附件':'重新提取图片'} · {data?.total||0} 条 · {data?.operation?`正在${data.operation==='publish'?'写回':data.operation==='reextract'?'重新提取图片并生成':'处理'}`:finished?'本批已完成':'等待审核'}</div></div>
      <div className="my-2 flex flex-wrap gap-3 text-xs">{Object.entries(data?.counts||{}).map(([status,count])=><span key={status}>{statusNames[status]||status} {count}</span>)}</div>
      {data?.technical_image_enabled && <div className="mb-2 flex flex-wrap items-center gap-2 text-xs">
        <label>技术参数图片
          <select className="ml-2 rounded border p-1.5" value={technicalMode} disabled={busy}
            onChange={event=>setTechnicalMode(event.target.value as typeof technicalMode)}>
            {Object.entries(technicalImageNames).map(([mode,label])=><option key={mode} value={mode}>{label}</option>)}
            {technicalScope==='selected' && <option value="inherit">跟随批次默认</option>}
          </select>
        </label>
        <label>应用范围
          <select className="ml-2 rounded border p-1.5" value={technicalScope} disabled={busy} onChange={event=>{
            const scope = event.target.value as typeof technicalScope
            setTechnicalScope(scope)
            if(scope==='batch' && technicalMode==='inherit') setTechnicalMode(data.technical_image_default??'screenshot')
          }}>
            <option value="selected">仅已勾选 SKU</option>
            <option value="batch">批次默认</option>
          </select>
        </label>
        <Button size="sm" variant="outline" disabled={busy||(technicalScope==='selected'&&(!chosen.length||hasExistingMode))}
          onClick={()=>saveTechnicalImage.mutate({scope:technicalScope,mode:technicalMode,records:chosen})}>
          {technicalScope==='batch'?'保存批次默认':`应用到已勾选 SKU${chosen.length?`（${chosen.length} 条）`:''}`}
        </Button>
        <span className="text-slate-600">当前批次默认 · {technicalImageNames[data.technical_image_default??'screenshot']}</span>
      </div>}
      <div className="flex flex-wrap items-center gap-2 text-xs">
        <input aria-label="搜索SKU" className="rounded border px-2 py-1.5" placeholder="搜索SKU / 型号 / 名称" value={search} onChange={e=>setSearch(e.target.value)}/>
        <select aria-label="审核筛选" className="rounded border p-1.5" value={filter} onChange={e=>setFilter(e.target.value)}><option value="all">全部（异常优先）</option><option value="abnormal">有问题或提示</option><option value="interface_image_only">接口说明仅有图片</option><optgroup label="批量处理待处理项">{Object.entries(pendingEffectReasons).map(([key,reason])=><option key={key} value={key}>待处理 · {reason}</option>)}</optgroup>{Object.entries(statusNames).map(([key,name])=><option key={key} value={key}>{name}</option>)}</select>
        <select aria-label="审核密度" className="rounded border p-1.5" value={columns} onChange={e=>setColumns(Number(e.target.value))}><option value={1}>单列宽幅对照</option><option value={2}>两列清晰对照</option><option value={4}>四列密集对照</option><option value={6}>六列密集对照</option></select>
        <select aria-label="对照内容" className="rounded border p-1.5" value={comparisonView} disabled={Boolean(effectReason)} onChange={e=>updateProductDetailSearch({view:e.target.value==='original'?null:e.target.value})}><option value="original">原拼接图 / 生成图</option><option value="annotated">标注图 / 生成图</option><option value="images">图片区域 / 生成图</option></select>
        {fileInput()}
        <Button size="sm" variant="outline" disabled={busy||!filteredTotal} onClick={()=>selectAll.mutate()}>选中筛选全部{filteredTotal}条（跨页）</Button>
        <Button size="sm" variant="outline" disabled={busy||!data} onClick={()=>selectImageOnly.mutate()}>勾选接口说明仅有图片</Button>
        <Button size="sm" variant="outline" disabled={!selected.size} onClick={()=>setSelected(new Map())}>清空选择</Button>
        <b>已选{chosen.length} · 可通过{approvable.length} · 可写回{publishable.length}</b>
      </div>
      <div className="mt-2 flex flex-wrap items-center gap-2">
        {effectReason?<Button size="sm" variant="outline" disabled={busy||!confirmable.length}
          onClick={()=>confirmEffect.mutate({reason:filter,records:confirmable})}>确认当前效果（{confirmable.length} 条）</Button>:null}
        <Button size="sm" disabled={busy||!approvable.length} onClick={()=>action.mutate({name:'approve',records:approvable})}>批量通过 {approvable.length} 条</Button>
        <Button size="sm" variant="outline" disabled={busy||!chosen.length} onClick={()=>action.mutate({name:'exclude',records:chosen})}>批量排除</Button>
        <Button size="sm" variant="outline" title="重新生成选中的记录，生成后需重新审核" disabled={busy||!chosen.length} onClick={()=>action.mutate({name:'prepare',records:chosen})}>重新生成参数图{chosen.length ? `（${chosen.length} 条）` : ''}</Button>
        {showReextract?
          <Button size="sm" variant="outline" title={hasExistingMode?'请取消勾选使用已有附件的记录':'重选透图并重裁自动图片，保留人工截图与归属。完成后需重新审核'} disabled={busy||!chosen.length||hasExistingMode} onClick={()=>action.mutate({name:'reextract',records:chosen})}>重新提取图片并生成{chosen.length ? `（${chosen.length} 条）` : ''}</Button>:null}
        <Button size="sm" disabled={busy||!publishable.length} onClick={()=>action.mutate({name:'publish',records:publishable})}>确认写回已通过的 {publishable.length} 条</Button>
        {data?.counts.published?<Button size="sm" variant="outline" disabled={busy} onClick={()=>action.mutate({name:'sync_views',records:[]})}>重试结果列顺序与空页隐藏</Button>:null}
        <span className="text-xs text-slate-500">写回更新{(data?.output_fields||['参数图']).join('、')}与分页，只有提取模式会写入已确认的新裁图；原参数值不改。</span>
      </div>
      {(error||query.error||data?.error)?<p role="alert" className="mt-2 text-sm text-red-700">{error||data?.error||describeError(query.error)}</p>:null}
      {editNotice?<p role="status" className="my-2 text-sm text-blue-800">{editNotice}</p>:null}
      {data?.source_task_id?<Link className="text-xs text-blue-700 underline" href={`/product-detail-generator/batch/${data.source_task_id}`}>查看来源批次</Link>:null}
      <SkuRerun key={taskId} taskId={taskId} disabled={busy||!data}/>
      <FillRerun taskId={taskId} data={data} selectedRecords={chosen} disabled={busy||!data} onChange={refresh}/>
    </header>
    {data?.original_matches.some(m=>m.status==='unmatched')?<div className="m-4 rounded border border-amber-300 bg-amber-50 p-2 text-sm">未关联原图：{data.original_matches.filter(m=>m.status==='unmatched').map(m=>m.filename).join('、')}，请在对应卡片中单独补齐。</div>:null}
    <p className="px-4 pt-3 text-xs text-slate-600">原图与生成图顶部对齐、按宽度完整展开，仅显示高度超过6000像素的极长图需要在图内滚动；可切换多列，窄屏自动单列。</p>
    {effectReason?<p className="px-4 pt-2 text-sm text-slate-700">本次仅确认「{effectReason}」。{filteredTotal ? `共 ${filteredTotal} 条待确认。` : '当前没有这一类待处理记录。'}</p>:null}
    {effectReason && staleEffectSelection ? <p className="px-4 pt-2 text-sm text-amber-800">有 {staleEffectSelection} 条旧勾选已变化或不再符合此原因，请重新选择当前筛选结果。</p> : null}
    <section className="grid grid-cols-1 gap-3 p-4 lg:[grid-template-columns:repeat(var(--review-columns),minmax(0,1fr))]" aria-label="SKU批量对照卡片" style={{'--review-columns':columns} as CSSProperties}>
      {filtered.map(record=><article data-testid="batch-sku-card" key={record.record_id} className={`overflow-hidden rounded-lg border bg-white ${record.issues.length?'border-amber-400':record.status==='published'?'border-green-500':'border-slate-200'}`}>
        {record.extraction_outdated?<p className="bg-amber-50 px-2 py-1 text-xs text-amber-800">裁图使用旧规则。重新生成参数图时会更新仍按自动规则处理的裁图，保留人工截图与归属。</p>:null}
        <div className="flex items-center gap-2 px-2 py-1 text-xs"><input aria-label={`选择SKU ${record.sku}`} type="checkbox" disabled={busy||record.status==='publishing'} checked={selected.has(record.record_id)} onChange={()=>toggle(record)}/><b className="min-w-0 flex-1 truncate" title={`${record.sku} ${record.product_model}`}>{record.sku||'缺少SKU'} {record.product_model}</b><span>{statusNames[record.status]}</span></div>
        <div className="grid w-full grid-cols-2 gap-px bg-slate-200">{[[comparisonView==='images'?'图片区域':comparisonView==='annotated'?'标注图':'原拼接图',cardSource(record)],['生成图',record.generated]].map(([label,path])=><section key={label} className="min-w-0 bg-white"><h2 className="border-b px-2 py-1 text-xs font-medium text-slate-600">{label}{label==='生成图'?` · ${record.pages.length}页`:''}</h2><div role="region" aria-label={`SKU ${record.sku} ${label}对照`} tabIndex={0} className="max-h-[6000px] overflow-auto overscroll-contain focus-visible:outline focus-visible:outline-2 focus-visible:outline-blue-500">{image(path,label,'h-auto',record.revision,record.status)}</div></section>)}</div>
        {filter==='png_height_out_of_range'&&record.main_png_sizing?<p className="px-2 pt-2 text-sm">
          原图设备高度 {record.main_png_sizing.reference_height ?? '未知'} px · 当前透图显示高度 {record.main_png_sizing.rendered_height ?? record.main_png_sizing.display_height} px
        </p>:null}
        {Boolean(record.main_png_confirmed_issues?.length)?<p className="px-2 pt-2 text-xs text-emerald-700">已确认当前效果 · {record.main_png_confirmed_issues?.join('、')}</p>:null}
        <div className="min-h-10 px-2 py-1 text-[11px]"><p>图片 {record.image_count} · 裁图 {record.crop_count} · 版本 {record.revision}</p><p className={`truncate ${record.issues.length?'text-amber-800':'text-slate-500'}`} title={[...record.issues,...record.warnings].join('；')}>{record.issues[0]||(record.status==='publishing'?record.publish_stage:'')||record.warnings[0]||'可放大核对图片范围、标题和字段'}</p></div>
        <Button size="sm" variant="outline" className="m-2 mt-0" aria-label={`放大对照SKU ${record.sku}`} onClick={()=>openComparison(record.record_id)}>查看裁图与映射</Button>
        {record.main_png_sizing?.issue && record.main_png_sizing.editable && record.generated
          ? <Button size="sm" variant="outline" className="mb-2" disabled={saveHeight.isPending} aria-label={`调整透图 SKU ${record.sku}`}
              onClick={()=>{setError('');openComparison(record.record_id,true)}}>调整透图</Button> : null}
      </article>)}
    </section>
    <footer className="flex items-center justify-center gap-4 pb-6 text-sm"><Button variant="outline" disabled={!currentPage} onClick={()=>setPage(currentPage-1)}>上一页</Button><span>第{currentPage+1}/{Math.max(1,Math.ceil(filteredTotal/24))}页 · 筛选{filteredTotal}条 · 每页24条</span><Button variant="outline" disabled={(currentPage+1)*24>=filteredTotal} onClick={()=>setPage(currentPage+1)}>下一页</Button></footer>
    <dialog ref={dialog} onCancel={e=>{e.preventDefault();closeComparison()}}
      onPointerDownCapture={e=>{dialogBackdropPress.current=e.button===0&&e.target===e.currentTarget}}
      onPointerUpCapture={e=>{dialogBackdropPress.current=dialogBackdropPress.current&&e.target===e.currentTarget}}
      onPointerCancel={()=>{dialogBackdropPress.current=false}}
      onClick={e=>{
        const close=e.target===e.currentTarget&&dialogBackdropPress.current
        dialogBackdropPress.current=false
        if(close)closeComparison()
      }} className="m-auto max-h-[94vh] w-[96vw] max-w-none overflow-auto rounded-xl border p-0 backdrop:bg-black/50">
      {active?<div className="p-4"><div className="sticky top-0 z-10 flex items-center justify-between gap-3 bg-white py-2"><h2 className="font-bold">SKU {active.sku} · {statusNames[active.status]} · 版本{active.revision}{active.last_published_revision!=null&&active.status!=='published'?" · 上一版已写回":null}</h2><div className="flex items-center gap-2">{fileInput(active.record_id)}<Button size="sm" variant="outline" onClick={()=>updateProductDetailSearch({zoom:zoom?null:'1'},true)}>{zoom?'缩回整图':'放大读字'}</Button><Button size="sm" variant="outline" onClick={()=>closeComparison()}>关闭对照</Button></div></div>
        <p className="mb-2 text-sm text-amber-800">{[...active.issues,...active.warnings].join('；')}</p>{error?<p role="alert" className="mb-2 text-sm text-red-700">{error}</p>:null}
        {active.image_source_mode==='extract' && <p className="mb-2 text-xs text-slate-600">
          技术参数图片 · {technicalImageNames[active.technical_image_mode??'screenshot']} · {active.technical_image_override?'SKU 单独设置':'批次默认'}
        </p>}
        {active.obsolete_image_fields?.length ? <p className="mb-2 text-sm text-amber-800">重新写回时将清理上一版的 {active.obsolete_image_fields.join('、')} 及对应的旧图注。</p> : null}
        {panel==='template' && active.template_editable ? <BatchSkuTemplateEditor key={active.record_id}
          taskId={taskId} record={active} busy={busy} onClose={()=>updateProductDetailSearch({panel:null,field:null})}
        onSaved={async()=>{updateProductDetailSearch({panel:null,field:null});await refresh()}}/> : panel==='height' && (active.main_png_sizing || active.screenshot_sizing) ? <MainPngHeightEditor key={`${active.record_id}-${active.revision}`}
          taskId={taskId} record={active} screenshot={Boolean(active.screenshot_sizing)} busy={saveHeight.isPending||!(active.main_png_sizing || active.screenshot_sizing)?.editable}
          onSave={(height,crop)=>saveHeight.mutate({recordId:active.record_id,sku:active.sku,session:dialogSession.current,body:{revision:active.revision,height,crop:active.screenshot_sizing?null:crop,screenshot:Boolean(active.screenshot_sizing)}})}
          onClose={()=>updateProductDetailSearch({panel:null})}/> : <>
        {active.timings&&Object.keys(active.timings).length?<details className="mb-3 rounded border p-2 text-xs"><summary>本SKU处理耗时（累计）</summary><dl className="mt-2 grid grid-cols-2 gap-1">{Object.entries(active.timings).map(([stage,timing])=><div key={stage}><dt className="inline">{timingNames[stage]||stage}：</dt><dd className="inline">{timing.seconds.toFixed(2)}秒 · {timing.calls}次{stage === "render" && timing.last_seconds !== undefined ? `（最近一次 ${timing.last_seconds.toFixed(2)} 秒）` : null}</dd></div>)}</dl></details>:null}
        <div className="grid grid-cols-3 gap-3">{[['原拼接图',active.original],['编号标注图',active.annotated],['生成完整长图',active.generated]].map(([label,path])=><section key={label} className="rounded border p-2"><h3 className="text-sm font-semibold">{label}</h3><div className="max-h-[65vh] overflow-auto">{path?<img src={`${productBatchFile(taskId,path,active.revision)}&status=${active.status}`} alt={label} className={zoom?'w-full':'h-[60vh] w-full object-contain object-top'}/>:<p className="p-6 text-sm text-slate-500">{label==='编号标注图'&&data?.request.image_source_mode==='existing'?'已有附件模式，不重新裁图':active.status==='preparing'?'正在处理，完成后自动显示…':'暂无图片'}</p>}</div></section>)}</div>
        <div className="my-3 flex flex-wrap items-center gap-3"><h3 className="mr-auto font-semibold">编号图片、识别标题与映射位置</h3>
          {active.global_image_path_rules && <Button variant="outline" onClick={()=>showPanel('image-paths')}>图片路径</Button>}
          {active.template_editable && <Button variant="outline" disabled={busy||hasImageEdits} onClick={()=>showPanel('order')}>字段与图片排序</Button>}
          {active.template_editable ? <Button variant="outline" disabled={busy||hasImageEdits} onClick={()=>{setError('');showPanel('template')}}>用此 SKU 编辑模板</Button> : null}
          {active.main_png_sizing?.editable && active.generated ? <Button variant="outline" disabled={imageBusy||saveHeight.isPending||hasImageEdits} onClick={()=>{setError('');showPanel('height')}}>调整透图</Button> : null}
          {active.screenshot_sizing?.editable && active.generated ? <Button variant="outline" disabled={imageBusy||saveHeight.isPending||hasImageEdits} onClick={()=>{setError('');showPanel('height')}}>调整截图高度</Button> : null}
          <Button variant="outline" disabled={imageBusy||!canCrop} onClick={()=>{setDiscardOpen(false);setCropId((active.assets.find(hasTechnicalBounds)||active.assets.find(canEditCrop))?.id||nextCropDraftId())}}>修改截图与图片归属</Button><Button variant="outline" disabled={imageBusy||!canCrop} onClick={()=>{setCropId(null);setDiscardOpen(true)}}>舍弃误拼区域</Button></div>
        {active.caption_replacements && <Button variant="outline" disabled={imageBusy||hasImageEdits} onClick={()=>showPanel('captions')}>敏感词替换</Button>}
        {panel==='captions' && active.caption_replacements && <CaptionReplacementsEditor key={activeId} initial={active.caption_replacements} disabled={imageBusy||hasImageEdits} onSaved={refresh}/>}
        {panel==='image-paths' && active.global_image_path_rules && <ImagePathRulesEditor key={activeId} taskId={taskId} record={active} onSaved={refresh}/>}
        {panel==='order' && active.template_editable && <OrderEditor key={`order-${activeId}-${active.revision}`} taskId={taskId} record={active} busy={busy} onClose={()=>updateProductDetailSearch({panel:null})} onSaved={async()=>{updateProductDetailSearch({panel:null});setEditNotice('排序已保存，正在生成当前 SKU；其他记录在下次生成时应用。');await refresh()}}/>}
        {!!active.field_mapping_sources?.length && activeQuery.data && <BatchFieldMappingEditor
          key={`${active.record_id}-${active.revision}`} record={active}
          localOnly={data?.request.data_source==='main'}
          busy={busy||hasImageEdits||active.editable===false}
          onSave={(source,target)=>edit.mutate({recordId:active.record_id,sku:active.sku,session:dialogSession.current,body:{
            revision:active.revision,mapping_version:activeQuery.data.mapping_version,
            source_mapping:{source_path:source,target_path:target},
          }})}/>}
        {discardOpen?<SourceDiscardEditor record={active} busy={imageBusy} source={`${productBatchFile(taskId,active.original,active.revision)}&status=${active.status}`}
          onStage={area=>{setSourceExclusions([...exclusions,area]);setDiscardOpen(false)}} onCancel={()=>setDiscardOpen(false)}/>:null}
        {exclusions.map((area,index)=><details className="my-2 rounded border p-2 text-xs" key={index}>
          <summary>舍弃区域 {index+1} · {area.box.join('，')} · {area.source_paths.length} 个历史字段</summary>
          <ul className="my-2">{area.source_paths.map(path=><li key={path}>{path}</li>)}</ul>
          <Button size="sm" variant="outline" disabled={imageBusy||!canCrop} onClick={()=>setSourceExclusions(exclusions.filter((_,i)=>i!==index))}>撤销此区域舍弃</Button>
        </details>)}
        {cropId!==null?<CropEditor key={`${activeId}-${cropId}-${active.revision}`} source={`${productBatchFile(taskId,active.original,active.revision)}&status=${active.status}`} initialBox={cropDrafts[cropId]?.box||cropAsset?.source_box} initialAnchor={technicalBounds?cropAsset!.anchor:cropDrafts[cropId]?.anchor||choices.find(c=>c.id===cropId)?.anchor||cropAsset?.anchor||(!cropAsset?'技术参数':'')} paths={active.field_options} busy={imageBusy}
            technicalBounds={technicalBounds} newCrop={!cropAsset} rowCropTrial={taskId === trialBatchId} initialDeviceBox={cropDrafts[cropId]?.device_box??cropAsset?.device_box} initialFixedWidth={cropDrafts[cropId]?.fixed_width??!cropAsset?.free_width} hasDraft={Boolean(cropDrafts[cropId])}
            controls={<div className="my-2 flex flex-wrap items-center gap-2">
              <label className="flex items-center gap-2 text-sm">选择要修改的截图
                <select value={cropId} onChange={e=>setCropId(e.target.value)} className="rounded border bg-white p-2" disabled={imageBusy}>
                  {active.assets.map((a,i)=>canEditCrop(a)?<option key={a.id} value={a.id}>图片{i+1}{a.anchor?` · ${a.anchor}`:''}{cropDrafts[a.id]?'（已修改）':''}</option>:null)}
                  {Array.from(new Set([...Object.keys(cropDrafts).filter(id=>!active.assets.some(a=>a.id===id)),...(!cropAsset?[cropId]:[])])).map((id,i)=><option key={id} value={id}>新增截图{i+1}</option>)}
                </select>
              </label>
              <Button variant="outline" disabled={imageBusy} onClick={()=>setCropId(nextCropDraftId())}>新增一张截图</Button>
              <Button variant="outline" disabled={imageBusy} onClick={()=>{setCropDrafts(current=>{const next={...current};delete next[cropId];return next});if(cropAsset)updateChoice(cropId,{anchor:cropAsset.anchor});setCropId(null)}}>撤销本张修改</Button>
            </div>}
            onDraftChange={draft=>{setCropDrafts(current=>({...current,[cropId]:draft}));if(cropAsset&&!technicalBounds)updateChoice(cropId,{anchor:draft.anchor})}}
            onSave={()=>setCropId(null)} onCancel={()=>setCropId(null)}/>:null}
        {Object.keys(cropDrafts).length>0?<p className="my-2 text-sm text-blue-800">已保留 {Object.keys(cropDrafts).length} 张截图修改草稿，尚未生成。<Button variant="outline" size="sm" onClick={()=>{setCropDrafts({});setCropId(null);setPlacementPlans([]);setChoices(active.assets.map(a=>({id:a.id,anchor:a.anchor,decision:a.decision})))}} disabled={imageBusy}>放弃本次图片修改</Button></p>:null}
        <div className="grid gap-3 md:grid-cols-3 xl:grid-cols-4">{active.assets.map((asset,index)=>{
          const choice=choices.find(c=>c.id===asset.id)
          const rendered=active.rendered_technical_image
          const screenshotSelected=rendered?.mode==='screenshot' && rendered.asset_id===asset.id
          const screenshotIncludesCaption=screenshotSelected && rendered.path===asset.original_crop && !asset.device_bounds_only
          const alternatePng=rendered?.mode==='screenshot' && asset.source_kind==='main_png' && asset.anchor==='技术参数'
          if(alternatePng && !screenshotSelected) return null
          const draft=cropDrafts[asset.id]
          const showCaptions=(!alternatePng || screenshotSelected) && !screenshotIncludesCaption
          const previewPath=screenshotSelected?rendered.path:asset.path
          const title=screenshotSelected?(previewPath===asset.device_crop?'技术参数设备截图':screenshotIncludesCaption?'完整原截图':'技术参数截图'):
            asset.origin==='existing'?'飞书已有附件':asset.source_kind==='main_png'?'主图透图':'本轮提取图片'
          return <section key={asset.id} className="rounded border p-2 text-xs">
            <p className="font-bold">#{index+1} {title}</p>
            {asset.technical_image_excluded && <p className="my-1 font-medium text-blue-800">不使用图片：本图及图注已从生成图排除，原素材留作对照。</p>}
            {screenshotSelected && <p className="my-1 font-medium text-emerald-700">当前生成图使用此截图</p>}
            {asset.reextract_conflict&&asset.decision==='pending'?<p className="my-1 font-medium text-amber-800">重提取后待确认</p>:null}
            {draft ? <><p className="my-1 text-blue-800">截图修改草稿（尚未保存）</p><DraftImage source={`${productBatchFile(taskId,active.original,active.revision)}&status=${active.status}`} draft={draft}/></>
              : image(previewPath,screenshotSelected?'当前技术参数截图':`图片${index+1}`)}
            {asset.source_name&&!alternatePng?<p className="my-1 break-all">源文件：{asset.source_name}</p>:null}<p className="my-1 break-all">识别标题：{asset.title||'未识别'}</p><label className="block">所属层级<select aria-label={`图片${index+1}所属层级`} disabled={imageBusy||active.editable===false} className="my-1 w-full rounded border p-1" value={choice?.anchor||''} onChange={e=>updateChoice(asset.id,{anchor:e.target.value})}><option value="">待人工指定</option>{choice?.anchor && cropDrafts[asset.id]?.valid && !active.field_options.includes(choice.anchor) ? <option value={choice.anchor}>{choice.anchor}（新增图片标题）</option> : null}{active.field_options.map(path=><option key={path}>{path}</option>)}</select></label><select aria-label={`图片${index+1}处理决定`} disabled={imageBusy||active.editable===false} className="w-full rounded border p-1" value={choice?.decision||'keep'} onChange={e=>updateChoice(asset.id,{decision:e.target.value})}><option value="pending">待确认</option><option value="keep">保留</option><option value="exclude">排除</option>{asset.origin==='extracted'?<>{active.assets.some(other=>other.origin==="existing"&&other.anchor===choice?.anchor)?<option value="use_existing">沿用本层级已有附件</option>:null}<option value="replace">{asset.source_kind==='main_png'&&!screenshotSelected?'采用主图透图并替换本层级附件':'采用截图并替换本层级附件'}</option></>:null}</select>
          {useTechnicalPng && asset.source_kind!=='main_png' && choice?.anchor==='技术参数' && choice.decision==='keep'
            ? <p className="my-1 text-blue-800">技术参数优先展示主图透图，本图留作对照。</p> : null}
          {asset.original_crop && asset.original_crop !== previewPath ? <details className="my-2"><summary className="cursor-pointer">查看完整原截图</summary>{image(asset.original_crop,'完整原截图','h-auto',active.revision,active.status)}</details> : null}
          {showCaptions && asset.caption_image && asset.caption_image !== asset.original_crop ? <div className="my-2"><p>原图注 · 文字待核对</p>{image(asset.caption_image,'原图注','h-auto',active.revision,active.status)}</div> : null}
          <CaptionEditor label={`图片${index+1}图注`} disabled={imageBusy||active.editable===false||Boolean(asset.technical_image_excluded)} lines={captionDrafts[asset.id]??asset.captions?.map(line=>line.text)??[]} onChange={lines=>setCaptionDrafts(current=>({...current,[asset.id]:lines}))}/>
          {screenshotIncludesCaption?<p className="text-amber-800">完整原截图中的文字仍在图片内，新增图注将另排在图片下方。</p>:null}
          {active.image_placement?.[asset.id]?<ImagePlacementReview key={`${activeId}-${active.revision}-${asset.id}`} taskId={taskId} recordId={activeId} revision={active.revision} assetId={asset.id} info={active.image_placement[asset.id]} paths={active.field_options} busy={imageBusy||!canCrop} staged={placementPlans.find(plan=>plan.asset_id===asset.id)} onStage={stagePlacement}/>:null}
        </section>})}{Object.entries(cropDrafts).filter(([id])=>!active.assets.some(a=>a.id===id)).map(([id,draft])=><section key={id} className="rounded border p-2 text-xs"><p className="font-bold">新增截图 · 修改草稿（尚未保存）</p><DraftImage source={`${productBatchFile(taskId,active.original,active.revision)}&status=${active.status}`} draft={draft}/><p className="my-1">所属层级：{draft.anchor || '待人工指定'}</p></section>)}</div>
        {placementPlans.length?<p role="status" className="my-3 rounded border border-blue-200 bg-blue-50 p-2 text-sm text-blue-900">已暂存{placementPlans.length}个图片归属方案，涉及{new Set(placementPlans.flatMap(plan=>plan.matches.map(row=>row.record_id))).size}个SKU。点击下方“保存全部修改并生成参数图”后生效，不写飞书。{placementPlans.map(plan=><span className="mt-1 block text-xs" key={plan.asset_id}>{plan.asset_id} → {plan.anchor} · {plan.scope==='batch'?'本批同类图片':'仅当前图片'}</span>)}</p>:null}
        {Object.keys(active.new_parameters||{}).length?<section className="mt-3 rounded border border-blue-200 bg-blue-50 p-3 text-xs"><h3 className="font-semibold">以前已确认的新建文字字段</h3>{Object.entries(active.new_parameters).map(([path,value])=><p key={path} className="mt-1 break-all">{path}：{value}</p>)}</section>:null}
        <div className="mt-4 flex items-center gap-3"><Button disabled={imageBusy||active.editable===false||pendingChoice||invalidCrop||invalidCaption} onClick={saveImageEdits}>保存全部修改并生成参数图（需重新审核）</Button><span className="text-xs text-slate-500">{pendingChoice?'请先确认标为「待确认」的图片。':invalidCrop?'请补齐要保留的截图范围或归属。':invalidCaption?'请填写或删除空白图注。':'未归属的图片可选择目标层级或排除。'}</span></div>
        </>}
      </div>:activeId?<div className="space-y-2 p-4">
        <p role={activeQuery.isError?'alert':'status'}>{activeQuery.isFetching?'正在读取此 SKU…':activeQuery.error?describeError(activeQuery.error):'未找到此 SKU 的审核详情'}</p>
        <div className="flex gap-2">
          {!activeQuery.isFetching?<Button variant="outline" onClick={()=>void activeQuery.refetch()}>重新读取</Button>:null}
          <Button variant="outline" onClick={()=>closeComparison()}>关闭对照</Button>
        </div>
      </div>:null}
    </dialog>
  </main>
}
