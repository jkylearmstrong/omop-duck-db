# Survival simulation results

Produced by `scripts/validation/simulate_survival.py`; see its docstring for the data-generating models.

Seed 20261213, 1000 replicates of n = 200, alpha = 0.05, 20 s. Nominal coverage 0.95. fg_null coverage = 1 - type I error.

| scenario   |   truth |   reps |   n |   mean_estimate |    bias |   empirical_sd |   mean_se |   coverage |   mc_se_coverage |
|:-----------|--------:|-------:|----:|----------------:|--------:|---------------:|----------:|-----------:|-----------------:|
| km         |  0.6065 |   1000 | 200 |          0.6063 | -0.0002 |         0.0357 |    0.0362 |     0.9570 |           0.0064 |
| cif        |  0.2361 |   1000 | 200 |          0.2344 | -0.0017 |         0.0298 |    0.0312 |     0.9610 |           0.0061 |
| fg_null    |  0.0000 |   1000 | 200 |         -0.0121 | -0.0121 |         0.3160 |    0.3155 |     0.9610 |           0.0061 |
| fg_effect  |  0.5000 |   1000 | 200 |          0.4972 | -0.0028 |         0.2879 |    0.2856 |     0.9550 |           0.0066 |
