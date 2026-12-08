const assert = require('node:assert/strict')
const fs = require('node:fs')
const vm = require('node:vm')
const ts = require('typescript')

const source = fs.readFileSync(`${__dirname}/../features/field-review/mapping-review-page.tsx`, 'utf8')
const start = source.indexOf('  const buildAssignment = (')
const end = source.indexOf('  const assignDiscard =', start)
assert.ok(start > 0 && end > start)
const scope = { major: '光模块', minor: '25G' }
let draft = { assignments: {} }
const context = {
  reviewPaths: [{ source_path: '技术参数.产品参数.光纤接口', occurrences: [{ sku: '123', category: '25G', parameter_value: 'LC' }] }],
  reviewItemKey: (item) => item.source_path,
  selectedCategoryScope: scope,
  mappingScopeLabel: (value) => value,
  setDraft: (update) => { draft = update(draft) },
  setError: () => {},
}
vm.createContext(context)
vm.runInContext(ts.transpile(source.slice(start, end)), context)
for (const mappingScope of ['persistent', 'global', 'major', 'category']) {
  vm.runInContext(`assignGroup('技术参数.产品参数.光纤接口', 'draft:test', '技术参数.基本信息.光纤接口', 'map', true, '${mappingScope}')`, context)
  const assignment = JSON.parse(JSON.stringify(draft.assignments['技术参数.产品参数.光纤接口']))
  assert.equal(assignment.mapping_scope, mappingScope)
  assert.deepEqual(assignment.category_scope, mappingScope === 'category' ? scope : mappingScope === 'major' ? {major: scope.major} : undefined)
  assert.equal(assignment.new_target_path, '技术参数.基本信息.光纤接口')
  assert.equal(assignment.first_parameter_value, 'LC')
}
console.log('映射按钮写入范围检查通过')
