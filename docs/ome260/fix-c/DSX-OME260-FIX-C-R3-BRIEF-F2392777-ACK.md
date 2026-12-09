# DSX-OME260-FIX-C-R3-BRIEF-F2392777-ACK

Record of the fi-sec ACK conditions for OME-260 fix C, round 3, as given in the round-3 brief (`/srv/fleet/inputs/o260cr3/TASK-OME260-FIX-C-R3.md`, sha256 `642150730962769ae8863a4775430bb5ece426b857cb79be98d7695285d8fa37`). The ruling it implements is `DSX-OME260-FIX-C-R2-77E130D9-C6-OPEN-ORDERS-RULING.md` (sha256 `7e381cd19507e8dbe1980def581181e9ed22bbf85dc4a606fe8ca239ac8a7016`). Both conditions are binding.

## C1: fencing

If the per-slot claim can expire or be taken over (a TTL, or stale-claim recovery), every put and every cell insert carries the claim token, and is refused once the attempt no longer holds the claim. V-race must include this order: attempt 1 claims and stalls past expiry; attempt 2 takes over and commits; attempt 1 resumes. The result must be one object, one cell and one event ID, with a RED for it.

## C2: owed-receipt drain

C-5's drain is not scheduled, so the redelivery path itself must settle the owed-receipt row from (b). RED: a crash after publish, then ONE redelivery, writes the receipt exactly once with no second publish.

## Scope addition (operator, from fi-sec 19597091)

After items 1–3 and C1/C2, also schedule the C-5 receipt drain with the repo's existing scheduler, idempotent under concurrency. REDs: (1) an owed receipt with no redelivery is drained and written exactly once; (2) two concurrent drains give one receipt and one publish. If it does not fit the time box, it is marked OPEN with the next step; it never displaces items 1–3, C1 or C2.

How each condition is met, with its RED id, is in `RESULT-r3.md` (rows C1, C2 and C-5).
