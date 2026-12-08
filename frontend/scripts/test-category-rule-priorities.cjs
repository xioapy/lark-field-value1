const assert = require('node:assert/strict')
const fs = require('node:fs')
const vm = require('node:vm')
const ts = require('typescript')
const { arrayMove } = require('@dnd-kit/sortable')

const source = fs.readFileSync(`${__dirname}/../components/category-field-rules-panel.tsx`, 'utf8')
assert.ok(!source.includes("priority: level === 'major' ? null"), '大类优先级不得在保存时清空')
assert.ok(source.includes("{!archived && group.action === 'map' ? <Card>"), '大类和小类必须共用排序区')
const start = source.indexOf('  const rank = ')
const end = source.indexOf('  const describe = ', start)
assert.ok(start >= 0 && end > start)
const ranked = [
  {source_path: '参数.光学.来源A', priority: 1, mode: 'inherit'},
  {source_path: '参数.光学.来源B', priority: 2, mode: 'override'},
]
const changes = new Map()
const context = {ranked, arrayMove, edit: (source, patch) => changes.set(source, {mode: 'override', ...patch})}
vm.createContext(context)
vm.runInContext(ts.transpile(source.slice(start, end)), context)
vm.runInContext('moveRanked(1, 0)', context)
assert.equal(changes.get(ranked[1].source_path).priority, 1)
assert.equal(changes.get(ranked[0].source_path).priority, 2)
assert.equal(changes.get(ranked[0].source_path).mode, 'override')
assert.equal(ranked[0].priority, 1, '继承来源的全局优先级保持不变')
changes.clear()
vm.runInContext('moveRanked(0, -1); moveRanked(1, 2)', context)
assert.equal(changes.size, 0)
console.log('大类/小类成员排序、范围隔离及边界检查通过')
