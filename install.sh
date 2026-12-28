#!/usr/bin/env bash
# Repeatable Linux & macOS installer for Ronove.
# Syncs global guidance, VOICE.md, optional CONTEXT.md, skills, and CLI runtime
# across Claude Code, Codex, and Antigravity without touching credentials or sessions.
set -euo pipefail

repo_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
client_home="${RONOVE_HOME:-$HOME}"
backup_root="$client_home/.local/share/ronove/backups"
backup_dir="$backup_root/$(date +%Y%m%d-%H%M%S)-$$"
runtime_dir="$client_home/.local/share/ronove/runtime"
mkdir -p "$backup_dir" "$runtime_dir"

install_file() {
  local target="$1"
  local source_file="$2"
  mkdir -p "$(dirname "$target")"
  if [[ -e "$target" ]]; then
    local rel="${target#"$client_home"/}"
    mkdir -p "$backup_dir/$(dirname "$rel")"
    cp -p "$target" "$backup_dir/$rel"
  fi
  install -m 644 "$repo_dir/$source_file" "$target"
}

# 1. Global instructions and voice/context files
install_file "$client_home/.codex/AGENTS.md" guidance.md
install_file "$client_home/.claude/CLAUDE.md" guidance.md
install_file "$client_home/.gemini/GEMINI.md" guidance.md
for client_dir in "$client_home/.codex" "$client_home/.claude" "$client_home/.gemini"; do
  install_file "$client_dir/VOICE.md" VOICE.md
  install_file "$client_dir/CONTEXT.md" CONTEXT.md
done
cat "$repo_dir/config/claude/addendum.md" >> "$client_home/.claude/CLAUDE.md"
install_file "$client_home/.claude/RTK.md" config/claude/RTK.md

# 2. Sync self-contained runtime (edits in your git checkout never break a live tower)
python3 - "$repo_dir" "$runtime_dir" <<'PY'
import pathlib, shutil, sys

src, dst = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
for folder in ("bin", "core", "templates", "skills"):
    target = dst / folder
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(src / folder, target, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
for exe in (dst / "bin").iterdir():
    if exe.is_file():
        exe.chmod(0o755)
for py in (dst / "skills" / "ronove-remote" / "scripts").glob("*.py"):
    py.chmod(0o755)
PY

# 3. Link skills into shared .agents/skills and each client's global skills directory
mkdir -p "$client_home/.agents/skills"
for skill in ronove-setup ronove-orchestrate ronove-review ronove-remote; do
  ln -sfn "$runtime_dir/skills/$skill" "$client_home/.agents/skills/$skill"
  for dir in "$client_home/.codex/skills" "$client_home/.claude/skills" "$client_home/.gemini/config/skills"; do
    mkdir -p "$dir"
    if [[ -L "$dir/$skill" || ! -e "$dir/$skill" ]]; then
      ln -sfn "$client_home/.agents/skills/$skill" "$dir/$skill"
    fi
  done
done

# 4. Link CLI commands into ~/.local/bin from the installed runtime copy
mkdir -p "$client_home/.local/bin"
for tool in ronove heavy-run lane-run wt-run; do
  tool_src="$runtime_dir/bin/$tool"
  tool_dst="$client_home/.local/bin/$tool"
  if [[ -L "$tool_dst" || ! -e "$tool_dst" ]]; then
    ln -sfn "$tool_src" "$tool_dst"
  else
    echo "Notice: $tool_dst is not a symlink; keeping existing file." >&2
  fi
done

# 5. Merge non-destructive Claude Code attribution settings (preserves user language, hooks, and MCPs)
claude_settings="$client_home/.claude/settings.json"
if [[ -e "$claude_settings" ]]; then
  cp -p "$claude_settings" "$backup_dir/claude-settings.json"
fi
python3 - "$claude_settings" "$repo_dir/config/claude/settings.json" <<'PY'
import json, os, pathlib, sys, tempfile

target, shared = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
try:
    data = json.loads(target.read_text(encoding="utf-8")) if target.exists() else {}
    shared_data = json.loads(shared.read_text(encoding="utf-8"))
    for key, val in shared_data.items():
        if key == "attribution":
            data["attribution"] = val
        else:
            data.setdefault(key, val)
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".settings.")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    os.replace(tmp, target)
except (OSError, ValueError, TypeError) as exc:
    print(f"Notice: Claude settings unchanged ({exc})", file=sys.stderr)
PY

# 6. Rotate installer-created backups (keep latest 5; manual folders untouched; Linux & macOS safe)
python3 - "$backup_root" <<'PY'
import pathlib, re, shutil, sys

root = pathlib.Path(sys.argv[1])
pattern = re.compile(r"^\d{8}-\d{6}-\d+$")
auto = sorted(p for p in root.iterdir() if p.is_dir() and pattern.fullmatch(p.name))
for old in auto[:-5]:
    shutil.rmtree(old, ignore_errors=True)
PY

echo "Ronove installed. Previous copies: $backup_dir"
echo "Make sure $client_home/.local/bin is on PATH, then run: ronove doctor --offline"
echo "To personalize your voice, models, and workflow, open any agent and say: let's configure ronove"
