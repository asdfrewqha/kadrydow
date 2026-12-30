#!/usr/bin/env bash
set -euo pipefail
cd "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

export PATH="/opt/homebrew/bin:/usr/local/bin:${HOME}/.docker/bin:/Applications/Docker.app/Contents/Resources/bin:/Applications/OrbStack.app/Contents/MacOS/xbin:${PATH}"

if [[ "${1:-}" == "--check" ]]; then
  bash -n "${BASH_SOURCE[0]}"
  bash -n "./start_docker_mac_linux.sh"
  echo "CHECK_OK: Start_Mac.command syntax valid"
  exit 0
fi

if command -v xattr >/dev/null 2>&1; then
  xattr -cr Start_Mac.command start_docker_mac_linux.sh deploy_mac_linux.sh 2>/dev/null || true
fi

exec bash ./start_docker_mac_linux.sh "$@"
