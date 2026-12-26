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
	return u.tracingBillingMode(context.Background(), orgID)
}

// tracingBillingMode resolves the org's tracing billing mode ("storage" or
// "events"): local cache, shared Redis cache, then Postgres. Preserve the
// last known mode if the sources are unavailable; default to storage on cold start.
func (u *UsageEmitter) tracingBillingMode(ctx context.Context, orgID string) string {
	mode, _ := u.tracingBillingModeKnown(ctx, orgID)
	return mode
}

// tracingBillingModeKnown is tracingBillingMode, and reports known false
// when the mode fell back to "storage" because Postgres failed with no known
// mode for the org (no local entry). A missing row, or no Postgres at all, is
// a known storage default; a stale local mode served during an outage is known.
func (u *UsageEmitter) tracingBillingModeKnown(ctx context.Context, orgID string) (string, bool) {
	// A collision merely evicts the previous org; never use another org's mode.
	slot := maphash.String(u.modeSeed, orgID) % uint64(len(u.modes))
	u.modeMu.Lock()
	entry := u.modes[slot]
	u.modeMu.Unlock()
	stale := "storage"
	if entry.orgID == orgID {
		stale = entry.mode
		if time.Since(entry.at) < localBillingModeTTL {
			return stale, true
		}
	}
	remember := func(mode string) string {
		u.modeMu.Lock()
		u.modes[slot] = cachedBillingMode{orgID: orgID, mode: mode, at: time.Now()}
		u.modeMu.Unlock()
		return mode
	}
	cacheKey := "tracing_billing_mode:" + orgID
	// Redis commands each keep their short request deadline.
	redisCtx, cancel := context.WithTimeout(ctx, redisRequestTimeout)
	cached, err := u.rdb.Get(redisCtx, cacheKey).Result()
	cancel()
	if err == nil && cached != "" {
		return remember(cached), true
	}
	if err != nil && err != redis.Nil && entry.orgID == orgID {
		// Serve stale locally for a short retry window, but never overwrite a
		// concurrent refresh or another org that has since taken this slot.
		u.modeMu.Lock()
		if u.modes[slot] == entry {
			u.modes[slot].at = time.Now().Add(staleBillingModeRetry - localBillingModeTTL)
		}
		u.modeMu.Unlock()
		return stale, true
	}
	if u.pg == nil {
		return "storage", true
	}

	const q = `SELECT tracing_billing_mode FROM usage_organizationsubscription
		WHERE organization_id = $1 AND deleted = false LIMIT 1`

	mode := "storage"
	var got string
	// Only wait longer when no known mode can stand in for a slow read.
	pgTimeout := redisRequestTimeout
	if entry.orgID != orgID {
		pgTimeout = coldBillingModePGTimeout
	}
	pgCtx, pgCancel := context.WithTimeout(ctx, pgTimeout)
	defer pgCancel()
	if err := u.pg.QueryRow(pgCtx, q, orgID).Scan(&got); err != nil {
		if err != pgx.ErrNoRows {
			// Transient PG error: don't pin the storage fallback in the shared cache.
			u.log.Warn("tracing_billing_mode lookup failed", "err", err, "org", orgID)
			return stale, entry.orgID == orgID
		}
	} else if got != "" {
		mode = got
	}

	setCtx, setCancel := context.WithTimeout(ctx, redisRequestTimeout)
	defer setCancel()
	_ = u.rdb.SetEx(setCtx, cacheKey, mode, tracingBillingModeTTL).Err()
	return remember(mode), true
}
