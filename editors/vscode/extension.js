'use strict';

const vscode = require('vscode');
const { spawn } = require('child_process');
const path = require('path');
const fs = require('fs');

const proc = typeof process !== 'undefined' ? process : require('process');
const Buf = typeof Buffer !== 'undefined' ? Buffer : require('buffer').Buffer;
const timers = typeof setTimeout !== 'undefined'
  ? { setTimeout, clearTimeout }
  : require('timers');

const DEFAULT_DEBOUNCE_MS = 150;
const MAX_RESTARTS_IN_WINDOW = 3;
const RESTART_WINDOW_MS = 60000;
const RESTART_BACKOFF_MS = [250, 750, 1500];

function assertNoControlChars(value, label = 'argument') {
  const s = String(value);
  if (/[\r\n\0]/.test(s)) {
    throw new Error(`Refusing unsafe control character in ${label}`);
  }
  return s;
}

/**
 * Safely wrap a Windows `.cmd`/`.bat` launch via `cmd.exe /d /s /c` with
 * `shell: false` and `windowsVerbatimArguments: true` (avoids Node
 * CVE-2024-27980 and handles paths with spaces without shell injection).
 */
function buildWinBatchSpawn(batchPath, args) {
  const quoteCmdToken = (raw, label) => {
    const s = assertNoControlChars(raw, label);
    if (/["%!]/.test(s)) {
      throw new Error(`Refusing unsafe cmd.exe metacharacter in ${label}`);
    }
    return `"${s}"`;
  };
  const tokens = [
    quoteCmdToken(batchPath, 'batch path'),
    ...(Array.isArray(args) ? args : []).map((a, i) => quoteCmdToken(a, `arg[${i}]`)),
  ];
  const comspec = (proc.env && (proc.env.ComSpec || proc.env.COMSPEC)) || 'cmd.exe';
  return {
    command: comspec,
    args: ['/d', '/s', '/c', `"${tokens.join(' ')}"`],
    shell: false,
    windowsVerbatimArguments: true,
  };
}

/**
 * Cross-platform launch resolver for `thea lsp`, `thea doctor`, etc.
 *
 * Priority order:
 *  1. Explicit user setting `thea.path` (non-empty and !== 'thea')
 *  2. Direct native tooling binary (`build/mac/thea-tooling`, `bin/thea-tooling`,
 *     or `build/win/thea-tooling.exe`) — zero shell wrapper overhead
 *  3. Native workspace CLI (`build/mac/thea`, `build/linux/thea`, `build/win/thea.exe`,
 *     `bin/thea.exe`, `bin/thea`, or safe `cmd.exe /d /s /c` wrapper around `bin/thea.cmd`)
 *  4. Legacy `<ws>/build/thea`
 *  5. Fallback `thea` on `PATH`
 */
function resolveTheaLaunch(workspaceRoot, platform = proc.platform, options = {}) {
  const subcommand = options.subcommand || 'lsp';
  const extraArgs = Array.isArray(options.extraArgs) ? options.extraArgs : [];
  const existsSync = options.existsSync || fs.existsSync;
  const pathMod = platform === 'win32' ? path.win32 : path.posix;

  let configuredPath = options.configuredPath;
  let configuredArgs = options.configuredArgs;
  if (configuredPath === undefined || configuredArgs === undefined) {
    const cfg = vscode.workspace && typeof vscode.workspace.getConfiguration === 'function'
      ? vscode.workspace.getConfiguration('thea')
      : null;
    if (configuredPath === undefined) {
      configuredPath = cfg ? cfg.get('path', 'thea') : 'thea';
    }
    if (configuredArgs === undefined) {
      configuredArgs = cfg ? cfg.get('lsp.args', ['lsp']) : ['lsp'];
    }
  }

  const trimmedPath = typeof configuredPath === 'string' ? configuredPath.trim() : '';
  const lspArgs = Array.isArray(configuredArgs) && configuredArgs.length > 0
    ? configuredArgs.map(String)
    : ['lsp'];
  const subArgs = subcommand === 'lsp' ? lspArgs : [subcommand, ...extraArgs];

  // 1. Explicit user `thea.path`
  if (trimmedPath && trimmedPath !== 'thea') {
    if (platform === 'win32' && /\.(cmd|bat)$/i.test(trimmedPath)) {
      return {
        ...buildWinBatchSpawn(trimmedPath, subArgs),
        mode: 'configured',
      };
    }
    return {
      command: trimmedPath,
      args: subArgs,
      shell: false,
      windowsVerbatimArguments: false,
      mode: 'configured',
    };
  }

  if (workspaceRoot) {
    // 2. Direct native tooling binary
    if (platform === 'win32') {
      const winTooling = pathMod.join(workspaceRoot, 'build', 'win', 'thea-tooling.exe');
      if (existsSync(winTooling)) {
        return {
          command: winTooling,
          args: [
            pathMod.join(workspaceRoot, 'bin', 'thea.cmd'),
            pathMod.join(workspaceRoot, 'library'),
            subcommand,
            ...extraArgs,
          ],
          shell: false,
          windowsVerbatimArguments: false,
          mode: 'native-win',
        };
      }
    } else {
      const macTooling = pathMod.join(workspaceRoot, 'build', 'mac', 'thea-tooling');
      if (existsSync(macTooling)) {
        return {
          command: macTooling,
          args: [
            pathMod.join(workspaceRoot, 'bin', 'thea'),
            pathMod.join(workspaceRoot, 'library'),
            subcommand,
            ...extraArgs,
          ],
          shell: false,
          windowsVerbatimArguments: false,
          mode: 'native-mac',
        };
      }
      const binTooling = pathMod.join(workspaceRoot, 'bin', 'thea-tooling');
      if (existsSync(binTooling)) {
        return {
          command: binTooling,
          args: [
            pathMod.join(workspaceRoot, 'bin', 'thea'),
            pathMod.join(workspaceRoot, 'library'),
            subcommand,
            ...extraArgs,
          ],
          shell: false,
          windowsVerbatimArguments: false,
          mode: 'native-bin',
        };
      }
    }

    // 3. Workspace native CLI binary or launcher
    if (platform === 'win32') {
      const winCli = pathMod.join(workspaceRoot, 'build', 'win', 'thea.exe');
      if (existsSync(winCli)) {
        return {
          command: winCli,
          args: [subcommand, ...extraArgs],
          shell: false,
          windowsVerbatimArguments: false,
          mode: 'native-win-cli',
        };
      }
      const binWinCli = pathMod.join(workspaceRoot, 'bin', 'thea.exe');
      if (existsSync(binWinCli)) {
        return {
          command: binWinCli,
          args: [subcommand, ...extraArgs],
          shell: false,
          windowsVerbatimArguments: false,
          mode: 'native-win-bin',
        };
      }
      const winCmd = pathMod.join(workspaceRoot, 'bin', 'thea.cmd');
      if (existsSync(winCmd)) {
        return {
          ...buildWinBatchSpawn(winCmd, [subcommand, ...extraArgs]),
          mode: 'wrapper-win-cmd',
        };
      }
    } else {
      const osSub = platform === 'darwin' ? 'mac' : 'linux';
      const nativeCli = pathMod.join(workspaceRoot, 'build', osSub, 'thea');
      if (existsSync(nativeCli)) {
        return {
          command: nativeCli,
          args: [subcommand, ...extraArgs],
          shell: false,
          windowsVerbatimArguments: false,
          mode: 'native-unix-cli',
        };
      }
      const unixCli = pathMod.join(workspaceRoot, 'bin', 'thea');
      if (existsSync(unixCli)) {
        return {
          command: unixCli,
          args: [subcommand, ...extraArgs],
          shell: false,
          windowsVerbatimArguments: false,
          mode: 'wrapper-unix',
        };
      }
    }

    // 4. Legacy `<workspace>/build/thea`
    const legacy = pathMod.join(workspaceRoot, 'build', platform === 'win32' ? 'thea.exe' : 'thea');
    if (existsSync(legacy)) {
      return {
        command: legacy,
        args: subArgs,
        shell: false,
        windowsVerbatimArguments: false,
        mode: 'legacy-build',
      };
    }
    if (platform === 'win32') {
      const legacyNoExt = pathMod.join(workspaceRoot, 'build', 'thea');
      if (existsSync(legacyNoExt)) {
        return {
          command: legacyNoExt,
          args: subArgs,
          shell: false,
          windowsVerbatimArguments: false,
          mode: 'legacy-build',
        };
      }
    }
  }

  // 5. Fallback `thea` on PATH
  return {
    command: 'thea',
    args: subArgs,
    shell: false,
    windowsVerbatimArguments: false,
    mode: 'path-fallback',
  };
}

/**
 * Resolve the cleanest command for `Thea: Run Current File`.
 */
function resolveRunFileCommand(filePath, workspaceRoot, platform = proc.platform, options = {}) {
  assertNoControlChars(filePath, 'file path');
  const existsSync = options.existsSync || fs.existsSync;
  const pathMod = platform === 'win32' ? path.win32 : path.posix;
  let configuredPath = options.configuredPath;
  if (configuredPath === undefined) {
    const cfg = vscode.workspace && typeof vscode.workspace.getConfiguration === 'function'
      ? vscode.workspace.getConfiguration('thea')
      : null;
    configuredPath = cfg ? cfg.get('path', 'thea') : 'thea';
  }
  const trimmedPath = typeof configuredPath === 'string' ? configuredPath.trim() : '';
  if (trimmedPath && trimmedPath !== 'thea') {
    const isBatch = platform === 'win32' && /\.(cmd|bat)$/i.test(trimmedPath);
    return { command: trimmedPath, args: ['run', filePath], shell: false, isBatch, mode: 'configured' };
  }

  if (workspaceRoot) {
    if (platform === 'win32') {
      const winCli = pathMod.join(workspaceRoot, 'build', 'win', 'thea.exe');
      if (existsSync(winCli)) {
        return { command: winCli, args: ['run', filePath], shell: false, isBatch: false, mode: 'native-win-cli' };
      }
      const binWinCli = pathMod.join(workspaceRoot, 'bin', 'thea.exe');
      if (existsSync(binWinCli)) {
        return { command: binWinCli, args: ['run', filePath], shell: false, isBatch: false, mode: 'native-win-bin' };
      }
      const winCmd = pathMod.join(workspaceRoot, 'bin', 'thea.cmd');
      if (existsSync(winCmd)) {
        return { command: winCmd, args: ['run', filePath], shell: false, isBatch: true, mode: 'wrapper-win-cmd' };
      }
    } else {
      const osSub = platform === 'darwin' ? 'mac' : 'linux';
      const nativeCli = pathMod.join(workspaceRoot, 'build', osSub, 'thea');
      if (existsSync(nativeCli)) {
        return { command: nativeCli, args: ['run', filePath], shell: false, isBatch: false, mode: 'native-unix-cli' };
      }
      const unixCli = pathMod.join(workspaceRoot, 'bin', 'thea');
      if (existsSync(unixCli)) {
        return { command: unixCli, args: ['run', filePath], shell: false, isBatch: false, mode: 'wrapper-unix' };
      }
    }
  }

  return { command: 'thea', args: ['run', filePath], shell: false, isBatch: false, mode: 'path-fallback' };
}

/**
 * Quote a single argument strictly literally for terminal fallback:
 *  - Rejects `\r`, `\n`, `\0` (fail-closed)
 *  - Windows (PowerShell): single-quoted `'...'` with `'` -> `''` (zero `$(...)`/`%VAR%` interpolation)
 *  - POSIX (`sh`/`bash`/`zsh`): single-quoted `'...'` with `'` -> `'\''`
 */
function shellQuote(arg, platform = proc.platform) {
  const s = assertNoControlChars(arg, 'shell argument');
  if (platform === 'win32') {
    if (/^[A-Za-z0-9_./:\\-]+$/.test(s)) return s;
    return "'" + s.replace(/'/g, "''") + "'";
  }
  if (/^[A-Za-z0-9_./:@%+=,-]+$/.test(s)) return s;
  return "'" + s.replace(/'/g, "'\\''") + "'";
}

function formatTerminalCommand(command, args, platform = proc.platform) {
  const parts = [command, ...args].map((a) => shellQuote(a, platform));
  if (platform === 'win32') {
    return `& ${parts.join(' ')}`;
  }
  return parts.join(' ');
}

/**
 * Execute `Thea: Run Current File` with zero shell interpolation via
 * `vscode.tasks.executeTask` + `vscode.ProcessExecution`, falling back to a
 * strictly literal-quoted integrated terminal only if tasks API is unavailable.
 */
async function executeRunFile(filePath, workspaceRoot, platform = proc.platform, options = {}) {
  const runCmd = resolveRunFileCommand(filePath, workspaceRoot, platform, options);
  const canUseTasks =
    vscode.tasks &&
    typeof vscode.tasks.executeTask === 'function' &&
    typeof vscode.Task === 'function';
  if (canUseTasks && !runCmd.isBatch && typeof vscode.ProcessExecution === 'function') {
    const exec = new vscode.ProcessExecution(runCmd.command, runCmd.args, {
      cwd: workspaceRoot || undefined,
    });
    const scope =
      (vscode.workspace && vscode.workspace.workspaceFolders && vscode.workspace.workspaceFolders[0]) ||
      (vscode.TaskScope ? vscode.TaskScope.Workspace : 2);
    const task = new vscode.Task(
      { type: 'thea', command: 'runFile' },
      scope,
      'Thea Run',
      'thea',
      exec
    );
    await vscode.tasks.executeTask(task);
    return { method: 'process-task', command: runCmd.command, args: runCmd.args };
  }
  if (canUseTasks && runCmd.isBatch && typeof vscode.ShellExecution === 'function') {
    const exec = new vscode.ShellExecution(runCmd.command, runCmd.args, {
      cwd: workspaceRoot || undefined,
    });
    const scope =
      (vscode.workspace && vscode.workspace.workspaceFolders && vscode.workspace.workspaceFolders[0]) ||
      (vscode.TaskScope ? vscode.TaskScope.Workspace : 2);
    const task = new vscode.Task(
      { type: 'thea', command: 'runFile' },
      scope,
      'Thea Run',
      'thea',
      exec
    );
    await vscode.tasks.executeTask(task);
    return { method: 'shell-task', command: runCmd.command, args: runCmd.args };
  }

  const existing = (vscode.window.terminals || []).find((t) => t.name === 'Thea Run');
  const terminal = existing || vscode.window.createTerminal({ name: 'Thea Run', cwd: workspaceRoot || undefined });
  terminal.show(true);
  const line = formatTerminalCommand(runCmd.command, runCmd.args, platform);
  terminal.sendText(line, true);
  return { method: 'terminal', line, command: runCmd.command, args: runCmd.args };
}

/**
 * Compute bounded auto-restart decision (at most `maxRetries` restarts in `windowMs`).
 */
function evaluateAutoRestart(crashTimestamps, nowMs, maxRetries = MAX_RESTARTS_IN_WINDOW, windowMs = RESTART_WINDOW_MS) {
  const recent = crashTimestamps.filter((ts) => nowMs - ts <= windowMs);
  recent.push(nowMs);
  const attempt = recent.length;
  const allow = attempt <= maxRetries;
  const delayMs = RESTART_BACKOFF_MS[Math.min(attempt - 1, RESTART_BACKOFF_MS.length - 1)] || 1500;
  return { allow, attempt, delayMs, recent };
}

/**
 * Convert `thea_agent_mcp.py gpu-check` JSON payload into diagnostic descriptors.
 */
function parseGpuCheckDiagnostics(payload) {
  if (!payload || !Array.isArray(payload.diagnostics)) {
    return [];
  }
  return payload.diagnostics.map((d) => {
    const line = Math.max(0, (Number(d.line) || 1) - 1);
    const startCol = Math.max(0, (Number(d.col) || 1) - 1);
    const endCol = Math.max(startCol + 1, (Number(d.end_col) || startCol + 1) - 1);
    const code = d.error_code || 'TH900';
    const hint = d.fixit_hint ? ` (${d.fixit_hint})` : '';
    return {
      line,
      startCol,
      endCol,
      severity: d.severity === 'error' ? 'error' : 'warning',
      code,
      message: `${d.message || ''}${hint}`,
      source: 'thea-gpu',
    };
  });
}

/**
 * Minimal zero-dependency JSON-RPC 2.0 stdio LSP client for `thea lsp`.
 * Includes per-document `didChange` debouncing with flush-before-request,
 * EPIPE safety, and structured error handling.
 */
class TheaLspClient {
  constructor(command, args, workspaceRoot, outputChannel, diagnosticCollection, options = {}) {
    this.command = command;
    this.args = Array.isArray(args) ? args : [];
    this.workspaceRoot = workspaceRoot;
    this.output = outputChannel;
    this.diagnostics = diagnosticCollection;
    this.windowsVerbatimArguments = Boolean(options.windowsVerbatimArguments);
    this.spawnFn = options.spawnFn || spawn;
    this.debounceMs = typeof options.debounceMs === 'number' && options.debounceMs >= 0
      ? options.debounceMs
      : DEFAULT_DEBOUNCE_MS;
    this.onUnexpectedExit = typeof options.onUnexpectedExit === 'function' ? options.onUnexpectedExit : null;
    this.proc = null;
    this.nextId = 1;
    this.pending = new Map();
    this.pendingChanges = new Map();
    this.buffer = Buf.alloc(0);
    this.ready = false;
    this.disposed = false;
  }

  log(line) {
    if (this.output && typeof this.output.appendLine === 'function') {
      this.output.appendLine(line);
    }
  }

  start() {
    if (this.proc) {
      return Promise.resolve();
    }
    this.disposed = false;
    this.log(`[thea-lsp] starting: ${this.command} ${this.args.join(' ')}`);
    const opts = {
      stdio: ['pipe', 'pipe', 'pipe'],
      cwd: this.workspaceRoot || undefined,
      shell: false,
      windowsVerbatimArguments: this.windowsVerbatimArguments,
    };

    try {
      this.proc = this.spawnFn(this.command, this.args, opts);
    } catch (err) {
      this.log(`[thea-lsp spawn error] ${err.message}`);
      return Promise.reject(err);
    }

    if (this.proc.stdin && typeof this.proc.stdin.on === 'function') {
      this.proc.stdin.on('error', (err) => {
        this.log(`[thea-lsp stdin error] ${err.message}`);
      });
    }
    if (this.proc.stdout && typeof this.proc.stdout.on === 'function') {
      this.proc.stdout.on('data', (chunk) => this.onData(chunk));
    }
    if (this.proc.stderr && typeof this.proc.stderr.on === 'function') {
      this.proc.stderr.on('data', (chunk) => {
        this.log(`[thea-lsp stderr] ${chunk.toString('utf8').trimEnd()}`);
      });
    }

    this.proc.on('error', (err) => {
      this.log(`[thea-lsp error] ${err.message}`);
      this.proc = null;
      this.ready = false;
      this.rejectAll(err);
    });
    this.proc.on('exit', (code, signal) => {
      this.log(`[thea-lsp exited] code=${code} signal=${signal}`);
      const wasDisposed = this.disposed;
      this.clearAllPendingChanges();
      this.proc = null;
      this.ready = false;
      this.rejectAll(new Error(`thea lsp exited (code=${code}, signal=${signal})`));
      if (!wasDisposed && this.onUnexpectedExit) {
        this.onUnexpectedExit(code, signal);
      }
    });

    const rootUri = this.workspaceRoot && vscode.Uri && typeof vscode.Uri.file === 'function'
      ? vscode.Uri.file(this.workspaceRoot).toString()
      : null;
    return this.sendRequest('initialize', {
      processId: proc.pid,
      rootUri,
      rootPath: this.workspaceRoot || null,
      capabilities: {
        textDocument: {
          hover: { contentFormat: ['markdown', 'plaintext'] },
          completion: { completionItem: { snippetSupport: false } },
          publishDiagnostics: {},
          documentSymbol: { hierarchicalDocumentSymbolSupport: true },
          rename: {},
          formatting: {},
        },
      },
    }).then((initResult) => {
      this.ready = true;
      this.sendNotification('initialized', {});
      return initResult;
    });
  }

  rejectAll(err) {
    for (const [, entry] of this.pending) {
      entry.reject(err);
    }
    this.pending.clear();
  }

  onData(chunk) {
    const piece = Buf.isBuffer(chunk) ? chunk : Buf.from(chunk);
    this.buffer = Buf.concat([this.buffer, piece]);
    while (true) {
      const headerEnd = this.buffer.indexOf('\r\n\r\n');
      if (headerEnd < 0) {
        break;
      }
      const headerText = this.buffer.slice(0, headerEnd).toString('ascii');
      let contentLength = -1;
      for (const line of headerText.split('\r\n')) {
        const m = /^content-length:\s*(\d+)/i.exec(line.trim());
        if (m) {
          contentLength = parseInt(m[1], 10);
        }
      }
      if (contentLength < 0) {
        this.buffer = this.buffer.slice(headerEnd + 4);
        continue;
      }
      const totalLen = headerEnd + 4 + contentLength;
      if (this.buffer.length < totalLen) {
        break;
      }
      const bodyBytes = this.buffer.slice(headerEnd + 4, totalLen);
      this.buffer = this.buffer.slice(totalLen);
      try {
        const msg = JSON.parse(bodyBytes.toString('utf8'));
        this.handleMessage(msg);
      } catch (e) {
        this.log(`[thea-lsp parse error] ${e.message}`);
      }
    }
  }

  handleMessage(msg) {
    if (Object.prototype.hasOwnProperty.call(msg, 'id') && msg.id !== null) {
      const pending = this.pending.get(msg.id);
      if (pending) {
        this.pending.delete(msg.id);
        if (msg.error) {
          pending.reject(new Error(msg.error.message || 'LSP error'));
        } else {
          pending.resolve(msg.result);
        }
      }
      return;
    }
    if (msg.method === 'textDocument/publishDiagnostics' && msg.params) {
      this.applyDiagnostics(msg.params);
    }
  }

  applyDiagnostics(params) {
    if (!params.uri || !this.diagnostics) {
      return;
    }
    const uri = vscode.Uri.parse(params.uri);
    const items = (params.diagnostics || []).map((d) => {
      const range = lspRangeToVsCode(d.range);
      const sev = d.severity === 1
        ? vscode.DiagnosticSeverity.Error
        : d.severity === 2
          ? vscode.DiagnosticSeverity.Warning
          : vscode.DiagnosticSeverity.Information;
      const diag = new vscode.Diagnostic(range, d.message || '', sev);
      diag.source = d.source || 'thea';
      if (d.code !== undefined && d.code !== null) {
        diag.code = d.code;
      }
      return diag;
    });
    this.diagnostics.set(uri, items);
  }

  writeMessage(obj) {
    if (!this.proc || !this.proc.stdin || !this.proc.stdin.writable) {
      return false;
    }
    try {
      const json = JSON.stringify(obj);
      const body = Buf.from(json, 'utf8');
      const header = Buf.from(`Content-Length: ${body.length}\r\n\r\n`, 'ascii');
      this.proc.stdin.write(Buf.concat([header, body]));
      return true;
    } catch (err) {
      this.log(`[thea-lsp write error] ${err.message}`);
      return false;
    }
  }

  sendRequest(method, params) {
    if (!this.proc) {
      return Promise.reject(new Error('Language server is not running'));
    }
    const id = this.nextId++;
    return new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject });
      const ok = this.writeMessage({ jsonrpc: '2.0', id, method, params });
      if (!ok) {
        this.pending.delete(id);
        reject(new Error('Language server stdin is not writable'));
      }
    });
  }

  sendNotification(method, params) {
    this.writeMessage({ jsonrpc: '2.0', method, params });
  }

  scheduleDidChange(uriStr, version, text) {
    const existing = this.pendingChanges.get(uriStr);
    if (existing && existing.timer !== null) {
      timers.clearTimeout(existing.timer);
    }
    if (this.debounceMs <= 0) {
      this.pendingChanges.delete(uriStr);
      this.sendNotification('textDocument/didChange', {
        textDocument: { uri: uriStr, version },
        contentChanges: [{ text }],
      });
      return;
    }
    const timer = timers.setTimeout(() => {
      this.pendingChanges.delete(uriStr);
      if (this.ready && this.proc) {
        this.sendNotification('textDocument/didChange', {
          textDocument: { uri: uriStr, version },
          contentChanges: [{ text }],
        });
      }
    }, this.debounceMs);
    this.pendingChanges.set(uriStr, { timer, version, text });
  }

  flushDidChange(uriStr) {
    if (uriStr !== undefined) {
      const entry = this.pendingChanges.get(uriStr);
      if (!entry) return false;
      if (entry.timer !== null) {
        timers.clearTimeout(entry.timer);
      }
      this.pendingChanges.delete(uriStr);
      if (this.ready && this.proc) {
        this.sendNotification('textDocument/didChange', {
          textDocument: { uri: uriStr, version: entry.version },
          contentChanges: [{ text: entry.text }],
        });
        return true;
      }
      return false;
    }
    let flushed = false;
    for (const key of Array.from(this.pendingChanges.keys())) {
      if (this.flushDidChange(key)) {
        flushed = true;
      }
    }
    return flushed;
  }

  clearDidChange(uriStr) {
    const entry = this.pendingChanges.get(uriStr);
    if (entry && entry.timer !== null) {
      timers.clearTimeout(entry.timer);
    }
    this.pendingChanges.delete(uriStr);
  }

  clearAllPendingChanges() {
    for (const entry of this.pendingChanges.values()) {
      if (entry && entry.timer !== null) {
        timers.clearTimeout(entry.timer);
      }
    }
    this.pendingChanges.clear();
  }

  async safeRequest(uriStr, method, params, fallback) {
    if (!this.ready || !this.proc) {
      return fallback;
    }
    try {
      if (uriStr) {
        this.flushDidChange(uriStr);
      }
      return await this.sendRequest(method, params);
    } catch (err) {
      this.log(`[thea-lsp ${method} failed] ${err && err.message ? err.message : String(err)}`);
      return fallback;
    }
  }

  async stop() {
    this.disposed = true;
    this.clearAllPendingChanges();
    if (!this.proc) {
      return;
    }
    let shutdownTimer = null;
    try {
      await Promise.race([
        this.sendRequest('shutdown', null),
        new Promise((resolve) => {
          shutdownTimer = timers.setTimeout(() => {
            shutdownTimer = null;
            resolve();
          }, 1000);
        }),
      ]);
      this.sendNotification('exit', null);
    } catch (_) {
      // Ignore shutdown errors on teardown
    } finally {
      if (shutdownTimer !== null) {
        timers.clearTimeout(shutdownTimer);
        shutdownTimer = null;
      }
    }
    if (this.proc) {
      try {
        this.proc.kill();
      } catch (_) {
        // Ignore kill race
      }
      this.proc = null;
    }
    this.ready = false;
  }
}

function lspRangeToVsCode(range) {
  if (!range || !range.start || !range.end) {
    return new vscode.Range(0, 0, 0, 1);
  }
  return new vscode.Range(
    new vscode.Position(Math.max(0, range.start.line || 0), Math.max(0, range.start.character || 0)),
    new vscode.Position(Math.max(0, range.end.line || 0), Math.max(0, range.end.character || 0))
  );
}

function vsCodePosToLsp(pos) {
  return { line: pos.line, character: pos.character };
}

function lspSymbolKindToVsCode(kind) {
  const map = {
    5: vscode.SymbolKind.Class,
    6: vscode.SymbolKind.Method,
    8: vscode.SymbolKind.Field,
    10: vscode.SymbolKind.Enum,
    11: vscode.SymbolKind.Interface,
    12: vscode.SymbolKind.Function,
    13: vscode.SymbolKind.Variable,
    22: vscode.SymbolKind.EnumMember,
    26: vscode.SymbolKind.TypeParameter,
  };
  return map[kind] || vscode.SymbolKind.Symbol;
}

function lspCompletionKindToVsCode(kind) {
  const map = {
    2: vscode.CompletionItemKind.Method,
    3: vscode.CompletionItemKind.Function,
    5: vscode.CompletionItemKind.Field,
    6: vscode.CompletionItemKind.Variable,
    9: vscode.CompletionItemKind.Module,
    10: vscode.CompletionItemKind.Enum,
    11: vscode.CompletionItemKind.Interface,
    12: vscode.CompletionItemKind.Function,
    13: vscode.CompletionItemKind.Variable,
    14: vscode.CompletionItemKind.Keyword,
  };
  return map[kind] || vscode.CompletionItemKind.Text;
}

function toDocumentSymbols(items) {
  return (items || []).map((s) => {
    const sym = new vscode.DocumentSymbol(
      s.name || '<anon>',
      s.detail || '',
      lspSymbolKindToVsCode(s.kind),
      lspRangeToVsCode(s.range),
      lspRangeToVsCode(s.selectionRange || s.range)
    );
    if (Array.isArray(s.children) && s.children.length > 0) {
      sym.children = toDocumentSymbols(s.children);
    }
    return sym;
  });
}

function resolveTheaExecutable(workspaceRoot) {
  return resolveTheaLaunch(workspaceRoot).command;
}

// Cache headings per document version, so scrolling never scans the file.
function installSectionStatus(context) {
  const item = vscode.window.createStatusBarItem('thea.visibility', vscode.StatusBarAlignment.Right, 50);
  item.name = 'Thea visibility section';
  const cache = new WeakMap();

  function update() {
    const editor = vscode.window.activeTextEditor;
    if (!editor || editor.document.languageId !== 'thea') return item.hide();
    const doc = editor.document;
    let index = cache.get(doc);
    if (!index || index.version !== doc.version) {
      const sections = [];
      // A bare identifier on a continuation line belongs to its expression.
      // Ignore brackets and section words inside triple-quoted strings,
      // single-line strings, and comments while counting depth.
      const tokens = /\/\/[^\r\n]*|"""(?:\\[\s\S]|[^\\])*?"""|"(?:\\.|[^"\\\r\n])*"|[()[\]{}]|^(public|private)[ \t]*(?=\/\/|$)/gm;
      let depth = 0;
      for (const match of doc.getText().matchAll(tokens)) {
        if (match[1] && depth === 0) {
          sections.push({ line: doc.positionAt(match.index).line, name: match[1] });
        } else if ('([{'.includes(match[0])) {
          depth++;
        } else if (')]}'.includes(match[0]) && depth > 0) {
          depth--;
        }
      }
      index = { version: doc.version, sections };
      cache.set(doc, index);
    }
    if (index.sections.length === 0) return item.hide();

    const cursor = editor.selection.active;
    const ranges = editor.visibleRanges;
    const followsCursor = !ranges.length || ranges.some((range) => range.contains(cursor));
    const line = followsCursor ? cursor.line : ranges[0].start.line;
    let current;
    for (const section of index.sections) {
      if (section.line > line) break;
      current = section;
    }
    const name = current ? current.name : 'private';
    item.text = (name === 'public' ? '$(globe) ' : '$(lock) ') + name;
    const source = current ? `section on line ${current.line + 1}` : 'default before the first section';
    item.tooltip = `Thea ${name} ${source} · ${followsCursor ? "cursor" : "first visible line"}`;
    item.show();
  }

  context.subscriptions.push(
    item,
    vscode.window.onDidChangeActiveTextEditor(update),
    vscode.window.onDidChangeTextEditorSelection(update),
    vscode.window.onDidChangeTextEditorVisibleRanges(update),
    vscode.workspace.onDidChangeTextDocument(({ document }) => {
      if (document === vscode.window.activeTextEditor?.document) update();
    })
  );
  update();
}

let activeClient = null;
let restartTimer = null;
let isStopping = false;
let sessionGen = 0;

async function activate(context) {
  isStopping = false;
  const activationGen = ++sessionGen;
  installSectionStatus(context);
  const output = vscode.window.createOutputChannel('Thea');
  const diagnostics = vscode.languages.createDiagnosticCollection('thea');
  const gpuDiagnostics = vscode.languages.createDiagnosticCollection('thea-gpu');
  context.subscriptions.push(output, diagnostics, gpuDiagnostics);

  const folders = vscode.workspace.workspaceFolders;
  const workspaceRoot = folders && folders.length > 0 ? folders[0].uri.fsPath : '';

  let lspStatus = null;
  let crashTimestamps = [];

  function ensureLspStatus() {
    if (!lspStatus && vscode.window && typeof vscode.window.createStatusBarItem === 'function') {
      lspStatus = vscode.window.createStatusBarItem('thea.lspStatus', vscode.StatusBarAlignment.Right, 49);
      lspStatus.name = 'Thea Language Server';
      lspStatus.command = 'thea.restartServer';
      context.subscriptions.push(lspStatus);
    }
    return lspStatus;
  }

  function setLspStatus(state, detail) {
    const bar = ensureLspStatus();
    if (!bar) return;
    if (state === 'starting') {
      bar.text = '$(sync~spin) Thea LSP';
      bar.tooltip = detail || 'Starting Thea Language Server… (click to restart)';
    } else if (state === 'ready') {
      bar.text = '$(sparkle) Thea LSP';
      bar.tooltip = detail || 'Thea Language Server is running (click to restart)';
    } else {
      bar.text = '$(warning) Thea LSP';
      bar.tooltip = detail || 'Thea Language Server stopped or failed (click to restart)';
    }
    if (typeof bar.show === 'function') {
      bar.show();
    }
  }

  function syncOpenDocuments(client) {
    const docs = (vscode.workspace && vscode.workspace.textDocuments) || [];
    for (const doc of docs) {
      if (doc.languageId === 'thea') {
        client.sendNotification('textDocument/didOpen', {
          textDocument: {
            uri: doc.uri.toString(),
            languageId: 'thea',
            version: doc.version,
            text: doc.getText(),
          },
        });
      }
    }
  }

  async function startClient(expectedGen) {
    const cfg = vscode.workspace.getConfiguration('thea');
    if (!cfg.get('lsp.enabled', true)) {
      return;
    }
    const myGen = expectedGen !== undefined ? expectedGen : ++sessionGen;
    if (isStopping || myGen !== sessionGen) {
      return;
    }
    if (restartTimer !== null) {
      timers.clearTimeout(restartTimer);
      restartTimer = null;
    }

    const launch = resolveTheaLaunch(workspaceRoot, proc.platform, { subcommand: 'lsp' });
    const rawDebounce = cfg.get('lsp.debounceMs', DEFAULT_DEBOUNCE_MS);
    const debounceMs = typeof rawDebounce === 'number' && rawDebounce >= 0 ? rawDebounce : DEFAULT_DEBOUNCE_MS;

    setLspStatus('starting', `Starting Thea LSP (${launch.mode}: ${launch.command})…`);
    const client = new TheaLspClient(
      launch.command,
      launch.args,
      workspaceRoot,
      output,
      diagnostics,
      {
        windowsVerbatimArguments: launch.windowsVerbatimArguments,
        debounceMs,
        onUnexpectedExit: (code, signal) => {
          if (isStopping || myGen !== sessionGen) return;
          const decision = evaluateAutoRestart(crashTimestamps, Date.now());
          crashTimestamps = decision.recent;
          if (decision.allow) {
            const msg = `Thea LSP exited unexpectedly (code=${code}, signal=${signal}); restarting (${decision.attempt}/${MAX_RESTARTS_IN_WINDOW}) in ${decision.delayMs}ms…`;
            if (output && typeof output.appendLine === 'function') {
              output.appendLine(`[thea] ${msg}`);
            }
            setLspStatus('starting', msg);
            restartTimer = timers.setTimeout(() => {
              restartTimer = null;
              if (!isStopping && myGen === sessionGen) {
                startClient(myGen).catch(() => {});
              }
            }, decision.delayMs);
          } else {
            const msg = `Thea LSP crashed ${MAX_RESTARTS_IN_WINDOW} times within 60s; auto-restart paused. Click to restart or inspect Output.`;
            if (output && typeof output.appendLine === 'function') {
              output.appendLine(`[thea] ${msg}`);
            }
            setLspStatus('error', msg);
          }
        },
      }
    );
    activeClient = client;

    try {
      await client.start();
      if (isStopping || myGen !== sessionGen) {
        await client.stop();
        if (activeClient === client) {
          activeClient = null;
        }
        return;
      }
      setLspStatus('ready', `Thea LSP active (${launch.mode}: ${launch.command}) — click to restart`);
      syncOpenDocuments(client);
    } catch (err) {
      if (activeClient === client) {
        activeClient = null;
      }
      if (isStopping || myGen !== sessionGen) {
        return;
      }
      if (output && typeof output.appendLine === 'function') {
        output.appendLine(`[thea] failed to start LSP (${launch.command}): ${err.message}`);
      }
      setLspStatus('error', `Failed to start Thea LSP: ${err.message} (click to restart)`);
    }
  }

  await startClient(activationGen);

  context.subscriptions.push(
    vscode.workspace.onDidOpenTextDocument((doc) => {
      if (doc.languageId === 'thea' && activeClient && activeClient.ready) {
        activeClient.sendNotification('textDocument/didOpen', {
          textDocument: {
            uri: doc.uri.toString(),
            languageId: 'thea',
            version: doc.version,
            text: doc.getText(),
          },
        });
      }
    }),
    vscode.workspace.onDidChangeTextDocument((event) => {
      const doc = event.document;
      if (doc.languageId === 'thea' && activeClient && activeClient.ready) {
        activeClient.scheduleDidChange(doc.uri.toString(), doc.version, doc.getText());
      }
    }),
    vscode.workspace.onDidSaveTextDocument((doc) => {
      if (doc.languageId === 'thea' && activeClient && activeClient.ready) {
        const uriStr = doc.uri.toString();
        activeClient.flushDidChange(uriStr);
        activeClient.sendNotification('textDocument/didSave', {
          textDocument: { uri: uriStr },
          text: doc.getText(),
        });
      }
    }),
    vscode.workspace.onDidCloseTextDocument((doc) => {
      const uriStr = doc.uri ? doc.uri.toString() : '';
      if (gpuDiagnostics && doc.uri && typeof gpuDiagnostics.delete === 'function') {
        gpuDiagnostics.delete(doc.uri);
      }
      if (doc.languageId === 'thea' && activeClient) {
        activeClient.clearDidChange(uriStr);
        if (activeClient.ready) {
          activeClient.sendNotification('textDocument/didClose', {
            textDocument: { uri: uriStr },
          });
        }
      }
    })
  );

  const selector = { language: 'thea', scheme: 'file' };

  context.subscriptions.push(
    vscode.languages.registerHoverProvider(selector, {
      async provideHover(doc, pos) {
        if (!activeClient || !activeClient.ready) return null;
        const uriStr = doc.uri.toString();
        const res = await activeClient.safeRequest(
          uriStr,
          'textDocument/hover',
          { textDocument: { uri: uriStr }, position: vsCodePosToLsp(pos) },
          null
        );
        if (!res || !res.contents) return null;
        const md = typeof res.contents === 'string' ? res.contents : res.contents.value;
        return new vscode.Hover(new vscode.MarkdownString(md || ''));
      },
    }),
    vscode.languages.registerDefinitionProvider(selector, {
      async provideDefinition(doc, pos) {
        if (!activeClient || !activeClient.ready) return null;
        const uriStr = doc.uri.toString();
        const res = await activeClient.safeRequest(
          uriStr,
          'textDocument/definition',
          { textDocument: { uri: uriStr }, position: vsCodePosToLsp(pos) },
          null
        );
        if (!res) return null;
        if (Array.isArray(res)) {
          return res
            .filter((loc) => loc && loc.uri)
            .map((loc) => new vscode.Location(vscode.Uri.parse(loc.uri), lspRangeToVsCode(loc.range)));
        }
        if (!res.uri) return null;
        return new vscode.Location(vscode.Uri.parse(res.uri), lspRangeToVsCode(res.range));
      },
    }),
    vscode.languages.registerReferenceProvider(selector, {
      async provideReferences(doc, pos, ctx) {
        if (!activeClient || !activeClient.ready) return [];
        const uriStr = doc.uri.toString();
        const res = await activeClient.safeRequest(
          uriStr,
          'textDocument/references',
          {
            textDocument: { uri: uriStr },
            position: vsCodePosToLsp(pos),
            context: { includeDeclaration: Boolean(ctx && ctx.includeDeclaration) },
          },
          []
        );
        return (res || [])
          .filter((loc) => loc && loc.uri)
          .map((loc) => new vscode.Location(vscode.Uri.parse(loc.uri), lspRangeToVsCode(loc.range)));
      },
    }),
    vscode.languages.registerCompletionItemProvider(
      selector,
      {
        async provideCompletionItems(doc, pos) {
          if (!activeClient || !activeClient.ready) return [];
          const uriStr = doc.uri.toString();
          const res = await activeClient.safeRequest(
            uriStr,
            'textDocument/completion',
            { textDocument: { uri: uriStr }, position: vsCodePosToLsp(pos) },
            []
          );
          const list = Array.isArray(res) ? res : (res && Array.isArray(res.items) ? res.items : []);
          return list.map((item) => {
            const ci = new vscode.CompletionItem(item.label, lspCompletionKindToVsCode(item.kind));
            if (item.detail) ci.detail = item.detail;
            return ci;
          });
        },
      },
      '.',
      ':',
      ' '
    ),
    vscode.languages.registerDocumentSymbolProvider(selector, {
      async provideDocumentSymbols(doc) {
        if (!activeClient || !activeClient.ready) return [];
        const uriStr = doc.uri.toString();
        const res = await activeClient.safeRequest(
          uriStr,
          'textDocument/documentSymbol',
          { textDocument: { uri: uriStr } },
          []
        );
        return toDocumentSymbols(res);
      },
    }),
    vscode.languages.registerDocumentFormattingEditProvider(selector, {
      async provideDocumentFormattingEdits(doc) {
        if (!activeClient || !activeClient.ready) return [];
        const uriStr = doc.uri.toString();
        const res = await activeClient.safeRequest(
          uriStr,
          'textDocument/formatting',
          {
            textDocument: { uri: uriStr },
            options: { tabSize: 2, insertSpaces: true },
          },
          []
        );
        return (res || []).map((edit) => vscode.TextEdit.replace(lspRangeToVsCode(edit.range), edit.newText));
      },
    }),
    vscode.languages.registerRenameProvider(selector, {
      async provideRenameEdits(doc, pos, newName) {
        if (!activeClient || !activeClient.ready) return null;
        const uriStr = doc.uri.toString();
        const res = await activeClient.safeRequest(
          uriStr,
          'textDocument/rename',
          {
            textDocument: { uri: uriStr },
            position: vsCodePosToLsp(pos),
            newName,
          },
          null
        );
        if (!res || !res.changes) return null;
        const edit = new vscode.WorkspaceEdit();
        for (const [targetUriStr, edits] of Object.entries(res.changes)) {
          const uri = vscode.Uri.parse(targetUriStr);
          for (const e of edits) {
            edit.replace(uri, lspRangeToVsCode(e.range), e.newText);
          }
        }
        return edit;
      },
    }),
    vscode.commands.registerCommand('thea.restartServer', async () => {
      const nextGen = ++sessionGen;
      crashTimestamps = [];
      if (restartTimer !== null) {
        timers.clearTimeout(restartTimer);
        restartTimer = null;
      }
      const prev = activeClient;
      activeClient = null;
      if (prev) {
        await prev.stop();
      }
      if (isStopping || nextGen !== sessionGen) {
        return;
      }
      diagnostics.clear();
      await startClient(nextGen);
      if (!isStopping && nextGen === sessionGen && vscode.window && typeof vscode.window.showInformationMessage === 'function') {
        vscode.window.showInformationMessage('Thea Language Server restarted.');
      }
    }),
    vscode.commands.registerCommand('thea.runDoctor', () => {
      try {
        const launch = resolveTheaLaunch(workspaceRoot, proc.platform, { subcommand: 'doctor' });
        output.show(true);
        output.appendLine(`[thea doctor] running: ${launch.command} ${launch.args.join(' ')}`);
        const child = spawn(launch.command, launch.args, {
          cwd: workspaceRoot || undefined,
          shell: false,
          windowsVerbatimArguments: launch.windowsVerbatimArguments,
        });
        child.stdout.on('data', (d) => output.append(d.toString('utf8')));
        child.stderr.on('data', (d) => output.append(d.toString('utf8')));
        child.on('error', (err) => {
          output.appendLine(`[thea doctor error] ${err.message}`);
        });
      } catch (err) {
        output.show(true);
        output.appendLine(`[thea doctor error] ${err.message}`);
      }
    }),
    vscode.commands.registerCommand('thea.runFile', async () => {
      const editor = vscode.window.activeTextEditor;
      if (!editor || editor.document.languageId !== 'thea') {
        if (vscode.window.showWarningMessage) {
          vscode.window.showWarningMessage('Open a Thea (.th / .thea) file to run.');
        }
        return;
      }
      if (editor.document.isDirty && typeof editor.document.save === 'function') {
        await editor.document.save();
      }
      try {
        await executeRunFile(editor.document.uri.fsPath, workspaceRoot, proc.platform);
      } catch (err) {
        output.show(true);
        output.appendLine(`[thea run error] ${err.message}`);
      }
    }),
    vscode.commands.registerCommand('thea.gpuCheck', async () => {
      const editor = vscode.window.activeTextEditor;
      if (!editor || editor.document.languageId !== 'thea') {
        if (vscode.window.showWarningMessage) {
          vscode.window.showWarningMessage('Open a Thea (.th / .thea) file to run GPU Check.');
        }
        return;
      }
      if (editor.document.isDirty && typeof editor.document.save === 'function') {
        await editor.document.save();
      }
      const filePath = editor.document.uri.fsPath;
      const mcpScript = workspaceRoot ? path.join(workspaceRoot, 'tools', 'thea_agent_mcp.py') : '';
      if (!mcpScript || !fs.existsSync(mcpScript)) {
        output.show(true);
        output.appendLine('[thea gpu-check] tools/thea_agent_mcp.py not found in workspace.');
        return;
      }
      const pyBin = proc.platform === 'win32' ? 'python' : 'python3';
      output.show(true);
      output.appendLine(`[thea gpu-check] checking ${filePath}…`);
      const child = spawn(pyBin, [mcpScript, 'gpu-check', '--path', filePath], {
        cwd: workspaceRoot || undefined,
      });
      let stdout = '';
      let stderr = '';
      child.stdout.on('data', (d) => { stdout += d.toString('utf8'); });
      child.stderr.on('data', (d) => { stderr += d.toString('utf8'); });
      child.on('error', (err) => {
        output.appendLine(`[thea gpu-check error] ${err.message}`);
      });
      child.on('close', () => {
        if (stderr.trim()) {
          output.appendLine(`[thea gpu-check stderr] ${stderr.trim()}`);
        }
        try {
          const payload = JSON.parse(stdout);
          if (payload && payload.error) {
            output.appendLine(`[thea gpu-check error] ${payload.error}`);
            return;
          }
          const parsed = parseGpuCheckDiagnostics(payload);
          const vsDiags = parsed.map((d) => {
            const range = new vscode.Range(
              new vscode.Position(d.line, d.startCol),
              new vscode.Position(d.line, d.endCol)
            );
            const sev = d.severity === 'error'
              ? vscode.DiagnosticSeverity.Error
              : vscode.DiagnosticSeverity.Warning;
            const diag = new vscode.Diagnostic(range, d.message, sev);
            diag.source = d.source;
            diag.code = d.code;
            return diag;
          });
          gpuDiagnostics.set(editor.document.uri, vsDiags);
          if (parsed.length === 0) {
            output.appendLine(`[thea gpu-check] CLEAN (0 errors, 0 warnings) in ${payload.wall_ms ?? '?'}ms.`);
          } else {
            output.appendLine(`[thea gpu-check] ${payload.error_count || 0} error(s), ${payload.warning_count || 0} warning(s):`);
            for (const item of parsed) {
              output.appendLine(`  L${item.line + 1}:${item.startCol + 1} [${item.code}] ${item.severity}: ${item.message}`);
            }
          }
        } catch (err) {
          output.appendLine(`[thea gpu-check parse error] ${err.message}`);
          if (stdout.trim()) output.appendLine(stdout.trim());
        }
      });
    })
  );
}

async function deactivate() {
  isStopping = true;
  sessionGen++;
  if (restartTimer !== null) {
    timers.clearTimeout(restartTimer);
    restartTimer = null;
  }
  const client = activeClient;
  activeClient = null;
  if (client) {
    await client.stop();
  }
}

module.exports = {
  activate,
  deactivate,
  TheaLspClient,
  buildWinBatchSpawn,
  resolveTheaLaunch,
  resolveTheaExecutable,
  resolveRunFileCommand,
  executeRunFile,
  formatTerminalCommand,
  evaluateAutoRestart,
  parseGpuCheckDiagnostics,
  shellQuote,
  DEFAULT_DEBOUNCE_MS,
  MAX_RESTARTS_IN_WINDOW,
  RESTART_WINDOW_MS,
};
