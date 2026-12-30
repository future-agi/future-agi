# ClickHouse 25.3 migration (replaced)

Future AGI stores traces, spans, scores, metrics and vectors in TrajectDB. The
ClickHouse 25.3 schema, its cutover switches and the trajectory item store that this
page described are no longer part of the product.

- Moving an install that still has its traces in ClickHouse:
  [docs/MIGRATION_TRAJECTDB.md](../../docs/MIGRATION_TRAJECTDB.md).
- What the upgrade changes for an install, and what stays where it is:
  [INSTALLATION.md, Upgrading to this release](../../INSTALLATION.md#upgrading-to-this-release).
- The schema now: `futureagi/tracer/services/trajectdb/schema/`, applied by
  `tracer.services.trajectdb.apply_schema`.

The page stays because comments in the code still point here. The full text of the
ClickHouse guide is in the Git history of this file.
