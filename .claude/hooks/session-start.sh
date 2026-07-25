#!/bin/bash
set -euo pipefail

# Bootstrap the project for Claude Code on the web sessions.
# Only run in the remote environment; local sessions manage their own setup.
if [ "${CLAUDE_CODE_REMOTE:-}" != "true" ]; then
  exit 0
fi

cd "$CLAUDE_PROJECT_DIR"

# Install npm dependencies (idempotent; benefits from container-state caching).
npm install
