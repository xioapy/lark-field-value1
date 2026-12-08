const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const ts = require('typescript')

const code = ts.transpileModule(fs.readFileSync(path.join(__dirname, '../lib/utils.ts'), 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
}).outputText
let selected = '', copied = '', removed = false, focused = false, succeeds = true
const field = { value: '', style: {}, select() { selected = this.value }, remove() { removed = true } }
const context = {
  exports: {}, require, navigator: {},
  document: {
    activeElement: { closest() { return null }, focus() { focused = true } },
    body: { appendChild() {} }, createElement() { return field },
    execCommand(command) { assert.equal(command, 'copy'); copied = selected; return succeeds },
  },
}
vm.runInNewContext(code, context)
;(async () => {
  await context.exports.copyText('\\\\server\\products\\1001')
  assert.equal(copied, '\\\\server\\products\\1001')
  assert(removed && focused)
  succeeds = false
  await assert.rejects(context.exports.copyText('1001'), /复制失败/)
  context.navigator.clipboard = { async writeText(value) { copied = value } }
  await context.exports.copyText('1002')
  assert.equal(copied, '1002')
  console.log('PASS: HTTP fallback, failure reporting, and Clipboard API')
})().catch(error => { console.error(error); process.exitCode = 1 })
