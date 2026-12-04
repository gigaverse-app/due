// Modular V1 contract for Due's core claim, fencing, reaping, and settlement lifecycle.
//
// Modelled code: package/src/due/django/runtime/coordination.py
//   (claim_work, dispatch_due_work, accept_delivery, renew_work, complete_work,
//    reap_expired_work, supersede_work)
//
// Covered:
//   - Single work row with 2 competing workers ("w1", "w2"), the Sweeper (reaper),
//     and a Superseder.
//   - Token + revision fencing under PostgreSQL row locks.
//   - Standard crash-recovery lease (an expired-but-unreaped owner still wins until
//     reaped or superseded).
//   - Free recovery of expired QUEUED reservations (lost broker delivery spends 0 retries).
//
// Not covered (modular sibling contracts / separate suites):
//   - External side-effect evidence (`requires_effect_evidence` / `UNKNOWN` reconciliation).
//   - `ReopenAfter` same-revision repair loops.
//   - Multi-row batch contention, OS process kills, and real wall-clock races.
//
// Update this model whenever coordination.py's claim, fence, reap, or supersede rules change.
module claim_and_settlement {
  type Claim = { badge: int, rev: int }
  type MaybeClaim = SomeClaim(Claim) | NoClaim
  type Event = { op: str, worker: str }
  type View = {
    workStatus: str,
    claimGeneration: int,
    desiredRevision: int,
    rearmCount: int,
    finalizerRuns: int,
    lastOutcome: str,
  }

  pure val MAX_REARMS = 2
  pure val WORKERS = Set("w1", "w2")

  var event: Event
  var observed: View

  // Internal model state tracking each worker's captured WorkClaim snapshot,
  // the last dispatched queue delivery, and the logical crash timer.
  var workerClaims: str -> MaybeClaim
  var pendingDelivery: MaybeClaim
  var activeBadge: int
  var clock: int
  var leaseExpires: int

  pure def isClaimable(s: str): bool = s == "ready" or s == "retryable"

  pure def hasAuthority(
    status: str,
    active: int,
    rev: int,
    held: MaybeClaim
  ): bool = match held {
    | NoClaim => false
    | SomeClaim(c) => status == "claimed" and c.badge == active and c.rev == rev
  }

  action init = all {
    event' = { op: "init", worker: "" },
    observed' = {
      workStatus: "ready",
      claimGeneration: 0,
      desiredRevision: 1,
      rearmCount: 0,
      finalizerRuns: 0,
      lastOutcome: "noop",
    },
    workerClaims' = Map("w1" -> NoClaim, "w2" -> NoClaim),
    pendingDelivery' = NoClaim,
    activeBadge' = 0,
    clock' = 0,
    leaseExpires' = -1,
  }

  // claim_work(model, work_id, lease_duration=LEASE)
  action claim(worker: str): bool = {
    val ok = isClaimable(observed.workStatus)
    val nextBadge = if (ok) observed.claimGeneration + 1 else activeBadge
    all {
      event' = { op: "claim", worker: worker },
      observed' = if (ok) {
        ...observed,
        workStatus: "claimed",
        claimGeneration: nextBadge,
        lastOutcome: "accepted",
      } else {
        ...observed,
        lastOutcome: "rejected",
      },
      workerClaims' = if (ok)
        workerClaims.set(worker, SomeClaim({ badge: nextBadge, rev: observed.desiredRevision }))
      else
        workerClaims,
      pendingDelivery' = pendingDelivery,
      activeBadge' = nextBadge,
      clock' = clock,
      leaseExpires' = if (ok) clock else leaseExpires,
    }
  }

  // dispatch_due_work(model, publish=..., lease_duration=LEASE)
  action dispatch: bool = {
    val ok = isClaimable(observed.workStatus)
    val nextBadge = if (ok) observed.claimGeneration + 1 else activeBadge
    all {
      event' = { op: "dispatch", worker: "" },
      observed' = if (ok) {
        ...observed,
        workStatus: "queued",
        claimGeneration: nextBadge,
        lastOutcome: "accepted",
      } else {
        ...observed,
        lastOutcome: "rejected",
      },
      workerClaims' = workerClaims,
      pendingDelivery' = if (ok)
        SomeClaim({ badge: nextBadge, rev: observed.desiredRevision })
      else
        pendingDelivery,
      activeBadge' = nextBadge,
      clock' = clock,
      leaseExpires' = if (ok) clock else leaseExpires,
    }
  }

  // accept_delivery(model, work_id, token, lease_duration=LEASE)
  action acceptDelivery(worker: str): bool = {
    val ok = match pendingDelivery {
      | NoClaim => false
      | SomeClaim(d) => observed.workStatus == "queued" and d.badge == activeBadge
    }
    all {
      event' = { op: "acceptDelivery", worker: worker },
      observed' = if (ok) {
        ...observed,
        workStatus: "claimed",
        lastOutcome: "accepted",
      } else {
        ...observed,
        lastOutcome: "rejected",
      },
      workerClaims' = if (ok)
        workerClaims.set(worker, SomeClaim({ badge: activeBadge, rev: observed.desiredRevision }))
      else
        workerClaims,
      pendingDelivery' = pendingDelivery,
      activeBadge' = activeBadge,
      clock' = clock,
      leaseExpires' = if (ok) clock else leaseExpires,
    }
  }

  // Advance virtual clock by one lease-expiring tick (+60s > 30s lease).
  action advanceClock: bool = all {
    event' = { op: "advanceClock", worker: "" },
    observed' = { ...observed, lastOutcome: "noop" },
    workerClaims' = workerClaims,
    pendingDelivery' = pendingDelivery,
    activeBadge' = activeBadge,
    clock' = clock + 1,
    leaseExpires' = leaseExpires,
  }

  // reap_expired_work(model, max_rearms=2, retry_delay=timedelta(0))
  action reapExpired: bool = {
    val expired = (observed.workStatus == "queued" or observed.workStatus == "claimed") and leaseExpires < clock
    val fromQueued = expired and observed.workStatus == "queued"
    val exhausted = expired and observed.workStatus == "claimed" and observed.rearmCount >= MAX_REARMS
    all {
      event' = { op: "reapExpired", worker: "" },
      observed' = if (fromQueued) {
        ...observed,
        workStatus: "retryable",
        lastOutcome: "accepted",
      } else if (exhausted) {
        ...observed,
        workStatus: "exhausted",
        lastOutcome: "accepted",
      } else if (expired) {
        ...observed,
        workStatus: "retryable",
        rearmCount: observed.rearmCount + 1,
        lastOutcome: "accepted",
      } else {
        ...observed,
        lastOutcome: "rejected",
      },
      workerClaims' = workerClaims,
      pendingDelivery' = pendingDelivery,
      activeBadge' = activeBadge,
      clock' = clock,
      leaseExpires' = if (expired) -1 else leaseExpires,
    }
  }

  // renew_work(claim, lease_duration=LEASE) — fenced by badge + revision, not wall clock (rule 2A).
  action renew(worker: str): bool = {
    val ok = hasAuthority(observed.workStatus, activeBadge, observed.desiredRevision, workerClaims.get(worker))
    all {
      event' = { op: "renew", worker: worker },
      observed' = { ...observed, lastOutcome: if (ok) "accepted" else "rejected" },
      workerClaims' = workerClaims,
      pendingDelivery' = pendingDelivery,
      activeBadge' = activeBadge,
      clock' = clock,
      leaseExpires' = if (ok) clock else leaseExpires,
    }
  }

  // complete_work(claim, finalize=...) — fenced by badge + revision, not wall clock (rule 2A).
  action complete(worker: str): bool = {
    val ok = hasAuthority(observed.workStatus, activeBadge, observed.desiredRevision, workerClaims.get(worker))
    all {
      event' = { op: "complete", worker: worker },
      observed' = if (ok) {
        ...observed,
        workStatus: "succeeded",
        finalizerRuns: observed.finalizerRuns + 1,
        lastOutcome: "accepted",
      } else {
        ...observed,
        lastOutcome: "rejected",
      },
      workerClaims' = workerClaims,
      pendingDelivery' = pendingDelivery,
      activeBadge' = activeBadge,
      clock' = clock,
      leaseExpires' = if (ok) -1 else leaseExpires,
    }
  }

  // supersede_work(model, work_id, reset_budget=True)
  action supersede: bool = all {
    event' = { op: "supersede", worker: "" },
    observed' = {
      ...observed,
      workStatus: "ready",
      desiredRevision: observed.desiredRevision + 1,
      rearmCount: 0,
      lastOutcome: "accepted",
    },
    workerClaims' = workerClaims,
    pendingDelivery' = pendingDelivery,
    activeBadge' = activeBadge,
    clock' = clock,
    leaseExpires' = -1,
  }

  action inspect: bool = all {
    event' = { op: "inspect", worker: "" },
    observed' = observed,
    workerClaims' = workerClaims,
    pendingDelivery' = pendingDelivery,
    activeBadge' = activeBadge,
    clock' = clock,
    leaseExpires' = leaseExpires,
  }

  action step = {
    nondet worker = WORKERS.oneOf()
    any {
      all { isClaimable(observed.workStatus), claim(worker) },
      all { isClaimable(observed.workStatus), dispatch },
      all {
        pendingDelivery != NoClaim and (observed.workStatus == "queued" or observed.workStatus == "claimed"),
        acceptDelivery(worker),
      },
      all {
        (observed.workStatus == "queued" or observed.workStatus == "claimed") and leaseExpires >= clock,
        advanceClock,
      },
      all {
        (observed.workStatus == "queued" or observed.workStatus == "claimed") and leaseExpires < clock,
        reapExpired,
      },
      all { workerClaims.get(worker) != NoClaim and observed.workStatus == "claimed", renew(worker) },
      all { workerClaims.get(worker) != NoClaim and observed.workStatus == "claimed", complete(worker) },
      all { observed.workStatus != "ready", supersede },
    }
  }

  // @invariant: finalizer runs at most once per revision, retry budget never exceeds MAX_REARMS,
  // and revision is always positive.
  val safeCoordination = and {
    observed.desiredRevision >= 1,
    observed.rearmCount >= 0,
    observed.rearmCount <= MAX_REARMS,
    observed.finalizerRuns <= observed.desiredRevision,
    observed.claimGeneration == activeBadge,
  }

  // Story 1 (The Zombie Worker): w1 freezes, Sweeper reaps, w2 takes over, stale w1 is rejected.
  run staleWorkerBlockedAfterReapTest =
    init
      .then(claim("w1"))
      .then(advanceClock)
      .then(reapExpired)
      .then(claim("w2"))
      .then(complete("w1"))
      .then(all {
        assert(observed.lastOutcome == "rejected" and observed.finalizerRuns == 0 and observed.workStatus == "claimed"),
        complete("w2"),
      })
      .then(all {
        assert(observed.lastOutcome == "accepted" and observed.finalizerRuns == 1 and observed.workStatus == "succeeded"),
        inspect,
      })

  // Story 2 (Outdated Work): user bumps job to Version 2 mid-flight; stale w1 is rejected and w2 finishes v2.
  run supersedeFencesInFlightTest =
    init
      .then(claim("w1"))
      .then(supersede)
      .then(complete("w1"))
      .then(all {
        assert(observed.lastOutcome == "rejected" and observed.desiredRevision == 2 and observed.finalizerRuns == 0),
        claim("w2"),
      })
      .then(complete("w2"))
      .then(all {
        assert(observed.lastOutcome == "accepted" and observed.desiredRevision == 2 and observed.finalizerRuns == 1),
        inspect,
      })

  // Story 3 (Slow Worker Beats the Sweeper — rule 2A): timer expires, nobody swept yet, w1 still finishes once.
  run expiredButUnreapedStillWinsTest =
    init
      .then(claim("w1"))
      .then(advanceClock)
      .then(complete("w1"))
      .then(all {
        assert(observed.lastOutcome == "accepted" and observed.finalizerRuns == 1 and observed.workStatus == "succeeded"),
        inspect,
      })

  // Story 4 (Lost Queue Message Costs Zero Retries): queued delivery expires and is swept with 0 budget spent.
  run lostDeliveryCostsZeroBudgetTest =
    init
      .then(dispatch)
      .then(advanceClock)
      .then(reapExpired)
      .then(all {
        assert(observed.workStatus == "retryable" and observed.rearmCount == 0),
        claim("w1"),
      })
      .then(complete("w1"))
      .then(all {
        assert(observed.workStatus == "succeeded" and observed.rearmCount == 0 and observed.finalizerRuns == 1),
        inspect,
      })
}
