# PECS VS Code access tracker

This extension source records VS Code document-open and active-range events for
workspace files. It writes through the workspace's installed
`.pecs/tools/append_ai_chat_history.py` helper, so access events share the
existing `.pecs/ai_chat_history.json` store, lock, and atomic replacement path.
It does not create a second journal or read source files outside the active
workspace.

Each event contains a workspace-relative path, event kind, timestamp, source
text SHA-256, and the system modification time captured by the history writer.
It does not store source text. The active-range signal records only the current
line selection. `ide_document_open` is file-level evidence; it does not prove a
specific function was read. All records are adapter-reported observations, not
proof of execution, successful behavior, or causality.

The extension is source-only and is not installed by the current PECS workspace
installer. Do not claim native VS Code events are collected in a target workspace
until the extension is packaged, installed, enabled, and verified there.

Run the dependency-free unit tests with:

```sh
node --test
```
