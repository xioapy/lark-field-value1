const assert = require('node:assert/strict')
const fs = require('node:fs')
const vm = require('node:vm')
const ts = require('typescript')

const source = fs.readFileSync(`${__dirname}/../features/field-review/mapping-review-page.tsx`, 'utf8')
for (const requiredUi of ['普通映射草稿写入范围', '加入来源大类标准路径', '大类标准路径', '一键自建 + 映射已选', '混合推荐', '大类字段', '小类字段', '大类标准组：', '小类标准组：', '当前大类标准组', '当前小类标准组', '待处理路径排序', '点击复制路径']) {
  assert.ok(source.includes(requiredUi), `缺少验收交互：${requiredUi}`)
}
assert.ok(source.includes('for (const suggestion of selected?.suggestions || [])'), '三类建议应由同一结果一次分桶')
assert.ok(!source.includes('major: mixed.filter'), '大类建议不应再次扫描混合推荐')
assert.ok(source.includes('可直接选择或搜索全部标准组'), '界面应提示可搜索完整标准组')
const rankingSource = source.slice(source.indexOf('    const ranked = [...visibleSuggestions]'), source.indexOf('  }, [selectedCategoryScope, suggestionScope, visibleSuggestions])'))
assert.ok(rankingSource.includes('全部标准组 · 按相似度排序'), '混合推荐不应按组类型分区')
const rankingContext = {
  visibleSuggestions: [
    { target_path: '耐受湿度', score: 51.59, recommendation_scopes: [{ type: 'major' }] },
    { target_path: '耐受电压', score: 26.45, recommendation_scopes: [{ type: 'major' }] },
    { target_path: '大气压力', score: 81.56 },
    { target_path: '当前已选', score: 0, is_current: true },
  ],
}
vm.createContext(rankingContext)
const rankedSections = vm.runInContext(`(() => { ${rankingSource} })()`, rankingContext)
assert.deepEqual(Array.from(rankedSections[0].items, (item) => item.target_path), ['当前已选', '大气压力', '耐受湿度', '耐受电压'])
assert.equal(rankingContext.visibleSuggestions[0].target_path, '耐受湿度', '排序不应修改查询缓存中的原数组')
const scope = { major: '网络设备', minor: '交换机' }
const row = { source_path: '参数.旧分组.品牌', assignment_key: 'scoped-key', preview_path: '参数.新分组.品牌', matched: false }
let draft = { assignments: {}, pre_replace: { excluded_source_paths: [] } }
let error = ''
const context = {
  reviewPaths: [{ source_path: row.source_path, assignment_key: row.assignment_key, available_category_scopes: [scope], occurrences: [] }],
  reviewItemKey: (item) => item.assignment_key || item.source_path,
  categoryScopeKey: (scope) => `${scope.major}\u001f${scope.minor || ''}`,
  mappingScopeLabel: (scope) => scope === 'global' ? '全局' : scope === 'major' ? '大类' : '小类',
  categoryScopeSelections: {}, selectedCategoryScope: null, preReplaceMappingScope: 'category',
  preReplaceRows: [row], draft, row,
  setDraft: (update) => { draft = update(draft); context.draft = draft },
  setError: (value) => { error = value }, setMessage: () => {}, window: { confirm: () => true },
}
vm.createContext(context)
vm.runInContext(ts.transpile(source.slice(source.indexOf('  const buildAssignment = ('), source.indexOf('  const assignGroup = '))), context)
vm.runInContext(ts.transpile(source.slice(source.indexOf('  const preReplaceCategory = '), source.indexOf('  const updatePriority = '))), context)
vm.runInContext("applyPreReplaceRows('auto')", context)
assert.equal(draft.assignments[row.assignment_key].new_target_path, row.preview_path)
assert.equal(draft.assignments[row.assignment_key].mapping_scope, 'category')
assert.equal(draft.assignments[row.assignment_key].category_scope.minor, scope.minor)
assert.equal(draft.assignments[row.source_path], undefined)
context.preReplaceMappingScope = 'major'
vm.runInContext("applyPreReplaceRows('auto')", context)
assert.equal(draft.assignments[row.assignment_key].mapping_scope, 'major')
assert.deepEqual(JSON.parse(JSON.stringify(draft.assignments[row.assignment_key].category_scope)), { major: scope.major })
context.preReplaceMappingScope = 'global'
row.matched = true; row.action = 'map'; row.group_id = 'global-group'; row.target_path = row.preview_path; row.group_source = 'global'
vm.runInContext("applyPreReplaceRows('auto')", context)
assert.equal(draft.assignments[row.assignment_key].group_id, 'global-group')
assert.equal(draft.assignments[row.assignment_key].category_scope, undefined)
row.action = 'delete'
const previous = draft
vm.runInContext("applyPreReplaceRows('auto')", context)
assert.equal(draft, previous)
assert.match(error, /删除组/)
context.preReplaceMappingScope = 'category'; context.reviewPaths[0].available_category_scopes = []
vm.runInContext("applyPreReplaceRow(row, 'new')", context)
assert.equal(draft, previous)
assert.match(error, /明确的小类/)
context.preReplaceMappingScope = 'major'; context.reviewPaths[0].available_category_scopes = [scope, { major: '传输设备', minor: 'OTN' }]
vm.runInContext("applyPreReplaceRow(row, 'new')", context)
assert.equal(draft, previous)
assert.match(error, /明确的大类/)

const panel = fs.readFileSync(`${__dirname}/../features/field-review/category-field-rules-panel.tsx`, 'utf8')
let rows = [
  { source_path: '参数.分组.A', target_path: '参数.分组.旧目标', action: 'map', priority: 1 },
  { source_path: '参数.分组.B', target_path: '参数.分组.新目标', action: 'map', priority: 2 },
]
let selected = ''
let confirmed = false
const merge = {
  rows, members: [rows[0]], group: rows[0], editedTarget: rows[1].target_path,
  normalizeParameterPath: (value) => value.trim(),
  window: { confirm: () => confirmed },
  setRows: (update) => { rows = update(rows); merge.rows = rows },
  setSearch: () => {}, setMessage: () => {}, setSelectedGroup: (key) => { selected = key },
}
vm.createContext(merge)
vm.runInContext(ts.transpile(panel.slice(panel.indexOf('  const groupKey = '), panel.indexOf('  for (const row of visible)'))), merge)
vm.runInContext(ts.transpile(panel.slice(panel.indexOf('  const changeTarget = '), panel.indexOf('  const addRule = '))), merge)
vm.runInContext('changeTarget()', merge)
assert.equal(rows[0].target_path, '参数.分组.旧目标', '取消合并不会改动草稿')
confirmed = true
vm.runInContext('changeTarget()', merge)
assert.equal(rows[0].target_path, rows[1].target_path)
assert.ok(rows.every((row) => row.priority === null && row.mode === 'override'))
assert.equal(selected, 'map:参数.分组.新目标')
console.log('预替换范围、自建/命中、删除保护与小类合并检查通过')
