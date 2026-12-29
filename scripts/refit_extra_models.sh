#!/bin/bash
# Fits the three models that scripts/refit_models.sh leaves out (LightGBM, CatBoost and GRU-D) on the same frozen study frame and the same discharge-time
# features as its stage "main", judges them on the held-out stays and saves them. Nothing is registered or promoted. OUT holds weights and row-level scores
# fitted on patient data: keep it private.
#
# Set these, then run  bash scripts/refit_extra_models.sh
#   RUN, RUN_JSON, ENCOUNTER, PROCEDURES, FINGERPRINT   as in scripts/refit_models.sh
#   DAILY_VALUES  the folder written by scripts/extract_daily_values.py from the same stays, with the same cutoff
#   OUT           a new private folder            LABEL   the run's short name; it starts the id of every saved model and must be new in the registry
#   CUTOFF, CHAMPION_AUROC                        as in scripts/refit_models.sh
# A second step registers them for research:  python -m omop_etl.cli registry register-run --registry <registry> --dir $OUT/models --expect 3 --by <name>
# Status: $OUT/status.txt; one log per stage beside it.
for v in RUN RUN_JSON ENCOUNTER PROCEDURES DAILY_VALUES FINGERPRINT OUT LABEL; do
  [ -n "${!v}" ] || { echo "set $v (see the top of this file)" >&2; exit 2; }
done
[ -e "$OUT/status.txt" ] && { echo "$OUT already holds a run; use a new folder" >&2; exit 2; }
mkdir -p "$OUT" || exit 2
CUTOFF=${CUTOFF:-2021-08-01}; CHAMPION_AUROC=${CHAMPION_AUROC:-0.713}
S=$(cd "$(dirname "$0")" && pwd)
export PYTHONPATH=$(dirname "$S")/python
CHAMP=$RUN/champion/pre_$CUTOFF
JUDGE=(--private-dir "$RUN" --run-json "$RUN_JSON" --champion-bundle "$CHAMP" --benchmark "$RUN/benchmark/Study_benchmark_manifest.json" --cutoff "$CUTOFF"
  --expect-champion "$FINGERPRINT" --expect-champion-auroc "$CHAMPION_AUROC" --n-boot 1000 --no-attribution
  --extra-features "$ENCOUNTER" "$PROCEDURES" --exclude-features '^(mdc|drg)_' --seeds 42 43 44 45 46)  # billing codes are not known at discharge
stage() {  # name, limit in minutes, command
  local n=$1 m=$2 t=$SECONDS; shift 2
  echo "$n started" >> "$OUT/status.txt"
  timeout ${m}m "$@" > "$OUT/$n.log" 2>&1; local rc=$?
  echo "$n exit $rc, $((SECONDS - t)) s" >> "$OUT/status.txt"
}
stage verify 5 python -m omop_etl.cli registry verify-copy --bundle "$CHAMP" --expect "$FINGERPRINT"
grep -q "verify exit 0" "$OUT/status.txt" || { echo "stopped: champion copy not verified" >> "$OUT/status.txt"; exit 1; }
stage trees 40 python "$S/run_challenger.py" "${JUDGE[@]}" --archs lightgbm catboost --save-models "$OUT/models" --run-label "$LABEL" --save-prefix "$LABEL-trees" \
  --out-dir "$OUT/trees"
stage grud 90 python "$S/run_challenger.py" "${JUDGE[@]}" --device cuda --archs grud --daily-values "$DAILY_VALUES" --tune 8 --batch-size 512 \
  --save-models "$OUT/models" --run-label "$LABEL" --save-prefix "$LABEL-grud" --out-dir "$OUT/grud"
stage saved_models 5 python -m omop_etl.cli registry register-run --dir "$OUT/models" --expect 3 --check-only
echo "all stages done" >> "$OUT/status.txt"
