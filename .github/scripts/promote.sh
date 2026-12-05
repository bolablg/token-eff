#!/usr/bin/env bash
set -euo pipefail

: "${GH_TOKEN:?Set the PROMOTE_TOKEN repository Actions secret to a token with write access to the target branch.}"
: "${REPO:?REPO is required}"
: "${SOURCE:?SOURCE is required}"
: "${SOURCE_SHA:?SOURCE_SHA is required}"
: "${TARGET:?TARGET is required}"
: "${COMMIT_MSG:?COMMIT_MSG is required}"

source_path=$(jq -nr --arg name "$SOURCE" '$name | @uri')
tip=$(gh api "repos/${REPO}/git/ref/heads/${source_path}" --jq '.object.sha')
if [[ "$tip" != "$SOURCE_SHA" ]]; then
  echo "Skipping superseded run for ${SOURCE_SHA}. The tip of ${SOURCE} is now ${tip}."
  exit 0
fi

if merge_sha=$(gh api -X POST "repos/${REPO}/merges" \
  -f base="${TARGET}" \
  -f head="${SOURCE_SHA}" \
  -f commit_message="${COMMIT_MSG}" --jq '.sha'); then
  if [[ -n "$merge_sha" ]]; then
    echo "Merged ${SOURCE_SHA} into ${TARGET} at ${merge_sha}."
  else
    echo "${TARGET} already contains ${SOURCE_SHA}."
  fi
  exit 0
fi

# The server may have completed the merge before the client lost the response.
if ahead=$(gh api "repos/${REPO}/compare/${TARGET}...${SOURCE_SHA}" --jq '.ahead_by') && [[ "$ahead" = "0" ]]; then
  echo "Confirmed that ${TARGET} contains ${SOURCE_SHA}."
  exit 0
fi

echo "::error::Could not confirm promotion of ${SOURCE_SHA} to ${TARGET}. Check the API error above and the target branch before rerunning."
exit 1
