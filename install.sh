#!/usr/bin/env bash
# Install (or update) Nix Packages from its git repository.
#
#   curl -fsSL https://raw.githubusercontent.com/matthewgibbs/nixos-package-manager-gui/main/install.sh | bash
#   ./install.sh --branch some-branch
#
# Clones the repository (or pulls it if it is already there), builds the app
# with Nix and adds it to your user profile with `nix profile`. No root needed.
set -euo pipefail

REPO_URL="https://github.com/matthewgibbs/nixos-package-manager-gui.git"
PNAME="nix-packages-gui"
branch="main"
dir="${XDG_DATA_HOME:-$HOME/.local/share}/nix-packages-gui/source"
action="install"

usage() {
  cat <<EOF
Usage: install.sh [options]

Clones or updates the Nix Packages repository, builds the app and installs it
into your Nix user profile. Run it again to update.

Options:
  -b, --branch NAME   Branch to install (default: main)
  -d, --dir PATH      Where to keep the clone
                      (default: ${XDG_DATA_HOME:-\$HOME/.local/share}/nix-packages-gui/source)
  -r, --repo URL      Repository to clone (default: $REPO_URL)
      --uninstall     Remove the app from your profile (the clone is kept)
  -h, --help          Show this help
EOF
}

say() { printf '\033[1m==>\033[0m %s\n' "$*"; }
die() { printf '\033[1;31merror:\033[0m %s\n' "$*" >&2; exit 1; }

while [ $# -gt 0 ]; do
  case "$1" in
    -b|--branch) [ $# -ge 2 ] || die "$1 needs a value"; branch="$2"; shift 2 ;;
    -d|--dir)    [ $# -ge 2 ] || die "$1 needs a value"; dir="$2"; shift 2 ;;
    -r|--repo)   [ $# -ge 2 ] || die "$1 needs a value"; REPO_URL="$2"; shift 2 ;;
    --uninstall) action="uninstall"; shift ;;
    -h|--help)   usage; exit 0 ;;
    *) usage >&2; die "unknown option: $1" ;;
  esac
done

[ "$(id -u)" -ne 0 ] || die "run this as your normal user, not root: it installs into your own profile"
command -v nix >/dev/null 2>&1 || die "Nix is not installed. See https://nixos.org/download"

# Works whether or not flakes are switched on in nix.conf.
nix_() { nix --extra-experimental-features "nix-command flakes" "$@"; }

# `nix profile install` was renamed to `nix profile add` in Nix 2.27.
if nix_ profile add --help >/dev/null 2>&1; then add_cmd=add; else add_cmd=install; fi

# Profile entries are named after the flake's folder, not the package, so find
# ours by its store path. Prints entry names (or indexes, on Nix before 2.20).
installed_entries() {
  local json
  json="$(mktemp)"
  nix_ profile list --json >"$json" 2>/dev/null || { rm -f "$json"; return 0; }
  # shellcheck disable=SC2016 # ${n} below is Nix, not shell
  nix_ eval --raw --impure --expr '
    let
      els = (builtins.fromJSON (builtins.readFile "'"$json"'")).elements;
      ours = e: builtins.any (p: builtins.match ".*-'"$PNAME"'-[0-9].*" p != null) (e.storePaths or [ ]);
      names = if builtins.isList els
        then builtins.genList toString (builtins.length els)
        else builtins.attrNames els;
      pick = n: if builtins.isList els then builtins.elemAt els (builtins.fromJSON n) else els.${n};
    in
    builtins.concatStringsSep "\n" (builtins.filter (n: ours (pick n)) names)' || true
  rm -f "$json"
}

remove_old() {
  local entries
  entries="$(installed_entries)"
  [ -n "$entries" ] || return 0
  # shellcheck disable=SC2086 # one entry per word
  nix_ profile remove $entries
}

if [ "$action" = "uninstall" ]; then
  say "Removing $PNAME from your profile"
  remove_old
  say "Done. The source is still in $dir; delete it if you don't need it."
  exit 0
fi

# The repository uses SHA-256 object names, which needs git 2.29 or later.
# Use a git from nixpkgs if there is none, or it is too old.
git_ok() {
  command -v git >/dev/null 2>&1 || return 1
  local v; v="$(git --version | awk '{print $3}')"
  [ "$(printf '%s\n2.29\n' "$v" | sort -V | head -n1)" = "2.29" ]
}
if git_ok; then
  git_() { git "$@"; }
else
  say "Using git from nixpkgs (git is missing or older than 2.29)"
  git_() { nix_ shell nixpkgs#git --command git "$@"; }
fi

if [ -d "$dir/.git" ]; then
  say "Updating $dir to branch $branch"
  if [ -n "$(git_ -C "$dir" status --porcelain)" ]; then
    die "$dir has local changes. Commit or discard them, or use --dir for a fresh clone."
  fi
  git_ -C "$dir" remote set-url origin "$REPO_URL"
  git_ -C "$dir" fetch --quiet origin "+refs/heads/$branch:refs/remotes/origin/$branch" \
    || die "could not fetch branch '$branch' from $REPO_URL"
  git_ -C "$dir" checkout --quiet -B "$branch" "origin/$branch"
elif [ -e "$dir" ] && [ -n "$(ls -A "$dir" 2>/dev/null)" ]; then
  die "$dir exists and is not a git clone. Remove it or pick another --dir."
else
  say "Cloning $REPO_URL (branch $branch) into $dir"
  mkdir -p "$(dirname "$dir")"
  git_ clone --quiet --branch "$branch" "$REPO_URL" "$dir" \
    || die "could not clone branch '$branch' from $REPO_URL"
fi
say "At commit $(git_ -C "$dir" log -1 --format='%h %s')"

# Nix can't read SHA-256 git repositories yet, so build from a path: flake
# (the files in the folder) rather than a git+file: one.
flake="path:$(cd "$dir" && pwd)"

# Build first, so a failed build leaves any installed version alone.
say "Building (the first build downloads GTK and Python, which can take a few minutes)"
nix_ build --no-link "$flake#default"

say "Installing into your profile"
remove_old
nix_ profile "$add_cmd" "$flake#default"

script="install.sh"
[ -f "$dir/install.sh" ] && script="$dir/install.sh"
again="$script"
[ "$branch" = main ] || again="$script --branch $branch"

cat <<EOF

Nix Packages is installed. Open it from your app menu (you may need to log out
and back in the first time), or run:

  $PNAME

To update later, run $again again. To remove it, run $script --uninstall.

For system-wide installs to work, import /etc/nixos/nix-packages-gui.nix from
your configuration once (the app shows how). For the full integration (polkit
prompt text, update notifications, Flatpak), use the NixOS module instead; see
the README in $dir.
EOF
