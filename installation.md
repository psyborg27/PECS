# Installation

This document describes how to install PECS v1.0.0-alpha1 and refresh
manifest-managed workspace integrations after updating the PECS service.

## Requirements

- Python 3.9 or newer
- `watchdog` Python package
- `pip`, `setuptools`, and `wheel`
- Git
- VS Code (recommended for task integration)

## Supported Platforms

- macOS
- Linux
- Windows 10 / 11

## Recommended Install Location

Install PECS into a stable directory that is not transient:

- `~/Developer/PECS/`
- `~/Applications/PECS/`
- `C:\Users\<USER>\Developer\PECS\`

Do not install from `Downloads`, `Desktop`, `/tmp`, or removable media.

## Fresh Installation

```bash
git clone <repo-url> ~/Developer/PECS
cd ~/Developer/PECS
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip setuptools wheel
python -m pip install -r requirements.txt
python -m pip install -e .
pecs doctor
```

## Editable Installation

The repository is intended to be installed in editable mode for CLI and script access.

```bash
python -m pip install -e .
```

## Workspace Bootstrap

Install PECS workspace assets for a target workspace:

```bash
./install_pecs_workspace.sh "/path/to/workspace"
```

Or use the CLI:

```bash
pecs bootstrap-workspace "/path/to/workspace" --repo-root "$(pwd)"
```

This deploys or refreshes manifest-managed consumer instructions, local daemon
launchers, MCP registrations, and continuity support. The upgrade path preserves
user-owned workspace configuration and existing continuity history while
replacing assets that PECS owns.

### Nested source workspace with a parent MCP service

By default, the MCP service root is the target workspace. To install or upgrade
a nested source workspace while using an ancestor workspace for project-wide
history, pass that ancestor separately. The service root must be the target
workspace itself or one of its ancestors. PECS continues to install assets and
run the daemon for the target workspace; only the MCP registration points at
the ancestor. When consulting the nested source, pass the child as
`source_workspace_root` so candidates remain child-scoped.

CLI bootstrap and upgrade:

```bash
pecs bootstrap-workspace "/path/to/Auto-Toc/Beta 2" \
  --repo-root "/path/to/PECS" --upgrade \
  --mcp-service-root "/path/to/Auto-Toc"

pecs upgrade-workspace "/path/to/Auto-Toc/Beta 2" \
  --repo-root "/path/to/PECS" \
  --mcp-service-root "/path/to/Auto-Toc"
```

The platform wrappers accept the same optional root:

```bash
./install_pecs_workspace.sh "/path/to/Auto-Toc/Beta 2" "/path/to/Auto-Toc"
```

```powershell
.\install_pecs_workspace.ps1 `
  -WorkspaceRoot "C:\path\to\Auto-Toc\Beta 2" `
  -McpServiceRoot "C:\path\to\Auto-Toc"
```

If `--mcp-service-root` (or the wrapper equivalent) is omitted, the existing
behavior is unchanged and the MCP service root defaults to the target
workspace.

## Verification

After bootstrap, verify the installation:

```bash
pecs doctor
pecs status "/path/to/workspace"
pecs validate "/path/to/workspace"
```

After verification, confirm the installed workspace has the current
`locality_card.v3` consumer guidance and route-flow reporting. Confirm MCP
registration points to the intended PECS service root. A read-only MCP
consultation should explicitly request `response_view: "locality_card.v3"` and
return the compact candidate paths/ranges, cited static routes, evidence states,
history attribution, and uncertainty from the updated service. The default
`consumer_summary.v1` and the v1/v2 views remain available for compatibility;
do not infer installation or daemon revision from the response view alone.

## Daemon Startup

Start the workspace daemon using the installed scripts:

```bash
bash .pecs/run_pecs_daemon.sh "/path/to/workspace"
```

Or use the CLI through workspace bootstrap assets.

## Workspace Registration

If the PECS install root changes, rebind workspace bindings:

```bash
pecs rebind-workspace "/path/to/workspace" --repo-root "$(pwd)"
```

## Upgrading

Refresh each target workspace after updating PECS. On macOS/Linux, the
install_pecs_workspace.sh wrapper runs the canonical bootstrap; on Windows,
install_pecs_workspace.ps1 does the same. Both preserve user-owned workspace
settings and refresh manifest-managed assets and the workspace daemon setup.

After updating PECS, run:

```bash
pecs upgrade-workspace "/path/to/workspace" --repo-root "$(pwd)"
```

The compatibility entry point `pecs-pro-install-workspace` now delegates real
install/upgrade work to `bootstrap-workspace`, including daemon stop, restart,
and producer-identity verification. Its `--verify-only` mode remains
non-mutating. MCP registration updates the client configuration; stdio MCP
processes remain owned by their IDE host and must reconnect through that host.

For a nested target that must use a parent MCP service, add
`--mcp-service-root "/path/to/parent"`; the daemon remains rooted at the target.

## Reinstallation

To reinstall PECS into a new location, clone the repository again and repeat the installation steps. Then rebind or re-bootstrap target workspaces.

## Moving PECS Installation

If the repository moves, update workspace bindings:

```bash
pecs rebind-workspace "/path/to/workspace" --repo-root "$(pwd)"
```

## Rebiding Workspaces

To refresh all bound workspaces after a repository move:

```bash
pecs rebind-all-workspaces --repo-root "$(pwd)"
```

## Uninstallation and Cleanup

PECS does not provide a dedicated uninstall command. Remove the install directory and workspace asset deployments as needed.

Recommended cleanup steps:

- stop the daemon with `pecs stop-daemon "/path/to/workspace"`
- remove `.pecs/` from target workspaces if no longer needed
- remove installed workspace assets

## Common Installation Problems

- **Missing Python 3.9+**: ensure the correct interpreter is active.
- **Daemon does not start**: verify workspace root and `.pecs/run_pecs_daemon.sh` permissions.
- **Workspace assets not applied**: rerun `pecs bootstrap-workspace` or `pecs install-workspace-assets`.
- **Legacy install root**: use `pecs rebind-workspace` or `pecs rebind-all-workspaces`.

## Notes

This document describes the current Alpha 1 installation workflow only.
