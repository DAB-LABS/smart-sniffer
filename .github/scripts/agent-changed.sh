#!/usr/bin/env bash
# Usage: agent-changed.sh <tag>
#
# Did the agent change in this release? Prints "update" when anything under
# agent/, install.sh or install.ps1 changed since the previous release tag,
# or when there is no previous tag; "unchanged" otherwise. The previous tag
# goes to stderr, for the log.
#
# The previous tag is the nearest v* tag reachable from the tag's parent
# commit, so the tag itself (and any other tag on the same commit) is never
# its own previous tag. A release (v1.3.1) is compared with the previous
# release, not with its own release candidates; a pre-release (v1.4.0-rc2)
# with any earlier v* tag. Needs the full history and tags (fetch-depth: 0).
set -euo pipefail

tag="${1:?usage: agent-changed.sh <tag>}"
case "$tag" in
  v*-*) exclude=() ;;
  *) exclude=(--exclude 'v*-*') ;;
esac

if ! prev=$(git describe --tags --abbrev=0 --match 'v*' "${exclude[@]}" "${tag}^" 2>/dev/null); then
  echo "previous tag: none" >&2
  echo update
  exit 0
fi
echo "previous tag: $prev" >&2
# Any failure to compare counts as changed: the update block is the safe one.
if git diff --quiet "$prev" "$tag" -- agent install.sh install.ps1; then
  echo unchanged
else
  echo update
fi
