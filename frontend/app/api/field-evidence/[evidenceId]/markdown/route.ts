import { NextRequest } from 'next/server'

export const dynamic = 'force-dynamic'

const HISTORY_ID = /^history:[0-9a-f]{64}$/
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i

export async function GET(request: NextRequest, {params}: {params: {evidenceId: string}}) {
  if (!UUID.test(params.evidenceId) && !HISTORY_ID.test(params.evidenceId)) return new Response('无效的证据 ID', {status: 400})

  const frontendPort = request.nextUrl.port
  const backendPort = frontendPort === '3003' ? '8003' : frontendPort === '3002' ? '8002' : frontendPort === '3001' ? '8001' : '8000'
  const configured = process.env.INTERNAL_API_URL || process.env.NEXT_PUBLIC_API_URL
  const backendBase = configured?.startsWith('http://') || configured?.startsWith('https://')
    ? configured.replace(/\/$/, '') : `http://127.0.0.1:${backendPort}`
  const endpoint = HISTORY_ID.test(params.evidenceId) ? 'global-ai-review/history/evidence' : 'field-mapping-groups/evidence'
  const url = `${backendBase}/api/${endpoint}/${encodeURIComponent(params.evidenceId)}/markdown`

  try {
    const response = await fetch(url, {cache: 'no-store'})
    if (!response.ok) return new Response('Markdown 不可访问', {status: response.status})
    return new Response(await response.text(), {headers: {
      'Content-Type': 'text/plain; charset=utf-8',
      'Cache-Control': 'no-store',
      'X-Content-Type-Options': 'nosniff',
    }})
  } catch {
    return new Response('Markdown 服务不可访问', {status: 502})
  }
}
