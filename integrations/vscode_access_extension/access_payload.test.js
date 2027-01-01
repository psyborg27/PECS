'use strict';

const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const os = require('node:os');
const path = require('node:path');
const test = require('node:test');
const { createAccessPayload, workspaceRelativePath } = require('./access_payload');

test('file-open payload records hash and relative workspace path', () => {
  const root = path.join(os.tmpdir(), 'pecs-root');
  const file = path.join(root, 'src', 'module.py');
  const text = 'def run(): pass\n';
  const payload = createAccessPayload({
    workspaceRoot: root,
    filePath: file,
    sourceText: text,
    signal: 'ide_document_open',
    sourceEventId: 'event-1',
    observedAt: '2026-11-21T10:00:00.000Z',
  });
  assert.equal(payload.locality_access.path, 'src/module.py');
  assert.equal(payload.locality_access.producer, 'vscode_extension');
  assert.equal(payload.locality_access.source_sha256,
    crypto.createHash('sha256').update(text, 'utf8').digest('hex'));
  assert.equal(payload.ts, Date.parse('2026-11-21T10:00:00.000Z') / 1000);
});

test('active selection records its exact line range', () => {
  const root = path.join(os.tmpdir(), 'pecs-root');
  const payload = createAccessPayload({
    workspaceRoot: root,
    filePath: path.join(root, 'src', 'module.py'),
    sourceText: 'line 1\nline 2\n',
    signal: 'ide_active_range',
    lineRange: { start: 2, end: 2 },
    sourceEventId: 'event-2',
  });
  assert.deepEqual(payload.locality_access.line_range, { start: 2, end: 2 });
});

test('outside, generated, and sensitive paths are not tracked', () => {
  const root = path.join(os.tmpdir(), 'pecs-root');
  assert.equal(workspaceRelativePath(root, path.join(os.tmpdir(), 'other.py')), null);
  assert.equal(workspaceRelativePath(root, path.join(root, '.pecs', 'history.py')), null);
  assert.equal(workspaceRelativePath(root, path.join(root, '.env')), null);
});

test('range signals reject malformed ranges and unknown signal names', () => {
  const root = path.join(os.tmpdir(), 'pecs-root');
  const base = {
    workspaceRoot: root,
    filePath: path.join(root, 'src', 'module.py'),
    sourceText: 'x',
  };
  assert.equal(createAccessPayload({ ...base, signal: 'ide_active_range' }), null);
  assert.equal(createAccessPayload({ ...base, signal: 'file_read' }), null);
});
