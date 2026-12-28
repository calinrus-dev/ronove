#!/usr/bin/env bash
# Print a self-contained setup script for Claude Code web/cloud sessions.
# Installs VOICE.md, cloud.md, check_text.py, and clean attribution settings without secrets.
set -euo pipefail

repo_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
encode() { base64 < "$1" | tr -d '\n'; }

cat <<EOF
#!/usr/bin/env bash
set -euo pipefail
mkdir -p "\$HOME/.claude/scripts"
printf '%s' '$(encode "$repo_dir/config/claude/cloud.md")' | base64 -d > "\$HOME/.claude/CLAUDE.md"
printf '%s' '$(encode "$repo_dir/VOICE.md")' | base64 -d > "\$HOME/.claude/VOICE.md"
printf '%s' '$(encode "$repo_dir/core/check_text.py")' | base64 -d > "\$HOME/.claude/scripts/check_text.py"
chmod +x "\$HOME/.claude/scripts/check_text.py"
python3 - "\$HOME/.claude/settings.json" <<'PY'
import json, pathlib, sys
p = pathlib.Path(sys.argv[1])
data = json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}
data["attribution"] = {"commit": "", "pr": "", "sessionUrl": False}
p.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
PY
echo "Ronove cloud setup applied."
EOF
