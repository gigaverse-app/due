---
title: Performance engineering
description: How Due cut coordination from 5 commits to 2, outpaced Procrastinate by 9.1-9.8x, and beat hand-tuned native bulk email 5/5 while keeping every pytest-obligation guarantee intact.
---

# From Safe to Fastest: How Due Outpaced Procrastinate and Hand-Tuned Bulk Code Without Giving Up a Single Guarantee

Most teams assume durable background execution comes with a permanent performance tax.

If you want transactional admission, fenced worker ownership, crash-ambiguity receipts, and automatic recovery, conventional wisdom says you accept extra round trips, extra locks, and extra latency—or else you hand-write bespoke SQL for every high-volume job and hope you did not miss a subtle crash edge case.

We refused that tradeoff. Across a focused series of releases from `django-due` **0.11** through **0.14.3**, we kept every safety invariant intact and drove Due's PostgreSQL coordination cost down until:

- On a matched two-stage durable workflow against **Procrastinate 3.10**, Due runs **9.1–9.8× faster** (`295.6–318.4 ms` vs `2,897.5 ms`) while passing the same 11-case real-process crash matrix.
- On Due's own bulk execution benchmark, single-worker throughput jumped **2.17×** (`87.8 → 190.1 jobs/s`), 8-worker throughput jumped **3.82×** (`188.3 → 720.1 jobs/s`), and Python CPU dropped **4.13×** (`537 → 130 µs/member`).
- Against Gigaverse's own **hand-tuned, task-specific native bulk email engine**—written solely for SES reminder campaigns with zero generic framework layer—`django-due==0.14.3` now wins **5 out of 5** production scenarios (**−7.8% to −33.9% wall time**), using **45.5% fewer SQL statements** (`6.0` vs `11.0`) and **66.7% fewer commits** (`1.0` vs `3.0`) per 50-recipient chunk, while providing stronger fencing, receipt durability, and generated crash proofs.

This article explains the techniques that made that possible, the benchmarks that proved it (including one optimization we reverted when wall time did not move), how [pytest-obligation](https://github.com/gigaverse-app/pytest-obligation) let us rewrite hot-path SQL without breaking production invariants, and why **AI agents paired with executable contracts** turned out to be remarkably effective at systems performance tuning.

!!! note "Measurement discipline"
    Every number below is tied to a specific revision, workload, and host setup. Benchmarks on local PostgreSQL with zero-delay provider stubs isolate coordination and persistence overhead—they do not erase external API latency or claim universal superiority across all architectures. See [Methodology and boundaries](#6-methodology-and-boundaries).

---

## 1. The Starting Point: Correct First, Expensive by Accident

Early Due prioritized clear, isolated state transitions. Every durability guarantee lived behind its own explicit transaction and ORM call:

1. **Claim the work row:** `BEGIN`, `SELECT ... FOR UPDATE`, `SELECT clock_timestamp()`, `UPDATE` state/lease/token, `COMMIT`.
2. **Renew lease before provider entry:** another `UPDATE` even when the worker had *just* claimed the row milliseconds earlier.
3. **Record an `UNKNOWN` external attempt:** `BEGIN`, lock work row, `SELECT clock_timestamp(), EXISTS(...)`, `INSERT INTO due_effectattempt`, `COMMIT`.
4. **Call the external provider** (with zero database locks held).
5. **Persist the provider receipt:** `BEGIN`, lock attempt row, `UPDATE due_effectattempt`, `COMMIT`.
6. **Settle work and clear attempt repair flags:** `BEGIN`, lock work row, `UPDATE` work row, `UPDATE` attempt row, `COMMIT`.

On `django-due==0.14.1`, a single completed inline bulk chunk cost **5 server commits, 4 explicit `BEGIN`/`COMMIT` transactions, 4 row locks, 2 standalone clock reads, 20 SQL lines in the statement-cost contract, 5,972 WAL bytes, and 537 µs/member of Python/Pydantic CPU**.

When we benchmarked Due (`0.14.2`, even *after* our first major speedup wave) against Gigaverse's existing hand-tuned native bulk email dispatcher on 50–200 recipient campaigns, Due still trailed by **+19.6% to +31.6%** in wall time.

That gap forced a sharper question: **how many of those round trips were required by crash-safety semantics, and how many were simply boundary friction?**

The answer was almost all friction. A non-repeatable external call only has **two** true durability boundaries:

1. **Pre-I/O:** durably claim ownership and record an `UNKNOWN` attempt *before* crossing the network so a mid-call crash never authorizes a blind retry.
2. **Post-I/O:** durably record the provider's receipt *and* settle the work row *after* the network call returns, while preserving the receipt if the worker lost its lease fence in flight.

Everything else was overhead waiting to be folded.

---

## 2. The Techniques: From 5 Commits / 20 SQL Lines to 2 Commits / 3 Statements

![Collapsing Due's PostgreSQL coordination waterfall from 5 commits and 20 SQL lines in 0.14.1 down to 2 commits and 3 SQL statements in 0.14.3 while keeping provider I/O unlocked and preserving fence-loss receipt durability](../documentation/assets/performance/sql-fusion-timeline.svg)

### 2.1 Let PostgreSQL Own the Clock (`STATEMENT_TIMESTAMP()` & `DatabaseTime`)

Early versions paid separate `SELECT clock_timestamp()` round trips before claims, renewals, continuations, and deadline wakeups. Across [PR #153](https://github.com/gigaverse-app/due/pull/153), [PR #157](https://github.com/gigaverse-app/due/pull/157), [PR #178](https://github.com/gigaverse-app/due/pull/178), and [PR #179](https://github.com/gigaverse-app/due/pull/179), we moved clock evaluation into PostgreSQL itself:

- Transition timestamps, lease renewals, continuation schedules, and deadline hints compute time inside the `UPDATE` statement (`statement_time` / `clock_timestamp()`).
- Eligibility predicates judge time windows directly in SQL (`DatabaseTime`) at the claim statement rather than fetching rows into Python to compare timestamps.
- Inside atomic CTEs that acquire a row lock before checking lease expiry, `clock_timestamp()` is sampled **strictly after** `SELECT ... FOR UPDATE` via `WITH locked AS MATERIALIZED (...), now_ts AS MATERIALIZED (SELECT clock_timestamp() AS ts)` so lock wait time can never extend an expired lease.

### 2.2 Inline Receipts and Self-Owned Work Tables

Initially, every bulk chunk lived in separate work and receipt tables, multiplying inserts, locks, and index writes. Two structural changes eliminated whole tables from the hot path:

- **Self-owned work rows** (`c2fcdc5`): business models like `EmailCampaignChunk` own their durable work columns directly—no separate work-table join or second row lock.
- **Inline attempt receipts** (`3e58bac`, [PR #128](https://github.com/gigaverse-app/due/pull/128), [PR #147](https://github.com/gigaverse-app/due/pull/147)): bulk provider receipts live inline in JSONB on `due_effectattempt`, updated with a single conditional autocommit CAS (`WHERE outcome = 'unknown' AND receipt = %s::jsonb`) that falls back cleanly to a locked merge if a concurrent webhook or diagnostics write mutated the row.
- **UUIDv7 attempt identities and sparse integer indexes** ([PR #133](https://github.com/gigaverse-app/due/pull/133), `d40ab86`): time-ordered UUIDv7 keys keep B-tree inserts sequential and exclude UUID work rows from integer attempt indexes.

### 2.3 Single-Statement Atomic SQL Templates and the Python CPU Diet ([PR #218](https://github.com/gigaverse-app/due/pull/218))

Once round trips shrank, profiling revealed a second bottleneck: **Django ORM query compilation and Pydantic deep-copying dominated single-worker CPU** (`537 µs/member`, or `118.1 ms` of Python time on a 9-chunk × 50-item run!).

PR #218 attacked both layers simultaneously:

- **Static cached SQL templates** (`ModelSqlMeta` + direct `hydrate_row`): `claim_work`, `accept_delivery`, `record_effect_attempt`, `observe_effect_outcome`, inline receipt updates, and single-row completion compile once into static SQL compatible with `psycopg3` prepared statements, while reusing Django's exact field converters and `from_db` semantics (and automatically routing custom model loaders or `pre_init`/`post_init` hooks back through the ORM).
- **Skip redundant fresh-claim lease renewal:** when a worker just acquired its claim in the same execution step, Due no longer issues an immediate `UPDATE` to renew a lease that is milliseconds old.
- **Eliminate Pydantic allocation churn:** cached `TypeAdapter` instances, pure-Python completion checks, `model_construct` for validated internal merges, and shallow scalar model cloning (`model.model_copy(deep=False)` when all fields are immutable scalars, never re-invoking `model_post_init`).

The result on `measure_execution.py`: Python CPU fell **4.13×** (`537 → 130 µs/member`), WAL fell **9.5%**, and 8-worker throughput jumped **3.82×** (`188.3 → 720.1 jobs/s`).

### 2.4 Opt-In `ClaimFusion` for Database-Only Stages ([PR #182](https://github.com/gigaverse-app/due/pull/182))

For database-only transitions (such as multi-stage checkout pipelines), claiming in TX 1 and transitioning in TX 2 exists so a process that crashes mid-transition still has its attempt counted against its retry budget.

`ClaimFusion.AUTO` exploits a simple deterministic invariant: **a rollback never moves `available_at`.** If a worker starts within a tight on-time window (`claim_fusion_window`, default 1s) of `available_at`, Due fuses claim + transition + release into **1 transaction and 1 work-row write**. If the process dies and rolls back, the recovery redelivery arrives *after* the window and automatically falls back to a committed, counted claim.

On the Widget Store 10-stage checkout benchmark against DBOS (same CI run, both arm orders):

| Metric (10-stage checkout journey) | Due before `#182` | Due with `ClaimFusion.AUTO` | Change | DBOS (same run) |
| --- | ---: | ---: | ---: | ---: |
| Work + product row updates | 231–232 | **172–176** | **−25%** | 110 |
| Application SQL calls | 1,792–1,799 | **1,556–1,597** | **−12%** | 3,755 |
| Statement WAL bytes | 87.5–88.0 KB | **58.8–60.7 KB** | **−32%** | 183.8 KB |
| `BEGIN` + `COMMIT` statements | 340–342 | **222–232** | **−33%** | ~1,580 |
| PostgreSQL container CPU (`Due ÷ DBOS`) | 0.94–0.96 | **0.89–0.92** | **~4–7% lower** | 1.00 |

### 2.5 Fused Phase A + Phase B for Bulk External Operations ([PR #221](https://github.com/gigaverse-app/due/pull/221) & [PR #223](https://github.com/gigaverse-app/due/pull/223))

The final leap—what pushed Due past hand-tuned native bulk code—collapsed the entire inline bulk external operation into **2 server commits and 3 SQL statements**:

- **Phase A (Pre-I/O — 1 TX, 1 commit, 2 statements):** Statement 1 claims/accepts the row and holds its row lock while checking the round budget (so an exhausted budget writes zero `EffectAttempt` rows). Statement 2 runs under a fresh `READ COMMITTED` snapshot—seeing any attempt committed by a prior lock holder—verifies `clock_timestamp() < lease_expires_at`, no blocking `EffectAttempt`, and empty `bulk_progress`, then inserts the initial `UNKNOWN` `EffectAttempt` with inline membership JSONB.
- **Provider I/O:** runs completely unlocked.
- **Phase B (Post-I/O — 1 autocommit CTE, 1 round trip, 1 commit):**

```sql
WITH locked_work AS (
    SELECT id FROM <work_table>
    WHERE id = %s AND state = 'claimed' AND ownership_token = %s
    FOR UPDATE
),
locked_attempt AS (
    SELECT id FROM due_effectattempt
    WHERE id = %s AND outcome = 'unknown' AND receipt = %s::jsonb
    FOR UPDATE
),
settled AS (
    UPDATE <work_table>
    SET state = 'succeeded', bulk_progress = %s::jsonb, ...
    WHERE id IN (SELECT id FROM locked_work)
      AND EXISTS (SELECT 1 FROM locked_attempt)
    RETURNING id
),
recorded AS (
    UPDATE due_effectattempt
    SET outcome = 'applied',
        receipt = %s::jsonb,
        repair_pending = NOT EXISTS (SELECT 1 FROM settled),
        receipt_pending = NOT EXISTS (SELECT 1 FROM settled)
    WHERE id IN (SELECT id FROM locked_attempt)
    RETURNING id, repair_pending
)
SELECT
    (SELECT count(*) FROM settled) AS settled_count,
    (SELECT count(*) FROM recorded) AS recorded_count
```

Look closely at what that single CTE guarantees:

1. **Strict `work → attempt` lock order:** `locked_work` locks the work row before `locked_attempt` locks `due_effectattempt`, eliminating deadlocks with concurrent recovery or settlement.
2. **Fence loss in flight is crash-safe:** if another worker reclaimed the row while the provider call was in flight, `locked_work` and `settled` are empty—so the work row is untouched—yet `recorded` *still commits* `outcome = 'applied'` with `repair_pending = true` and `receipt_pending = true`. Recovery settles the work locally from the receipt without ever calling the provider again.
3. **`BEFORE UPDATE` triggers returning `NULL` are crash-safe:** even if a database trigger suppresses `settled` after `locked_work` matched, `NOT EXISTS (SELECT 1 FROM settled)` still leaves `repair_pending = true` so the receipt is never lost.
4. **Concurrent webhook mutation falls back cleanly:** if `receipt = old_receipt_json` misses, both `settled` and `recorded` write zero rows and Due falls back to its locked merge path.

**PR #223 (`django-due==0.14.3`) unlocked Phase B for real production applications.** In `#221`, any capability with custom `progress_updates` or custom receipt validation had to opt out of Phase B so user code would never run before the receipt was durable or read stale fields. In `#223`, capabilities can explicitly declare:

- `pure_evidence_validation = True` (validation inspects only in-memory receipt data, no DB writes)
- `fuse_progress_updates_reads = ("campaign_id", "recipients")` (the exact columns `progress_updates` reads, verified unchanged under the Phase B lock)
- `execution_scope()` (reusable campaign/batch session across chunks)
- `finalize_batch_is_noop()` (skip post-batch re-read when no hook needs it)

With those opt-in contracts—verified by conformance tests so an undeclared read or side effect cannot slip through—real production bulk operations run at full 2-commit speed.

### 2.6 Knowing When to Revert ([PR #163](https://github.com/gigaverse-app/due/pull/163) → [PR #167](https://github.com/gigaverse-app/due/pull/167))

Not every clever reduction in SQL count survives empirical testing. In PR #163, we added an opt-in mode that fused claim + local application preparation + initial `UNKNOWN` attempt into a single transaction.

It removed 4 SQL statements, 2 writes, and 2 commits—and **all 879 safety and conformance tests passed**. Then we benchmarked it on the two-chunk mail workload:

- **Before `#163`:** `47.74 ms` median delivery
- **After `#163`:** `48.34 ms` median delivery

Holding row locks across application preparation added lock scope and API complexity for **zero latency improvement**. In [PR #167](https://github.com/gigaverse-app/due/pull/167), we reverted it completely. Only optimizations that move real wall time, throughput, or database load stay in Due.

---

## 3. Benchmarks

### 3.1 Blowing Past Procrastinate & Scaling Due's Runtime

![Two-panel quantitative bar chart comparing Due against Procrastinate 3.10 on the 20-book two-stage workflow (9.1 to 9.8x faster) and showing Due inline bulk throughput scaling from 87.8 to 190.1 jobs/s at 1 worker and 188.3 to 720.1 jobs/s at 8 workers](../documentation/assets/performance/procrastinate-and-throughput.svg)

#### Matched 20-Book 2-Stage Workflow (`index_book → publish_book`, Real PostgreSQL)

Both implementations in [`examples/comparison/`](../examples/comparison/README.md) run the same `Book` model and real SQLite search index, use transactional admission, stable provider keys, bounded retries, and stalled-job recovery, and pass the identical 11-case real-process crash and rollback matrix.

| Arm (20 books, 2 stages each) | Before (`0.14.1`) | After (`0.14.2+`, PR `#218`) | Improvement |
| --- | ---: | ---: | ---: |
| Procrastinate `3.10.0` | `2,705.2 ms` | `2,897.5 ms` | Baseline |
| Due queued | `594.4 ms` (640 SQL) | **`318.4 ms`** (440 SQL) | **1.87× faster** (**9.1×** vs Procrastinate) |
| Due direct | `456.8 ms` (560 SQL) | **`295.6 ms`** (440 SQL) | **1.54× faster** (**9.8×** vs Procrastinate) |

*Fairness note:* Procrastinate operates a general PostgreSQL job queue with an async worker loop and `LISTEN`/`NOTIFY` polling, whereas Due runs dedicated work tables designed to live beside Django models (and uses Celery/Beat for queued transport in production). Both achieve atomic admission and crash recovery; the benchmark illustrates the coordination advantage of dedicated work-table SQL over generic queue polling for multi-stage Django workflows.

#### Due Inline Bulk Execution (`measure_execution.py`, 96 Chunks × 10 Members, PG 15.19)

Measured via [`package/tests/bulk/measure_execution.py`](../package/tests/bulk/measure_execution.py) (median of 3 runs, Python 3.14.7, Django 6.0.9, localhost PostgreSQL):

| Workers | Revision | Commits/job | Jobs/s | p50 ms | p95 ms | CPU µs/member | WAL bytes/job |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | `0.14.1` (`6bb28eb`) | 5.00 | 87.80 | 11.25 | 12.67 | 537 | 5,972 |
| 1 | PR `#218` (`060b4e4`) | **4.00** | **190.13 (2.17×)** | **5.17** | **5.85** | **130 (4.13×)** | **5,407 (−9.5%)** |
| 8 | `0.14.1` (`6bb28eb`) | 5.00 | 188.26 | 38.48 | 58.99 | 667 | 5,918 |
| 8 | PR `#218` (`060b4e4`) | **4.00** | **720.09 (3.82×)** | **10.49** | **12.57** | **195 (3.42×)** | **5,387 (−9.0%)** |

On a 9-chunk × 50-item inline bulk campaign (`composed_inline_chunk`, average of 5 rounds), wall time fell from **`182.27 ms`** (`99` SQL, `171` RTTs, `118.1 ms` Python) to **`54.72 ms`** ordinary (**3.33× faster**) and **`43.68 ms`** with bounded set-based settlement (`settlement_batch_size=4`, **4.17× faster**).

---

### 3.2 Surpassing Task-Specific Hand-Tuned Native Bulk Email (5/5)

The hardest benchmark for any general library is a **hand-written, task-specific engine built for one job**. Gigaverse's production reminder email engine (`main`) was purpose-built for SES bulk sending: custom claim queries, custom pacing, custom chunk state transitions, zero abstraction layers.

When we migrated that engine onto Due (`gigaverse-backend` PR `#5549`), `django-due==0.14.2` initially trailed native `main` by **+19.6% to +31.6%**. Upgrading to `django-due==0.14.3` ([PR #223](https://github.com/gigaverse-app/due/pull/223)) and adopting `pure_evidence_validation`, `fuse_progress_updates_reads`, `execution_scope()`, `finalize_batch_is_noop()`, and campaign-scoped chunk draining flipped every single scenario:

![Two-panel quantitative bar chart showing Due 0.14.3 beating hand-tuned native bulk email on all 5 scenarios by 7.8% to 33.9% wall time, cutting marginal per-chunk SQL statements by 45.5% and commits by 66.7% while matching WAL volume](../documentation/assets/performance/due-vs-native-bulk-email.svg)

| Scenario (ABBA interleaved, N=10/arm, PG15, zero-delay SES stub) | Native (`main`) | Due `0.14.2` (before)* | Due `0.14.3` + Tier 1/2 | Δ vs Native | SQL (Native → Due) | Commits (Native → Due) | WAL KB (Native → Due) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **50t / 2 chunks (success)** | 45.75 ms | 49.96 ms (+19.6%) | **39.53 ms** | **−13.6%** | 41 → **32** (−22%) | 7 → **3** (−57%) | 9.55 → 11.69 |
| **100t / 3 chunks (success)** | 59.92 ms | 71.17 ms (+22.3%) | **55.22 ms** | **−7.8%** | 52 → **38** (−27%) | 10 → **4** (−60%) | 16.28 → 19.08 |
| **200t / 5 chunks (success)** | 94.58 ms | 114.08 ms (+25.7%) | **83.24 ms** | **−12.0%** | 74 → **50** (−32%) | 16 → **6** (−63%) | 31.40 → 33.72 |
| **50t / 2 chunks (throttle)** | 73.82 ms | 69.44 ms (+31.6%) | **48.78 ms** | **−33.9%** | 50 → **39** (−22%) | 9 → **4** (−56%) | 14.98 → 17.49 |
| **50t / 2 chunks (permanent)** | 47.56 ms | 52.06 ms (+24.5%) | **42.07 ms** | **−11.6%** | 41 → **32** (−22%) | 7 → **3** (−57%) | 9.62 → 11.66 |

*\*Each Due `0.14.2` percentage is against its own paired ABBA native run (`41.78 / 58.18 / 90.74 / 52.77 / 41.80 ms`). End-to-end latency (Admission + Delivery) also won **5/5** for Due (`−3.6%` to `−29.7%`).*

Look at the **marginal cost per 50-recipient chunk** (`50t → 200t`, divided by 3 additional chunks):

- **Wall time per chunk:** `16.28 ms` (Native) → **`14.57 ms`** (Due, **−10.5%**)
- **SQL statements per chunk:** `11.0` (Native) → **`6.0`** (Due, **−45.5%**)
- **Server commits per chunk:** `3.0` (Native) → **`1.0`** (Due, **−66.7%**)
- **WAL volume per chunk:** `7.28 KB` (Native) → **`7.34 KB`** (Due, **+0.8% parity**)

And critically, the Due version is **safer than the hand-tuned native code it replaced**: it enforces formal ownership-token fencing, records `UNKNOWN` attempt receipts before SES calls so crashes never double-send recipients, repairs interrupted settlements automatically from durable receipts, and carries generated `pytest-obligation` conformance and statement-cost proofs on every PR.

---

## 4. `pytest-obligation`: The Safety Net and Two-Way Cost Ratchet

Rewriting database coordination into multi-CTE SQL templates is notoriously dangerous. One mistimed `clock_timestamp()`, one inverted lock order (`attempt → work` instead of `work → attempt`), one custom hook running before a receipt is durable, and you have a silent double-send bug or a production deadlock that only triggers under load.

We could optimize this aggressively because [pytest-obligation](https://github.com/gigaverse-app/pytest-obligation) gave us **two independent, executable oracles** on every commit.

![Four-stage closed-loop engineering workflow showing AI tuning, pytest-obligation safety and crash proofs, the two-way statement-cost ratchet, and empirical benchmark gates](../documentation/assets/performance/obligation-safety-ratchet.svg)

### 4.1 Executable Correctness & Real Crash-History Proofs

Every capability enrolled in `effect_contract_suite` generates real-PostgreSQL tests covering lost notifications, duplicate deliveries, lease expiry, stale-worker fencing, lock order, retry limits, and real child-process deaths. Due's own conformance report runs **1,132 contract checks across 17 applications** with zero failures and zero coverage gaps.

That safety net proved its worth in [PR #222](https://github.com/gigaverse-app/due/pull/222). During adversarial reviews of `#218` and `#221`, **15 subtle parity findings** surfaced—including:

- Waiting claims under real PostgreSQL lock contention observing an `UNKNOWN` attempt committed by the previous lock holder
- Primary write-routing enforcement (`RejectReplicaRead`) on every fast SQL path
- `BEFORE UPDATE` triggers returning `NULL` during fused Phase B completion
- Real child-process `SIGKILL` death *inside* the application's `progress_updates` callback, verifying the durable receipt survives and recovery finishes with exactly one external provider call
- Custom Pydantic `model_post_init` and Django 6.1 `fetch_mode` / custom model loaders
- A seeded retry-order mutation that escaped a two-member example, which Hypothesis immediately shrank to 3 recipients (`a, z, A`)

PR #222 turned **15 out of 15** findings into permanent executable contracts and replayed them against the historical commits to prove every single regression would have failed CI red.

### 4.2 Strict Two-Way Statement-Cost Contracts ([PR #183](https://github.com/gigaverse-app/due/pull/183))

Speedups rot quickly if nobody notices a stray `.refresh_from_db()` or extra clock read six months later. In PR #183, we added generated statement-cost contracts backed by [`package/obligation_cost_baseline.yaml`](../package/obligation_cost_baseline.yaml) for three paths on every enrolled work table:

- **`idle tick`** — runs on every Beat cadence when nothing is owed
- **`per owed row`** — marginal SQL per additional owed row (`(tick(3) - tick(1)) / 2`), catching hidden N+1 queries
- **`one delivery`** — full execution from reservation to settlement

The ratchet works in **both directions**:

- Send **one extra statement** → CI fails (`sends more than recorded`).
- Eliminate **a statement** → CI fails (`sends less than recorded — keep the saving`) until you re-record the lower baseline with `OBLIGATION_COST_BASELINE=update`.

Look at how that ratchet tracked `composed_inline_chunk_self_test: one delivery` across commits:

| Commit / PR | `begin` / `commit` | Row locks | Clock selects | DML (`insert` + `update`) | Total baseline lines |
| --- | ---: | ---: | ---: | ---: | ---: |
| `8d4d100` (PR `#183`, `0.14.0`) | 4 / 4 | 4 | 2 | 6 | **20** |
| `060b4e4` (PR `#218`, single-stmt SQL) | 2 / 2 | 1 | 0 | 5 | **10** |
| `58204e5` (PR `#221`, Phase A + B) | 2 / 2 | 1 | 0 | 4 | **9** *(3 SQL / 2 commits on fused path)* |

And the dividend compounds downstream: when `gigaverse-backend` upgraded from `django-due==0.14.2` to `0.14.3`, its `test_statement_cost` suite immediately flagged **80 existing obligation contracts** across unrelated domains (account purges, community renditions, feed projections, media teardowns, recording starts) with *"sends less than recorded — keep the saving"* and **zero regressions**. Every adopter got faster automatically, and CI locked those savings in forever.

---

## 5. Why AI Shines at Systems Performance Tuning

This progression—more than 25 surgical performance PRs spanning `due`, `pytest-obligation`, and `gigaverse-backend`—highlighted a structural strength of modern AI coding agents that deserves explicit acknowledgment.

**Database and runtime performance engineering is disproportionately suited to AI agents—*when* paired with strict executable oracles:**

1. **Relentless mechanical precision across abstraction boundaries.** Finding the last 30 milliseconds in a Django + PostgreSQL + Pydantic stack is rarely one grand algorithmic insight. It is tracing 14 call frames to notice a redundant `SELECT clock_timestamp()`, rewriting a 4-query ORM sequence into a materialized `FOR UPDATE ... RETURNING` CTE that matches Django's exact `from_db` converter contract, checking `CLAIM_COUNTER_CEILING` overflow semantics, and eliminating shallow Pydantic copy overhead. Humans burn out halfway through that grind; AI agents stay sharp on the 20th micro-optimization.
2. **Fast hypothesis-to-benchmark iteration.** In a single session, an agent can profile a hot path, synthesize a candidate SQL template, run an ABBA interleaved benchmark against real PostgreSQL, inspect WAL bytes and per-member CPU microseconds, and move immediately to the next bottleneck—or prove an idea does not pay rent and revert it.
3. **Why executable contracts are the missing half.** Unconstrained AI optimization is dangerous: an agent optimizing purely for latency will gladly weaken a lock boundary, skip a snapshot check, or silently break custom hooks. Putting `pytest-obligation`'s 1,132 crash/interleaving checks, adversarial parity reviews (`#222`), and strict statement-cost baselines (`#183`) in the loop turns AI speed into **verified speed**. The agent cannot cheat the oracle; it has to find optimizations that genuinely preserve every invariant.

The division of labor that beat hand-tuned native code was clear: **humans** defined the non-negotiable durability guarantees, built the contract-testing framework, and enforced empirical honesty; **AI agents** systematically collapsed the implementation overhead across SQL, ORM hydration, Pydantic serialization, and application adoption until safety was no longer slower.

---

## 6. Methodology and Boundaries

To keep these comparisons honest and reproducible:

- **Reproduce Due's bulk execution benchmark:**
  ```bash
  cd package
  ../.venv/bin/python -m pytest -qs tests/bulk/measure_execution.py
  ```
- **Reproduce the Procrastinate crash matrix:**
  ```bash
  uv run pytest integration_tests/comparison -v
  ```
- **Verify statement-cost contracts:**
  ```bash
  uv run pytest -p no:xdist -q package/ -k test_statement_cost --obligation-cost-baseline-complete
  ```
- **What these measurements isolate:** local PostgreSQL coordination, WAL volume, transaction commits, SQL round trips, and worker Python CPU with zero-delay provider stubs. Real production campaigns also pay network latency to external providers (e.g., AWS SES) and broker transport overhead.
- **What Due still does not promise:** Due does not promise exactly-once external execution or replace a workflow engine's arbitrary control-flow history. See [Architecture and guarantees](../package/docs/architecture.md), [When Due is the right tool](why-due.md), [Demo comparisons](demo-comparisons.md), and [What the tests establish](../package/docs/verification.md).
