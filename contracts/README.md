# Due Quint Contracts

Behavioral contracts checked by [pytest-quint-connect](https://pytest-quint-connect.readthedocs.io/en/latest/)
against Due's real Django/PostgreSQL coordination runtime.

Each contract is sized to be reviewed genuinely by a human in **one sitting** (one focused state
machine, 3–5 paired Disaster Stories and Fire-Alarm Tests). Reviewer vocabulary is maintained in
[GLOSSARY.md](GLOSSARY.md).

## Contracts

| Contract | Modelled code | What it guards |
| --- | --- | --- |
| [claim_and_settlement](claim_and_settlement/README.md) | `package/src/due/django/runtime/coordination.py` | Single-row claim, queue delivery, crash-recovery lease, stale-worker fencing, supersession, and zero-budget queue-loss recovery |

## Run locally

```bash
uv sync --locked --group contracts
DUE_DATABASE_URL=postgresql://due:due@127.0.0.1:55439/due \
  uv run --no-sync pytest -c contracts/quint.ini contracts --quint-require-complete
```

## Latest verified contract summary

<!-- pytest-quint-connect:start -->
<!-- pytest-quint-connect:contracts claim-and-settlement -->
<!-- pytest-quint-connect:evidence 440db1af920e73ba renderer 1.4.1 -->
<a href="https://github.com/gigaverse-app/pytest-quint-connect" title="Mutants are planted fake bugs: deliberately broken copies of the code, used only during this test run. Each must make some history diverge, proving the tests are meaningful: they would notice that kind of bug"><img alt="Quint contracts: 1 contract passed · 36 histories · 4/4 mutants caught" src="https://img.shields.io/badge/Quint_contracts-1_contract_passed_%C2%B7_36_histories_%C2%B7_4%2F4_mutants_caught-brightgreen"></a>

<details>
<summary>✅ 1 contract · 41/41 cases · 4/4 mutants caught · 36 histories</summary>

| | <img width="2000" height="1" align="right" alt="">Contract | Cases passed | [Mutants caught](https://github.com/gigaverse-app/pytest-quint-connect/blob/v1.4.1/docs/why.md#proof-that-the-tests-can-fail "Mutants are planted fake bugs: deliberately broken copies of the code, used only during this test run. Each must make some history diverge, proving the tests are meaningful: they would notice that kind of bug") |
| :-: | :-- | --: | --: |
| ✅ | `claim-and-settlement` `claim_and_settlement/test_claim_and_settlement_contract.py::test_claim_and_settlement`<br><sub>36 histories (4 witnesses, 32 samples, seed 17) · every action covered · Quint 0.33.1</sub> | 41/41 | 4/4 |

</details>

<details>
<summary>🧪 4 mutants (planted fake bugs), all caught</summary>

| Contract | [Mutant](https://github.com/gigaverse-app/pytest-quint-connect/blob/v1.4.1/docs/why.md#proof-that-the-tests-can-fail "Mutants are planted fake bugs: deliberately broken copies of the code, used only during this test run. Each must make some history diverge, proving the tests are meaningful: they would notice that kind of bug") | <img width="2000" height="1" align="right" alt="">What it breaks | Caught by | At |
| :-- | :-- | :-- | :-- | :-- |
| `claim-and-settlement` | `drop-fencing-token` | WorkClaim._authority() omits fencing_token so a zombie worker hijacks its successor's claim and runs finalize() | `witness-staleWorkerBlockedAfterReapTest`<br><sub>samples: 1/32 diverge</sub> | state 5, after `complete(worker='w1')` |
| `claim-and-settlement` | `supersede-skips-revision-bump` | supersede_work() resets the row to READY without incrementing desired_revision | `witness-supersedeFencesInFlightTest`<br><sub>samples: 32/32 diverge</sub> | state 2, after `supersede()` |
| `claim-and-settlement` | `reject-expired-unreaped` | WorkClaim.locked_work() rejects an expired claim even before the reaper revokes it (drifting from crash-recovery lease rule 2A) | `witness-expiredButUnreapedStillWinsTest`<br><sub>samples: 8/32 diverge</sub> | state 3, after `complete(worker='w1')` |
| `claim-and-settlement` | `charge-queued-expiry` | reaping an expired QUEUED delivery spends retry budget (increments rearm_count) instead of recovering transport loss for free | `witness-lostDeliveryCostsZeroBudgetTest`<br><sub>samples: 4/32 diverge</sub> | state 3, after `reapExpired()` |

</details>

<details open>
<summary>What <code>claim-and-settlement</code> says</summary>

**Actions**, and the code each one drives:

- `init`: create a fresh PrimitiveOwner and PrimitiveWork row in PostgreSQL at logical clock 0
- `claim`: claim_work(PrimitiveWork, work_id, lease_duration=30s) for worker w1 or w2
- `dispatch`: dispatch_due_work(PrimitiveWork, publish=..., lease_duration=30s) reserving QUEUED
- `acceptDelivery`: accept_delivery(PrimitiveWork, work_id, token, lease_duration=30s) for worker w1 or w2
- `advanceClock`: advance the deterministic database test clock by +60s (past the 30s lease)
- `reapExpired`: reap_expired_work(PrimitiveWork, max_rearms=2, retry_delay=0s)
- `renew`: renew_work(claim, lease_duration=30s) using worker w1 or w2's captured WorkClaim
- `complete`: complete_work(claim, finalize=...) writing the finalizer count to PrimitiveOwner in PostgreSQL
- `supersede`: supersede_work(PrimitiveWork, work_id, reset_budget=True)
- `inspect`: read PrimitiveWork and PrimitiveOwner from PostgreSQL without mutating either row

**Invariant** `safeCoordination`, checked while sampling histories.

**Witnesses**, scenarios replayed exactly as written: `staleWorkerBlockedAfterReapTest`, `supersedeFencesInFlightTest`, `expiredButUnreapedStillWinsTest`, `lostDeliveryCostsZeroBudgetTest`.

**Bounds**: seed `17` · max_samples `300` · max_steps `12` · n_traces `32`.

**Witness `staleWorkerBlockedAfterReapTest`, step by step**: the observation the model starts from, then what it expects each action to change.

| State | Action | Model expects |
| --: | :-- | :-- |
| `0` | `init()` | `{ claimGeneration: 0, desiredRevision: 1, finalizerRuns: 0, lastOutcome: "noop", rearmCount: 0, workStatus: "ready" }` |
| `1` | `claim(worker='w1')` | `claimGeneration: 0 → 1`<br>`lastOutcome: "noop" → "accepted"`<br>`workStatus: "ready" → "claimed"` |
| `2` | `advanceClock()` | `lastOutcome: "accepted" → "noop"` |
| `3` | `reapExpired()` | `lastOutcome: "noop" → "accepted"`<br>`rearmCount: 0 → 1`<br>`workStatus: "claimed" → "retryable"` |
| `4` | `claim(worker='w2')` | `claimGeneration: 1 → 2`<br>`workStatus: "retryable" → "claimed"` |
| `5` | `complete(worker='w1')` | `lastOutcome: "accepted" → "rejected"` |
| `6` | `complete(worker='w2')` | `finalizerRuns: 0 → 1`<br>`lastOutcome: "rejected" → "accepted"`<br>`workStatus: "claimed" → "succeeded"` |
| `7` | `inspect()` | unchanged |

</details>

<sub>Generated by [pytest-quint-connect](https://github.com/gigaverse-app/pytest-quint-connect) from contract receipts; [what a passing run proves](https://github.com/gigaverse-app/pytest-quint-connect/blob/v1.4.1/docs/limits.md).</sub>
<!-- pytest-quint-connect:end -->
