'use strict';

const crypto = require('node:crypto');
const path = require('node:path');

const TRACKED_EXTENSIONS = new Set([
  '.py', '.pyi', '.js', '.jsx', '.mjs', '.cjs', '.ts', '.tsx', '.java',
  '.kt', '.kts', '.go', '.rs', '.c', '.h', '.cc', '.cpp', '.hpp', '.cs',
  '.swift', '.rb', '.php', '.scala', '.sql', '.sh', '.ps1', '.json', '.yaml',
  '.yml', '.toml', '.ini', '.md', '.rst', '.xml', '.html', '.css', '.scss',
]);
const EXCLUDED_PARTS = new Set([
  '.git', '.pecs', 'node_modules', '.venv', 'venv', 'dist', 'build',
  '__pycache__', '.next', 'coverage',
]);
const SENSITIVE_BASENAMES = new Set([
  '.env', '.env.local', '.env.production', 'id_rsa', 'id_ed25519',
  'credentials', 'secrets.json',
]);

function workspaceRelativePath(workspaceRoot, filePath) {
  const relative = path.relative(path.resolve(workspaceRoot), path.resolve(filePath));
  if (!relative || path.isAbsolute(relative) || relative === '..' || relative.startsWith(`..${path.sep}`)) {
    return null;
  }
  const parts = relative.split(path.sep);
  if (parts.some((part) => EXCLUDED_PARTS.has(part.toLowerCase()))) return null;
  const basename = path.basename(relative).toLowerCase();
  if (SENSITIVE_BASENAMES.has(basename) || basename.startsWith('.env.')) return null;
  if (!TRACKED_EXTENSIONS.has(path.extname(basename))) return null;
  return parts.join('/');
}

function createAccessPayload({
  workspaceRoot,
  filePath,
  sourceText,
  signal,
  lineRange = null,
  sourceEventId,
  observedAt = new Date().toISOString(),
}) {
  const relativePath = workspaceRelativePath(workspaceRoot, filePath);
  if (!relativePath) return null;
  if (!['ide_document_open', 'ide_active_range'].includes(signal)) return null;
  if (signal === 'ide_active_range') {
    if (!lineRange || !Number.isInteger(lineRange.start) || !Number.isInteger(lineRange.end)
        || lineRange.start < 1 || lineRange.end < lineRange.start) return null;
  }
  const text = String(sourceText ?? '');
  return {
    source: 'vscode',
    event_type: 'locality_access',
    message: 'VS Code extension observed workspace file access',
    ts: Date.parse(observedAt) / 1000,
    locality_access: {
      schema: 'pecs.locality_access.v1',
      producer: 'vscode_extension',
      signal,
      path: relativePath,
      line_range: lineRange,
      source_sha256: crypto.createHash('sha256').update(text, 'utf8').digest('hex'),
      observed_at: observedAt,
      source_event_id: sourceEventId,
    },
  };
}

module.exports = { createAccessPayload, workspaceRelativePath };
