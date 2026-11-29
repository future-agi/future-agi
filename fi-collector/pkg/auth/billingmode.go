package auth

import (
	"context"
	"hash/maphash"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/redis/go-redis/v9"
)

// tracingBillingModeTTL matches the Python emitter's cache (ee.usage) so both
// services share the same tracing_billing_mode:{org} key.
const tracingBillingModeTTL = 5 * time.Minute

const localBillingModeTTL = 30 * time.Second
const staleBillingModeRetry = 3 * time.Second

const coldBillingModePGTimeout = 2 * time.Second

func (u *UsageEmitter) ingestionBillingMode(orgID string) string {
	ctx, cancel := context.WithTimeout(context.Background(), 2*redisRequestTimeout)
	defer cancel()
	return u.tracingBillingMode(ctx, orgID)
}

// tracingBillingMode resolves the org's tracing billing mode ("storage" or
// "events"): local cache, shared Redis cache, then Postgres. Preserve the
// last known mode if the sources are unavailable; default to storage on cold start.
func (u *UsageEmitter) tracingBillingMode(ctx context.Context, orgID string) string {
	// A collision merely evicts the previous org; never use another org's mode.
	slot := maphash.String(u.modeSeed, orgID) % uint64(len(u.modes))
	u.modeMu.Lock()
	entry := u.modes[slot]
	u.modeMu.Unlock()
	stale := "storage"
	if entry.orgID == orgID {
		stale = entry.mode
		if time.Since(entry.at) < localBillingModeTTL {
			return stale
		}
	}
	remember := func(mode string) string {
		u.modeMu.Lock()
		u.modes[slot] = cachedBillingMode{orgID: orgID, mode: mode, at: time.Now()}
		u.modeMu.Unlock()
		return mode
	}
	cacheKey := "tracing_billing_mode:" + orgID
	// Reserve part of a cold lookup budget for the authoritative Postgres fallback.
	redisCtx, cancel := context.WithTimeout(ctx, redisRequestTimeout)
	cached, err := u.rdb.Get(redisCtx, cacheKey).Result()
	cancel()
	if err == nil && cached != "" {
		return remember(cached)
	}
	if err != nil && err != redis.Nil && entry.orgID == orgID {
		// Serve stale locally for a short retry window, but never overwrite a
		// concurrent refresh or another org that has since taken this slot.
		u.modeMu.Lock()
		if u.modes[slot] == entry {
			u.modes[slot].at = time.Now().Add(staleBillingModeRetry - localBillingModeTTL)
		}
		u.modeMu.Unlock()
		return stale
	}
	if u.pg == nil {
		return "storage"
	}

	const q = `SELECT tracing_billing_mode FROM usage_organizationsubscription
		WHERE organization_id = $1 AND deleted = false LIMIT 1`

	mode := "storage"
	var got string
	// A cold lookup is rare and authoritative; don't let the short Redis
	// request budget turn a slow read into a guessed storage dimension. Preserve
	// cancellation only through the explicit lookup timeout.
	pgCtx, pgCancel := context.WithTimeout(context.WithoutCancel(ctx), coldBillingModePGTimeout)
	defer pgCancel()
	if err := u.pg.QueryRow(pgCtx, q, orgID).Scan(&got); err != nil {
		if err != pgx.ErrNoRows {
			// Transient PG error: don't pin the storage fallback in the shared cache.
			u.log.Warn("tracing_billing_mode lookup failed", "err", err, "org", orgID)
			return stale
		}
	} else if got != "" {
		mode = got
	}

	_ = u.rdb.SetEx(ctx, cacheKey, mode, tracingBillingModeTTL).Err()
	return remember(mode)
}
