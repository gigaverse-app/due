// ============================================================================
// Claim & Settlement (V1) — Behavioral Contract for Due
// ============================================================================
//
// Plain-English reviewer glossary: contracts/GLOSSARY.md
// Modelled code: package/src/due/django/runtime/coordination.py
//   (claim_work, dispatch_due_work, accept_delivery, renew_work, complete_work,
//    reap_expired_work, supersede_work)
//
// Why this contract matters:
//   Workers can freeze, queue messages can vanish, and users can edit a job
//   while an older worker is still running. These rules guarantee that once a
//   job is handed to a newer worker or bumped to a newer Job Version, an old
//   worker can never run the Final Save.
//
// Covered:
//   - One work row with two competing workers ("w1", "w2"), the Sweeper,
//     and a Superseder.
//   - Worker Badge + Job Version fencing under PostgreSQL row locks.
//   - Standard crash-recovery lease (rule 2A): an expired-but-unreaped owner
//     may still finish until the Sweeper reclaims or a Superseder bumps the job.
//   - Free recovery of expired QUEUED reservations (a lost broker message
//     spends 0 of the retry budget).
//
// Not covered (modular sibling contracts / separate suites):
//   - External side-effect evidence (`requires_effect_evidence` / UNKNOWN).
//   - `ReopenAfter` same-revision repair loops.
//   - Multi-row batch contention, OS process kills, and real wall-clock races.
//
// When to update:
//   Update this file and coordination.py in the same pull request whenever
//   claim, fencing, reaping, or superseding semantics change.

module claim_and_settlement {

  // ==========================================================================
  // 1. TYPES
  // ==========================================================================

  /// A worker's local snapshot of authority captured when claiming a job:
  /// its unique Worker Badge (`badge`) and the Job Version (`rev`) it claimed.
  type Claim = {
    badge: int,
    rev: int,
  }

  /// Either a captured Claim or none (for workers that have not claimed yet,
  /// or when no queue delivery has been published yet).
  type MaybeClaim =
    | SomeClaim(Claim)
    | NoClaim

  /// The API call recorded on each trace step for the Python driver to replay.
  type Event = {
    op: str,
    worker: str,
  }

  /// Public state read back from PostgreSQL after every step (`observe()`).
  /// Every field maps directly to a real database column or the Final Save row.
  type View = {
    workStatus: str,      // "ready" | "queued" | "claimed" | "retryable" | "succeeded" | "exhausted"
    claimGeneration: int, // Latest Worker Badge issued by the database
    desiredRevision: int, // Current Job Version (bumped on supersede)
    rearmCount: int,      // Retries Used against MAX_REARMS
    finalizerRuns: int,   // Count of Final Saves committed to the owner row
    lastOutcome: str,     // "accepted" | "rejected" | "noop"
  }

  /// Model-only bookkeeping that the public API cannot show directly:
  /// each worker's held Claim, the latest published queue delivery, and the
  /// logical Crash Timer (`clock` vs. `leaseExpires`).
  type ModelState = {
    workerClaims: str -> MaybeClaim,
    pendingDelivery: MaybeClaim,
    activeBadge: int,
    clock: int,
    leaseExpires: int,
  }

  /// Result returned by every pure transition function below.
  type Transition = {
    obs: View,
    st: ModelState,
  }


  // ==========================================================================
  // 2. CONSTANTS
  // ==========================================================================

  /// Maximum retries before an expired claimed job becomes permanently exhausted.
  pure val MAX_REARMS: int = 2

  /// The two competing workers simulated in every history.
  pure val WORKERS: Set[str] = Set("w1", "w2")


  // ==========================================================================
  // 3. PURE TRANSITION LOGIC
  //    All domain rules live here so actions stay thin and easy to read.
  // ==========================================================================

  /// A job can be claimed or dispatched only while waiting in the pile.
  pure def isClaimable(status: str): bool =
    status == "ready" or status == "retryable"

  /// A worker holds authority only when the job is still "claimed" AND its
  /// held Worker Badge and Job Version both match the database row.
  /// Notice that wall-clock expiry is NOT checked here (rule 2A: the Crash
  /// Timer only makes a job eligible for the Sweeper).
  pure def hasAuthority(obs: View, st: ModelState, worker: str): bool =
    match st.workerClaims.get(worker) {
      | NoClaim => false
      | SomeClaim(held) => and {
          obs.workStatus == "claimed",
          held.badge == st.activeBadge,
          held.rev == obs.desiredRevision,
        }
    }

  /// Helper for transitions that leave both the database row and internal
  /// bookkeeping untouched, recording only that the call was rejected.
  pure def reject(obs: View, st: ModelState): Transition = {
    obs: { ...obs, lastOutcome: "rejected" },
    st: st,
  }

  /// Direct claim: worker grabs a waiting job, gets the next Worker Badge,
  /// and arms a fresh Crash Timer.
  pure def applyClaim(obs: View, st: ModelState, worker: str): Transition =
    if (isClaimable(obs.workStatus)) {
      val nextBadge = obs.claimGeneration + 1
      val ticket = SomeClaim({ badge: nextBadge, rev: obs.desiredRevision })
      {
        obs: {
          ...obs,
          workStatus: "claimed",
          claimGeneration: nextBadge,
          lastOutcome: "accepted",
        },
        st: {
          ...st,
          workerClaims: st.workerClaims.set(worker, ticket),
          activeBadge: nextBadge,
          leaseExpires: st.clock,
        },
      }
    } else {
      reject(obs, st)
    }

  /// Broker dispatch: reserves a waiting job as "queued" with a fresh Worker
  /// Badge and publishes a delivery token for a worker to pick up later.
  pure def applyDispatch(obs: View, st: ModelState): Transition =
    if (isClaimable(obs.workStatus)) {
      val nextBadge = obs.claimGeneration + 1
      val ticket = SomeClaim({ badge: nextBadge, rev: obs.desiredRevision })
      {
        obs: {
          ...obs,
          workStatus: "queued",
          claimGeneration: nextBadge,
          lastOutcome: "accepted",
        },
        st: {
          ...st,
          pendingDelivery: ticket,
          activeBadge: nextBadge,
          leaseExpires: st.clock,
        },
      }
    } else {
      reject(obs, st)
    }

  /// Delivery handoff: a worker accepts the published queue delivery only if
  /// the job is still "queued" and the delivery's badge is still active.
  pure def applyAcceptDelivery(obs: View, st: ModelState, worker: str): Transition = {
    val canAccept = match st.pendingDelivery {
      | NoClaim => false
      | SomeClaim(delivery) =>
          obs.workStatus == "queued" and delivery.badge == st.activeBadge
    }

    if (canAccept) {
      val ticket = SomeClaim({ badge: st.activeBadge, rev: obs.desiredRevision })
      {
        obs: {
          ...obs,
          workStatus: "claimed",
          lastOutcome: "accepted",
        },
        st: {
          ...st,
          workerClaims: st.workerClaims.set(worker, ticket),
          leaseExpires: st.clock,
        },
      }
    } else {
      reject(obs, st)
    }
  }

  /// Virtual clock tick: advances time past the current Crash Timer (+60s > 30s).
  pure def applyAdvanceClock(obs: View, st: ModelState): Transition = {
    obs: { ...obs, lastOutcome: "noop" },
    st: { ...st, clock: st.clock + 1 },
  }

  /// The Sweeper: reclaims an expired "queued" or "claimed" job.
  /// - Expired "queued" (lost queue message) returns to "retryable" with
  ///   0 Retries Used spent (Story 4).
  /// - Expired "claimed" spends 1 retry, or marks the job "exhausted" once
  ///   Retries Used has already reached MAX_REARMS.
  pure def applyReapExpired(obs: View, st: ModelState): Transition = {
    val isInFlight = obs.workStatus == "queued" or obs.workStatus == "claimed"
    val isExpired  = isInFlight and st.leaseExpires < st.clock

    if (not(isExpired)) {
      reject(obs, st)
    } else if (obs.workStatus == "queued") {
      {
        obs: {
          ...obs,
          workStatus: "retryable",
          lastOutcome: "accepted",
        },
        st: { ...st, leaseExpires: -1 },
      }
    } else if (obs.rearmCount >= MAX_REARMS) {
      {
        obs: {
          ...obs,
          workStatus: "exhausted",
          lastOutcome: "accepted",
        },
        st: { ...st, leaseExpires: -1 },
      }
    } else {
      {
        obs: {
          ...obs,
          workStatus: "retryable",
          rearmCount: obs.rearmCount + 1,
          lastOutcome: "accepted",
        },
        st: { ...st, leaseExpires: -1 },
      }
    }
  }

  /// Lease heartbeat: extends the Crash Timer if the worker still holds
  /// authority (fenced by Worker Badge + Job Version, not wall clock).
  pure def applyRenew(obs: View, st: ModelState, worker: str): Transition =
    if (hasAuthority(obs, st, worker)) {
      {
        obs: { ...obs, lastOutcome: "accepted" },
        st: { ...st, leaseExpires: st.clock },
      }
    } else {
      reject(obs, st)
    }

  /// Final Save & settlement: marks the job "succeeded" and increments
  /// `finalizerRuns` atomically only if the worker still holds authority.
  pure def applyComplete(obs: View, st: ModelState, worker: str): Transition =
    if (hasAuthority(obs, st, worker)) {
      {
        obs: {
          ...obs,
          workStatus: "succeeded",
          finalizerRuns: obs.finalizerRuns + 1,
          lastOutcome: "accepted",
        },
        st: { ...st, leaseExpires: -1 },
      }
    } else {
      reject(obs, st)
    }

  /// User edit / supersede: bumps Job Version, resets Retries Used to 0,
  /// and returns the job to "ready" so any in-flight worker is fenced out.
  pure def applySupersede(obs: View, st: ModelState): Transition = {
    obs: {
      ...obs,
      workStatus: "ready",
      desiredRevision: obs.desiredRevision + 1,
      rearmCount: 0,
      lastOutcome: "accepted",
    },
    st: { ...st, leaseExpires: -1 },
  }


  // ==========================================================================
  // 4. STATE
  // ==========================================================================

  /// The API call executed on the most recent step.
  var event: Event

  /// Public state observed from PostgreSQL after every step.
  var observed: View

  /// Internal model bookkeeping (held worker claims, pending delivery, clock).
  var model: ModelState


  // ==========================================================================
  // 5. ACTIONS
  //    Each action maps 1-to-1 to a real call in coordination.py.
  // ==========================================================================

  /// Fresh database with one "ready" job at Job Version 1 and 0 Retries Used.
  action init: bool = all {
    event' = { op: "init", worker: "" },
    observed' = {
      workStatus: "ready",
      claimGeneration: 0,
      desiredRevision: 1,
      rearmCount: 0,
      finalizerRuns: 0,
      lastOutcome: "noop",
    },
    model' = {
      workerClaims: WORKERS.mapBy(_ => NoClaim),
      pendingDelivery: NoClaim,
      activeBadge: 0,
      clock: 0,
      leaseExpires: -1,
    },
  }

  /// Worker grabs a waiting job directly and receives a fresh Worker Badge.
  /// Drives: `claim_work(model, work_id, lease_duration=LEASE)`
  action claim(worker: str): bool = {
    val updated = applyClaim(observed, model, worker)
    all {
      event'    = { op: "claim", worker: worker },
      observed' = updated.obs,
      model'    = updated.st,
    }
  }

  /// Dispatcher reserves a waiting job as "queued" and publishes a delivery token.
  /// Drives: `dispatch_due_work(model, publish=..., lease_duration=LEASE)`
  action dispatch: bool = {
    val updated = applyDispatch(observed, model)
    all {
      event'    = { op: "dispatch", worker: "" },
      observed' = updated.obs,
      model'    = updated.st,
    }
  }

  /// Worker accepts the published queue delivery and takes ownership.
  /// Drives: `accept_delivery(model, work_id, token, lease_duration=LEASE)`
  action acceptDelivery(worker: str): bool = {
    val updated = applyAcceptDelivery(observed, model, worker)
    all {
      event'    = { op: "acceptDelivery", worker: worker },
      observed' = updated.obs,
      model'    = updated.st,
    }
  }

  /// Advances the test database clock past the current Crash Timer (+60s).
  /// Drives: virtual clock bump (`use_database_clock`)
  action advanceClock: bool = {
    val updated = applyAdvanceClock(observed, model)
    all {
      event'    = { op: "advanceClock", worker: "" },
      observed' = updated.obs,
      model'    = updated.st,
    }
  }

  /// The Sweeper reclaims an expired "queued" or "claimed" job.
  /// Drives: `reap_expired_work(model, max_rearms=2, retry_delay=timedelta(0))`
  action reapExpired: bool = {
    val updated = applyReapExpired(observed, model)
    all {
      event'    = { op: "reapExpired", worker: "" },
      observed' = updated.obs,
      model'    = updated.st,
    }
  }

  /// Worker extends its Crash Timer while still holding authority.
  /// Drives: `renew_work(claim, lease_duration=LEASE)`
  action renew(worker: str): bool = {
    val updated = applyRenew(observed, model, worker)
    all {
      event'    = { op: "renew", worker: worker },
      observed' = updated.obs,
      model'    = updated.st,
    }
  }

  /// Worker attempts the Final Save and marks the job "succeeded".
  /// Drives: `complete_work(claim, finalize=...)`
  action complete(worker: str): bool = {
    val updated = applyComplete(observed, model, worker)
    all {
      event'    = { op: "complete", worker: worker },
      observed' = updated.obs,
      model'    = updated.st,
    }
  }

  /// Newer user input bumps Job Version and resets Retries Used to 0.
  /// Drives: `supersede_work(model, work_id, reset_budget=True)`
  action supersede: bool = {
    val updated = applySupersede(observed, model)
    all {
      event'    = { op: "supersede", worker: "" },
      observed' = updated.obs,
      model'    = updated.st,
    }
  }

  /// Read-only observation step used at the end of witness assertions.
  action inspect: bool = all {
    event'    = { op: "inspect", worker: "" },
    observed' = observed,
    model'    = model,
  }


  // ==========================================================================
  // 6. EXPLORATION (STEP) & UNBREAKABLE RULE (INVARIANT)
  // ==========================================================================

  /// Nondeterministic step used for random history sampling.
  /// Guards skip pointless dead loops while keeping stale-worker `renew` /
  /// `complete` and duplicate `acceptDelivery` attempts enabled so fencing
  /// bugs are caught both by witnesses and by random exploration.
  action step: bool = {
    nondet worker = WORKERS.oneOf()
    any {
      // Claim or dispatch whenever the job is waiting
      all {
        isClaimable(observed.workStatus),
        claim(worker),
      },
      all {
        isClaimable(observed.workStatus),
        dispatch,
      },

      // Accept (or attempt duplicate accept of) a published queue delivery
      all {
        model.pendingDelivery != NoClaim,
        observed.workStatus == "queued" or observed.workStatus == "claimed",
        acceptDelivery(worker),
      },

      // Tick the clock only when an active Crash Timer has not yet expired
      all {
        observed.workStatus == "queued" or observed.workStatus == "claimed",
        model.leaseExpires >= model.clock,
        advanceClock,
      },

      // Run the Sweeper once the Crash Timer has expired
      all {
        observed.workStatus == "queued" or observed.workStatus == "claimed",
        model.leaseExpires < model.clock,
        reapExpired,
      },

      // Let ANY worker holding a past or current Claim try to renew or finish
      all {
        model.workerClaims.get(worker) != NoClaim,
        observed.workStatus == "claimed",
        renew(worker),
      },
      all {
        model.workerClaims.get(worker) != NoClaim,
        observed.workStatus == "claimed",
        complete(worker),
      },

      // Supersede once the job has moved past its initial "ready" state
      all {
        observed.workStatus != "ready",
        supersede,
      },
    }
  }

  // @invariant: Final Save runs at most once per Job Version, Retries Used
  // never exceeds MAX_REARMS, Job Version is always positive, and the database
  // Worker Badge stays in sync with the model's active badge.
  val safeCoordination: bool = and {
    observed.desiredRevision >= 1,
    observed.rearmCount >= 0,
    observed.rearmCount <= MAX_REARMS,
    observed.finalizerRuns <= observed.desiredRevision,
    observed.claimGeneration == model.activeBadge,
  }


  // ==========================================================================
  // 7. DISASTER-STORY WITNESSES
  //    Each witness replays one concrete bad-luck story on every PR and pairs
  //    with a Fire-Alarm Test (mutant) in quint-connect.json.
  // ==========================================================================

  /// Story 1 — The Zombie Worker (Fire-Alarm: `drop-fencing-token`)
  /// Worker 1 freezes past its Crash Timer, the Sweeper puts the job back,
  /// Worker 2 takes over with Badge #2, and stale Worker 1 wakes up and tries
  /// to run the Final Save. Worker 1 must be rejected; Worker 2 finishes once.
  run staleWorkerBlockedAfterReapTest =
    init
      // Step 1: Worker 1 grabs the job (Badge #1)
      .then(claim("w1"))

      // Step 2: Worker 1 freezes; the Crash Timer expires and the Sweeper reclaims
      .then(advanceClock)
      .then(reapExpired)

      // Step 3: Worker 2 takes over with a fresh Worker Badge (Badge #2)
      .then(claim("w2"))

      // Step 4 (The Trap): Zombie Worker 1 wakes up and tries to run Final Save
      .then(complete("w1"))
      .then(all {
        assert(and {
          observed.lastOutcome == "rejected",
          observed.finalizerRuns == 0,
          observed.workStatus == "claimed",
        }),
        // Worker 2 finishes legitimately
        complete("w2"),
      })

      // Final check: exactly one Final Save committed
      .then(all {
        assert(and {
          observed.lastOutcome == "accepted",
          observed.finalizerRuns == 1,
          observed.workStatus == "succeeded",
        }),
        inspect,
      })

  /// Story 2 — Outdated Work (Fire-Alarm: `supersede-skips-revision-bump`)
  /// While Worker 1 is still working on Job Version 1, a user edits the job
  /// (bumping it to Version 2). Worker 1's Final Save must be rejected, and
  /// Worker 2 later finishes Version 2 cleanly.
  run supersedeFencesInFlightTest =
    init
      // Step 1: Worker 1 claims Version 1
      .then(claim("w1"))

      // Step 2: User edit bumps the job to Version 2
      .then(supersede)

      // Step 3 (The Trap): Worker 1 finishes Version 1 and tries Final Save
      .then(complete("w1"))
      .then(all {
        assert(and {
          observed.lastOutcome == "rejected",
          observed.desiredRevision == 2,
          observed.finalizerRuns == 0,
        }),
        // Worker 2 claims the new Version 2
        claim("w2"),
      })

      // Step 4: Worker 2 finishes Version 2
      .then(complete("w2"))
      .then(all {
        assert(and {
          observed.lastOutcome == "accepted",
          observed.desiredRevision == 2,
          observed.finalizerRuns == 1,
        }),
        inspect,
      })

  /// Story 3 — Slow Worker Beats the Sweeper, Rule 2A
  /// (Fire-Alarm: `reject-expired-unreaped`)
  /// Worker 1's Crash Timer expires, but the Sweeper has not reclaimed the job
  /// yet and no other worker has taken over. Worker 1 still owns the active
  /// badge and is allowed to finish once rather than wasting completed work.
  run expiredButUnreapedStillWinsTest =
    init
      // Step 1: Worker 1 claims the job (Badge #1)
      .then(claim("w1"))

      // Step 2: Crash Timer expires, but the Sweeper has NOT run yet
      .then(advanceClock)

      // Step 3: Slow Worker 1 finishes before anyone takes over
      .then(complete("w1"))
      .then(all {
        assert(and {
          observed.lastOutcome == "accepted",
          observed.finalizerRuns == 1,
          observed.workStatus == "succeeded",
        }),
        inspect,
      })

  /// Story 4 — Lost Queue Message Costs Zero Retries
  /// (Fire-Alarm: `charge-queued-expiry`)
  /// A job is dispatched to the broker ("queued") but the message disappears
  /// before any worker accepts it. When the Sweeper recovers the expired
  /// reservation, Retries Used must remain 0 of 2.
  run lostDeliveryCostsZeroBudgetTest =
    init
      // Step 1: Dispatcher reserves the job as "queued"
      .then(dispatch)

      // Step 2: Broker drops the message; Crash Timer expires; Sweeper recovers
      .then(advanceClock)
      .then(reapExpired)
      .then(all {
        assert(and {
          observed.workStatus == "retryable",
          observed.rearmCount == 0,
        }),
        // Step 3: A worker claims the recovered job
        claim("w1"),
      })

      // Step 4: Worker finishes with 0 Retries Used spent
      .then(complete("w1"))
      .then(all {
        assert(and {
          observed.workStatus == "succeeded",
          observed.rearmCount == 0,
          observed.finalizerRuns == 1,
        }),
        inspect,
      })
}
