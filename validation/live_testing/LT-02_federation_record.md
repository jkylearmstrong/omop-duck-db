# LT-02 record: vocabulary stamping and the pooling stop (template)

Copy, fill in after a federated run, and keep in the repository only what the rules in [README.md](README.md) allow.

| Field | Value |
|---|---|
| Run label | |
| Date | |
| Package version and git commit (pooling side) | |
| Number of sites that sent a bundle | |
| Every bundle built by the package (yes/no) | |

## First pooling attempt

| Question | Answer |
|---|---|
| Did `check_pooling_compatibility()` stop the pooling (yes/no) | |
| Field(s) that differed (for example `vocabulary_version`, an option name) | |
| Number of sites with an unrecorded or "Unknown" vocabulary version | |
| Number of sites whose options differed from the others | |
| Was `allow_mixed` or an equivalent override used (yes/no, and why) | |

## Round trip to fix it

Describe what was changed and by whom (by role, not by site), how many exchanges it took, and the outcome of the final pooling
attempt. No site names.

## Scoring

Outcome: as predicted / surprise / not run. Prediction: at least one site's first bundle stops the pooling. Surprise: every site
pools cleanly on the first try.
