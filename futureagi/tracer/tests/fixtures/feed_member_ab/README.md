# Feed membership projection A/B

This is an isolated-change PostgreSQL benchmark, not a measurement of either deployed feed endpoint. Both arms use the same Django models, managers, schema, connection and synthetic fixture (apparatus base `4feded6120283eb6448c0b9f7caf91a8f68500b0`). The checked-in inputs are full, byte-for-byte source files, not importable test modules.

| Input | Git provenance | SHA-256 of file bytes |
| --- | --- | --- |
| `before.py.txt` | `futureagi/tracer/queries/feed.py` at A `6783469a618ab2ac57364a10d5c92d5e9c444ac7`, blob `c69b87e3a732be51a718996395acc57bf366dffa` | `cbda818c00302481fa4022d777526d214af75b9d75d7e513c9a7c7fc61f3bfbd` |
| `after.py.txt` | Same path at B `a3a04ddfa82590e3b7638c39c3f9560a1399e178` (first parent A), blob `06368b89413925c34da46b4137a1a96c15b1721f` | `1c9d037d5ab45ddfe03db6ab4f95908f12f017d3927f03f212306aba2d912c84` |
| `membership.py.txt` | `futureagi/tracer/services/feed_escalation_inputs.py`, identical at A and B | `153de3792477096b488b92c4fbff46e7304fabe827c03daf8d30b01f347ea1e4` |

Pytest checks the hashes and selects the original AST nodes for `list_clusters`' issue-PK and count assignments, the count helpers, the session resolver and their membership selector. It does not run the rest of the feed or fetch Git history. Seeds run inside the normal Django test transaction, after checking the loopback PostgreSQL target (`15432/test_tfc_test`, `default_direct` mirror).

Each shape discards two warmups per arm, then takes eight paired samples in a fixed, balanced order. `read_ns` covers the first ORM queryset cache fill, including SQL, fetch and conversion on the client. A sums its users and sessions reads; B materializes one shared `DISTINCT` projection. Construction, count consumers, oracle checks and fixture setup are outside the clock. Signed differences are A minus B; no duration is a pass criterion. Full four-column multisets, SQL counts, reader pair coverage and output maps are correctness criteria.

The recorder is a logical reader, not ClickHouse SQL, physical batches, or CH latency. The ordinary shard may still have EE and CH scaffolding. Untimed controls in `1f1t` include fan-out, session turns, provenance and singleton-project collisions. The mixed-project diagonal is a **negative** control: the historical user reader receives separate project and trace lists. It must be rejected for asking for four pairs instead of two; neither arm then reaches the session count. This is not evidence of mixed-project isolation.

## Recover the evidence

The existing CI artifacts are retained for 3 days. Retrieve and preserve the matching collected-ID and JUnit artifacts within that window; expired artifacts cannot substantiate a result.

1. Use one Backend CI run, commit and attempt. In `collected-ids-main-<group>`, check the eligible inventory, selected shard IDs and terminal verdicts for `tracer/tests/test_feed_member_projection_ab.py::test_feed_member_projection_ab` with `[1f1t]`, `[1001f1t]`, `[1001f1001t]`. Each must be selected and pass exactly once across the main shards.
2. From the matching `junit-results-main-<group>` artifacts, parse `junit-<group>.xml`. On each matching `testcase`, read `properties/property[@name='feed_member_projection_ab']/@value` with an XML parser, then decode the value as JSON. Do not use JUnit testcase duration as the projection measurement.
3. Require three matching complete records, eight complete pairs each (24 total), two warmups per arm, four `AB` and four `BA` per shape, and both recorded historical rejections in `1f1t`. Expect A row counts `[findings, findings]` and B `[traces]`; check raw component times and sums in their recorded order. Missing properties, duplicates, setup/teardown errors, failed assertions, or partial samples invalidate the dataset; an error record is diagnostic only. A missing or interrupted shard is not a zero-duration sample.
