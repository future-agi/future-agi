// Command fi-observed-catalog-backfill repairs the observed suggestion index.
// Source access is SELECT-only. Apply publishes through the live Kafka contract,
// or with FI_OBSERVED_CATALOG_MODE=direct writes the index with the collector's
// sink; it never writes spans, changes a catalog version, or switches a reader.
package main

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"math"
	"os"
	"os/signal"
	"syscall"
	"time"

	"github.com/future-agi/future-agi/fi-collector/pkg/observedcatalog"
	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"
)

type options struct {
	project, checkpointPath string
	since, until            time.Time
	pageSize, maxPages      int
	delay                   time.Duration
	apply                   bool
	source                  *sourceReader
	kafka                   observedcatalog.KafkaConfig
	index                   observedcatalog.TrajectDBConfig // direct mode
	limits                  observedcatalog.Limits
	pgDSN                   string
}

func parseOptions(args []string, getenv func(string) string) (options, error) {
	var cfg options
	var since, until string
	flags := flag.NewFlagSet("fi-observed-catalog-backfill", flag.ContinueOnError)
	flags.SetOutput(io.Discard)
	flags.StringVar(&cfg.project, "project", "", "one current project UUID; ownership is verified in PostgreSQL")
	flags.StringVar(&since, "since", "", "inclusive RFC3339 observation time")
	flags.StringVar(&until, "until", "", "exclusive RFC3339 observation time")
	flags.BoolVar(&cfg.apply, "apply", false, "publish observations to Kafka, or the index in direct mode (default: read-only preview)")
	flags.StringVar(&cfg.checkpointPath, "checkpoint", "", "local resumable progress file, required with --apply")
	flags.IntVar(&cfg.pageSize, "page-size", 64, "source identities per bounded page, 1..256")
	flags.IntVar(&cfg.maxPages, "max-pages", 100, "maximum pages per invocation; resume with the same checkpoint")
	flags.DurationVar(&cfg.delay, "page-delay", 100*time.Millisecond, "minimum pause between pages to yield to live traffic")
	if err := flags.Parse(args); err != nil {
		return cfg, err
	}
	if flags.NArg() != 0 {
		return cfg, errors.New("unexpected positional arguments")
	}
	id, err := uuid.Parse(cfg.project)
	if err != nil || id == uuid.Nil || id.String() != cfg.project {
		return cfg, errors.New("--project must be a canonical nonzero UUID")
	}
	cfg.since, err = time.Parse(time.RFC3339Nano, since)
	if err != nil {
		return cfg, errors.New("--since must be RFC3339")
	}
	cfg.until, err = time.Parse(time.RFC3339Nano, until)
	if err != nil || !cfg.since.Before(cfg.until) {
		return cfg, errors.New("--until must be RFC3339 and greater than --since")
	}
	cfg.since, cfg.until = cfg.since.UTC(), cfg.until.UTC()
	// The scan passes hours to the source as nanoseconds in 64 bits.
	if cfg.since.Before(time.Unix(0, 0)) || cfg.until.After(time.Unix(0, math.MaxInt64).Add(-time.Hour)) {
		return cfg, errors.New("--since and --until must be between 1970 and 2262")
	}
	if cfg.pageSize < 1 || cfg.pageSize > 256 || cfg.maxPages < 1 || cfg.delay < 0 || cfg.delay > time.Minute {
		return cfg, errors.New("invalid page bounds/delay")
	}
	if cfg.apply && cfg.checkpointPath == "" {
		return cfg, errors.New("--apply requires --checkpoint")
	}
	source, err := sourceConfigFromEnv(getenv)
	if err != nil {
		return cfg, err
	}
	if cfg.source, err = newSourceReader(source); err != nil {
		return cfg, err
	}
	cfg.pgDSN = getenv("FI_PG_DSN")
	if cfg.pgDSN == "" {
		return cfg, errors.New("FI_PG_DSN is required for current project ownership verification")
	}
	if cfg.apply {
		// The collector's own mode: Kafka where a consumer writes the index,
		// the index writer itself where the collector does (direct).
		switch getenv("FI_OBSERVED_CATALOG_MODE") {
		case "", "kafka":
			cfg.kafka, err = observedcatalog.KafkaConfigFromEnv(getenv)
		case "direct":
			cfg.index, err = observedcatalog.TrajectDBConfigFromEnv(getenv)
			if err == nil {
				_, err = observedcatalog.NewTrajectDBSink(cfg.index)
			}
		default:
			err = errors.New("--apply requires FI_OBSERVED_CATALOG_MODE kafka or direct")
		}
		if err != nil {
			return cfg, err
		}
	}
	cfg.limits, err = observedcatalog.LimitsFromEnv(getenv)
	if err != nil {
		return cfg, err
	}
	return cfg, nil
}

type scopeReader interface {
	Scope(context.Context, string) (observedcatalog.Scope, error)
}
type postgresScope struct{ conn *pgx.Conn }

func newPostgresScope(ctx context.Context, dsn string) (*postgresScope, error) {
	cfg, err := pgx.ParseConfig(dsn)
	if err != nil {
		return nil, errors.New("invalid PostgreSQL source configuration")
	}
	cfg.RuntimeParams["default_transaction_read_only"] = "on"
	cfg.RuntimeParams["statement_timeout"] = "10000"
	cfg.ConnectTimeout = 10 * time.Second
	conn, err := pgx.ConnectConfig(ctx, cfg)
	if err != nil {
		return nil, errors.New("PostgreSQL ownership connection failed")
	}
	return &postgresScope{conn}, nil
}

func (p *postgresScope) Scope(ctx context.Context, project string) (observedcatalog.Scope, error) {
	call, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	var scope observedcatalog.Scope
	err := p.conn.QueryRow(call, `SELECT p.organization_id::text, p.workspace_id::text, p.id::text
 FROM tracer_project p
 JOIN accounts_workspace w ON w.id = p.workspace_id AND w.organization_id = p.organization_id
 JOIN accounts_organization o ON o.id = p.organization_id
 WHERE p.id = $1::uuid AND NOT p.deleted AND NOT w.deleted AND w.is_active`, project).
		Scan(&scope.OrganizationID, &scope.WorkspaceID, &scope.ProjectID)
	if err != nil {
		return scope, errors.New("project ownership unavailable, deleted or projectless; no observations published")
	}
	return scope, nil
}

func scanBinding(cfg options, scope observedcatalog.Scope) string {
	// Never persist credentials. Include the destination to prevent resuming a
	// different Kafka cluster/topic with already-published progress.
	// The leading element versions the binding. It is 3 because the source is
	// TrajectDB and After holds only a trace and span id: a checkpoint written
	// by an older backfill cannot be resumed.
	binding := []any{3, cfg.source.url, cfg.source.database, scope, cfg.since, cfg.until, cfg.kafka.Brokers, cfg.kafka.Topic, cfg.limits}
	if cfg.index.URL != "" {
		// Direct writes bind the index instead.
		binding = append(binding, "direct", cfg.index.URL, cfg.index.Database)
	}
	data, _ := json.Marshal(binding)
	digest := sha256.Sum256(data)
	return hex.EncodeToString(digest[:])
}

// Apply the live writer's eligibility policy; unknown failures stay fatal.
func extractionPolicyExclusion(report observedcatalog.Report) (uint64, error) {
	if report.Complete && len(report.GapReasons) == 0 {
		return 0, nil
	}
	if report.PolicyExclusion() {
		return 1, nil // affected spans, not the number of omitted values
	}
	return 0, fmt.Errorf("source page has extraction gaps %v; no checkpoint advanced", report.GapReasons)
}

func buildPage(rows []map[string]any, scope observedcatalog.Scope, since, until time.Time, limits observedcatalog.Limits) (observedcatalog.Batch, pageReport, error) {
	var batches []observedcatalog.Batch
	var result pageReport
	for _, row := range rows {
		seen, err := time.Parse(observedcatalog.TimeLayout, fmt.Sprint(row["start_time"]))
		if err != nil {
			return observedcatalog.Batch{}, pageReport{}, errors.New("invalid source timestamp")
		}
		if seen.Before(since) || !seen.Before(until) {
			continue
		}
		if row["project_id"] != scope.ProjectID {
			return observedcatalog.Batch{}, pageReport{}, errors.New("source project does not match authorized project")
		}
		org, ok := row["org_id"].(string)
		if !ok || org != scope.OrganizationID {
			result.Quarantined = append(result.Quarantined, quarantinedSpan{
				Project: scope.ProjectID, Seen: seen.Format(observedcatalog.TimeLayout), Key: rowKey(row),
				Reason: "source_organization_mismatch_or_missing",
			})
			continue
		}
		batch, report, err := observedcatalog.Extract(observedcatalog.ScopedSpan{
			OrganizationID: scope.OrganizationID, WorkspaceID: scope.WorkspaceID, Row: row,
		}, limits)
		if err != nil {
			return observedcatalog.Batch{}, pageReport{}, err
		}
		excluded, err := extractionPolicyExclusion(report)
		if err != nil {
			return observedcatalog.Batch{}, pageReport{}, err
		}
		result.PolicyExclusions += excluded
		batches = append(batches, batch)
	}
	return observedcatalog.Merge(batches...), result, nil
}

// Replay newest hours first so recent suggestions arrive before older history.
// Scan progress is a checkpoint/receipt concern, not a picker-page verdict.
func lastHour(until time.Time) time.Time {
	bucket := until.Truncate(time.Hour)
	// --until is exclusive, so a value exactly on the hour selects no rows in
	// its own bucket.
	if bucket.Equal(until) {
		bucket = bucket.Add(-time.Hour)
	}
	return bucket
}

func runSpans(ctx context.Context, cfg options, scopes scopeReader, publisher observedcatalog.Publisher, output io.Writer) error {
	scope, err := scopes.Scope(ctx, cfg.project)
	if err != nil {
		return err
	}
	progress := checkpoint{Binding: scanBinding(cfg, scope), Hour: lastHour(cfg.until)}
	if cfg.apply {
		lock, err := lockCheckpoint(cfg.checkpointPath)
		if err != nil {
			return err
		}
		defer lock.Close()
		// Seed a fresh checkpoint at the newest bucket that can hold rows, not at
		// --until itself: an --until exactly on the hour selects no rows in its own
		// bucket, and seeding there puts the scan outside its own bounds.
		progress, err = loadCheckpoint(cfg.checkpointPath, progress.Binding, lastHour(cfg.until))
		if err != nil {
			return err
		}
		if progress.Hour.Before(cfg.since.Truncate(time.Hour).Add(-time.Hour)) || progress.Hour.After(lastHour(cfg.until)) {
			return errors.New("checkpoint hour is outside requested scan")
		}
	}
	encoder := json.NewEncoder(output)
	for pages := 0; pages < cfg.maxPages && !progress.Complete; pages++ {
		if err := ctx.Err(); err != nil {
			return err
		}
		rows, err := cfg.source.page(ctx, cfg.project, progress.Hour, progress.After, cfg.pageSize)
		if err != nil {
			return err
		}
		batch, report, err := buildPage(rows, scope, cfg.since, cfg.until, cfg.limits)
		if err != nil {
			return err
		}
		if report.PolicyExclusions > ^uint64(0)-progress.PolicyExclusionSpans || uint64(len(report.Quarantined)) > ^uint64(0)-progress.QuarantinedSpans {
			return errors.New("checkpoint policy exclusion count would overflow; page not published")
		}
		current, err := scopes.Scope(ctx, cfg.project)
		if err != nil || current != scope {
			return errors.New("project ownership changed during scan; page not published")
		}
		if cfg.apply {
			if err := recordQuarantine(cfg.checkpointPath+".quarantine.jsonl", report.Quarantined); err != nil {
				return fmt.Errorf("record rejected source identities: %w", err)
			}
		}
		if cfg.apply && !batch.Empty() {
			if err := publisher.Publish(ctx, batch); err != nil {
				return err
			}
		}
		progress.Pages++
		progress.Rows += uint64(len(rows))
		progress.PolicyExclusionSpans += report.PolicyExclusions
		progress.QuarantinedSpans += uint64(len(report.Quarantined))
		if len(rows) < cfg.pageSize {
			progress.Hour = progress.Hour.Add(-time.Hour)
			progress.After = spanKey{}
		} else {
			progress.After = rowKey(rows[len(rows)-1])
		}
		progress.Complete = progress.Hour.Before(cfg.since.Truncate(time.Hour))
		if cfg.apply {
			if err := saveCheckpoint(cfg.checkpointPath, progress); err != nil {
				return err
			}
		}
		receipt := map[string]any{"preview": !cfg.apply, "source_rows": len(rows), "keys": len(batch.Keys), "values": len(batch.Values), "scan_complete": progress.Complete, "pages_read": progress.Pages, "consumer_visibility_verified": false, "policy_exclusion_spans": report.PolicyExclusions, "quarantined_spans": len(report.Quarantined)}
		if cfg.apply {
			receipt["recorded_policy_exclusion_spans"] = progress.PolicyExclusionSpans
			receipt["recorded_quarantined_spans"] = progress.QuarantinedSpans
		}
		if err := encoder.Encode(receipt); err != nil {
			return err
		}
		if !progress.Complete && cfg.delay > 0 {
			timer := time.NewTimer(cfg.delay)
			select {
			case <-ctx.Done():
				timer.Stop()
				return ctx.Err()
			case <-timer.C:
			}
		}
	}
	if !progress.Complete {
		if !cfg.apply {
			// A preview keeps no checkpoint, so running it again starts over.
			hours := int(lastHour(cfg.until).Sub(cfg.since.Truncate(time.Hour))/time.Hour) + 1
			return fmt.Errorf("page budget reached (--max-pages %d); preview incomplete, and a preview keeps no checkpoint to resume: "+
				"raise --max-pages (this range has %d hours, each at least one page) or narrow --since/--until", cfg.maxPages, hours)
		}
		return errors.New("page budget reached; scan incomplete, resume the same checkpoint")
	}
	return nil
}

func main() {
	ctx, cancel := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer cancel()
	err := run(ctx, os.Args[1:], os.Getenv, os.Stdout)
	if errors.Is(err, flag.ErrHelp) {
		fmt.Fprint(os.Stdout, `Repair observed attributes using SELECT-only source access, publishing to Kafka
or, with FI_OBSERVED_CATALOG_MODE=direct, writing the index directly.

Preview spans:
  fi-observed-catalog-backfill --project UUID --since RFC3339 --until RFC3339
Apply/resume: add --apply --checkpoint /writable/progress.json
Bounds: --page-size 64 --max-pages 100 --page-delay 100ms
Every hour of the range takes at least one page. A preview keeps no checkpoint:
raise --max-pages to at least the range's hours or narrow it.

Project ownership is read with FI_PG_DSN. Spans are read with the collector's own
FI_TRAJECTDB_URL, FI_TRAJECTDB_API_KEY (or API_KEY_FILE) and FI_TRAJECTDB_DATABASE;
each can be overridden with the FI_OBSERVED_BACKFILL_ prefix instead of FI_, e.g.
FI_OBSERVED_BACKFILL_TRAJECTDB_API_KEY for a key that may only read.
Apply uses FI_OBSERVED_CATALOG_KAFKA_BROKERS and optional KAFKA_TOPIC/KAFKA_GROUP
with the same FI_OBSERVED_CATALOG_ prefix. With FI_OBSERVED_CATALOG_MODE=direct
(installs without Kafka) apply writes the index where the collector does:
FI_TRAJECTDB_*, or FI_OBSERVED_CATALOG_TRAJECTDB_* for a server of its own.
Live and backfill share FI_OBSERVED_CATALOG_MAX_KEYS_PER_SPAN and
FI_OBSERVED_CATALOG_MAX_ARRAY_MEMBERS_PER_SPAN.
Extraction policy limits omit ineligible suggestions, retaining eligible siblings.
Operator progress counts affected spans; malformed source and unknown failures
remain fatal. Increasing limits requires a new overlapping repair checkpoint.
Rows with missing or conflicting source organization are never published.
Apply records their identities in CHECKPOINT.quarantine.jsonl before advancing;
the checkpoint and page receipts count them separately from indexed spans.

Progress proves Kafka (or direct index write) acknowledgement, not consumer
visibility or complete source history. Re-run overlapping source ranges to
repair late-arriving spans.
`)
		return
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, "observed catalog backfill:", err)
		os.Exit(1)
	}
}

func run(ctx context.Context, args []string, getenv func(string) string, output io.Writer) error {
	cfg, err := parseOptions(args, getenv)
	if err != nil {
		return err
	}
	owner, err := newPostgresScope(ctx, cfg.pgDSN)
	if err != nil {
		return err
	}
	defer owner.conn.Close(context.Background())
	var publisher observedcatalog.Publisher
	if cfg.apply && cfg.index.URL != "" {
		publisher, err = observedcatalog.NewTrajectDBSink(cfg.index)
		if err != nil {
			return err
		}
	} else if cfg.apply {
		producer, err := observedcatalog.NewProducer(cfg.kafka)
		if err != nil {
			return err
		}
		defer producer.Close()
		publisher = producer
	}
	return runSpans(ctx, cfg, owner, publisher, output)
}
