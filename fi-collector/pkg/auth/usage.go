package auth

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"hash/maphash"
	"log/slog"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/redis/go-redis/v9"
)

const (
	usageStreamKey = "usage:events"
	// Eight batches absorb short stalls without growing process memory unboundedly.
	usageQueueSize      = 8 * usageBatchSize
	redisRequestTimeout = 100 * time.Millisecond
	// DefaultUsageMaxLen caps the stream when USAGE_EVENTS_MAX_LEN is unset:
	// at ~160 bytes an entry, ~160 MB while its consumer is behind or stopped.
	// The Python emitter's default (tfc/settings/settings.py) is the same.
	DefaultUsageMaxLen = 1_000_000
)

// UsageEmitter writes billing events to the Redis Stream consumed by
// the Temporal UsageConsumerWorkflow (Future AGI Cloud only). Same stream +
// schema as the Python emitter (ee/usage/services/emitter.py). Created
// unless USAGE_EVENTS_ENABLED=false, which every self-hosted install sets:
// without that consumer the stream only grows.
type UsageEmitter struct {
	rdb      *redis.Client
	pg       *pgxpool.Pool
	log      *slog.Logger
	maxLen   int64
	now      func() time.Time // dates request-time usage
	modeMu   sync.Mutex
	modeSeed maphash.Seed
	modes    [1024]cachedBillingMode
	worker   *usageWorker
}

type cachedBillingMode struct {
	orgID string
	mode  string
	at    time.Time
}

// NewUsageEmitter creates an emitter. Returns nil if rdb is nil (disabled).
// pg (read pool) resolves the org's tracing billing mode; nil → storage default.
// maxLen caps the stream (approximately); <= 0 → DefaultUsageMaxLen.
func NewUsageEmitter(rdb *redis.Client, pg *pgxpool.Pool, log *slog.Logger, maxLen int64) *UsageEmitter {
	if rdb == nil {
		return nil
	}
	if maxLen <= 0 {
		maxLen = DefaultUsageMaxLen
	}
	return &UsageEmitter{rdb: rdb, pg: pg, log: log, maxLen: maxLen, now: time.Now, modeSeed: maphash.MakeSeed()}
}

// Namespace for deterministic billing event_ids (re-poll → same id → consumer dedups).
var billingDedupNS = uuid.MustParse("a7c3e1f0-5d29-4b6a-8c14-9f2b0e6d3a71")

// billingEventID is deterministic per dedupKey so re-polls dedup to a single
// event even if the org's billing mode flips between polls; empty dedupKey →
// random id (a request with several traces).
func billingEventID(dedupKey string) string {
	if dedupKey == "" {
		return uuid.New().String()
	}
	return uuid.NewSHA1(billingDedupNS, []byte(dedupKey)).String()
}

// UsageOwner is whom an event is for: the org that is billed, and the
// workspace of the key that sent the traces. The consumer keeps the workspace
// with the event, so that usage can be shown for each workspace; it reads it
// from properties.workspace_id, as the Python emitter writes it.
type UsageOwner struct {
	OrgID       string
	WorkspaceID string
	// Reservation, when set, held the request's bytes since it was admitted
	// (ReserveIngestBytes); it ends when they are counted, in the month they
	// were admitted in.
	Reservation *IngestReservation
}

// withWorkspace adds the workspace to an event's properties, a JSON object.
// Without one the properties stay byte for byte as they are.
func withWorkspace(properties, workspaceID string) string {
	if workspaceID == "" {
		return properties
	}
	id, err := json.Marshal(workspaceID)
	if err != nil {
		return properties
	}
	return properties[:len(properties)-1] + `,"workspace_id":` + string(id) + "}"
}

// EmitIngestion is EmitIngestionFor without a workspace.
func (u *UsageEmitter) EmitIngestion(orgID string, numTraces, numSpans int, payloadBytes int64, dedupKey string) {
	u.EmitIngestionFor(UsageOwner{OrgID: orgID}, numTraces, numSpans, payloadBytes, dedupKey)
}

// EmitIngestionFor records usage for the ONE dimension the org is billed on,
// resolved from its tracing_billing_mode: storage mode → observe_add (bytes);
// events mode → tracing_event (traces+spans). Non-empty dedupKey → deterministic
// event_ids so re-exports bill once. Fire-and-forget; errors logged, not returned.
func (u *UsageEmitter) EmitIngestionFor(owner UsageOwner, numTraces, numSpans int, payloadBytes int64, dedupKey string) {
	orgID := owner.OrgID
	if u == nil {
		return
	}

	// Bind the billing dimension to acceptance, not to the time a queued
	// write reaches Redis. A fresh mode needs no network round-trip.
	mode := u.ingestionBillingMode(orgID)
	nowTime := u.now().UTC()
	now := nowTime.Format(time.RFC3339)
	var counter *ingestBytesDelta
	if payloadBytes > 0 {
		counter = newIngestBytesDelta(orgID, nowTime, payloadBytes, owner.Reservation)
	}
	u.submitWithCounter(func() map[string]any {
		if mode == "storage" {
			if payloadBytes > 0 {
				return map[string]any{
					"event_id":   billingEventID(dedupKey),
					"org_id":     orgID,
					"event_type": "observe_add",
					"timestamp":  now,
					"amount":     strconv.FormatInt(payloadBytes, 10),
					"properties": withWorkspace(fmt.Sprintf(`{"spans":%d,"source":"fi-collector","payload_bytes":%d,"raw_bytes":%d,"stored_bytes":%d}`, numSpans, payloadBytes, payloadBytes, payloadBytes), owner.WorkspaceID),
				}
			}
			return nil
		}

		// events mode: bill on traces+spans while recording byte telemetry for
		// extended retention measurement and byte-cap accounting.
		tracingUnits := numTraces + numSpans
		if tracingUnits > 0 {
			return map[string]any{
				"event_id":   billingEventID(dedupKey),
				"org_id":     orgID,
				"event_type": "tracing_event",
				"timestamp":  now,
				"amount":     strconv.Itoa(tracingUnits),
				"properties": withWorkspace(fmt.Sprintf(`{"traces":%d,"source":"fi-collector","payload_bytes":%d,"raw_bytes":%d,"stored_bytes":%d}`, tracingUnits, payloadBytes, payloadBytes, payloadBytes), owner.WorkspaceID),
			}
		}
		return nil
	}, counter)
}

func (u *UsageEmitter) xaddArgs(fields map[string]any) *redis.XAddArgs {
	return &redis.XAddArgs{
		Stream: usageStreamKey,
		MaxLen: u.maxLen,
		Approx: true,
		Values: fields,
	}
}

var errNoEntryID = errors.New("XADD returned no entry id")

// xaddErr is nil only when Redis confirmed the event with its entry id. A
// command that got no reply can be without an error of its own.
func xaddErr(cmd *redis.StringCmd) error {
	if err := cmd.Err(); err != nil {
		return err
	}
	if strings.TrimSpace(cmd.Val()) == "" {
		return errNoEntryID
	}
	return nil
}

// ResolveTracingBillingMode resolves the org's tracing billing mode as
// EmitIngestion does (the same local cache and per-source deadlines). known
// is false only when no known mode exists for the org and Postgres failed
// (EmitIngestion then bills storage, and does not cache it).
func (u *UsageEmitter) ResolveTracingBillingMode(orgID string) (mode string, known bool) {
	if u == nil {
		return "storage", true
	}
	return u.tracingBillingModeKnown(context.Background(), orgID)
}
