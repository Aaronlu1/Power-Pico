// Runs extension.js against a stub `vscode` module.
//
// `node --check` only proves the file parses; stray identifiers such as an
// object-shorthand property that was never defined pass that check and fail at
// runtime. This exercises the real code paths against a live device instead.

const Module = require('module');
const path = require('path');

const registered = new Map();
const messages = { info: [], error: [], warn: [] };
const statusBar = { text: '', tooltip: '', command: '', shown: false,
                    show() { this.shown = true; }, hide() { this.shown = false; } };
const postedToWebview = [];
let webviewDisposed = false;
let lastPanel = null;

const fakeVscode = {
  StatusBarAlignment: { Right: 2 },
  ViewColumn: { Beside: -2 },
  MarkdownString: class { constructor(v) { this.value = v; } },
  Uri: { file: (p) => ({ fsPath: p }) },
  workspace: {
    workspaceFolders: [{ uri: { fsPath: path.join(__dirname, '..', '..') } }],
    getConfiguration: () => ({
      get: (key) => {
        const values = {
          pythonPath: 'py',
          pythonArgs: ['-3'],
          // deliberately unset: the harness should exercise the real
          // auto-detection, which has to survive the extension being moved
          // into tools/ next to tools/powerpico-cli
          cliDir: '',
          port: '',
          windowMs: 100,
          chartPoints: 300,
        };
        return values[key];
      },
    }),
  },
  window: {
    createStatusBarItem: () => statusBar,
    createOutputChannel: () => ({ appendLine() {}, show() {}, dispose() {} }),
    showInformationMessage: (m) => { messages.info.push(m); return Promise.resolve(undefined); },
    showErrorMessage: (m) => { messages.error.push(m); return Promise.resolve(undefined); },
    showWarningMessage: (m) => { messages.warn.push(m); return Promise.resolve('Continue'); },
    showQuickPick: () => Promise.resolve('auto'),
    createWebviewPanel: () => {
      const panel = {
        webview: {
          html: '',
          postMessage: (m) => { postedToWebview.push(m); return Promise.resolve(true); },
        },
        reveal() {},
        onDidDispose(cb) { panel._dispose = cb; },
        dispose() { webviewDisposed = true; if (panel._dispose) panel._dispose(); },
      };
      lastPanel = panel;
      return panel;
    },
  },
  commands: {
    registerCommand: (id, fn) => { registered.set(id, fn); return { dispose() {} }; },
    executeCommand: () => Promise.resolve(),
  },
};

const originalLoad = Module._load;
Module._load = function (request) {
  if (request === 'vscode') {
    return fakeVscode;
  }
  return originalLoad.apply(this, arguments);
};

const ext = require('../extension.js');

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function main() {
  const context = { subscriptions: [] };
  ext.activate(context);

  console.log('registered commands:', [...registered.keys()].sort().join(', '));
  const expected = ['powerpico.calGet', 'powerpico.fwMenu', 'powerpico.rangeGet',
                    'powerpico.rangeSet', 'powerpico.read', 'powerpico.showChart',
                    'powerpico.startMonitor', 'powerpico.stopMonitor'];
  const missing = expected.filter((c) => !registered.has(c));
  console.log(missing.length ? `MISSING: ${missing.join(', ')}` : 'all commands present');

  // 1) one-shot read through the real CLI
  await registered.get('powerpico.read')();
  console.log('read ->', messages.info[messages.info.length - 1] || '(none)');

  // 2) chart panel loads and gets its config message
  registered.get('powerpico.showChart')();
  await sleep(50);
  console.log('chart html loaded:', lastPanel ? lastPanel.webview.html.length + ' bytes' : 'NO PANEL');
  console.log('config message sent:', postedToWebview.some((m) => m.type === 'config'));

  // 3) start the stream, let it produce windows, then stop
  registered.get('powerpico.startMonitor')();
  await sleep(2500);
  const windowMsgs = postedToWebview.filter((m) => m.type === 'window');
  console.log('chart windows received:', windowMsgs.length);
  if (windowMsgs.length) {
    const w = windowMsgs[windowMsgs.length - 1];
    console.log('  last: ' + w.voltageV.toFixed(4) + ' V  ' + w.currentUa.toFixed(3) +
                ' uA  samples=' + w.samples + '  rateHz=' + w.meta.rateHz);
  }
  console.log('status bar:', statusBar.shown ? JSON.stringify(statusBar.text) : '(hidden)');

  registered.get('powerpico.stopMonitor')();
  await sleep(300);

  // 4) error path: a command that cannot succeed against a bad port
  messages.error.length = 0;
  await registered.get('powerpico.rangeGet')();
  console.log('rangeGet ->', messages.error.length ? messages.error[0] : messages.info[messages.info.length - 1]);

  ext.deactivate();
  console.log('errors seen:', messages.error.length);
}

main().then(() => process.exit(0)).catch((err) => {
  console.error('HARNESS FAILED:', err);
  process.exit(1);
});
