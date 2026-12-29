'use strict';

const assert = require('node:assert/strict');
const { EventEmitter } = require('node:events');
const fs = require('node:fs');
const path = require('node:path');
const { PassThrough } = require('node:stream');
const vm = require('node:vm');

const VSCODE_DIR = path.resolve(__dirname, '..');

function loadExtensionWithMockVscode(configValues = {}, extraVscode = {}) {
  class Position {
    constructor(line, character) {
      this.line = line;
      this.character = character;
    }
  }
  class Range {
    constructor(start, end) {
      this.start = start;
      this.end = end;
    }
  }
  class Diagnostic {
    constructor(range, message, severity) {
      this.range = range;
      this.message = message;
      this.severity = severity;
    }
  }
  class Location {
    constructor(uri, range) {
      this.uri = uri;
      this.range = range;
    }
  }
  class MarkdownString {
    constructor(value) {
      this.value = value;
    }
  }
  class Hover {
    constructor(contents) {
      this.contents = contents;
    }
  }
  class ProcessExecution {
    constructor(processPath, args, options) {
      this.process = processPath;
      this.args = args;
      this.options = options;
    }
  }
  class ShellExecution {
    constructor(commandLine, args, options) {
      this.commandLine = commandLine;
      this.args = args;
      this.options = options;
    }
  }
  class Task {
    constructor(definition, scope, name, source, execution) {
      this.definition = definition;
      this.scope = scope;
      this.name = name;
      this.source = source;
      this.execution = execution;
    }
  }
  const executedTasks = [];
  const sentTerminalLines = [];
  const registeredCommands = {};
  const vscode = {
    Position,
    Range,
    Diagnostic,
    Location,
    MarkdownString,
    Hover,
    ProcessExecution,
    ShellExecution,
    Task,
    TaskScope: { Global: 1, Workspace: 2 },
    DiagnosticSeverity: { Error: 0, Warning: 1, Information: 2, Hint: 3 },
    StatusBarAlignment: { Left: 1, Right: 2 },
    SymbolKind: { Class: 4, Method: 5, Field: 7, Enum: 9, Interface: 10, Function: 11, Variable: 12, EnumMember: 21, TypeParameter: 25, Symbol: 12 },
    CompletionItemKind: { Text: 0, Method: 1, Function: 2, Field: 4, Variable: 5, Module: 8, Enum: 12, Interface: 7, Keyword: 13 },
    Uri: {
      file: (p) => ({ fsPath: p, toString: () => `file://${p}` }),
      parse: (s) => ({ toString: () => s }),
    },
    tasks: {
      executeTask: async (task) => { executedTasks.push(task); },
    },
    window: {
      activeTextEditor: undefined,
      terminals: [],
      createOutputChannel: () => ({ appendLine() {}, append() {}, show() {} }),
      createStatusBarItem: () => ({ show() {}, hide() {} }),
      createTerminal: () => ({ show() {}, sendText(line) { sentTerminalLines.push(line); } }),
      onDidChangeActiveTextEditor: () => ({ dispose() {} }),
      onDidChangeTextEditorSelection: () => ({ dispose() {} }),
      onDidChangeTextEditorVisibleRanges: () => ({ dispose() {} }),
      showInformationMessage: () => {},
      showWarningMessage: () => {},
    },
    workspace: {
      workspaceFolders: [],
      textDocuments: [],
      getConfiguration: () => ({
        get: (key, fallback) => (Object.prototype.hasOwnProperty.call(configValues, key) ? configValues[key] : fallback),
      }),
      onDidOpenTextDocument: () => ({ dispose() {} }),
      onDidChangeTextDocument: () => ({ dispose() {} }),
      onDidSaveTextDocument: () => ({ dispose() {} }),
      onDidCloseTextDocument: () => ({ dispose() {} }),
    },
    languages: new Proxy(
      { createDiagnosticCollection: () => ({ set() {}, delete() {}, clear() {} }) },
      { get: (target, prop) => target[prop] || (() => ({ dispose() {} })) }
    ),
    commands: {
      registerCommand: (name, fn) => {
        registeredCommands[name] = fn;
        return { dispose() {} };
      },
    },
    ...extraVscode,
  };
  const extPath = path.join(VSCODE_DIR, 'extension.js');
  const src = fs.readFileSync(extPath, 'utf8');
  const mod = { exports: {} };
  const wrapper = vm.runInThisContext(
    `(function(exports, require, module, __filename, __dirname) {\n${src}\n})`,
    { filename: extPath }
  );
  const customRequire = extraVscode.__require || ((name) => (name === 'vscode' ? vscode : require(name)));
  wrapper(mod.exports, customRequire, mod, extPath, VSCODE_DIR);
  return { ext: mod.exports, vscode, executedTasks, sentTerminalLines, registeredCommands };
}

function makeFakeLspProcess(onMessage) {
  const proc = new EventEmitter();
  proc.stdin = new PassThrough();
  proc.stdout = new PassThrough();
  proc.stderr = new PassThrough();
  proc.killed = false;
  proc.kill = () => {
    if (!proc.killed) {
      proc.killed = true;
      proc.emit('exit', 0, 'SIGTERM');
    }
  };

  let inBuf = Buffer.alloc(0);
  const sendFrame = (obj) => {
    const body = Buffer.from(JSON.stringify(obj), 'utf8');
    const hdr = Buffer.from(`Content-Length: ${body.length}\r\n\r\n`, 'ascii');
    proc.stdout.write(Buffer.concat([hdr, body]));
  };

  proc.stdin.on('data', (chunk) => {
    inBuf = Buffer.concat([inBuf, chunk]);
    while (true) {
      const idx = inBuf.indexOf('\r\n\r\n');
      if (idx < 0) break;
      const m = /content-length:\s*(\d+)/i.exec(inBuf.slice(0, idx).toString('ascii'));
      if (!m) break;
      const len = parseInt(m[1], 10);
      if (inBuf.length < idx + 4 + len) break;
      const msg = JSON.parse(inBuf.slice(idx + 4, idx + 4 + len).toString('utf8'));
      inBuf = inBuf.slice(idx + 4 + len);
      onMessage(msg, sendFrame, proc);
    }
  });
  return proc;
}

function testResolveTheaLaunch(ext) {
  const mkExists = (paths) => {
    const set = new Set(paths);
    return (p) => set.has(p);
  };

  // 1. Explicit user setting takes top priority
  const cfgMac = ext.resolveTheaLaunch('/ws', 'darwin', {
    configuredPath: '/custom/thea',
    configuredArgs: ['lsp', '--verbose'],
    existsSync: mkExists(['/ws/build/mac/thea-tooling']),
  });
  assert.equal(cfgMac.command, '/custom/thea');
  assert.deepEqual(cfgMac.args, ['lsp', '--verbose']);
  assert.equal(cfgMac.shell, false);
  assert.equal(cfgMac.mode, 'configured');

  const cfgWinCmd = ext.resolveTheaLaunch('C:\\ws', 'win32', {
    configuredPath: 'C:\\My Tools\\thea.cmd',
    configuredArgs: ['lsp'],
    existsSync: mkExists([]),
  });
  // NEVER shell: true (CVE-2024-27980): uses safe cmd.exe /d /s /c + windowsVerbatimArguments
  assert.equal(cfgWinCmd.shell, false);
  assert.equal(cfgWinCmd.windowsVerbatimArguments, true);
  assert.match(cfgWinCmd.command, /cmd\.exe$/i);
  assert.deepEqual(cfgWinCmd.args.slice(0, 3), ['/d', '/s', '/c']);
  assert.equal(cfgWinCmd.args[3], '""C:\\My Tools\\thea.cmd" "lsp""');
  assert.equal(cfgWinCmd.mode, 'configured');

  // Unsafe control characters or cmd metacharacters rejected fail-closed
  assert.throws(() => ext.buildWinBatchSpawn('C:\\ws\\a.cmd', ['lsp\r\ncalc']));
  assert.throws(() => ext.buildWinBatchSpawn('C:\\ws\\a.cmd', ['%COMSPEC%']));
  assert.throws(() => ext.buildWinBatchSpawn('C:\\ws\\a"b.cmd', ['lsp']));

  // 2a. macOS native build/mac/thea-tooling (and bin/thea-tooling candidate)
  const macNative = ext.resolveTheaLaunch('/ws', 'darwin', {
    configuredPath: 'thea',
    existsSync: mkExists(['/ws/build/mac/thea-tooling', '/ws/bin/thea']),
  });
  assert.equal(macNative.command, '/ws/build/mac/thea-tooling');
  assert.deepEqual(macNative.args, ['/ws/bin/thea', '/ws/library', 'lsp']);
  assert.equal(macNative.shell, false);
  assert.equal(macNative.mode, 'native-mac');

  const binTooling = ext.resolveTheaLaunch('/ws', 'linux', {
    configuredPath: 'thea',
    existsSync: mkExists(['/ws/bin/thea-tooling', '/ws/bin/thea']),
  });
  assert.equal(binTooling.command, '/ws/bin/thea-tooling');
  assert.deepEqual(binTooling.args, ['/ws/bin/thea', '/ws/library', 'lsp']);
  assert.equal(binTooling.shell, false);
  assert.equal(binTooling.mode, 'native-bin');

  // 2b. Windows native build\win\thea-tooling.exe (zero shell wrapper overhead)
  const winNative = ext.resolveTheaLaunch('C:\\projects\\thea', 'win32', {
    configuredPath: 'thea',
    existsSync: mkExists(['C:\\projects\\thea\\build\\win\\thea-tooling.exe']),
  });
  assert.equal(winNative.command, 'C:\\projects\\thea\\build\\win\\thea-tooling.exe');
  assert.deepEqual(winNative.args, [
    'C:\\projects\\thea\\bin\\thea.cmd',
    'C:\\projects\\thea\\library',
    'lsp',
  ]);
  assert.equal(winNative.shell, false);
  assert.equal(winNative.mode, 'native-win');

  // 3a. macOS/Linux CLI wrapper bin/thea
  const unixWrap = ext.resolveTheaLaunch('/ws', 'darwin', {
    configuredPath: 'thea',
    existsSync: mkExists(['/ws/bin/thea']),
  });
  assert.equal(unixWrap.command, '/ws/bin/thea');
  assert.deepEqual(unixWrap.args, ['lsp']);
  assert.equal(unixWrap.mode, 'wrapper-unix');

  // 3b. Windows native build\win\thea.exe CLI
  const winNativeCli = ext.resolveTheaLaunch('C:\\ws', 'win32', {
    configuredPath: 'thea',
    existsSync: mkExists(['C:\\ws\\build\\win\\thea.exe', 'C:\\ws\\bin\\thea.cmd']),
  });
  assert.equal(winNativeCli.command, 'C:\\ws\\build\\win\\thea.exe');
  assert.deepEqual(winNativeCli.args, ['lsp']);
  assert.equal(winNativeCli.shell, false);
  assert.equal(winNativeCli.mode, 'native-win-cli');

  // 3c. Windows bin\thea.cmd fallback uses safe cmd.exe /d /s /c (NEVER shell: true!)
  const winCmd = ext.resolveTheaLaunch('C:\\My Dir\\ws', 'win32', {
    configuredPath: 'thea',
    existsSync: mkExists(['C:\\My Dir\\ws\\bin\\thea.cmd']),
  });
  assert.equal(winCmd.shell, false);
  assert.equal(winCmd.windowsVerbatimArguments, true);
  assert.equal(winCmd.args[3], '""C:\\My Dir\\ws\\bin\\thea.cmd" "lsp""');
  assert.equal(winCmd.mode, 'wrapper-win-cmd');

  // 4. Legacy <ws>/build/thea
  const legacy = ext.resolveTheaLaunch('/ws', 'linux', {
    configuredPath: 'thea',
    existsSync: mkExists(['/ws/build/thea']),
  });
  assert.equal(legacy.command, '/ws/build/thea');
  assert.equal(legacy.mode, 'legacy-build');

  // 5. Fallback PATH
  const fallback = ext.resolveTheaLaunch('/ws', 'darwin', {
    configuredPath: 'thea',
    existsSync: mkExists([]),
  });
  assert.equal(fallback.command, 'thea');
  assert.deepEqual(fallback.args, ['lsp']);
  assert.equal(fallback.mode, 'path-fallback');

  // Doctor subcommand uses resolved native launch properly
  const docWin = ext.resolveTheaLaunch('C:\\ws', 'win32', {
    configuredPath: 'thea',
    subcommand: 'doctor',
    existsSync: mkExists(['C:\\ws\\build\\win\\thea-tooling.exe']),
  });
  assert.deepEqual(docWin.args, ['C:\\ws\\bin\\thea.cmd', 'C:\\ws\\library', 'doctor']);

  // Run file helper across macOS & Windows (direct native CLI binaries)
  const runMac = ext.resolveRunFileCommand('/ws/demo.th', '/ws', 'darwin', {
    configuredPath: 'thea',
    existsSync: mkExists(['/ws/build/mac/thea']),
  });
  assert.equal(runMac.command, '/ws/build/mac/thea');
  assert.deepEqual(runMac.args, ['run', '/ws/demo.th']);

  const runWin = ext.resolveRunFileCommand('C:\\ws\\demo.th', 'C:\\ws', 'win32', {
    configuredPath: 'thea',
    existsSync: mkExists(['C:\\ws\\build\\win\\thea.exe']),
  });
  assert.equal(runWin.command, 'C:\\ws\\build\\win\\thea.exe');
  assert.deepEqual(runWin.args, ['run', 'C:\\ws\\demo.th']);

  assert.equal(ext.shellQuote('/path/with space/a.th', 'darwin'), "'/path/with space/a.th'");
  assert.equal(ext.shellQuote('C:\\My Dir\\a $(calc).th', 'win32'), "'C:\\My Dir\\a $(calc).th'");
  assert.equal(ext.shellQuote("C:\\O'Brien\\a.th", 'win32'), "'C:\\O''Brien\\a.th'");
  assert.equal(ext.formatTerminalCommand('python', ['C:\\ws\\a $(calc).th'], 'win32'), "& python 'C:\\ws\\a $(calc).th'");
  assert.throws(() => ext.shellQuote('bad\npath.th', 'darwin'));
  assert.throws(() => ext.shellQuote('bad\r\ncalc.th', 'win32'));
  assert.throws(() => ext.shellQuote('bad\x00.th', 'win32'));
}

async function testSafeRunFileAndLifecycle() {
  // 1. Primary path: ProcessExecution via vscode.tasks (ZERO shell interpolation!)
  const { ext, executedTasks } = loadExtensionWithMockVscode();
  const nastyPath = 'C:\\My Dir\\$(calc) %COMSPEC% `id`.th';
  const res = await ext.executeRunFile(nastyPath, 'C:\\My Dir', 'win32', {
    configuredPath: 'thea',
    existsSync: (p) => p === 'C:\\My Dir\\build\\win\\thea.exe',
  });
  assert.equal(res.method, 'process-task');
  assert.equal(executedTasks.length, 1);
  assert.equal(executedTasks[0].execution.process, 'C:\\My Dir\\build\\win\\thea.exe');
  assert.deepEqual(executedTasks[0].execution.args, ['run', nastyPath]);

  // 2. Fallback terminal path when vscode.tasks is absent: PowerShell single-quote `& '...'` literal
  const noTasks = loadExtensionWithMockVscode({}, { tasks: undefined });
  const termRes = await noTasks.ext.executeRunFile(nastyPath, 'C:\\My Dir', 'win32', {
    configuredPath: 'thea',
    existsSync: (p) => p === 'C:\\My Dir\\build\\win\\thea.exe',
  });
  assert.equal(termRes.method, 'terminal');
  assert.ok(termRes.line.startsWith("& 'C:\\My Dir\\build\\win\\thea.exe' "), termRes.line);
  assert.ok(termRes.line.includes(`'${nastyPath}'`), termRes.line);
  assert.equal(noTasks.sentTerminalLines.length, 1);

  // 3. Lifecycle: stop() clears its 1000ms shutdown timer cleanly (zero dangling timers),
  //    deactivate() racing in-flight activate() kills child, and rapid restartServer kills stale gens!
  const procs = [];
  const activeTimers = new Set();
  const harness = (() => {
    const extPath = path.join(VSCODE_DIR, 'extension.js');
    const src = fs.readFileSync(extPath, 'utf8');
    const mod = { exports: {} };
    const cmds = {};
    const mockVs = {
      DiagnosticSeverity: { Error: 0, Warning: 1, Information: 2, Hint: 3 },
      StatusBarAlignment: { Left: 1, Right: 2 },
      Uri: { file: (p) => ({ fsPath: p, toString: () => `file://${p}` }), parse: (s) => ({ toString: () => s }) },
      window: {
        activeTextEditor: undefined,
        createOutputChannel: () => ({ appendLine() {}, append() {}, show() {} }),
        createStatusBarItem: () => ({ show() {}, hide() {} }),
        onDidChangeActiveTextEditor: () => ({ dispose() {} }),
        onDidChangeTextEditorSelection: () => ({ dispose() {} }),
        onDidChangeTextEditorVisibleRanges: () => ({ dispose() {} }),
      },
      workspace: {
        workspaceFolders: [{ uri: { fsPath: '/ws' } }],
        textDocuments: [],
        getConfiguration: () => ({ get: (k, fb) => (k === 'lsp.enabled' ? true : k === 'path' ? 'fake-thea' : fb) }),
        onDidOpenTextDocument: () => ({ dispose() {} }),
        onDidChangeTextDocument: () => ({ dispose() {} }),
        onDidSaveTextDocument: () => ({ dispose() {} }),
        onDidCloseTextDocument: () => ({ dispose() {} }),
      },
      languages: new Proxy(
        { createDiagnosticCollection: () => ({ set() {}, delete() {}, clear() {} }) },
        { get: (t, p) => t[p] || (() => ({ dispose() {} })) }
      ),
      commands: { registerCommand: (n, fn) => { cmds[n] = fn; return { dispose() {} }; } },
    };
    const trackedSetTimeout = (fn, ms) => {
      const handle = setTimeout(() => {
        activeTimers.delete(handle);
        fn();
      }, ms);
      activeTimers.add(handle);
      return handle;
    };
    const trackedClearTimeout = (handle) => {
      activeTimers.delete(handle);
      clearTimeout(handle);
    };
    const wrapper = vm.runInThisContext(
      `(function(exports, require, module, __filename, __dirname, setTimeout, clearTimeout) {\n${src}\n})`,
      { filename: extPath }
    );
    wrapper(
      mod.exports,
      (name) => {
        if (name === 'vscode') return mockVs;
        if (name === 'child_process') {
          return {
            spawn: () => {
              const p = makeFakeLspProcess((msg, reply) => {
                if (msg.method === 'initialize') {
                  setTimeout(() => {
                    if (!p.killed) reply({ jsonrpc: '2.0', id: msg.id, result: { capabilities: {} } });
                  }, 35);
                } else if (msg.method === 'shutdown') {
                  reply({ jsonrpc: '2.0', id: msg.id, result: null });
                }
              });
              procs.push(p);
              return p;
            },
          };
        }
        return require(name);
      },
      mod,
      extPath,
      VSCODE_DIR,
      trackedSetTimeout,
      trackedClearTimeout
    );
    return { ext: mod.exports, cmds };
  })();

  // 3a. deactivate() during in-flight initialize kills child & leaves 0 leaked timers
  const actPromise = harness.ext.activate({ subscriptions: [] });
  await new Promise((r) => setTimeout(r, 10));
  await harness.ext.deactivate();
  await actPromise;
  assert.equal(procs.length, 1);
  assert.equal(procs[0].killed, true, 'In-flight LSP child must be killed when deactivate() races with activate()');
  assert.equal(activeTimers.size, 0, 'stop()/deactivate() must clear all timers with zero leaks');

  // 3b. Re-activate then trigger two overlapping restartServer calls -> only latest child stays alive!
  await harness.ext.activate({ subscriptions: [] });
  assert.equal(procs.length, 2);
  assert.equal(procs[1].killed, false);
  const r1 = harness.cmds['thea.restartServer']();
  await new Promise((r) => setTimeout(r, 5));
  const r2 = harness.cmds['thea.restartServer']();
  await Promise.all([r1, r2]);
  const alive = procs.filter((p) => !p.killed);
  assert.equal(alive.length, 1, `Expected exactly 1 live LSP child after concurrent restarts, got ${alive.length}`);
  await harness.ext.deactivate();
  assert.equal(procs.filter((p) => !p.killed).length, 0);
  assert.equal(activeTimers.size, 0, 'All shutdown/restart timers must be cleared after final deactivate()');
}

async function testDebounceFlushAndCrashSafety(ext) {
  const received = [];
  const logs = [];
  const output = { appendLine: (line) => logs.push(line) };
  const diags = { set() {}, delete() {}, clear() {} };

  let failNextHover = false;
  const fakeProc = makeFakeLspProcess((msg, reply) => {
    received.push(msg);
    if (msg.method === 'initialize') {
      reply({ jsonrpc: '2.0', id: msg.id, result: { capabilities: {} } });
    } else if (msg.method === 'textDocument/hover') {
      if (failNextHover) {
        reply({ jsonrpc: '2.0', id: msg.id, error: { code: -32603, message: 'boom' } });
      } else {
        reply({ jsonrpc: '2.0', id: msg.id, result: { contents: 'Int' } });
      }
    } else if (msg.method === 'shutdown') {
      reply({ jsonrpc: '2.0', id: msg.id, result: null });
    }
  });

  let unexpectedExitCount = 0;
  const client = new ext.TheaLspClient('fake-thea', ['lsp'], '/ws', output, diags, {
    debounceMs: 80,
    spawnFn: () => fakeProc,
    onUnexpectedExit: () => { unexpectedExitCount++; },
  });

  await client.start();
  assert.equal(client.ready, true);

  // Rapid edits must coalesce and flush BEFORE a hover request
  const uri = 'file:///ws/sample.th';
  client.scheduleDidChange(uri, 1, 'x = 1');
  client.scheduleDidChange(uri, 2, 'x = 2');
  client.scheduleDidChange(uri, 3, 'x = 3');

  // Immediately before flush, zero didChange sent
  assert.equal(received.filter((m) => m.method === 'textDocument/didChange').length, 0);

  const hoverRes = await client.safeRequest(
    uri,
    'textDocument/hover',
    { textDocument: { uri }, position: { line: 0, character: 0 } },
    null
  );
  assert.deepEqual(hoverRes, { contents: 'Int' });

  const methodsAfterHover = received.map((m) => m.method);
  const idxChange = methodsAfterHover.lastIndexOf('textDocument/didChange');
  const idxHover = methodsAfterHover.lastIndexOf('textDocument/hover');
  assert.ok(idxChange >= 0 && idxHover > idxChange, `Expected didChange before hover, got ${methodsAfterHover}`);
  assert.equal(received[idxChange].params.textDocument.version, 3);
  assert.equal(received[idxChange].params.contentChanges[0].text, 'x = 3');

  // Natural debounce firing after delay when no request flushes it
  client.scheduleDidChange(uri, 4, 'x = 4');
  client.scheduleDidChange(uri, 5, 'x = 5');
  await new Promise((r) => setTimeout(r, 130));
  const changes = received.filter((m) => m.method === 'textDocument/didChange');
  assert.equal(changes.length, 2, 'Should coalesce v4+v5 into a single debounced didChange');
  assert.equal(changes[1].params.textDocument.version, 5);

  // Crash-proof safeRequest: JSON-RPC error returns fallback instead of throwing
  failNextHover = true;
  const safeErrRes = await client.safeRequest(
    uri,
    'textDocument/hover',
    { textDocument: { uri }, position: { line: 0, character: 0 } },
    null
  );
  assert.equal(safeErrRes, null);
  assert.ok(logs.some((l) => l.includes('textDocument/hover failed') && l.includes('boom')));

  // Unexpected server crash triggers onUnexpectedExit and resolves pending safeRequest to fallback
  failNextHover = false;
  fakeProc.emit('exit', 139, null);
  assert.equal(unexpectedExitCount, 1);
  assert.equal(client.ready, false);
  const afterCrash = await client.safeRequest(uri, 'textDocument/documentSymbol', { textDocument: { uri } }, []);
  assert.deepEqual(afterCrash, []);
}

function testAutoRestartAndGpuParse(ext) {
  let history = [];
  const t0 = 100000;
  const r1 = ext.evaluateAutoRestart(history, t0);
  assert.equal(r1.allow, true);
  assert.equal(r1.attempt, 1);
  assert.equal(r1.delayMs, 250);
  history = r1.recent;

  const r2 = ext.evaluateAutoRestart(history, t0 + 1000);
  assert.equal(r2.allow, true);
  assert.equal(r2.attempt, 2);
  assert.equal(r2.delayMs, 750);
  history = r2.recent;

  const r3 = ext.evaluateAutoRestart(history, t0 + 2000);
  assert.equal(r3.allow, true);
  assert.equal(r3.attempt, 3);
  assert.equal(r3.delayMs, 1500);
  history = r3.recent;

  // 4th crash within 60s halts auto-restart
  const r4 = ext.evaluateAutoRestart(history, t0 + 3000);
  assert.equal(r4.allow, false);
  assert.equal(r4.attempt, 4);

  // After > 60s window expires, restarts are allowed again
  const r5 = ext.evaluateAutoRestart(history, t0 + 65000);
  assert.equal(r5.allow, true);
  assert.equal(r5.attempt, 1);

  // parseGpuCheckDiagnostics
  const parsed = ext.parseGpuCheckDiagnostics({
    diagnostics: [
      { line: 9, col: 5, end_col: 24, severity: 'warning', error_code: 'TH911', message: 'mem_none', fixit_hint: 'use mem_threadgroup' },
      { line: 1, col: 8, end_col: 11, severity: 'error', error_code: 'TH901', message: 'forbidden gpu' },
    ],
  });
  assert.equal(parsed.length, 2);
  assert.equal(parsed[0].line, 8);
  assert.equal(parsed[0].startCol, 4);
  assert.equal(parsed[0].endCol, 23);
  assert.equal(parsed[0].code, 'TH911');
  assert.equal(parsed[0].severity, 'warning');
  assert.match(parsed[0].message, /use mem_threadgroup/);
  assert.equal(parsed[1].severity, 'error');
  assert.equal(parsed[1].code, 'TH901');
}

function testTextMateGrammar() {
  const grammarPath = path.join(VSCODE_DIR, 'syntaxes', 'thea.tmLanguage.json');
  const grammar = JSON.parse(fs.readFileSync(grammarPath, 'utf8'));
  assert.equal(grammar.scopeName, 'source.thea');
  assert.equal(grammar.name, 'Thea');

  // Verify triple-quoted strings precede single-line strings in #expression
  const exprIncludes = grammar.repository.expression.patterns
    .map((p) => p.include)
    .filter(Boolean);
  assert.ok(
    exprIncludes.indexOf('#triple_fstrings') < exprIncludes.indexOf('#fstrings'),
    '#triple_fstrings must precede #fstrings'
  );
  assert.ok(
    exprIncludes.indexOf('#triple_strings') < exprIncludes.indexOf('#strings'),
    '#triple_strings must precede #strings'
  );

  // Compile EVERY regex in the grammar (verifies zero syntax errors / unclosed groups)
  const regexList = [];
  function walk(node, loc) {
    if (Array.isArray(node)) {
      node.forEach((item, i) => walk(item, `${loc}[${i}]`));
      return;
    }
    if (!node || typeof node !== 'object') return;
    for (const key of ['match', 'begin', 'end']) {
      if (typeof node[key] === 'string') {
        const pat = node[key];
        // Oniguruma safety: reject JS-only unicode property escapes or invalid flags
        assert.ok(!/\\p\{/.test(pat), `Avoid JS-only \\p{} in ${loc}.${key}`);
        const re = new RegExp(pat, 'm');
        regexList.push({ loc: `${loc}.${key}`, name: node.name || '', pat, re });
      }
    }
    for (const [k, v] of Object.entries(node)) {
      if (k !== 'match' && k !== 'begin' && k !== 'end') {
        walk(v, `${loc}.${k}`);
      }
    }
  }
  walk(grammar, 'grammar');
  assert.ok(regexList.length >= 25, `Expected >= 25 compiled grammar regexes, got ${regexList.length}`);

  const repoPatterns = (repoKey) => {
    const entry = grammar.repository[repoKey];
    const list = entry.patterns ? entry.patterns : [entry];
    return list.filter((p) => p.match || p.begin).map((p) => ({
      name: p.name || '',
      re: new RegExp(p.match || p.begin, 'm'),
      captures: p.captures || {},
    }));
  };

  // Attributes
  const attrPats = repoPatterns('attributes');
  for (const attr of ['@inline', '@no_alloc', '@no_block', '@layout', '@packed', '@custom_gpu']) {
    assert.ok(attrPats.some((p) => p.re.test(attr)), `Attribute not matched: ${attr}`);
  }

  // Triple-quoted strings & f-strings
  assert.ok(new RegExp(grammar.repository.triple_strings.begin).test('msl = """\nhello\n"""'));
  assert.ok(new RegExp(grammar.repository.triple_fstrings.begin).test('s = f"""hi {x}"""'));

  // Declarations: extern "C", class, layout class, type, trait, impl Trait for Type
  const declPats = repoPatterns('declarations');
  for (const line of [
    'extern "C" puts(s: U64) -> I32',
    'layout class Vec3',
    'class Counter',
    'type Expr',
    'trait Norm',
    'impl Norm for Vec3',
  ]) {
    assert.ok(declPats.some((p) => p.re.test(line)), `Declaration not matched: ${line}`);
  }

  // Imports (including metal & cuda)
  const impPats = repoPatterns('imports');
  for (const line of ['import metal', 'import cuda', 'from option import Ok, Err', 'pub import strings']) {
    assert.ok(impPats.some((p) => p.re.test(line)), `Import not matched: ${line}`);
  }

  // Keywords: let, no_block, extern, pub
  const kwPats = repoPatterns('keywords');
  for (const line of ['if let x = opt', 'no_block tick() -> Unit', 'extern foo()', 'pub x = 1']) {
    assert.ok(kwPats.some((p) => p.re.test(line)), `Keyword not matched: ${line}`);
  }

  // Modern Thea v2 types
  const primTypeRe = new RegExp(grammar.repository.types.patterns[0].match);
  for (const ty of [
    'F32', 'F64', 'Bytes', 'ByteBuffer', 'BitSet', 'Deque', 'RingBuffer',
    'PriorityQueue', 'Buffer', 'Device', 'Kernel', 'Stream', 'Dim3', 'Size', 'Thread',
  ]) {
    assert.ok(primTypeRe.test(ty), `Type not matched as support.type.primitive.thea: ${ty}`);
  }

  // ReDoS regression: linear-time function regex on 40,000 spaces must finish in < 50 ms!
  const fnRe = new RegExp(grammar.repository.functions.patterns[0].match);
  const evil = 'foo' + ' '.repeat(40000) + 'bar';
  const t0 = Date.now();
  assert.equal(fnRe.test(evil), false);
  const elapsed = Date.now() - t0;
  assert.ok(elapsed < 50, `Function regex took ${elapsed}ms on 40K spaces (possible ReDoS!)`);
  assert.equal(fnRe.test('foo[Int]('), true);
  assert.equal(fnRe.test('foo ('), true);
}

async function main() {
  const { ext } = loadExtensionWithMockVscode();
  testResolveTheaLaunch(ext);
  await testDebounceFlushAndCrashSafety(ext);
  await testSafeRunFileAndLifecycle();
  testAutoRestartAndGpuParse(ext);
  testTextMateGrammar();
  console.log('ok  VS Code launch resolver, debounced crash-proof LSP client, lifecycle safety, and TextMate grammar');
}

main().catch((err) => {
  console.error(err);
  process.exitCode = 1;
});
