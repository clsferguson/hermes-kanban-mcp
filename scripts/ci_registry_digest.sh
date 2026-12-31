#!/usr/bin/env bash
# Print an exact manifest digest, or "missing" for an explicit absent manifest.
# Other lookup errors are not evidence of absence.
set -euo pipefail
ref="${1:?image reference required}"
if result="$(docker buildx imagetools inspect "${ref}" --format '{{.Manifest.Digest}}' 2>&1)"; then
    if [[ "${result}" =~ ^sha256:[0-9a-f]{64}$ ]]; then
        printf '%s\n' "${result}"
    else
        printf 'Unexpected manifest digest response for %s\n' "${ref}" >&2
        exit 1
    fi
elif [[ "${result}" == *"manifest unknown"* || "${result}" == *"${ref}: not found"* ]]; then
    printf 'missing\n'
else
    printf 'Registry lookup failed for %s: %s\n' "${ref}" "${result}" >&2
    exit 1
fi
