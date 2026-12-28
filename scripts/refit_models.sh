#!/bin/bash
# Fits every readmission model of the package that has a settled recipe, on one frozen study frame, one stage after another: the discharge-time
# models, ChronoSite-Net, the study's own four models, the networks on the study's features, and the two federated models. A stage that fails does
# not stop the others. Nothing is registered or promoted. OUT holds weights and row-level scores fitted on patient data: keep it private.
#
# Needs a study run saved with --save-benchmark --export-champion --holdout-cutoff (see scripts/reproduce_study.py) and, from the same stays, the
# outputs of extract_encounter_fields.py, extract_procedure_groups.py, extract_intra_stay.py and extract_history.py. A GPU is strongly advised:
# about 3 hours on a DGX Spark for 225,000 stays. Set these, then run  bash scripts/refit_models.sh
#   RUN        the run's private folder             RUN_JSON  its Study_run.json
#   ENCOUNTER, PROCEDURES, TOKENS, HISTORY          the four extraction folders
#   FINGERPRINT  written by: python -m omop_etl.cli registry fingerprint --bundle $RUN/champion/pre_$CUTOFF --out <file>
#   OUT        a new private folder             LABEL     the run's short name, such as C540: it starts the id of every saved model
#   CUTOFF     first held-out admission date        CHAMPION_AUROC, CHALLENGER_AUROC  what your champion and the xgb_ef_discharge bundle score on
#   the held-out stays (the defaults are the study's; the run stops, or that stage fails, when they differ)
# Every judged model (28) is saved in $OUT/models; a second step registers them all for research:
#   python -m omop_etl.cli registry register-run --registry <registry> --dir $OUT/models --expect 28 --by <name>
# Status: $OUT/status.txt; one log per stage beside it.
for v in RUN RUN_JSON ENCOUNTER PROCEDURES TOKENS HISTORY FINGERPRINT OUT LABEL; do
  [ -n "${!v}" ] || { echo "set $v (see the top of this file)" >&2; exit 2; }
done
[ -e "$OUT/status.txt" ] && { echo "$OUT already holds a run; use a new folder" >&2; exit 2; }
mkdir -p "$OUT" || exit 2
CUTOFF=${CUTOFF:-2021-08-01}; CHAMPION_AUROC=${CHAMPION_AUROC:-0.713}; CHALLENGER_AUROC=${CHALLENGER_AUROC:-0.723}
S=$(cd "$(dirname "$0")" && pwd)
export PYTHONPATH=$(dirname "$S")/python
O=$OUT
FRAME="--private-dir $RUN --run-json $RUN_JSON"
CHAMP=$RUN/champion/pre_$CUTOFF
BENCH="--benchmark $RUN/benchmark/Study_benchmark_manifest.json"
BASE="$FRAME --champion-bundle $CHAMP $BENCH --cutoff $CUTOFF"
JUDGE="$BASE --expect-champion $FINGERPRINT --expect-champion-auroc $CHAMPION_AUROC --n-boot 1000 --no-attribution"
EXTRA="--extra-features $ENCOUNTER $PROCEDURES"
NODRG="--exclude-features ^(mdc|drg)_"  # billing codes, not known at discharge
TOK="--tokens $TOKENS"
HIST="--history $HISTORY"
SEEDS="42 43 44 45 46"
SAVE="--save-models $O/models --run-label $LABEL --save-prefix $LABEL"
stage() {  # name, limit in minutes, command
  local n=$1 m=$2 t=$SECONDS; shift 2
  echo "$n started" >> $O/status.txt
  timeout ${m}m "$@" > $O/$n.log 2>&1; local rc=$?
  echo "$n exit $rc, $((SECONDS - t)) s" >> $O/status.txt
}
set -f  # the pattern in NODRG is not a file name
stage verify 5 python -m omop_etl.cli registry verify-copy --bundle $CHAMP --expect $FINGERPRINT
grep -q "verify exit 0" $O/status.txt || { echo "stopped: champion copy not verified" >> $O/status.txt; exit 1; }

# 1. The discharge-time models (450 features), also with each site left out
stage main 75 python $S/run_challenger.py $JUDGE $EXTRA $TOK $NODRG --device cuda --archs xgboost tabm seq --mean-of xgboost tabm seq \
  --tune 8 --batch-size 512 --seeds $SEEDS --loso --loso-seeds 42 43 44 $SAVE-main --out-dir $O/main
# 2. ChronoSite-Net
stage chronosite 40 python $S/run_challenger.py $JUDGE $EXTRA $TOK $NODRG --device cuda --archs chronosite chronosite_tokens \
  --batch-size 512 --seeds $SEEDS $SAVE-chronosite --out-dir $O/chronosite
# 3. Saved models: XGBoost, and the equal mean of XGBoost, TabM and the sequence network; each fitted before the cutoff (judged) and on all stays
stage export_xgb 30 python $S/export_challenger.py $BASE --expect-champion $FINGERPRINT $EXTRA $NODRG --tree-seeds $SEEDS --version 4 \
  --out-dir $O/xgb_ef_discharge
stage export_blend 45 python $S/export_full_blend.py $BASE $EXTRA $NODRG $TOK --batch-size 512 --tabm-tune $O/main/tabm_tune.json \
  --seq-tune $O/main/seq_tune.json --seeds $SEEDS --tree-seeds $SEEDS --device cuda --out-dir $O/blend
# 4. What the models change, how well the risks hold
stage decision 15 python $S/compare_decision_utility.py --scores-dir $O/main $FRAME $BENCH --champion-bundle $CHAMP \
  --challenger-bundle $O/xgb_ef_discharge/pre_$CUTOFF --blend-dir $O/blend $TOK $EXTRA $NODRG --n-boot 1000 --seed 0 --out-dir $O/decision
stage recalibration 15 python $S/recalibrate_left_out_sites.py --loso-dir $O/main $FRAME --models xgboost champion_config \
  --sizes 50 100 200 500 1000 2000 --local-days 180 --gap-days 45 --n-draws 1000 --seed 0 --out-dir $O/recalibration
B="--bundle champion=$CHAMP --bundle challenger=$O/xgb_ef_discharge/pre_$CUTOFF"
stage coverage 15 python $S/check_conformal_coverage.py $FRAME --cutoff $CUTOFF $B $EXTRA --expect-auroc $CHAMPION_AUROC --loso-dir $O/main \
  --models xgboost champion_config --sizes 50 100 200 500 1000 2000 --local-days 180 --gap-days 45 --n-draws 1000 --seed 0 --out-dir $O/coverage
stage outage 15 python $S/simulate_feature_outage.py $FRAME --cutoff $CUTOFF $B $EXTRA --expect-auroc $CHAMPION_AUROC $CHALLENGER_AUROC --outage albumin=^lab_albumin \
  --outage specialty=^spec_ --outage "albumin_and_specialty=^(lab_albumin|spec_)" --outage all_labs=^lab_ --n-boot 500 --seed 0 --out-dir $O/outage
# 5. The manuscript's own four models on the same hold-out, for comparison
stage study 30 python $S/run_challenger.py $JUDGE --archs study_lr study_rf study_hgb study_xgb --seeds 42 $SAVE-study --out-dir $O/study
# 6. The networks on the study's 96 features
stage tabular96 40 python $S/run_challenger.py $JUDGE --device cuda --archs tabm mlp resnet --tune 12 --seeds $SEEDS --epochs 40 --batch-size 512 \
  --blend $SAVE-tabular96 --out-dir $O/tabular96
stage sequence96 130 python $S/run_challenger.py $JUDGE --device cuda --archs seq ft fused sard $TOK $HIST --tune 8 --seeds $SEEDS --epochs 40 \
  --batch-size 512 --blend $SAVE-sequence96 --out-dir $O/sequence96
# 7. The federated models on the study's features, and the same comparison for them
stage federated 20 python $S/fit_federated.py $FRAME --cutoff $CUTOFF --run-label $LABEL --full --out-dir $O/federated
stage federated_judged 15 python $S/run_challenger.py $JUDGE --archs --external federated_lr=$O/federated/federated_lr \
  --external fedprox=$O/federated/fedprox $SAVE-federated --out-dir $O/federated_judged
# 8. Every model above was saved and loads (nothing is registered)
stage saved_models 15 python -m omop_etl.cli registry register-run --dir $O/models --expect 28 --check-only
echo "all stages done" >> $O/status.txt
