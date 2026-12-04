# Contract Reviewer Glossary

This glossary maps Due's internal code and Quint terms to plain-English language for human
reviewers. Domain interviews, interactive model walkthroughs, and PR review briefs use the
**Reviewer Term** column consistently.

| Reviewer Term | Technical / Code Name | What it means in practice | How to present it in stories |
| --- | --- | --- | --- |
| **Worker Badge** | `fencing_token` (`WorkClaim.token`, `claim_generation`) | Unique ID stamped onto one worker's claim; proves which worker currently owns the job | *"Worker 1 gets Badge #1; Worker 2 gets Badge #2"* |
| **Job Version** | `desired_revision` | Counter bumped whenever newer user input makes in-flight work outdated | *"User saves an edit -> job bumps to Version 2"* |
| **The Sweeper** | `reap_expired_work()` (`_reap_one`) | Background cleanup that puts timed-out jobs back in the pile for another worker | *"Timer expires -> the Sweeper puts the job back"* |
| **Crash Timer** | `lease_expires_at` (lease duration) | Crash-detection timeout (liveness), **not** a hard business deadline; only makes a job eligible for the Sweeper | *"10-minute timer expires; if nobody swept the job yet, slow Worker 1 can still finish"* |
| **Retries Used** | `rearm_count` (bounded by `max_rearms`) | Count of real failed/expired worker attempts spent against the retry budget; lost queue messages do not spend it | *"Retries used stays 0 of 2 after a dropped queue message"* |
| **Final Save** | `finalize` callback inside `complete_work()` | Product state write that runs inside the same database transaction as marking the job done | *"Saves the receipt once on the customer's record"* |
| **Disaster Story** | `witness` (Quint `run ...Test`) | A specific bad-luck sequence of delays or crashes the test is forced to replay on every PR | 3–4 step comic storyboard anchored to one concrete job |
| **Fire-Alarm Test** | `mutant` (`quint-connect.json`) | A fake bug temporarily injected into a copy of the code to prove the test turns red when it happens | Paired directly underneath the Disaster Story that catches it |
