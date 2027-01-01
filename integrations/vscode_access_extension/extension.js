'use strict';

const crypto = require('node:crypto');
const { execFile } = require('node:child_process');
const path = require('node:path');
const vscode = require('vscode');
const { createAccessPayload } = require('./access_payload');

function activate(context) {
  const recent = new Map();

  function record(document, signal, lineRange = null) {
    const config = vscode.workspace.getConfiguration('pecs.accessTracking');
    if (!config.get('enabled', true) || document.uri.scheme !== 'file') return;
    const folder = vscode.workspace.getWorkspaceFolder(document.uri);
    if (!folder) return;
    const writer = path.join(folder.uri.fsPath, '.pecs', 'tools', 'append_ai_chat_history.py');
    const sourceEventId = crypto.randomUUID();
    const observedAt = new Date().toISOString();
    const payload = createAccessPayload({
      workspaceRoot: folder.uri.fsPath,
      filePath: document.uri.fsPath,
      sourceText: document.getText(),
      signal,
      lineRange,
      sourceEventId,
      observedAt,
    });
    if (!payload) return;

    const debounce = Math.max(0, Math.min(60000, config.get('selectionDebounceMs', 3000)));
    const key = [folder.uri.fsPath, payload.locality_access.path, signal,
      payload.locality_access.source_sha256].join('\0');
    const now = Date.now();
    const prior = recent.get(key);
    if (prior && now - prior < debounce) return;
    recent.set(key, now);
    if (recent.size > 2048) {
      for (const [oldKey, timestamp] of recent) {
        if (now - timestamp > 60000) recent.delete(oldKey);
        if (recent.size <= 1024) break;
      }
    }

    const python = config.get('pythonPath', 'python3');
    const args = [writer, folder.uri.fsPath, '--payload-json', JSON.stringify(payload)];
    execFile(python, args, { windowsHide: true, timeout: 10000 }, (error) => {
      if (error) console.error('[PECS Access Tracker] History append failed:', error.message);
    });
  }

  function currentRange(editor) {
    if (!editor) return;
    const line = Math.min(editor.selection.active.line, editor.selection.anchor.line) + 1;
    const end = Math.max(editor.selection.active.line, editor.selection.anchor.line) + 1;
    record(editor.document, 'ide_active_range', { start: line, end });
  }

  context.subscriptions.push(
    vscode.workspace.onDidOpenTextDocument((document) => record(document, 'ide_document_open')),
    vscode.window.onDidChangeActiveTextEditor((editor) => currentRange(editor)),
    vscode.window.onDidChangeTextEditorSelection((event) => currentRange(event.textEditor)),
  );

  for (const document of vscode.workspace.textDocuments) record(document, 'ide_document_open');
  currentRange(vscode.window.activeTextEditor);
}

function deactivate() {}

module.exports = { activate, deactivate };
