<#
.SYNOPSIS
Install PECS and bootstrap a Windows workspace interactively.
#>
[CmdletBinding()]
param(
    [string]$WorkspaceRoot = '',
    [string]$McpServiceRoot = ''
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$RepoRoot = Split-Path -Path $MyInvocation.MyCommand.Path -Parent

function Throw-InstallerError {
    param([string]$Message)
    throw $Message
}

function Resolve-WorkspaceRoot {
    param([string]$PathValue)
    if ([string]::IsNullOrWhiteSpace($PathValue)) {
        return $null
    }
    try {
        $resolved = Resolve-Path -LiteralPath $PathValue -ErrorAction Stop
        if (-not (Test-Path -LiteralPath $resolved.Path -PathType Container)) {
            return $null
        }
        return $resolved.Path
    } catch {
        return $null
    }
}

function Prompt-WorkspaceRoot {
    param([string]$PathValue)

    while ($true) {
        if ([string]::IsNullOrWhiteSpace($PathValue)) {
            $PathValue = Read-Host 'Enter the target workspace root path'
        }

        $resolved = Resolve-WorkspaceRoot -PathValue $PathValue
        if (-not $resolved) {
            Write-Host "Workspace does not exist or is not a folder: $PathValue" -ForegroundColor Yellow
            $PathValue = ''
            continue
        }

        try {
            $pecsDir = Join-Path -Path $resolved -ChildPath '.pecs'
            [System.IO.Directory]::CreateDirectory($pecsDir) | Out-Null
        } catch {
            Write-Host "Workspace path is not writable or .pecs cannot be created: $resolved" -ForegroundColor Red
            $PathValue = ''
            continue
        }

        return $resolved
    }
}

function Confirm-PecsVisibility {
    while ($true) {
        $answer = Read-Host 'Is the .pecs folder visible in the workspace explorer? [y/N]'
        switch ($answer.ToLower()) {
            'y' { return $true }
            'yes' { return $true }
            'n' { return $false }
            'no' { return $false }
            default { Write-Host 'Please answer y or n.' -ForegroundColor Yellow }
        }
    }
}

while ($true) {
    $WorkspaceRoot = Prompt-WorkspaceRoot -PathValue $WorkspaceRoot
    $pecsDir = Join-Path -Path $WorkspaceRoot -ChildPath '.pecs'
    Write-Host "Created or verified .pecs folder: $pecsDir"
    if (Confirm-PecsVisibility) { break }
    $WorkspaceRoot = Read-Host 'Re-enter the workspace root path, or press Enter to cancel'
    if ([string]::IsNullOrWhiteSpace($WorkspaceRoot)) {
        Throw-InstallerError 'Installer cancelled.'
    }
}

$pythonCommand = Join-Path $RepoRoot '.venv/Scripts/python.exe'
if (-not (Test-Path -LiteralPath $pythonCommand -PathType Leaf)) {
    $python = $null
    foreach ($name in @('python', 'python3', 'py')) {
        $python = Get-Command $name -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($python) { break }
    }
    if (-not $python) {
        Throw-InstallerError 'Python is not available on PATH. Install Python 3 or ensure python/py is in PATH.'
    }
    $pythonCommand = $python.Source
}

$workspaceArgs = @('bootstrap-workspace', $WorkspaceRoot, '--repo-root', $RepoRoot, '--upgrade')
if (-not [string]::IsNullOrWhiteSpace($McpServiceRoot)) {
    $workspaceArgs += @('--mcp-service-root', $McpServiceRoot)
}
Write-Host "Bootstrapping workspace: $WorkspaceRoot"
Push-Location -LiteralPath $RepoRoot
try {
    & $pythonCommand -m workspace_bridge_cli @workspaceArgs
    if ($LASTEXITCODE -ne 0) {
        Throw-InstallerError "Workspace bootstrap exited with code $LASTEXITCODE."
    }
    Write-Host 'Workspace bootstrap completed successfully.'
    Write-Host "Verify with: & $pythonCommand -m workspace_bridge_cli status '$WorkspaceRoot'"
} catch {
    Throw-InstallerError "Workspace bootstrap failed: $($_.Exception.Message)"
} finally {
    Pop-Location
}
