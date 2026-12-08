'use client'

import { useEffect, useMemo, useRef, useState } from 'react'
import { getApiBase, type DesignSelector } from '@/lib/api'

export type DesignHit = DesignSelector & {
  id: string; text: string; top: number; values: Record<string, string>; imageKey?: string
}

const frameScript = String.raw`<script>
const choices = '[data-layout-kind="title"],[data-layout-kind="section-title"],[data-layout-kind="label"],[data-layout-kind="content"],[data-layout-kind="field"],[data-image-layout-key],.pdg-image-caption,.divider';
const roles = {title:'title','section-title':'section',field:'row',label:'label',content:'content'};
const byId = new Map();
function getHit(node) {
  if (!node.getClientRects().length) return null;
  const imageGroup = node.closest('[data-image-anchor]');
  const group = node.closest('[data-design-content]');
  const caption = node.classList.contains('pdg-image-caption');
  const imageKey = node.dataset.imageLayoutKey;
  if (imageGroup && !imageKey && !caption) return null;
  const role = caption ? 'caption' : imageKey ? 'image' : roles[node.dataset.layoutKind] || 'divider';
  const path = (imageGroup || node).dataset.layoutKey || '';
  if (!path || path.startsWith('@image-section:')) return null;
  const nodeStyle = getComputedStyle(node);
  const style = caption ? getComputedStyle(node.parentElement) : imageKey ? getComputedStyle(imageGroup) : nodeStyle;
  const images = imageKey ? [...imageGroup.querySelectorAll('[data-image-layout-key]')] : [];
  const imageIndex = images.indexOf(node) + 1;
  const prefix = node.querySelector(':scope > .text-prefix');
  const prefixText = prefix?.textContent || '';
  const prefixMode = !prefix ? 'none' : prefix.classList.contains('prefix-text') ? 'text'
    : ({'•':'dot','▪':'square','—':'dash'})[prefixText] || 'dot';
  const deviceStyle = imageKey && node.matches('.pdg-main-png,.pdg-device-crop') ? nodeStyle : null;
  const primaryTitle = node.dataset.designFirstImageHeading && group?.querySelector('[data-layout-kind="title"]');
  const fieldGroupStyle = role === 'row' ? getComputedStyle(node.parentElement) : null;
  const context = (imageGroup || group)?.dataset;
  const hit = {
    id: role + ':' + path + (imageKey ? ':' + imageIndex : ''),
    role, path, imageKey, content: context?.designContent || 'all', position: context?.designPosition || 'any',
    text: role === 'title' || role === 'section' ? (node.querySelector('span:last-child')?.textContent || '').trim()
      : images.length > 1 ? node.alt + '（第 ' + imageIndex + ' 张）' : '',
    top: node.getBoundingClientRect().top,
    values: { font_family:style.fontFamily.split(',')[0].replace(/^['"]|['"]$/g, ''),
      font_size:style.fontSize, font_weight:style.fontWeight, letter_spacing:style.letterSpacing,
      line_height:style.lineHeight, text_align:style.textAlign,
      prefix_mode:prefixMode, prefix_text:prefixMode === 'text' ? prefixText : '',
      prefix_gap:prefix ? getComputedStyle(prefix).marginRight : '',
      color:role === 'divider' ? style.borderTopColor : nodeStyle.color, background:style.backgroundColor,
      min_height:style.minHeight, text_inset:style.paddingInlineStart,
      inset:role === 'section' ? String(Math.round(node.getBoundingClientRect().left)) : '',
      group_after:group ? getComputedStyle(group).paddingBottom : '',
      first_image_gap:primaryTitle ? getComputedStyle(primaryTitle).marginBottom : '',
      device_space_before:deviceStyle ? deviceStyle.paddingTop : '',
      device_space_after:deviceStyle ? deviceStyle.paddingBottom : '',
      space_before:caption ? style.paddingTop : style.marginTop, space_after:caption ? style.paddingBottom : style.marginBottom,
      width:style.borderTopWidth, style:style.borderTopStyle,
      placement:node.dataset.layoutKind?.startsWith('image-divider') ? 'around' : 'after',
      box_width:style.width, x_offset:style.marginLeft,
      wrap:style.whiteSpace === 'nowrap' ? 'single' : 'auto',
      value_mode:node.dataset.designValueMode || 'text',
      asset_id:node.querySelector('img[data-asset-id]')?.dataset.assetId || '',
      image_width:node.querySelector('img[data-asset-id]')?.getBoundingClientRect().width.toString() || '',
      flow:node.dataset.compact === 'true' ? 'compact' : 'full',
      gap:style.getPropertyValue('--content-gap').trim(),
      horizontal_gap:fieldGroupStyle?.getPropertyValue('--grid-horizontal-gap').trim(),
      vertical_gap:caption ? style.rowGap : node.dataset.designVerticalGap,
      max_per_row:fieldGroupStyle?.getPropertyValue('--items-columns').trim(),
      snap:fieldGroupStyle?.getPropertyValue('--items-snap').trim(),
      align:({'flex-start':'top','flex-end':'bottom'})[style.alignItems] || style.alignItems,
    },
  };
  byId.set(hit.id, node);
  return hit;
}
function report() {
  const height = document.querySelector('#pdg-document').offsetHeight;
  if (!height) return;
  byId.clear();
  const hits = [...document.querySelectorAll(choices)].map(getHit).filter(Boolean);
  const pages = [...document.querySelectorAll('[data-page-index]')];
  const pageStyle = pages.length ? getComputedStyle(pages[0]) : null;
  const lastStyle = pages.length ? getComputedStyle(pages[pages.length-1]) : null;
  parent.postMessage({kind:'design-layout', hits, pages:pages.length, height,
    canvas:pageStyle ? {margin_top:pageStyle.paddingTop,margin_bottom:lastStyle.paddingBottom,
      margin_left:pageStyle.paddingLeft,margin_right:pageStyle.paddingRight,background:pageStyle.backgroundColor} : {},
  }, '*');
}
window.addEventListener('load', async () => {
  await document.fonts.ready;
  window.__pdgPaginate?.();
  report();
  new ResizeObserver(report).observe(document.querySelector('#pdg-document'));
});
for (const eventType of ['click', 'dblclick']) {
  document.addEventListener(eventType, event => {
    const node = event.target.closest(choices);
    const hit = node && getHit(node);
    if (hit) parent.postMessage({kind:eventType === 'click' ? 'design-select' : 'design-edit', hit}, '*');
  });
}
window.addEventListener('message', event => {
  if (event.source !== parent || event.data?.kind !== 'design-highlight') return;
  document.querySelector('[data-design-selected]')?.removeAttribute('data-design-selected');
  byId.get(event.data.id)?.setAttribute('data-design-selected', '');
});
</script>`

function canvasDocument(markup: string) {
  const css = '<style>html,body{overflow:hidden!important}.pdg-page-break{display:none!important}[data-layout-kind],[data-image-anchor],.pdg-image-caption{cursor:default}[data-design-selected]{outline:2px solid #0e7490!important;outline-offset:-2px!important}</style>'
  const fonts = `${getApiBase().replace(/\/$/, '')}/api/product-detail/design/fonts/`
  return markup.replaceAll("url('https://parameter-chart-fonts.invalid/", `url('${fonts}`)
    .replace('</head>', css + '</head>').replace('</body>', frameScript + '</body>')
}

export default function DesignCanvas({ markup, zoom, selectedId, focusTop, onFit, onSelect, onEdit, onLayout }: {
  markup: string; zoom: number | null; selectedId: string; focusTop: number | null
  onFit: (width: number) => void; onSelect: (hit: DesignHit) => void
  onEdit: (hit: DesignHit) => void
  onLayout: (hits: DesignHit[], pages: number, canvas: Record<string, string>) => void
}) {
  const frame = useRef<HTMLIFrameElement>(null)
  const viewport = useRef<HTMLDivElement>(null)
  const [width, setWidth] = useState(800)
  const [height, setHeight] = useState(900)
  const [pages, setPages] = useState(0)
  const [showBreaks, setShowBreaks] = useState(true)
  const scale = zoom ?? Math.min(1, Math.max(.2, (width - 48) / 800))
  const callbacks = useRef({ onSelect, onEdit, onLayout, selectedId })
  callbacks.current = { onSelect, onEdit, onLayout, selectedId }
  const srcDoc = useMemo(() => {
    const doc = canvasDocument(markup)
    return showBreaks ? doc.replace('.pdg-page-break{display:none!important}', '') : doc
  }, [markup, showBreaks])

  useEffect(() => {
    const current = viewport.current
    if (!current) return
    const observer = new ResizeObserver(entries => setWidth(entries[0].contentRect.width))
    observer.observe(current)
    return () => observer.disconnect()
  }, [])
  useEffect(() => {
    const listener = (event: MessageEvent) => {
      if (!frame.current || event.source !== frame.current.contentWindow) return
      if (event.data?.kind === 'design-layout') {
        const { height, hits, pages, canvas } = event.data
        if (Number.isFinite(height) && height > 0) setHeight(height)
        setPages(pages)
        callbacks.current.onLayout(hits, pages, canvas)
        frame.current?.contentWindow?.postMessage({ kind: 'design-highlight', id: callbacks.current.selectedId }, '*')
      }
      if (event.data?.kind === 'design-select') callbacks.current.onSelect(event.data.hit)
      if (event.data?.kind === 'design-edit') callbacks.current.onEdit(event.data.hit)
    }
    window.addEventListener('message', listener)
    return () => window.removeEventListener('message', listener)
  }, [])
  useEffect(() => {
    frame.current?.contentWindow?.postMessage({ kind: 'design-highlight', id: selectedId }, '*')
  }, [selectedId])
  useEffect(() => {
    if (focusTop !== null) viewport.current?.scrollTo({ top: Math.max(0, focusTop * scale - 48), behavior: 'smooth' })
  }, [focusTop, scale])

  return <div className="flex min-h-0 min-w-0 flex-1 flex-col">
    <div ref={viewport} className="min-h-[380px] flex-1 overflow-auto bg-slate-200/80 px-6 pb-9 pt-6"
      style={{ backgroundImage: 'radial-gradient(#c2cbd5 0.7px, transparent 0.7px)', backgroundSize: '14px 14px' }}>
      {markup ? <div className="mx-auto bg-white shadow-lg ring-1 ring-slate-300" style={{ width: 800 * scale, height: height * scale }}>
        <iframe ref={frame} title="参数图实时预览" srcDoc={srcDoc} sandbox="allow-scripts" scrolling="no"
          className="block origin-top-left border-0" style={{ width: 800, height, transform: `scale(${scale})` }} />
      </div> : <div className="mx-auto mt-24 max-w-xs rounded-lg border border-slate-300 bg-white p-6 text-center text-sm text-slate-600">
        连接飞书视图并选择商品后，参数图会在这里显示。
      </div>}
    </div>
    <div className="flex items-center justify-between gap-2 border-t bg-white px-4 py-2 text-xs text-slate-600">
      <span>{markup ? `${pages || '–'} 页 · 800 px · JPG` : '800 px · 1 倍 · JPG'}</span>
      <div className="flex items-center gap-3">
        <label className="flex items-center gap-1.5"><input type="checkbox" checked={showBreaks} onChange={event => setShowBreaks(event.target.checked)} />显示分页线</label>
        <button type="button" className="rounded px-1.5 py-1 hover:bg-slate-100" onClick={() => onFit(scale)}>{Math.round(scale * 100)}% · {zoom === null ? '适合窗口' : '实际尺寸'}</button>
      </div>
    </div>
  </div>
}
