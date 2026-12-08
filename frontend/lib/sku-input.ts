/** 与重填入口共用：保留首次输入顺序，兼容从表格粘贴的空白分隔。 */
export function parseSkuInput(input: string): string[] {
  return Array.from(new Set(input.split(/[\s,，、;；]+/).map(sku => sku.trim()).filter(Boolean)))
}
