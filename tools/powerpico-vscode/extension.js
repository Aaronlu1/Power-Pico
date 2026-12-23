// PowerPico for VSCode.
//
// This extension is a shell: it spawns the powerpico Python CLI and renders
// what comes back. All protocol handling -- framing, CRC, raw-ADC to
// engineering units, Ymodem -- lives in the CLI, because that is the artefact
// scripts and agents can also call. Nothing here should grow protocol logic.

const vscode = require('vscode');
const { spawn } = require('child_process');
const readline = require('readline');
const path = require('path');
const fs = require('fs');

let statusBar;
let output;
/** Round-trip timing between a window landing and the status bar, in ms. */
const STATUS_THROTTLE_MS = 400;

// ---------------------------------------------------------------- CLI plumbing

function config() {
  return vscode.workspace.getConfiguration('powerpico');
}

/** True if `dir` looks like it holds the powerpico package. */
function looksLikeCliDir(dir) {
  return Boolean(dir) && fs.existsSync(path.join(dir, 'powerpico', 'cli.py'));
}

/** Find the directory holding the `powerpico` package. */
function resolveCliDir() {
  const configured = config().get('cliDir');
  if (configured) {
    return configured;
  }

  // The extension ships as tools/powerpico-vscode next to tools/powerpico-cli,
  // so the sibling is the first guess and needs no configuration.
  const candidates = [path.join(__dirname, '..', 'powerpico-cli')];
  for (const folder of vscode.workspace.workspaceFolders || []) {
    candidates.push(path.join(folder.uri.fsPath, 'powerpico-cli'));
    candidates.push(path.join(folder.uri.fsPath, 'tools', 'powerpico-cli'));
  }
  return candidates.find(looksLikeCliDir) || null;
}

function buildInvocation(cliArgs) {
  const dir = resolveCliDir();
  if (!dir) {
    throw new Error(
      'Cannot find the powerpico CLI. Set "powerpico.cliDir" to the folder that ' +
      'contains the powerpico package, or open a workspace containing powerpico-cli.'
    );
  }
  const python = config().get('pythonPath') || 'py';
  const args = (config().get('pythonArgs') || []).concat(['-m', 'powerpico.cli']);
  const port = config().get('port');
  const full = args.concat(cliArgs);
  if (port) {
    // global options are accepted after the subcommand too, so this is safe
    full.push('--port', port);
  }
  return { python, args: full, cwd: dir };
}

/** Run the CLI once and parse the single JSON object it prints. */
function runCli(cliArgs, timeoutMs = 30000) {
  return new Promise((resolve, reject) => {
    let invocation;
    try {
      invocation = buildInvocation(cliArgs.concat(['--json']));
    } catch (err) {
      reject(err);
      return;
    }

    const child = spawn(invocation.python, invocation.args, {
      cwd: invocation.cwd,
      windowsHide: true,
    });
    let stdout = '';
    let stderr = '';
    child.stdout.on('data', (chunk) => { stdout += chunk; });
    child.stderr.on('data', (chunk) => { stderr += chunk; });

    const timer = setTimeout(() => {
      child.kill();
      reject(new Error(`CLI timed out after ${timeoutMs} ms`));
    }, timeoutMs);

    child.on('error', (err) => {
      clearTimeout(timer);
      reject(new Error(`Cannot run "${invocation.python}": ${err.message}`));
    });
    child.on('close', () => {
      clearTimeout(timer);
      if (stderr.trim()) {
        output.appendLine(`[cli] ${stderr.trim()}`);
      }
      let parsed;
      try {
        parsed = JSON.parse(stdout.trim() || '{}');
      } catch (err) {
        reject(new Error(`CLI did not print JSON: ${stdout.slice(0, 200)}`));
        return;
      }
      resolve(parsed);
    });
  });
}

// ------------------------------------------------------------------- the stream

/**
 * A long-lived `monitor --stream` process. One child process, one open serial
 * port: spawning a fresh CLI per refresh would reopen the port every second.
 */
class Monitor {
  constructor(onWindow, onMeta) {
    this.onWindow = onWindow;
    this.onMeta = onMeta;
    this.child = null;
    this.rl = null;
  }

  get running() {
    return this.child !== null;
  }

  start() {
    if (this.child) {
      return;
    }
    const windowMs = config().get('windowMs') || 100;
    const invocation = buildInvocation([
      'monitor', '--stream', '--seconds', '0', '--interval-ms', String(windowMs),
    ]);

    output.appendLine(`[stream] ${invocation.python} ${invocation.args.join(' ')}`);
    this.child = spawn(invocation.python, invocation.args, {
      cwd: invocation.cwd,
      windowsHide: true,
    });

    this.rl = readline.createInterface({ input: this.child.stdout });
    this.rl.on('line', (line) => {
      const trimmed = line.trim();
      if (!trimmed) {
        return;
      }
      let payload;
      try {
        payload = JSON.parse(trimmed);
      } catch (err) {
        return; // a partial line or stray output; skip it
      }
      if (payload.ok === false) {
        output.appendLine(`[stream] error: ${payload.error}`);
        return;
      }
      this.onWindow(payload);
    });

    this.child.stderr.on('data', (chunk) => {
      output.appendLine(`[stream] ${String(chunk).trim()}`);
    });

    this.child.on('close', (code) => {
      output.appendLine(`[stream] exited with code ${code}`);
      this.child = null;
      this.rl = null;
      updateStatusBar(null);
      updateContextKey(false);
    });
  }

  stop() {
    if (!this.child) {
      return;
    }
    if (this.rl) {
      this.rl.close();
    }
    this.child.kill();
  }
}

// --------------------------------------------------------------------- the UI

function updateContextKey(running) {
  vscode.commands.executeCommand('setContext', 'powerpico.monitoring', running);
}

function updateStatusBar(window) {
  if (!statusBar) {
    return;
  }
  if (!window) {
    statusBar.hide();
    return;
  }
  const text = `${format(window.voltage_v.mean, 3)} V  ${format(window.current_ua.mean, 2)} \u00B5A`;
  statusBar.text = `$(pulse) ${text}`;
  statusBar.tooltip = new vscode.MarkdownString(
    `**${window.samples}** samples over the last ${window.window_ms} ms\n\n` +
    `range: ${(window.ranges || []).join(', ') || '-'}\n\n` +
    'Click to stop monitoring.'
  );
  statusBar.show();
}

function format(value, digits) {
  return typeof value === 'number' && isFinite(value) ? value.toFixed(digits) : '--';
}

// --------------------------------------------------------------- chart webview

let chartPanel = null;
let chartWindows = 0;

function showChart() {
  if (chartPanel) {
    chartPanel.reveal();
    return;
  }
  chartPanel = vscode.window.createWebviewPanel(
    'powerpicoChart',
    'PowerPico',
    vscode.ViewColumn.Beside,
    { enableScripts: true, retainContextWhenHidden: true }
  );

  const htmlPath = path.join(__dirname, 'chart.html');
  chartPanel.webview.html = fs.readFileSync(htmlPath, 'utf8');

  chartPanel.webview.postMessage({
    type: 'config',
    chartPoints: config().get('chartPoints') || 300,
  });

  chartPanel.onDidDispose(() => {
    chartPanel = null;
    chartWindows = 0;
  });
}

function pushChartWindow(window) {
  if (!chartPanel) {
    return;
  }
  // The device reports its own microsecond timestamp, so use that rather than
  // the host clock: the x-axis then reflects real sample spacing even when the
  // consumer falls behind and windows bunch up.
  chartPanel.webview.postMessage({
    type: 'window',
    timestampUs: window.timestamp_us,
    voltageV: window.voltage_v.mean,
    currentUa: window.current_ua.mean,
    samples: window.samples,
    // window_actual_ms is the span of device time the window really covers,
    // which is what the sample rate has to be divided by. Using the nominal
    // window length instead reported ~15 kHz from a 10 kHz device.
    meta: (() => {
      const ms = window.window_actual_ms || window.window_ms || 100;
      return {
        windowMs: ms,
        rateHz: Math.round((window.samples || 0) / (ms / 1000)),
      };
    })(),
  });
}

// ------------------------------------------------------------------- activation

function activate(context) {
  output = vscode.window.createOutputChannel('PowerPico');

  statusBar = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Right, 100);
  statusBar.command = 'powerpico.stopMonitor';

  let lastStatusAt = 0;
  let latest = null;

  const monitor = new Monitor(
    (window) => {
      latest = window;
      chartWindows += 1;
      pushChartWindow(window);
      const now = Date.now();
      if (!statusBar.text || now - lastStatusAt >= STATUS_THROTTLE_MS) {
        lastStatusAt = now;
        updateStatusBar(window);
      }
    },
    null
  );

  function start() {
    monitor.start();
    updateContextKey(true);
  }

  function stop() {
    monitor.stop();
    updateContextKey(false);
  }

  context.subscriptions.push(
    output,
    statusBar,
    { dispose: () => monitor.stop() },

    vscode.commands.registerCommand('powerpico.startMonitor', () => {
      if (monitor.running) {
        vscode.window.showInformationMessage('PowerPico is already monitoring.');
        return;
      }
      try {
        start();
      } catch (err) {
        vscode.window.showErrorMessage(err.message);
        return;
      }
      vscode.window.showInformationMessage('PowerPico: monitoring started.');
    }),

    vscode.commands.registerCommand('powerpico.stopMonitor', stop),

    vscode.commands.registerCommand('powerpico.showChart', async () => {
      showChart();
      if (!monitor.running) {
        vscode.window.showInformationMessage(
          'PowerPico: the chart fills once monitoring starts.',
          'Start monitoring'
        ).then((choice) => {
          if (choice === 'Start monitoring') {
            vscode.commands.executeCommand('powerpico.startMonitor');
          }
        });
      }
    }),

    vscode.commands.registerCommand('powerpico.read', async () => {
      try {
        const result = await runCli(['read', '--packets', '3']);
        const v = format(result.voltage_v && result.voltage_v.mean, 4);
        const i = format(result.current_ua && result.current_ua.mean, 3);
        vscode.window.showInformationMessage(`PowerPico: ${v} V, ${i} \u00B5A`);
      } catch (err) {
        vscode.window.showErrorMessage(`PowerPico: ${err.message}`);
      }
    }),

    vscode.commands.registerCommand('powerpico.rangeGet', async () => {
      try {
        const result = await runCli(['range', 'get']);
        if (result.ok === false) {
          throw new Error(result.error);
        }
        vscode.window.showInformationMessage(
          `PowerPico range: mode ${result.mode}, hardware ${result.hardware_range}`
        );
      } catch (err) {
        vscode.window.showErrorMessage(`PowerPico: ${err.message}`);
      }
    }),

    vscode.commands.registerCommand('powerpico.rangeSet', async () => {
      const choice = await vscode.window.showQuickPick(['auto', 'low', 'mid', 'high'], {
        placeHolder: 'Current range',
      });
      if (!choice) {
        return;
      }
      try {
        const result = await runCli(['range', 'set', choice]);
        if (result.ok === false) {
          throw new Error(result.error);
        }
        vscode.window.showInformationMessage(
          `PowerPico range set to ${result.mode} (hardware ${result.hardware_range})`
        );
      } catch (err) {
        vscode.window.showErrorMessage(`PowerPico: ${err.message}`);
      }
    }),

    vscode.commands.registerCommand('powerpico.calGet', async () => {
      try {
        const result = await runCli(['cal', 'get']);
        output.appendLine('[cal] ' + JSON.stringify(result, null, 2));
        output.show(true);
      } catch (err) {
        vscode.window.showErrorMessage(`PowerPico: ${err.message}`);
      }
    }),

    vscode.commands.registerCommand('powerpico.fwMenu', async () => {
      const go = await vscode.window.showWarningMessage(
        'Reboot the device into its bootloader and read the menu? No flash is written.',
        { modal: true },
        'Continue'
      );
      if (go !== 'Continue') {
        return;
      }
      try {
        const result = await runCli(['fw', 'menu'], 40000);
        output.appendLine('[fw menu] ' + JSON.stringify(result, null, 2));
        output.show(true);
        vscode.window.showInformationMessage(
          result.resumed_application
            ? 'PowerPico: bootloader entered, application resumed.'
            : 'PowerPico: device is sitting in the bootloader menu.'
        );
      } catch (err) {
        vscode.window.showErrorMessage(`PowerPico: ${err.message}`);
      }
    })
  );

}

function deactivate() {
  if (chartPanel) {
    chartPanel.dispose();
  }
}

module.exports = { activate, deactivate };
