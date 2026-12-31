package pricing

import (
	"context"
	"crypto/hmac"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"log/slog"
	"strings"
	"sync"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
	"github.com/redis/go-redis/v9"
)

const pricingInvalidateChannel = "fi:pricing:invalidate"

// rowQuerier is the subset of *pgxpool.Pool we need. Local interface keeps
// the package testable without a live Postgres.
type rowQuerier interface {
	QueryRow(ctx context.Context, sql string, args ...any) pgx.Row
}

// Matches Django's custom-rate lookup (tracer/utils/otel.py): among the
// organization's live rows visible from the span's workspace under
// workspace_scope_q (tfc/utils/base_model.py), the row for the exact name,
// else the best row whose match_pattern covers the name (* is the only
// wildcard): higher match_priority, then longer literal prefix, then older
// row. A default workspace also sees other default workspaces' rows and the
// organization's rows with no workspace; any other workspace sees only its
// own rows. A workspace outside the organization sees nothing. deleted=false
// mirrors Django's soft-delete manager, not a uniqueness constraint.
const customPricingFrom = `
FROM model_hub_customaimodel m
JOIN accounts_workspace w ON w.id = $3 AND w.organization_id = $1
LEFT JOIN accounts_workspace mw ON mw.id = m.workspace_id
WHERE m.organization_id = $1 AND m.deleted = false
  AND (m.user_model_id = $2
       OR (m.match_pattern <> '' AND $2 LIKE
           replace(replace(replace(replace(m.match_pattern,
             '\', '\\'), '%', '\%'), '_', '\_'), '*', '%')))
  AND (m.workspace_id = w.id
       OR (w.is_default AND (m.workspace_id IS NULL
            OR (mw.is_default AND mw.organization_id = w.organization_id))))
ORDER BY (m.user_model_id = $2) DESC, m.match_priority DESC,
         length(split_part(m.match_pattern, '*', 1)) DESC, m.created_at ASC
LIMIT 1`

// customPricingQuery reads the model's own rates and its dated prices
// (CustomAIModelPrice), oldest first.
const customPricingQuery = `
SELECT m.input_token_cost, m.output_token_cost,
  ARRAY(SELECT p.effective_from FROM model_hub_customaimodelprice p
        WHERE p.custom_model_id = m.id ORDER BY p.effective_from),
  ARRAY(SELECT p.input_token_cost FROM model_hub_customaimodelprice p
        WHERE p.custom_model_id = m.id ORDER BY p.effective_from),
  ARRAY(SELECT p.output_token_cost FROM model_hub_customaimodelprice p
        WHERE p.custom_model_id = m.id ORDER BY p.effective_from)` + customPricingFrom

// customPricingOwnRatesQuery reads the model's own rates only.
const customPricingOwnRatesQuery = `
SELECT m.input_token_cost, m.output_token_cost` + customPricingFrom

type customEntry struct {
	inPerMillion, outPerMillion float64
	froms                       []time.Time
	ins, outs                   []float64
	found                       bool
	expires                     time.Time
}

// ratesAt returns the rates in effect at an instant, selected as Django's
// CustomAIModel.price_at does: the latest dated price that began by then,
// else the earliest. Without dated prices they are the model's own rates. A
// zero instant is absent: the rates in effect at the clock.
func (e customEntry) ratesAt(at time.Time) (in, out float64) {
	i := len(e.froms) - 1
	if i < 0 || len(e.ins) != len(e.froms) || len(e.outs) != len(e.froms) {
		return e.inPerMillion, e.outPerMillion
	}
	if at.IsZero() {
		at = clock()
	}
	for i > 0 && at.Before(e.froms[i]) {
		i--
	}
	return e.ins[i], e.outs[i]
}

// errTTL bounds how long a transient DB failure is cached, distinct from the
// (much longer) positive/negative-result TTL. Django never cached errors —
// every unknown-model span retried the query — but that's a blocking DB call
// on the hot ingestion path, so during a PG outage it would multiply into a
// query storm. We deviate: cache the failure briefly so at most one query
// (and one Warn) per (org,model) fires every 45s. Worst case, custom-priced
// spans read cost 0 for up to 45s after PG recovers.
const errTTL = 45 * time.Second

// pgQueryTimeout bounds the detached PG lookup (see Cost). 500ms is well
// above a healthy query's latency but short enough that a wedged PG doesn't
// hold the query goroutine open indefinitely.
const pgQueryTimeout = 500 * time.Millisecond

// cacheSweepThreshold triggers an expired-entry sweep on the write path once
// the cache grows this large. Live (org,model) cardinality bounds
// steady-state size well below this in practice; the sweep exists only to
// reclaim space from entries whose TTL has passed (dead weight), not to cap
// live cardinality.
const cacheSweepThreshold = 8192

// CustomPricing resolves per-org model prices from PG with a TTL cache keyed
// by organization, workspace and model, the scope the query reads. Django's
// write path evicts entries over fi:pricing:invalidate, and the TTL bounds
// staleness if a pub/sub message is missed. Like Django, it keys the cache by
// a keyed digest of the model name instead of the name; the key is random per
// process.
type CustomPricing struct {
	db        rowQuerier
	ttl       time.Duration
	log       *slog.Logger
	digestKey [32]byte

	mu    sync.RWMutex
	epoch uint64
	cache map[string]customEntry
}

func NewCustomPricing(db rowQuerier, ttl time.Duration, log *slog.Logger) *CustomPricing {
	c := &CustomPricing{db: db, ttl: ttl, log: log, cache: map[string]customEntry{}}
	// crypto/rand.Read does not return an error; it stops the process when
	// the system source fails.
	_, _ = rand.Read(c.digestKey[:])
	return c
}

// modelDigest is the keyed digest of model that stands in for the name in
// the cache and, for a project whose values are scrubbed, in logs.
func (c *CustomPricing) modelDigest(model string) []byte {
	mac := hmac.New(sha256.New, c.digestKey[:])
	mac.Write([]byte(model))
	return mac.Sum(nil)
}

// cacheKey is the cache key for the model's price as seen from workspaceID.
func (c *CustomPricing) cacheKey(orgID, workspaceID, model string) string {
	return orgID + "\x00" + workspaceID + "\x00" + string(c.modelDigest(model))
}

type hiddenModelNameKey struct{}

// withHiddenModelName marks a lookup whose model name must not be logged:
// the span's project has PII redaction on, and the name is the one it was
// sent with.
func withHiddenModelName(ctx context.Context) context.Context {
	return context.WithValue(ctx, hiddenModelNameKey{}, true)
}

func modelNameHidden(ctx context.Context) bool {
	hidden, _ := ctx.Value(hiddenModelNameKey{}).(bool)
	return hidden
}

// InvalidateOrg drops every cached entry for orgID and advances epoch so an
// in-flight lookup that started before the invalidation will not store a stale
// entry back into the cache.
func (c *CustomPricing) InvalidateOrg(orgID string) {
	if c == nil || orgID == "" {
		return
	}
	prefix := orgID + "\x00"
	c.mu.Lock()
	for k := range c.cache {
		if strings.HasPrefix(k, prefix) {
			delete(c.cache, k)
		}
	}
	c.epoch++
	c.mu.Unlock()
}

// WatchInvalidations subscribes to fi:pricing:invalidate and evicts cached
// custom model prices for the named organization. Returns when ctx is done;
// no-op when c or rdb is nil.
func (c *CustomPricing) WatchInvalidations(ctx context.Context, rdb *redis.Client) {
	if c == nil || rdb == nil {
		return
	}
	pubsub := rdb.Subscribe(ctx, pricingInvalidateChannel)
	defer pubsub.Close()

	for {
		select {
		case msg, ok := <-pubsub.Channel():
			if !ok {
				return
			}
			var payload struct {
				OrganizationID string `json:"organization_id"`
			}
			if err := json.Unmarshal([]byte(msg.Payload), &payload); err != nil || payload.OrganizationID == "" {
				if c.log != nil {
					c.log.Warn("ignoring malformed pricing invalidation payload")
				}
				continue
			}
			c.InvalidateOrg(payload.OrganizationID)
		case <-ctx.Done():
			return
		}
	}
}

// Cost applies the configured USD rates per million input and output tokens,
// or the legacy per-thousand units when perMillion is false. The rates are
// those in effect at the instant at (pricedAt gives a span's). It returns
// ok=false when no price for this model is visible from workspaceID, and
// without a workspace it reads nothing: one workspace's price never prices
// another workspace's span.
func (c *CustomPricing) Cost(
	ctx context.Context, orgID, workspaceID, model string, promptTokens, completionTokens int32, perMillion bool, at time.Time,
) (float64, bool) {
	if orgID == "" || workspaceID == "" {
		return 0, false
	}
	key := c.cacheKey(orgID, workspaceID, model)

	c.mu.RLock()
	e, hit := c.cache[key]
	epoch := c.epoch
	c.mu.RUnlock()

	if !hit || time.Now().After(e.expires) {
		// Detach from the caller's (request) context: a client-cancelled
		// export request must not stall this PG lookup, and it must not
		// poison the 45s negative/error cache entry with a query that was
		// never really given a chance to complete. qctx keeps span
		// deadlines/values-free cancellation off the query, bounded by its
		// own timeout instead.
		qctx, cancel := context.WithTimeout(context.WithoutCancel(ctx), pgQueryTimeout)
		var row customEntry
		ttl := c.ttl
		err := c.db.QueryRow(qctx, customPricingQuery, orgID, model, workspaceID).
			Scan(&row.inPerMillion, &row.outPerMillion, &row.froms, &row.ins, &row.outs)
		var refused *pgconn.PgError
		if errors.As(err, &refused) {
			// PG answered but refused the statement, as a database without the
			// price history table does: price by the model's own rates and ask
			// for the history again after errTTL.
			c.logLookupFailure(ctx, orgID, workspaceID, model, err)
			row, ttl = customEntry{}, errTTL
			err = c.db.QueryRow(qctx, customPricingOwnRatesQuery, orgID, model, workspaceID).
				Scan(&row.inPerMillion, &row.outPerMillion)
		}
		cancel()
		switch {
		case err == nil:
			e = row
			e.found, e.expires = true, time.Now().Add(ttl)
		case errors.Is(err, pgx.ErrNoRows):
			e = customEntry{found: false, expires: time.Now().Add(c.ttl)}
		default:
			// Transient DB failure: log and cache briefly (errTTL) so the
			// hot path doesn't re-query — and re-Warn — for every span until
			// PG recovers. See errTTL comment for the tradeoff.
			c.logLookupFailure(ctx, orgID, workspaceID, model, err)
			e = customEntry{found: false, expires: time.Now().Add(errTTL)}
		}
		c.mu.Lock()
		if len(c.cache) >= cacheSweepThreshold {
			// Reclaim dead entries before growing further. Live
			// (org,model) cardinality bounds steady-state size; this only
			// clears entries whose TTL has already passed.
			now := time.Now()
			for k, v := range c.cache {
				if now.After(v.expires) {
					delete(c.cache, k)
				}
			}
		}
		if c.epoch == epoch {
			c.cache[key] = e
		}
		c.mu.Unlock()
	}

	if !e.found {
		return 0, false
	}
	// The cache contains raw configured rates; the caller picks the units.
	unit := 1_000.0
	if perMillion {
		unit = 1_000_000
	}
	in, out := e.ratesAt(at)
	return float64(promptTokens)*(in/unit) + float64(completionTokens)*(out/unit), true
}

// logLookupFailure logs a failed lookup. For a project whose values are
// scrubbed, the model is logged as a keyed digest, and the error text does
// not repeat the name.
func (c *CustomPricing) logLookupFailure(ctx context.Context, orgID, workspaceID, model string, err error) {
	if !modelNameHidden(ctx) {
		c.log.Warn("custom pricing lookup failed", "org", orgID, "workspace", workspaceID, "err", err)
		return
	}
	text := err.Error()
	if model != "" {
		text = strings.ReplaceAll(text, model, "[model]")
	}
	c.log.Warn("custom pricing lookup failed", "org", orgID, "workspace", workspaceID,
		"model_digest", hex.EncodeToString(c.modelDigest(model)[:8]), "err", text)
}
