# PECS — Project Execution Continuity System

PECS gives coding assistants local, source-cited context about a project. It maintains a workspace graph and a continuity record, then projects a bounded set of current code locations, observed callsites, and relevant project history for an engineering question. The distribution is currently versioned `1.0.0-alpha1`.

## How it works

```mermaid
flowchart TD
    Request["Plain-language engineering request"] --> Consumer["Consumer resolves intent and writes a focused question"]
    Consumer --> MCP["Local stdio MCP consultation"]
    CLI["PECS CLI consultation"] --> Projection
    MCP --> Projection["PECS-LITE projection and evidence validation"]
    Source["Current source in the selected workspace or child"] --> Producer["PECS-PRO daemon and workspace artifacts"]
    Producer --> Projection
    Source --> Fallback["Scoped source fallback when the child index is unusable"]
    Fallback --> Projection
    History["Imported conversation evidence at the service root"] --> Projection
    Projection --> Card["Locality card with source citations, static routes, history and uncertainty"]
    Card --> Verify["Consumer verifies relevant code and cites supported decisions"]
```

**PECS-PRO** owns the daemon and persisted topology, registry, and continuity artifacts. **PECS-LITE** is the query and projection layer. In a parent-service setup, the consumer passes the open child as `source_workspace_root`. Current code and static routes use the child scope. Conversation citations come from the pinned parent service. A static route describes source wiring. Runtime observations and verified outcomes require their own evidence. See the [query and projection contract](docs/PECS_CANONICAL_QUERY_AND_PROJECTION_CONTRACT.md) and [MCP integration guide](docs/integrations/PECS_MCP.md).

## Install on macOS or Linux

Install Git and Python 3.9 or newer with pip and venv. Some Linux distributions package venv separately as `python3-venv`. Use a persistent, user-owned checkout for PECS and an existing directory for the target project. The Python package installs its runtime dependencies through pip.

```bash
mkdir -p "$HOME/Developer"
git clone https://github.com/psyborg27/PECS.git "$HOME/Developer/PECS"
cd "$HOME/Developer/PECS"
python3 -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade pip setuptools wheel
python -m pip install -e .

workspace="/absolute/path/to/your/project"
pecs bootstrap-workspace "$workspace" --repo-root "$PWD"
pecs verify-workspace "$workspace"
pecs status "$workspace"
pecs doctor "$workspace"
```

For interactive bootstrap, use `bash ./install_pecs_workspace.sh "$workspace"` while the virtual environment is active. The wrapper prompts for the workspace path and asks you to confirm that `.pecs` is visible.

## Install on Windows

Install Git and Python 3.9 or newer with pip and the Python launcher. Use PowerShell. These commands call the virtual environment directly.

```powershell
$repo = Join-Path $HOME 'Developer\PECS'
New-Item -ItemType Directory -Force (Split-Path -Parent $repo) | Out-Null
git clone https://github.com/psyborg27/PECS.git $repo
Set-Location $repo
py -3 -m venv .venv
$python = Join-Path $repo '.venv\Scripts\python.exe'
$pecs = Join-Path $repo '.venv\Scripts\pecs.exe'
& $python -m pip install --upgrade pip setuptools wheel
& $python -m pip install -e .

$workspace = 'C:\path\to\your\project'
& $pecs bootstrap-workspace $workspace --repo-root $repo
& $pecs verify-workspace $workspace
& $pecs status $workspace
& $pecs doctor $workspace
```

For interactive bootstrap, activate the virtual environment and run
`.install_pecs_workspace.ps1 -WorkspaceRoot $workspace`, or keep the direct
CLI commands above if your execution policy restricts local scripts.

## Upgrade an existing PECS workspace

Update the PECS checkout to the intended release revision. From that checkout,
refresh the editable package with `python -m pip install -e .` using its
virtual-environment Python. Then run the canonical upgrade for each managed
workspace. It refreshes managed assets and continuity, keeps existing chat
history and user configuration, and checks the restarted daemon.

```bash
pecs upgrade-workspace "$workspace" --repo-root "$PWD"
pecs verify-workspace "$workspace"
pecs status "$workspace"
```

```powershell
& $pecs upgrade-workspace $workspace --repo-root $repo
& $pecs verify-workspace $workspace
& $pecs status $workspace
```

Use the `rollback_location` printed in the upgrade report to locate the
managed-file backups. See [installation and recovery](installation.md) for
asset refresh and install-root relocation.

## Use a parent service with a nested source checkout

Bootstrap the parent project first. For a client-only child, register the
parent's MCP service in the child client's project settings. For Codex, this is
the child's `.codex/config.toml`.

```toml
[mcp_servers.pecs]
command = "/absolute/path/to/PECS/.venv/bin/python"
args = ["-B", "-m", "integrations.pecs_mcp_server", "/absolute/path/to/parent"]
tool_timeout_sec = 480
```

On Windows, use the absolute path to `.venv\Scripts\python.exe`. Forward
slashes also work in TOML paths on Windows. Open a new consumer session in
the child so the client reads the project settings. For the Auto-TOC example,
the parent is Auto-TOC and the child source is `Beta 2`. Ask a normal engineering
question. The consumer should call `pecs_consult` with separate fields for the
question, source scope, and response view. For a read-only consultation:

```json
{
  "query": "Where does the page-mapping dialog write user-entered offsets, and which current callers open it?",
  "source_workspace_root": "/absolute/path/to/parent/Beta 2",
  "profile": "medium",
  "response_view": "locality_card.v3",
  "strict_no_write": true
}
```

If the child also needs its own managed PECS assets and daemon, the installer
accepts `--mcp-service-root <absolute-parent-path>` on both bootstrap and upgrade.
This pins the registered MCP service to the parent. The explicit child source
argument still belongs in each consultation.

For a quick check from a workspace with its own service, use
`pecs consult <workspace> --query "<focused engineering question>" --profile medium --response-view locality_card.v3 --no-write`.
The nested architecture and client setup are covered in the
[MCP integration guide](docs/integrations/PECS_MCP.md).

## Further reading

- [Architecture](docs/architecture.md)
- [Workspace lifecycle](docs/lifecycle.md)
- [Query pipeline](docs/query-pipeline.md)
- [Troubleshooting](docs/troubleshooting.md)
- [Changelog](CHANGELOG.md)
