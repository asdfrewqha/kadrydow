#!/usr/bin/env bash
set -euo pipefail
cd "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

PYTHON_BIN="python3"
if [[ -x "kadro_pipeline/.venv/bin/python" ]]; then
  PYTHON_BIN="kadro_pipeline/.venv/bin/python"
elif command -v python3 >/dev/null 2>&1; then
  PYTHON_BIN="python3"
else
  PYTHON_BIN="python"
fi

if [[ $# -eq 0 ]]; then
  echo "Использование:"
  echo "  ./deploy_mac_linux.sh status"
  echo "  ./deploy_mac_linux.sh feature имя-фичи"
  echo "  ./deploy_mac_linux.sh rollout [v1.0.1]"
  echo "  ./deploy_mac_linux.sh pull"
  echo "  ./deploy_mac_linux.sh rollback [v1.0.0] [--revert-main]"
  echo ""
  "$PYTHON_BIN" scripts/git_deploy.py status
  exit 0
fi

"$PYTHON_BIN" scripts/git_deploy.py "$@"
