# Mutation testing results

Run on 2026-12-13 with `scripts/validation/mutation_test.py` (seed 20261213, up to 80 sampled mutants per target; each mutant
changes one operator or small constant in the listed functions and the target's tests are run against it). *Before* is the first
run; *after* is the run once tests were added for the gaps it found (`tests/test_model_ablation_reference.py`,
`tests/test_omcp_set_operations.py`, new cases in `tests/test_survival_validation.py` and `tests/test_propensity_reference.py`).

| Target | Module | Killed before | Killed after |
| --- | --- | --- | --- |
| metrics | `model_ablation.py` (metric helpers) | 27 of 78 (35%) | 77 of 78 (99%) |
| omcp | `omcp_server.py` (count checks) | 72 of 80 (90%) | 74 of 80 (92%) |
| survival | `survival.py` | 51 of 80 (64%) | 57 of 80 (71%) |
| propensity | `propensity.py` | 47 of 80 (59%) | 51 of 80 (64%) |

Mutation testing is a check on the tests, not on the results: a survivor is a change no test notices. Some survivors are
equivalent (the change cannot alter a result); the notes say which ones look like that. The others are open test gaps.

## Surviving mutants after the new tests

### metrics

The one left turns the empty-class guard `n1 == 0 or n0 == 0` into `and`; the rank formula then gives NaN on its own, so it is equivalent.

| Line | Function | Mutation | Result |
| --- | --- | --- | --- |
| 34 | `_auroc` | Or -> And | survived |

### omcp

Defensive paths: the fallback when the output columns cannot be matched to the select list (not reachable from the tests' queries), and a guard in `_count_misuse` that a second check also covers.

| Line | Function | Mutation | Result |
| --- | --- | --- | --- |
| 189 | `_peel` | 1 -> 2 | survived |
| 253 | `_count_misuse` | Or -> And | survived |
| 286 | `_count_columns` | Or -> And | survived |
| 286 | `_count_columns` | 0 -> 1 | survived |
| 451 | `read_only_query` | not x -> x | survived |
| 452 | `read_only_query` | 0 -> 1 | survived |

### survival

Mostly the result objects' display and lookup helpers (`SurvivalResult`, `CIFResult`, `plot_cif`), which no numeric result depends on. In `_fine_gray_fit`, `Div -> Mult` on the Newton step changes only how the iteration reaches the same root; the `Gt -> GtE` survivors in `_aalen_johansen_se` and `_fine_gray_fit` change a branch only where a risk set or index is exactly zero, which the reference data do not reach.

| Line | Function | Mutation | Result |
| --- | --- | --- | --- |
| 23 | `SurvivalResult` | False -> True | survived |
| 49 | `SurvivalResult` | LtE -> Lt | survived |
| 82 | `SurvivalResult` | False -> True | survived |
| 94 | `SurvivalResult` | 5 -> 6 | survived |
| 100 | `SurvivalResult` | In -> NotIn | survived |
| 112 | `SurvivalResult` | 0 -> 1 | survived |
| 114 | `SurvivalResult` | 2 -> 3 | survived |
| 218 | `estimate_km_survival` | 0 -> 1 | survived |
| 267 | `estimate_km_survival` | 0 -> 1 | survived |
| 317 | `estimate_km_survival` | 0 -> 1 | survived |
| 400 | `estimate_km_survival` | 1 -> 2 | survived |
| 440 | `CIFResult` | 0 -> 1 | survived |
| 462 | `CIFResult` | In -> NotIn | survived |
| 472 | `CIFResult` | False -> True | survived |
| 500 | `_aalen_johansen_se` | Gt -> GtE | survived |
| 515 | `_aalen_johansen_se` | Gt -> GtE | survived |
| 616 | `estimate_cif` | Gt -> GtE | survived |
| 705 | `_fine_gray_fit` | Or -> And | survived |
| 715 | `_fine_gray_fit` | Gt -> GtE | survived |
| 735 | `_fine_gray_fit` | Div -> Mult | survived |
| 788 | `fine_gray_estimator` | And -> Or | survived |
| 894 | `plot_cif` | In -> NotIn | survived |
| 913 | `plot_cif` | 0 -> 1 | survived |

### propensity

Most are in `_fit_logistic_irls`: with no penalty the ridge terms are zero, so changing them changes nothing, and the starting value and tolerance change only the path to the same fit. The rest are the balance table's rounding digits and the guards for empty or constant inputs.

| Line | Function | Mutation | Result |
| --- | --- | --- | --- |
| 44 | `_fit_logistic_irls` | Sub -> Add | survived |
| 47 | `_fit_logistic_irls` | 0 -> 1 | survived |
| 53 | `_fit_logistic_irls` | Sub -> Add | survived |
| 56 | `_fit_logistic_irls` | Sub -> Add | survived |
| 57 | `_fit_logistic_irls` | Add -> Sub | survived |
| 66 | `_fit_logistic_irls` | Lt -> LtE | survived |
| 200 | `generate_propensity_weights` | 0 -> 1 | survived |
| 246 | `generate_propensity_weights` | 2 -> 3 | survived |
| 260 | `generate_propensity_weights` | Lt -> LtE | survived |
| 260 | `generate_propensity_weights` | Gt -> GtE | survived |
| 260 | `generate_propensity_weights` | 1 -> 2 | survived |
| 263 | `generate_propensity_weights` | 2 -> 3 | survived |
| 267 | `generate_propensity_weights` | Gt -> GtE | survived |
| 315 | `generate_propensity_weights` | 4 -> 5 | survived |
| 317 | `generate_propensity_weights` | 4 -> 5 | survived |
| 319 | `generate_propensity_weights` | 4 -> 5 | survived |
| 321 | `generate_propensity_weights` | 4 -> 5 | survived |
| 322 | `generate_propensity_weights` | 4 -> 5 | survived |
| 372 | `weight_diagnostics` | Gt -> GtE | survived |
| 375 | `weight_diagnostics` | 2 -> 3 | survived |
| 378 | `weight_diagnostics` | Gt -> GtE | survived |
| 379 | `weight_diagnostics` | 0 -> 1 | survived |
| 428 | `match_nearest_neighbor` | 0 -> 1 | survived |
| 431 | `match_nearest_neighbor` | Sub -> Add | survived |
| 433 | `match_nearest_neighbor` | Gt -> GtE | survived |
| 434 | `match_nearest_neighbor` | Gt -> GtE | survived |
| 446 | `match_nearest_neighbor` | LtE -> Lt | survived |
| 448 | `match_nearest_neighbor` | 1 -> 2 | survived |
| 472 | `match_nearest_neighbor` | 0 -> 1 | survived |
