#!/usr/bin/env bash
# Symlink the agent-mail skill into every agent harness on this machine that
# reads a skills directory, so any session — Claude Code, Codex, or anything
# following the ~/.agents convention — can invoke it. Idempotent.
#
#   ./install.sh                 install into every harness detected here
#   ./install.sh --list          show what would be done, change nothing
#   ./install.sh --target DIR    install into DIR too (repeatable)
#   ./install.sh --uninstall     remove only links pointing at this checkout
#
# Links whichever checkout this script lives in, so run the copy you want to
# be the installed one; keep that checkout available for the symlink.
set -euo pipefail

source_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
repo_root=$(cd -- "$source_dir/../.." && pwd -P)
skill_name=agent-mail

if [ ! -f "$source_dir/SKILL.md" ]; then
	echo "install.sh: no SKILL.md in $source_dir — wrong directory?" >&2
	exit 1
fi

# A harness is a skills directory plus the marker that proves the harness is
# actually installed. ~/.agents is the cross-agent convention (amp, opencode,
# cursor, gemini-cli and friends read it), so it is always created.
harnesses=(
	"$HOME/.agents/skills|always|cross-agent (~/.agents)"
	"$HOME/.claude/skills|$HOME/.claude|Claude Code"
	"$HOME/.codex/skills|$HOME/.codex|Codex"
)

list_only=false
uninstall=false
extra_targets=()

while [ $# -gt 0 ]; do
	case "$1" in
	--list) list_only=true ;;
	--uninstall) uninstall=true ;;
	--target)
		[ $# -ge 2 ] || { echo "install.sh: --target needs a directory" >&2; exit 1; }
		extra_targets+=("$2")
		shift
		;;
	-h | --help)
		sed -n '2,12p' "${BASH_SOURCE[0]}"
		exit 0
		;;
	*)
		echo "install.sh: unknown argument: $1" >&2
		exit 1
		;;
	esac
	shift
done

source_version=""
if [ -f "$repo_root/pyproject.toml" ]; then
	source_version=$(sed -n 's/^version = "\([^"]*\)"/\1/p' "$repo_root/pyproject.toml" | head -n 1)
fi
installed_path=$(command -v agent-mail || true)
installed_version=""
if [ -n "$installed_path" ]; then
	installed_version=$(agent-mail --version 2>/dev/null || true)
fi
if [ -n "$source_version" ]; then
	echo "source version: agent-mail $source_version"
fi
if [ -n "$installed_version" ]; then
	echo "installed version: $installed_version"
	if [ -n "$source_version" ] && [ "$installed_version" != "agent-mail $source_version" ]; then
		echo "install.sh: installed executable differs; use uv tool install --force $repo_root" >&2
	fi
elif [ -n "$installed_path" ]; then
	echo "installed version: legacy (no --version support)"
	echo "install.sh: installed executable cannot report its version; use uv tool install --force $repo_root" >&2
elif [ -n "$source_version" ]; then
	echo "installed version: unavailable (install explicitly with uv tool install $repo_root)"
else
	echo "installed version: unavailable"
fi

link_into() {
	local skills_dir=$1 label=$2
	local target="$skills_dir/$skill_name"

	if $list_only; then
		echo "would install: $target  [$label]"
		return 0
	fi

	if $uninstall; then
		if [ -L "$target" ] && [ "$(cd -- "$target" 2>/dev/null && pwd -P || true)" = "$source_dir" ]; then
			rm -- "$target"
			echo "removed: $target"
		else
			echo "preserved: $target (not owned by this checkout)"
		fi
		return 0
	fi

	if [ -L "$target" ]; then
		local current
		case "$(readlink "$target")" in
		/nix/store/*)
			echo "install.sh: refusing Home Manager / Nix-managed target: $target" >&2
			return 1
			;;
		esac
		current=$(cd -- "$target" 2>/dev/null && pwd -P || true)
		if [ "$current" = "$source_dir" ]; then
			echo "already installed: $target  [$label]"
			return 0
		fi
		case "$current" in
		/nix/store/*)
			echo "install.sh: refusing Home Manager / Nix-managed target: $target" >&2
			return 1
			;;
		esac
		echo "replacing existing symlink: $target -> $current"
		rm -- "$target"
	elif [ -e "$target" ]; then
		# Could be a real checkout or a Nix-managed file; never clobber it.
		echo "install.sh: $target exists and is not a symlink — skipping." >&2
		echo "  Move it aside and re-run to install there." >&2
		return 0
	fi

	mkdir -p "$skills_dir"
	ln -s -- "$source_dir" "$target"
	echo "installed: $target  [$label]"
}

installed=0
for entry in "${harnesses[@]}"; do
	IFS='|' read -r skills_dir marker label <<<"$entry"
	if [ "$marker" != always ] && [ ! -d "$marker" ]; then
		echo "skipping $label — $marker not present"
		continue
	fi
	link_into "$skills_dir" "$label"
	installed=$((installed + 1))
done

for dir in ${extra_targets+"${extra_targets[@]}"}; do
	link_into "$dir" "explicit --target"
	installed=$((installed + 1))
done

if [ "$installed" -eq 0 ]; then
	echo "install.sh: no harness found. Pass --target DIR to install anyway." >&2
	exit 1
fi

echo "no hooks or MCP config were installed; optional templates are in adapters/"
