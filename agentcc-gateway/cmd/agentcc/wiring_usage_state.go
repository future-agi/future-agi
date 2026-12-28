package main

import (
	"context"
	"log/slog"
	"regexp"
	"sync/atomic"
	"time"

	quotaplugin "github.com/futureagi/agentcc-gateway/internal/plugins/quota"
)

// usageStateMarkKey is the key under which the platform keeps a random mark in
// the Redis that it writes usage pauses and limits to.
const usageStateMarkKey = "usage_state:mark"

// usageStateSayAgain is how often the log says that the pauses are not found.
const usageStateSayAgain = 24 * time.Hour

var usageStateMark = regexp.MustCompile(`^[0-9a-f]{32}$`)

// usageStateWatch finds out whether the gateway reads usage pauses where the
// platform writes them. The platform sends its mark with the org configs. When
// the mark is not in the Redis that the quota plugin reads, no pause arrives,
// and nothing else would tell. The watch only says so, in the log and on
// /readyz. It changes nothing that the gateway does.
type usageStateWatch struct {
	quota   *quotaplugin.Plugin // nil without Redis
	missing atomic.Bool
	said    time.Time
	now     func() time.Time
	warn    func(msg string, args ...any)
}

func newUsageStateWatch(quota *quotaplugin.Plugin) *usageStateWatch {
	return &usageStateWatch{quota: quota, now: time.Now, warn: slog.Warn}
}

// look runs after every load of the org configs, one at a time.
func (w *usageStateWatch) look(ctx context.Context, mark string) {
	if !usageStateMark.MatchString(mark) {
		return // the platform counts no usage, is older than this, or its Redis is away
	}
	if w.quota != nil {
		value, err := w.quota.Value(ctx, usageStateMarkKey)
		if err != nil {
			return // that Redis does not answer, so nothing is known: the next load looks again
		}
		if value == mark {
			w.missing.Store(false)
			w.said = time.Time{}
			return
		}
	}
	w.missing.Store(true)
	if now := w.now(); w.said.IsZero() || now.Sub(w.said) >= usageStateSayAgain {
		w.said = now
		w.warn("an organization whose usage is paused is still served: the platform writes usage pauses to a Redis that this gateway does not read; " +
			"set AGENTCC_QUOTA_REDIS_URL to the REDIS_URL of the backend")
	}
}
