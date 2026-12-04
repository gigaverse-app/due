# Claim and settlement contract

Models Due's single-row claim, queue delivery, crash-recovery lease, stale-worker fencing,
supersession, and free queue-loss recovery against real PostgreSQL transactions in
[`coordination.py`](../../package/src/due/django/runtime/coordination.py).
Plain-English reviewer terms are defined in [`../GLOSSARY.md`](../GLOSSARY.md).

```mermaid
stateDiagram-v2
    [*] --> ready
    ready --> claimed: claim (new Worker Badge)
    ready --> queued: dispatch (new Worker Badge)
    queued --> claimed: acceptDelivery
    queued --> retryable: Sweeper (0 retries spent)
    claimed --> claimed: renew (fenced by badge + version)
    claimed --> succeeded: complete (fenced; Final Save runs once)
    claimed --> retryable: Sweeper (+1 retry used)
    claimed --> exhausted: Sweeper (retries exhausted)
    retryable --> claimed: claim (new Worker Badge)
    retryable --> queued: dispatch (new Worker Badge)
    claimed --> ready: supersede (Job Version + 1)
    succeeded --> ready: supersede (Job Version + 1)
```

## The 4 Disaster Stories and Fire-Alarm Tests

1. **The Zombie Worker** (`staleWorkerBlockedAfterReapTest`) — Worker 1 claims the job, freezes,
   the Sweeper returns the job to the pile, Worker 2 takes over with Badge #2, and Worker 1 wakes
   up with old Badge #1. Worker 1 is rejected and never runs the Final Save.
   - *Fire-alarm (`drop-fencing-token`):* omitting `fencing_token` from `WorkClaim._authority()`
     lets Worker 1 hijack Worker 2's claim.
2. **Outdated Work** (`supersedeFencesInFlightTest`) — Worker 1 is running Version 1 when a newer
   edit bumps the job to Version 2. Worker 1 is rejected and Worker 2 completes Version 2.
   - *Fire-alarm (`supersede-skips-revision-bump`):* omitting the `desired_revision` increment in
     `supersede_work()` leaves the row on Version 1.
3. **The Slow Worker Who Beats the Sweeper** (`expiredButUnreapedStillWinsTest`) — Worker 1's crash
   timer expires, nobody has swept the job yet, and Worker 1 finishes. Because no backup took over,
   Worker 1 commits once without wasting work.
   - *Fire-alarm (`reject-expired-unreaped`):* adding a wall-clock cutoff to
     `WorkClaim.locked_work()` rejects slow Worker 1 unnecessarily.
4. **A Lost Queue Message Doesn't Waste Retries** (`lostDeliveryCostsZeroBudgetTest`) — A job is
   reserved for queue delivery, the message disappears before any worker starts it, and the Sweeper
   recovers it with 0 retries spent.
   - *Fire-alarm (`charge-queued-expiry`):* charging `rearm_count` when reaping an expired `QUEUED`
     row burns retry budget on broker drops.
