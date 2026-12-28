$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $MyInvocation.MyCommand.Path
$homeDir = if ($env:RONOVE_HOME) { $env:RONOVE_HOME } else { $HOME }
$backupBase = if ($env:RONOVE_HOME) { Join-Path $homeDir 'backups' } else { Join-Path $env:LOCALAPPDATA 'ronove\backups' }
$runtimeDir = if ($env:RONOVE_HOME) { Join-Path $homeDir 'runtime' } else { Join-Path $env:LOCALAPPDATA 'ronove\runtime' }
$backup = Join-Path $backupBase (Get-Date -Format 'yyyyMMdd-HHmmss-fff')
New-Item -ItemType Directory -Force -Path $backup, $runtimeDir | Out-Null

$targets = @(
  @{ Path = (Join-Path $homeDir '.codex\AGENTS.md'); Name = 'AGENTS.md'; Source = 'guidance.md' },
  @{ Path = (Join-Path $homeDir '.claude\CLAUDE.md'); Name = 'CLAUDE.md'; Source = 'guidance.md' },
  @{ Path = (Join-Path $homeDir '.gemini\GEMINI.md'); Name = 'GEMINI.md'; Source = 'guidance.md' },
  @{ Path = (Join-Path $homeDir '.codex\VOICE.md'); Name = 'codex-VOICE.md'; Source = 'VOICE.md' },
  @{ Path = (Join-Path $homeDir '.claude\VOICE.md'); Name = 'claude-VOICE.md'; Source = 'VOICE.md' },
  @{ Path = (Join-Path $homeDir '.gemini\VOICE.md'); Name = 'gemini-VOICE.md'; Source = 'VOICE.md' },
  @{ Path = (Join-Path $homeDir '.codex\CONTEXT.md'); Name = 'codex-CONTEXT.md'; Source = 'CONTEXT.md' },
  @{ Path = (Join-Path $homeDir '.claude\CONTEXT.md'); Name = 'claude-CONTEXT.md'; Source = 'CONTEXT.md' },
  @{ Path = (Join-Path $homeDir '.gemini\CONTEXT.md'); Name = 'gemini-CONTEXT.md'; Source = 'CONTEXT.md' }
)
foreach ($entry in $targets) {
  $parent = Split-Path -Parent $entry.Path
  New-Item -ItemType Directory -Force -Path $parent | Out-Null
  if (Test-Path -LiteralPath $entry.Path) {
    Copy-Item -LiteralPath $entry.Path -Destination (Join-Path $backup $entry.Name)
  }
  Copy-Item -LiteralPath (Join-Path $repo $entry.Source) -Destination $entry.Path -Force
}

$addendum = Get-Content -LiteralPath (Join-Path $repo 'config\claude\addendum.md') -Raw
Add-Content -LiteralPath (Join-Path $homeDir '.claude\CLAUDE.md') -Value $addendum

foreach ($folder in @('bin', 'core', 'templates', 'skills')) {
  $dest = Join-Path $runtimeDir $folder
  if (Test-Path -LiteralPath $dest) { Remove-Item -LiteralPath $dest -Recurse -Force }
  Copy-Item -LiteralPath (Join-Path $repo $folder) -Destination $dest -Recurse -Force
}

foreach ($name in @('ronove-setup', 'ronove-orchestrate', 'ronove-review', 'ronove-remote')) {
  $source = Join-Path $runtimeDir "skills\$name"
  $skillTargets = @(
    (Join-Path $homeDir ".agents\skills\$name"),
    (Join-Path $homeDir ".codex\skills\$name"),
    (Join-Path $homeDir ".claude\skills\$name"),
    (Join-Path $homeDir ".gemini\config\skills\$name")
  )
  foreach ($target in $skillTargets) {
    $item = Get-Item -LiteralPath $target -ErrorAction SilentlyContinue
    if ($item -and $item.LinkType) { continue }
    New-Item -ItemType Directory -Force -Path $target | Out-Null
    Copy-Item -Path (Join-Path $source '*') -Destination $target -Recurse -Force
  }
}

$binDir = Join-Path $homeDir '.local\bin'
New-Item -ItemType Directory -Force -Path $binDir | Out-Null
$shim = "@echo off`r`nset PYTHONPATH=$runtimeDir;%PYTHONPATH%`r`npython -m core.cli %*`r`n"
Set-Content -LiteralPath (Join-Path $binDir 'ronove.cmd') -Value $shim -Encoding ASCII

# Rotate auto-created backups (keep latest 5)
$autoBackups = Get-ChildItem -LiteralPath $backupBase -Directory |
  Where-Object { $_.Name -match '^\d{8}-\d{6}-\d+$' } | Sort-Object Name
if ($autoBackups.Count -gt 5) {
  $autoBackups | Select-Object -First ($autoBackups.Count - 5) | Remove-Item -Recurse -Force
}

Write-Output "Ronove installed. Previous copies: $backup"
Write-Output 'Credentials, sessions, MCP servers, and per-project permissions were not modified.'
Write-Output 'Open any agent and say: let''s configure ronove'
