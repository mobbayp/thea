#!/bin/sh
set -eu

if [ "$#" -gt 1 ]; then
  printf 'Usage: tools/install.sh [--uninstall]\n' >&2
  exit 1
fi

action=install
case "${1-}" in
  "") ;;
  --uninstall) action=uninstall ;;
  -h|--help)
    printf 'Usage: tools/install.sh [--uninstall]\n'
    printf 'Symlinks thea into ${PREFIX:-$HOME/.local}/bin/thea.\n'
    exit 0
    ;;
  *)
    printf 'thea: unknown option: %s\n' "$1" >&2
    exit 1
    ;;
esac

if [ -n "${PREFIX-}" ]; then
  install_prefix=$PREFIX
elif [ -n "${HOME-}" ]; then
  install_prefix="$HOME/.local"
else
  printf 'thea: set PREFIX or HOME to choose an install directory\n' >&2
  exit 1
fi

case "$install_prefix" in
  /*) ;;
  *) printf 'thea: PREFIX must be an absolute path\n' >&2; exit 1 ;;
esac
while [ "$install_prefix" != / ] && [ "${install_prefix%/}" != "$install_prefix" ]; do
  install_prefix=${install_prefix%/}
done

script_dir=$(CDPATH= cd -P -- "$(dirname -- "$0")" && pwd -P)
repo_root=$(CDPATH= cd -P -- "$script_dir/.." && pwd -P)
launcher_bin="$repo_root/bin/thea"
case "$(uname -s)" in
  Darwin) native_bin="$repo_root/build/mac/thea" ;;
  Linux)  native_bin="$repo_root/build/linux/thea" ;;
  *)      native_bin="" ;;
esac

# Prefer the direct native binary in source checkouts (zero sh, zero Python);
# standalone release archives ship the native binary directly at bin/thea.
if [ -n "$native_bin" ] && [ -x "$native_bin" ] && [ ! -d "$native_bin" ]; then
  source_bin=$native_bin
else
  source_bin=$launcher_bin
fi

if [ "$install_prefix" = / ]; then
  target_dir="${DESTDIR:-}/bin"
  path_bin="/bin"
else
  target_dir="${DESTDIR:-}$install_prefix/bin"
  path_bin="$install_prefix/bin"
fi
target_link="$target_dir/thea"
case "$target_link" in
  -*) target_link="./$target_link" ;;
esac

resolve_link_target() {
  link_path=$1
  raw_target=$(readlink "$link_path") || return 1
  case "$raw_target" in
    /*) candidate=$raw_target ;;
    *)
      parent_dir=$(CDPATH= cd -P -- "$(dirname -- "$link_path")" 2>/dev/null && pwd -P) || return 1
      if [ "$parent_dir" = / ]; then
        candidate="/$raw_target"
      else
        candidate="$parent_dir/$raw_target"
      fi
      ;;
  esac
  cand_dir=$(CDPATH= cd -P -- "$(dirname -- "$candidate")" 2>/dev/null && pwd -P) || {
    printf '%s' "$candidate"
    return 0
  }
  cand_base=$(basename -- "$candidate")
  if [ "$cand_dir" = / ]; then
    printf '/%s' "$cand_base"
  else
    printf '%s/%s' "$cand_dir" "$cand_base"
  fi
}

is_this_repo_target() {
  cand=$1
  if [ "$cand" = "$source_bin" ] || [ "$cand" = "$launcher_bin" ]; then
    return 0
  fi
  if [ -n "$native_bin" ] && [ "$cand" = "$native_bin" ]; then
    return 0
  fi
  return 1
}

if [ "$action" = uninstall ]; then
  if [ ! -L "$target_link" ]; then
    if [ -e "$target_link" ]; then
      printf 'thea: refusing to remove non-symlink: %s\n' "$target_link" >&2
      exit 1
    fi
    printf 'thea is not installed at %s\n' "$target_link"
    exit 0
  fi
  raw_target=$(readlink "$target_link" || :)
  resolved_target=$(resolve_link_target "$target_link" || :)
  if ! is_this_repo_target "$raw_target" && ! is_this_repo_target "$resolved_target"; then
    printf 'thea: refusing to remove unrelated symlink: %s -> %s\n' "$target_link" "$raw_target" >&2
    exit 1
  fi
  rm -f -- "$target_link"
  printf 'Removed %s\n' "$target_link"
  exit 0
fi

if [ ! -x "$source_bin" ] || [ -d "$source_bin" ]; then
  printf 'thea: executable not found at %s\n' "$source_bin" >&2
  exit 1
fi

if [ -L "$target_link" ]; then
  if [ -d "$target_link" ]; then
    printf 'thea: refusing to overwrite symlink to directory: %s\n' "$target_link" >&2
    exit 1
  fi
  existing_raw=$(readlink "$target_link" || :)
  existing_resolved=$(resolve_link_target "$target_link" || :)
  case "$existing_raw" in
    */bin/thea|*/build/*/thea) ;;
    *)
      case "$existing_resolved" in
        */bin/thea|*/build/*/thea) ;;
        *)
          if ! is_this_repo_target "$existing_raw" && ! is_this_repo_target "$existing_resolved"; then
            printf 'thea: refusing to overwrite unrelated symlink: %s -> %s\n' "$target_link" "$existing_raw" >&2
            exit 1
          fi
          ;;
      esac
      ;;
  esac
elif [ -d "$target_link" ]; then
  printf 'thea: refusing to overwrite directory: %s\n' "$target_link" >&2
  exit 1
elif [ -e "$target_link" ]; then
  printf 'thea: refusing to overwrite existing non-symlink: %s\n' "$target_link" >&2
  exit 1
fi

mkdir -p -- "$target_dir"
ln -sf -- "$source_bin" "$target_link"
printf 'Installed %s -> %s\n' "$target_link" "$source_bin"

case ":${PATH:-}:" in
  *":$path_bin:"*) ;;
  *) printf 'Add to PATH: export PATH="%s:$PATH"\n' "$path_bin" ;;
esac
