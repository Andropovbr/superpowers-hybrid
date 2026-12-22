# Superpowers Hybrid Roadmap

Approved backlog. P0: operational safety; P1: high; P2: important; P3: future. No fixed deadlines.

## Foundation & Reliability

| ID | Issue | Priority | Dependencies |
|---|---|---|---|
| SH-01 | [#2: Isolate stable installation from development worktrees](https://github.com/Andropovbr/superpowers-hybrid/issues/2) | P0 | None |
| SH-02 | [#3: Audit worker isolation and credential handling](https://github.com/Andropovbr/superpowers-hybrid/issues/3) | P0 | None |
| SH-03 | [#4: Consolidate four-harness validation matrix](https://github.com/Andropovbr/superpowers-hybrid/issues/4) | P1 | #2 |
| SH-04 | [#5: Validate quota detection across providers](https://github.com/Andropovbr/superpowers-hybrid/issues/5) | P1 | None |
| SH-05 | [#6: Add configurable automatic activation](https://github.com/Andropovbr/superpowers-hybrid/issues/6) | P1 | None |
| SH-06 | [#7: Validate session recovery and review schedules](https://github.com/Andropovbr/superpowers-hybrid/issues/7) | P1 | #4 |
| SH-07 | [#8: Support manual worker dispatch](https://github.com/Andropovbr/superpowers-hybrid/issues/8) | P2 | #7 |
| SH-08 | [#9: Fix CLI and cross-platform maintenance issues](https://github.com/Andropovbr/superpowers-hybrid/issues/9) | P2 | None |
| SH-09 | [#10: Investigate controller quota exhaustion and recovery](https://github.com/Andropovbr/superpowers-hybrid/issues/10) | P2 | #5 |
| SH-10 | [#11: Evaluate desktop and native Windows compatibility](https://github.com/Andropovbr/superpowers-hybrid/issues/11) | P3 | #4 |

## Efficiency & Observability

| ID | Issue | Priority | Dependencies |
|---|---|---|---|
| SH-11 | [#12: Audit token consumption and context overhead](https://github.com/Andropovbr/superpowers-hybrid/issues/12) | P1 | None |
| SH-12 | [#13: Normalize usage metrics across harnesses](https://github.com/Andropovbr/superpowers-hybrid/issues/13) | P1 | None |
| SH-13 | [#14: Implement local Usage Report](https://github.com/Andropovbr/superpowers-hybrid/issues/14) | P1 | #13 |
| SH-14 | [#15: Investigate zero-inference quota interfaces](https://github.com/Andropovbr/superpowers-hybrid/issues/15) | P1 | None |
| SH-15 | [#16: Implement unified Quota Monitor](https://github.com/Andropovbr/superpowers-hybrid/issues/16) | P1 | #15 |
| SH-16 | [#17: Optimize measured execution overhead](https://github.com/Andropovbr/superpowers-hybrid/issues/17) | P2 | #12 |
| SH-17 | [#18: Evaluate lightweight workflow profiles and Caveman](https://github.com/Andropovbr/superpowers-hybrid/issues/18) | P2 | #12 |
| SH-18 | [#19: Benchmark native vs Superpowers vs Hybrid efficiency](https://github.com/Andropovbr/superpowers-hybrid/issues/19) | P2 | #13, #14 |

## Model Advisor MVP

| ID | Issue | Priority | Dependencies |
|---|---|---|---|
| SH-19 | [#20: Normalize model identity, provider and harness capabilities](https://github.com/Andropovbr/superpowers-hybrid/issues/20) | P1 | None |
| SH-20 | [#21: Define task taxonomy and benchmark sources](https://github.com/Andropovbr/superpowers-hybrid/issues/21) | P1 | None |
| SH-21 | [#22: Implement research-based Model Advisor](https://github.com/Andropovbr/superpowers-hybrid/issues/22) | P1 | #20, #21 |
| SH-22 | [#23: Add Manual, Recommended and Assisted modes](https://github.com/Andropovbr/superpowers-hybrid/issues/23) | P1 | #22 |

## Benchmark Registry

| ID | Issue | Priority | Dependencies |
|---|---|---|---|
| SH-23 | [#24: Investigate benchmark APIs and redistribution licenses](https://github.com/Andropovbr/superpowers-hybrid/issues/24) | P1 | None |
| SH-24 | [#25: Implement versioned Benchmark Registry](https://github.com/Andropovbr/superpowers-hybrid/issues/25) | P2 | #20, #24 |
| SH-25 | [#26: Automate registry updates through GitHub Actions](https://github.com/Andropovbr/superpowers-hybrid/issues/26) | P2 | #25 |
| SH-26 | [#27: Implement local cache and offline operation](https://github.com/Andropovbr/superpowers-hybrid/issues/27) | P2 | #25 |

## Intelligent Resource Optimization

| ID | Issue | Priority | Dependencies |
|---|---|---|---|
| SH-27 | [#28: Integrate quota awareness into Model Advisor](https://github.com/Andropovbr/superpowers-hybrid/issues/28) | P1 | #16, #22 |
| SH-28 | [#29: Add recommendation profiles and fallback suggestions](https://github.com/Andropovbr/superpowers-hybrid/issues/29) | P2 | #28 |
| SH-29 | [#30: Record local model performance and review quality](https://github.com/Andropovbr/superpowers-hybrid/issues/30) | P2 | #14 |
| SH-30 | [#31: Personalize recommendations using local history](https://github.com/Andropovbr/superpowers-hybrid/issues/31) | P3 | #30 |

## Public Distribution

| ID | Issue | Priority | Dependencies |
|---|---|---|---|
| SH-31 | [#32: Define project license and upstream compatibility](https://github.com/Andropovbr/superpowers-hybrid/issues/32) | P1 | None |
| SH-32 | [#33: Improve onboarding and clean-install validation](https://github.com/Andropovbr/superpowers-hybrid/issues/33) | P1 | #4 |
| SH-33 | [#34: Automate versioned release packaging](https://github.com/Andropovbr/superpowers-hybrid/issues/34) | P2 | #32 |
| SH-34 | [#35: Validate Agensi terms and packaging requirements](https://github.com/Andropovbr/superpowers-hybrid/issues/35) | P2 | #32 |
| SH-35 | [#36: Publish public beta](https://github.com/Andropovbr/superpowers-hybrid/issues/36) | P2 | #3, #33, #34, #35 |
| SH-36 | [#37: Evaluate commercialization opportunities](https://github.com/Andropovbr/superpowers-hybrid/issues/37) | P3 | #36 |

## Execution order

Start with SH-01, SH-11, SH-02, SH-12, SH-13, SH-14 and SH-15. Public beta need not wait for Model Advisor.
