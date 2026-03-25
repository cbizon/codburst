#!/usr/bin/env bash
# Run query_vision.py on every WCS PDF in the field notes directory.
#
# Usage:
#   ./run_all.sh                              # all files, all default models
#   ./run_all.sh --outdir results_run1        # write results to a specific directory
#   ./run_all.sh --models gpt-4.1,gpt-5      # specific models
#   ./run_all.sh --dpi 300                   # override DPI
#   ./run_all.sh --skip-existing             # skip any WCS-ID that already has results

set -euo pipefail

NOTES_DIR="/shared/users/FishNotes_Data/WCS field notes"
PROMPT="/shared/users/bizon/foundry/defaultprompt.txt"
SCRIPT="/shared/users/bizon/foundry/query_vision.py"
OUTDIR="/shared/users/bizon/foundry/results"

EXTRA_ARGS=()
SKIP_EXISTING=0

# Parse arguments
while [[ $# -gt 0 ]]; do
    case "$1" in
        --skip-existing) SKIP_EXISTING=1; shift ;;
        --outdir) OUTDIR="$2"; shift 2 ;;
        *) EXTRA_ARGS+=("$1"); shift ;;
    esac
done

mkdir -p "$OUTDIR"

PDFS=("$NOTES_DIR"/WCS-*.pdf)
TOTAL=${#PDFS[@]}
COUNT=0

echo "Found $TOTAL PDF files"
echo "Output dir: $OUTDIR"
echo

PARALLEL=10
RUNNING=0

wait_one() {
    wait -n 2>/dev/null || wait
    RUNNING=$((RUNNING - 1))
}

for PDF in "${PDFS[@]}"; do
    WCS_ID=$(basename "$PDF" .pdf)
    COUNT=$((COUNT + 1))

    if [[ $SKIP_EXISTING -eq 1 && -d "$OUTDIR/$WCS_ID" ]]; then
        echo "[$COUNT/$TOTAL] Skipping $WCS_ID (results exist)"
        continue
    fi

    while [[ $RUNNING -ge $PARALLEL ]]; do
        wait_one
    done

    echo "[$COUNT/$TOTAL] Starting $WCS_ID ..."
    python "$SCRIPT" "$PDF" "$PROMPT" --outdir "$OUTDIR" "${EXTRA_ARGS[@]}" &
    RUNNING=$((RUNNING + 1))
done

echo "Waiting for remaining jobs to finish..."
wait

echo
echo "Done. Results in $OUTDIR"
