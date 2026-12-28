#!/bin/bash
# Stay reader, on the DGX Spark: speed test, three seeds, choice of the saved points, freeze, and gate 1. Stops by itself when a rule fixed before the
# run says so. Held-out stays are not used. Start it detached; after an interruption the same command goes on where it ended.
#   WORK    private folder with the output of build_texts.py (reader/) and compare.py (reader/truth/comparators.parquet)
#   CODE    this commit's worktree         MODEL   folder of the base model
#   IMAGE   built from the Dockerfile here  STUDY   image with omop_etl's requirements (it runs gate1.py)
#   LIMIT_H hours that the speed test may project for everything up to gate 1 (default 72)
# Each step mounts only what it needs, without network: training sees the Fit group, scoring sees texts without outcomes, gate1.py sees outcomes and scores.
for v in WORK CODE MODEL IMAGE STUDY; do [ -n "${!v}" ] || { echo "set $v (see the top of this file)" >&2; exit 2; }; done
LIMIT_H=${LIMIT_H:-72}
R=$WORK/reader; L=$WORK/logs; S=$WORK/status.txt; H=/code/scripts/validation/stay_reader
mkdir -p "$L" "$WORK/adapters" "$WORK/scores" "$WORK/share" "$WORK/smoke"
exec 9> "$WORK/lock"; flock -n 9 || { echo "already running" >&2; exit 2; }
say() { echo "$(date -u +%FT%TZ) $*" >> "$S"; }
end() { say "$1"; exit "$2"; }
step() {  # name, command: a second try if it breaks; exit codes 2 (time limit) and 3 (a rule) are final
  local n=$1 try rc t; shift
  for try in 1 2; do
    t=$SECONDS; "$@" >> "$L/$n.log" 2>&1; rc=$?
    say "$n exit $rc, $(( (SECONDS - t) / 60 )) minutes"
    case $rc in 0) return 0 ;; 2) end "STOPPED: $n reached its time limit" 2 ;; 3) end "STOPPED: $n, a rule fixed before the run" 3 ;; esac
  done
  end "STOPPED: $n failed twice" 1
}
box="docker run --rm --name stay-reader --network none -e HF_HUB_OFFLINE=1 -e TOKENIZERS_PARALLELISM=false"
gpu="$box --gpus all --ipc=host -v $CODE:/code:ro -v $MODEL:/model:ro"
train() { $gpu -v "$R/fit:/fit:ro" -v "$1:/out" "$IMAGE" $H/train.py --model /model --fit /fit --out /out "${@:2}"; }
score() { $gpu -v "$R/texts:/texts:ro" -v "$WORK/adapters:/adapters:ro" -v "$WORK/scores:/scores" "$IMAGE" $H/score.py --model /model --texts /texts --out /scores "$@"; }
gate() { $box --entrypoint python -v "$CODE:/code:ro" -v "$MODEL:/model:ro" -v "$WORK/adapters:/adapters:ro" -v "$R/truth:/truth:ro" -v "$WORK/scores:/scores" -v "$WORK/share:/share" \
  "$STUDY" $H/gate1.py "$1" --truth /truth --scores /scores "${@:2}"; }

[ -e "$R/truth/comparators.parquet" ] || end "STOPPED: comparators.parquet is missing, run compare.py first" 1
[ -e "$WORK/scores/judged.json" ] && end "gate 1 was judged before; nothing to do" 0
say "started"
if [ ! -e "$WORK/projected" ]; then
  step smoke_train train "$WORK/smoke" --seed 42 --smoke 300
  step smoke_score score --set tune --first 400
  # stays to score: 4 points and the untrained model on 4,000 of Tune, the rest of Tune and all of Check once per seed
  tune=$(wc -l < "$R/texts/tune.jsonl"); check=$(wc -l < "$R/texts/check.jsonl")
  hours=$(awk -v t="$tune" -v c="$check" '/^SMOKE/ {for (i = 1; i < NF; i++) if ($i == "seeds") a = $(i + 1)} /minutes per 1,000 stays/ {for (i = 1; i < NF; i++) if ($(i + 1) == "minutes" && $(i + 2) == "per") b = $i}
    END {few = t < 4000 ? t : 4000; if (a == "" || b == "") print "unknown"; else printf "%.1f", a + b * (12 * few + few + 3 * (t - few) + 3 * c) / 60000}' "$L/smoke_train.log" "$L/smoke_score.log")
  say "projected up to gate 1: $hours hours"
  awk -v h="$hours" -v m="$LIMIT_H" 'BEGIN {exit !(h != "unknown" && h + 0 <= m + 0)}' || end "STOPPED: more than $LIMIT_H hours, or unknown" 3
  echo "$hours" > "$WORK/projected"
fi
for s in 42 43 44; do
  step "train_$s" train "$WORK/adapters" --seed $s
  for k in 1 2 3 4; do step "tune_${s}_$k" score --adapters /adapters --set tune --seed $s --point $k --first 4000; done
  step "pick_$s" gate pick --seed $s
  k=$(sed -n 's/.*use point \([1-4]\)$/\1/p' "$L/pick_$s.log" | tail -1)
  step "tune_${s}_all" score --adapters /adapters --set tune --seed $s --point "$k"
  [ $s = 42 ] && step first gate first
done
step untrained score --set tune --first 4000
[ -e "$WORK/scores/frozen.json" ] || step freeze gate freeze --model /model --adapters /adapters
for s in 42 43 44; do step "check_$s" score --adapters /adapters --set check --seed $s --frozen /scores/frozen.json; done
step judge gate judge --out /share/stay_reader_gate1.md
end "finished: share/stay_reader_gate1.md" 0
