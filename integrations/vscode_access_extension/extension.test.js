'use strict';

const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const Module = require('node:module');
const path = require('node:path');
const test = require('node:test');

function makeMockVscode(root, documents) {
  const listeners = {};
  const disposable = { dispose() {} };
  return {
    workspace: {
      textDocuments: documents,
      getConfiguration: () => ({ get: (_key, fallback) => fallback }),
      getWorkspaceFolder: () => ({ uri: { fsPath: root } }),
      onDidOpenTextDocument: (fn) => (listeners.open = fn, disposable),
    },
    window: {
      activeTextEditor: null,
      onDidChangeActiveTextEditor: (fn) => (listeners.active = fn, disposable),
      onDidChangeTextEditorSelection: (fn) => (listeners.selection = fn, disposable),
    },
    listeners,
  };
}

test('extension writes file-open and exact active-range events via canonical writer', () => {
  const root = path.join('/tmp', 'pecs-vscode-test');
  const filePath = path.join(root, 'src', 'screen.py');
  const document = {
    uri: { scheme: 'file', fsPath: filePath },
    getText: () => 'class Screen:\n    def paint(self):\n        return 1\n',
  };
  const vscode = makeMockVscode(root, [document]);
  const calls = [];
  const originalLoad = Module._load;
  Module._load = function (request, parent, isMain) {
    if (request === 'vscode') return vscode;
    if (request === 'node:child_process') {
      return {
        execFile: (executable, args, options, callback) => {
          calls.push({ executable, args, options });
          callback(null);
        },
      };
    }
    return originalLoad.call(this, request, parent, isMain);
  };

  try {
    const extensionPath = require.resolve('./extension');
    delete require.cache[extensionPath];
    const extension = require('./extension');
    extension.activate({ subscriptions: { push() {} } });
    vscode.listeners.open(document);
    vscode.listeners.selection({
      textEditor: {
        document,
        selection: {
          active: { line: 1 },
          anchor: { line: 2 },
        },
      },
    });
  } finally {
    Module._load = originalLoad;
  }

  assert.equal(calls.length, 2);
  assert.ok(calls.every((call) => call.args[0].endsWith('.pecs/tools/append_ai_chat_history.py')));
  const openPayload = JSON.parse(calls[0].args[calls[0].args.indexOf('--payload-json') + 1]);
  const rangePayload = JSON.parse(calls[1].args[calls[1].args.indexOf('--payload-json') + 1]);
  assert.equal(openPayload.locality_access.signal, 'ide_document_open');
  assert.equal(openPayload.locality_access.path, 'src/screen.py');
  assert.equal(openPayload.locality_access.producer, 'vscode_extension');
  assert.equal(openPayload.locality_access.source_sha256,
    crypto.createHash('sha256').update(document.getText(), 'utf8').digest('hex'));
  assert.deepEqual(rangePayload.locality_access.line_range, { start: 2, end: 3 });
  assert.equal(rangePayload.locality_access.signal, 'ide_active_range');
});
