#!/usr/bin/env bash
# Decide which of CI's per-language jobs run, and print kotlin=, swift=, python=, typescript= and csharp= as true or
# false (CI appends them to $GITHUB_OUTPUT). kotlin is the macOS job; the Linux Kotlin job runs on every change.
#
#   scripts/ci-scope.sh <event> <ref> <base-sha>
#
# macOS runners are the scarce ones and the merge queue tests the exact commit that lands, so:
#   pull_request  runs a language when its directory changes, and every language when a shared input changes: anything
#                 outside the five directories that is not docs, the changelog or another workflow
#   push to main  skips a job that already passed on this commit, as it has for one the merge queue landed; a commit
#                 that bypassed the queue runs, and so does the Kotlin job when the cache key's inputs changed and its
#                 run has a new cache to save
#   anything else (the merge queue, a manual run, another branch) runs everything
# A base that cannot be diffed, or a check-run lookup that fails, runs the job. Reads the changed files from git, so
# HEAD must be checked out and <base-sha> fetched. The push rule reads GITHUB_REPOSITORY, GITHUB_SHA and GH_TOKEN.
set -euo pipefail

event="${1:?event}"
ref="${2:?ref}"
base="${3:-}"

languages=(kotlin swift python typescript csharp)
# The name of each language's job in ci.yml, which is also its required check.
check_of() {
  case "$1" in
    kotlin) echo "Kotlin" ;;
    swift) echo "Swift" ;;
    python) echo "Python" ;;
    typescript) echo "TypeScript" ;;
    csharp) echo "C#" ;;
  esac
}

# Files no test job reads. The Linux Kotlin job checks the changelog fragments on every run.
inert='^(docs/|changelog\.d/|\.github/|\.claude/|[^/]+\.md$|LICENSE$|\.gitignore$)'
gating='^(\.github/workflows/ci\.yml$|\.github/actions/|scripts/ci-scope\.sh$)'
# Inputs of the cache key in meshtastic/kmp-toolchain's kotlin-toolchain-setup action, which the Kotlin jobs point at kotlin/.
cache_key='^kotlin/(.*/)?(kotlin|project\.yaml|module\.yaml|[^/]*\.module-template\.yaml|libs\.versions\.toml|plugin\.yaml)$'

all() {
  local language
  for language in "${languages[@]}"; do echo "$language=$1"; done
  echo "per-language jobs: run=$1 ($2)" >&2
  exit 0
}

case "$event" in
  pull_request) ;;
  push) [ "$ref" = refs/heads/main ] || all true "push to $ref" ;;
  *) all true "$event" ;;
esac

if [ -z "$base" ] || [ "$base" = 0000000000000000000000000000000000000000 ] || ! git cat-file -e "$base^{commit}" 2>/dev/null; then
  all true "no base to diff against"
fi
# --no-renames lists a moved file under both paths, so moving code into docs/ does not read as a docs change.
changed="$(git -c core.quotePath=false diff --name-only --no-renames "$base" HEAD)"
[ -n "$changed" ] || all true "no changed files"

has() { grep -Eq "$1" <<<"$changed"; }
has "$gating" && all true "the workflow or this script changed"

# A passed run of the job on this exact commit. A skipped one does not count, or a push would vouch for itself.
tested() {
  local name passed
  name=$(jq -rn --arg n "$(check_of "$1")" '$n | @uri') || return 1
  passed=$(gh api "repos/${GITHUB_REPOSITORY:?}/commits/${GITHUB_SHA:?}/check-runs?check_name=$name&status=completed&per_page=100" \
    --jq '[.check_runs[] | select(.conclusion == "success" and .app.slug == "github-actions")] | length' 2>/dev/null) || return 1
  [ "$passed" -gt 0 ] 2>/dev/null
}

case "$event" in
  pull_request)
    # Root Package.swift and Package.resolved belong to the Swift package alone.
    read_by_tests="$(grep -Ev "$inert" <<<"$changed" || true)"
    shared="$(grep -Ev '^((kotlin|swift|python|typescript|csharp)/|Package\.(swift|resolved)$)' <<<"$read_by_tests" || true)"
    [ -z "$shared" ] || all true "the pull request changes an input every language shares"
    for language in "${languages[@]}"; do
      own="^$language/"
      [ "$language" != swift ] || own='^(swift/|Package\.(swift|resolved)$)'
      if grep -Eq "$own" <<<"$read_by_tests"; then
        echo "$language=true"
      else
        echo "$language=false"
        echo "$language: skipped, the pull request does not change it and the merge queue runs it" >&2
      fi
    done
    ;;
  push)
    for language in "${languages[@]}"; do
      if [ "$language" = kotlin ] && has "$cache_key"; then
        echo "$language=true"
        echo "$language: runs, the cache key changed" >&2
      elif tested "$language"; then
        echo "$language=false"
        echo "$language: skipped, its job passed on this commit" >&2
      else
        echo "$language=true"
        echo "$language: runs, no passed job on this commit" >&2
      fi
    done
    ;;
esac
