#!/usr/bin/env pwsh
# SessionStart hook that runs continuum resume out of band without a model turn.
# Install as a Claude Code SessionStart hook to make detection instant.
# Global flags such as --json must precede the subcommand (issue #774).

if (Get-Command continuum -ErrorAction SilentlyContinue) {
    continuum --json resume 2>$null | Select-Object -First 1
}