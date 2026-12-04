#!/usr/bin/env bash
set -euo pipefail

: "${REPO:?REPO is required}"
: "${SOURCE:?SOURCE is required}"
: "${TARGET:?TARGET is required}"
: "${COMMIT_MSG:?COMMIT_MSG is required}"

ahead=$(gh api "repos/${REPO}/compare/${TARGET}...${SOURCE}" --jq '.ahead_by')
if [ "$ahead" = "0" ]; then
  echo "No new commits to merge from ${SOURCE} into ${TARGET}."
  exit 0
fi

if gh api -X POST "repos/${REPO}/merges" \
  -f base="${TARGET}" \
  -f head="${SOURCE}" \
  -f commit_message="${COMMIT_MSG}"; then
  echo "Merged ${SOURCE} into ${TARGET} via GitHub Merge API."
  exit 0
fi

echo "Direct merge not permitted (likely branch protection); falling back to PR auto-merge."
pr_num=$(gh pr list --repo "${REPO}" --base "${TARGET}" --head "${SOURCE}" --state open --json number --jq '.[0].number // empty')
if [ -z "$pr_num" ]; then
  pr_url=$(gh pr create --repo "${REPO}" --base "${TARGET}" --head "${SOURCE}" \
    --title "Auto-promote: ${SOURCE} -> ${TARGET}" \
    --body "${COMMIT_MSG}")
  pr_num=$(echo "$pr_url" | grep -oE '[0-9]+$')
fi

gh pr merge "${pr_num}" --repo "${REPO}" --merge --auto || gh pr merge "${pr_num}" --repo "${REPO}" --merge
