'use strict';

// Drive the extension's real activation and event handlers without an editor
// installation or a language server process.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const events = {};
const listen = name => fn => (events[name] ??= []).push(fn);
const emit = (name, value) => events[name].forEach(fn => fn(value));
const item = {
  show() { this.visible = true; },
  hide() { this.visible = false; },
};
let scans = 0;
let source = [
  'private = 7', 'public // interface', 'x = (', 'private', ')', 'y = 3',
  's = "( //" // [', 'private', 'helper() -> Int = y', 'public', 'z = y',
].join('\r\n');
const document = {
  languageId: 'thea',
  version: 1,
  getText() { scans++; return source; },
  positionAt(offset) { return { line: source.slice(0, offset).split('\n').length - 1 }; },
};
const editor = { document, selection: { active: { line: 0 } }, visibleRanges: [] };
const noop = () => {};
const vscode = {
  StatusBarAlignment: { Right: 2 },
  window: {
    activeTextEditor: editor,
    createOutputChannel: noop,
    createStatusBarItem: () => item,
    onDidChangeActiveTextEditor: listen('active'),
    onDidChangeTextEditorVisibleRanges: listen('scroll'),
    onDidChangeTextEditorSelection: listen('selection'),
  },
  workspace: {
    getConfiguration: () => ({ get: () => false }),
    onDidChangeTextDocument: listen('change'),
    onDidOpenTextDocument: noop,
    onDidCloseTextDocument: noop,
    onDidSaveTextDocument: noop,
  },
  languages: new Proxy({}, { get: () => noop }),
  commands: { registerCommand: noop },
};
const context = { module: {}, require: name => name === 'vscode' ? vscode : require(name) };
vm.runInNewContext(fs.readFileSync(require.resolve('../extension.js'), 'utf8'), context);

async function test() {
  await context.module.exports.activate({ subscriptions: [] });
  assert.equal(item.text, '$(lock) private'); // Before the first section.
  editor.selection.active.line = 5;
  emit('selection');
  assert.equal(item.text, '$(globe) public'); // Bare private inside parentheses.
  editor.visibleRanges = [{ start: { line: 8 }, contains: p => p.line >= 8 }];
  emit('scroll');
  assert.equal(item.text, '$(lock) private');
  assert.match(item.tooltip, /line 8/);
  editor.selection.active.line = 10;
  emit('selection');
  assert.equal(item.text, '$(globe) public');
  assert.equal(scans, 1, 'cursor and scroll events must reuse the section index');
  source = source.replace('\npublic\r\nz', '\nprivate\r\nz');
  document.version++;
  emit('change', { document });
  assert.equal(item.text, '$(lock) private');
  source = 'public = 1\nprivate(x: Int) -> Int = x\n// public\n  private field: Int\n';
  document.version++;
  emit('change', { document });
  assert.equal(item.visible, false);
  source = 'private\nf() -> Int = 1';
  document.version++;
  emit('change', { document });
  assert.equal(item.visible, true);

  // Triple-quoted strings containing `private` or unmatched `(` must not corrupt sections or depth!
  source = [
    'public',
    'doc = """',
    'private',
    'unmatched (',
    '"""',
    'visible_fn() -> Int = 1',
    'private',
    'hidden_fn() -> Int = 2',
  ].join('\n');
  document.version++;
  editor.visibleRanges = [];
  editor.selection.active.line = 5;
  emit('change', { document });
  assert.equal(item.text, '$(globe) public');
  editor.selection.active.line = 7;
  emit('selection');
  assert.equal(item.text, '$(lock) private');

  vscode.window.activeTextEditor = undefined;
  emit('active');
  assert.equal(item.visible, false);
  console.log('ok  VS Code section status follows selection, scrolling and edits');
}

test().catch(error => { console.error(error); process.exitCode = 1; });
