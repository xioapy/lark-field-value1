const assert = require('node:assert/strict')
const fs = require('node:fs')
const vm = require('node:vm')
const ts = require('typescript')

const source = fs.readFileSync(`${__dirname}/../components/category-field-rules-panel.tsx`, 'utf8')
const context = {
  rows: [{source_path: '技术参数.产品参数.波长', target_path: '技术参数.技术参数.波长',
    mode: 'inherit', action: 'map', priority: 2, global_priority: 3,
    global_target_path: '技术参数.技术参数.最新波长', global_action: 'map',
    inherited_target_path: '技术参数.技术参数.最新波长', inherited_action: 'map', inherited_priority: 3}],
  window: {confirm: () => true},
  setRows: (update) => {context.rows = update(context.rows)},
  setSelectedGroup: (value) => {context.selected = value},
  setMessage: () => {},
  normalizeParameterPath: (path) => path,
  categoryOptions: ['光模块 / QSFP(28)', '2M产品 / 2M线'],
  scopeLabel: '光模块 / QSFP(28)',
  level: 'category',
  scope: {major: '光模块', minor: 'QSFP(28)'},
}
context.members = context.rows
context.group = context.rows[0]
vm.createContext(context)
const declaration = (name) => source.split('\n').find((line) => line.includes(`const ${name} =`))
vm.runInContext(ts.transpile([
  declaration('edit'), declaration('groupKey'),
  source.slice(source.indexOf('  const inherit ='), source.indexOf('  const changeTarget =')),
].join('\n')), context)
vm.runInContext('archive()', context)
assert.equal(context.rows[0].mode, 'disabled')
assert.equal(context.rows[0].priority, null)
assert.ok(context.selected.startsWith('disabled:map:'))
vm.runInContext("changeGroupAction('map')", context)
assert.equal(context.rows[0].mode, 'override')
assert.ok(context.selected.startsWith('map:'))
vm.runInContext('inherit(rows[0])', context)
assert.equal(context.rows[0].mode, 'inherit')
assert.equal(context.rows[0].target_path, '技术参数.技术参数.最新波长')
assert.equal(context.rows[0].priority, 3)

const filter = source.match(/options=\{(.+?)\} placeholder=/)[1]
for (const [query, expected] of [['光模块 / QSFP(28)', 2], ['qsfp', 1], ['无匹配', 0]]) {
  context.categorySearch = query
  assert.equal(vm.runInContext(filter, context).length, expected)
}
console.log('小类搜索、归档草稿与恢复继承检查通过')
