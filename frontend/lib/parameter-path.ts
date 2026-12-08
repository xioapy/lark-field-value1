const separators = new Set(['.', '．', '。'])
const circledNumbers = /([\u2460-\u2473\u24ea\u3251-\u325f\u32b1-\u32bf])/

function normalizeSegment(value: string): string {
  return value.split(circledNumbers).map((part, index) => (
    index % 2 ? part : part.normalize('NFKC')
  )).join('').trim().replace(/\s+/g, ' ')
}

export function parseParameterPath(value: string): string[] {
  const parts: string[] = []
  let current = ''
  let escaped = false

  for (const character of value.trim()) {
    if (escaped) {
      if (character !== '\\' && !separators.has(character)) {
        throw new Error(`参数路径包含不支持的转义：\\${character}`)
      }
      current += character
      escaped = false
    } else if (character === '\\') {
      escaped = true
    } else if (separators.has(character)) {
      parts.push(normalizeSegment(current))
      current = ''
    } else {
      current += character
    }
  }
  if (escaped) throw new Error('参数路径末尾存在不完整的转义符')
  parts.push(normalizeSegment(current))
  if (!parts.length || parts.some((part) => !part)) throw new Error('参数路径存在空层级')
  return parts
}

export function serializeParameterPath(parts: string[]): string {
  if (!parts.length) throw new Error('参数路径为空')
  return parts.map((part) => {
    const normalized = normalizeSegment(part)
    if (!normalized) throw new Error('参数路径存在空层级')
    return Array.from(normalized, (character) => (
      character === '\\' || separators.has(character) ? `\\${character}` : character
    )).join('')
  }).join('.')
}

export function normalizeParameterPath(value: string): string {
  return serializeParameterPath(parseParameterPath(value))
}

export function isCompleteParameterPath(value: string): boolean {
  try {
    return parseParameterPath(value).length === 3
  } catch {
    return false
  }
}
