package quota

import (
	"context"
	"fmt"
	"log/slog"
	"math"
	"net/http"
	"strconv"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
	"github.com/redis/go-redis/v9"
)

const redisCmdTimeout = 200 * time.Millisecond

// What a refused caller is told, on the model routes and for a tool call.
const (
	TotalSpendPausedMessage = "Gateway requests paused — monthly total spend cap reached. Adjust your spend limit or contact support."
	StateUnavailableMessage = "Unable to verify organization quota and spend-cap state. Retry shortly."
)

type RedisClient interface {
	Get(ctx context.Context, key string) *redis.StringCmd
	Pipeline() redis.Pipeliner
}

type Plugin struct {
	rdb     RedisClient
	enabled bool
}

func New(rdb RedisClient, enabled bool) *Plugin {
	return &Plugin{rdb: rdb, enabled: enabled}
}

func (p *Plugin) Name() string { return "quota" }

// Check reads the Redis as a request does: nil when it answers.
func (p *Plugin) Check(ctx context.Context) error {
	if err := p.rdb.Get(ctx, "quota:check").Err(); err != nil && err != redis.Nil {
		return err
	}
	return nil
}

// SpendPaused reports whether the platform has paused what the org spends: its
// model credits (managed_spend) or everything (total_spend).
func (p *Plugin) SpendPaused(ctx context.Context, orgID string) (bool, error) {
	ctx, cancel := context.WithTimeout(ctx, redisCmdTimeout)
	defer cancel()

	pipe := p.rdb.Pipeline()
	credits := pipe.Get(ctx, fmt.Sprintf("pause:%s:managed_spend", orgID))
	total := pipe.Get(ctx, fmt.Sprintf("pause:%s:total_spend", orgID))
	if err := readPauses(ctx, pipe, credits, total); err != nil {
		return false, err
	}
	return credits.Val() != "" || total.Val() != "", nil
}

// TotalSpendPaused reports whether the platform has paused everything the org
// spends. A pause of its model credits alone is not one.
func (p *Plugin) TotalSpendPaused(ctx context.Context, orgID string) (bool, error) {
	ctx, cancel := context.WithTimeout(ctx, redisCmdTimeout)
	defer cancel()

	total, err := p.rdb.Get(ctx, fmt.Sprintf("pause:%s:total_spend", orgID)).Result()
	if err == redis.Nil {
		return false, nil
	}
	return total != "", err
}

// readPauses runs pipe and fails when one of the pauses in it was not read.
// Exec returns the first error only, which is redis.Nil for a missing key, and
// hides a connection that broke after it.
func readPauses(ctx context.Context, pipe redis.Pipeliner, pauses ...*redis.StringCmd) error {
	_, err := pipe.Exec(ctx)
	for _, pause := range pauses {
		if err == nil || err == redis.Nil {
			err = pause.Err()
		}
	}
	if err == redis.Nil {
		return nil
	}
	return err
}

// Priority 33: after auth (20), whose org it reads, and RBAC (30); before the
// guardrails (34), the response cache (35) and the budget (40). An org the
// quota refuses (its free-tier request limit reached, or paused when its
// budget limit is reached) is refused before any check reads its requests:
// a check would spend its work, and an external or FutureAGI check its call,
// on a request that is not served, and a request both refused here and
// blocked by a check gets this 429, which says why the org is refused.
func (p *Plugin) Priority() int { return 33 }

func (p *Plugin) ProcessRequest(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	if !p.enabled || p.rdb == nil {
		return pipeline.ResultContinue()
	}

	orgID := rc.Metadata[tenant.MetadataKeyOrgID]
	if orgID == "" {
		return pipeline.ResultContinue()
	}

	period := time.Now().UTC().Format("2006-01")
	quotaKey := fmt.Sprintf("quota:%s:gateway_requests", orgID)
	usageKey := fmt.Sprintf("usage:%s:gateway_requests:%s", orgID, period)
	pauseKey := fmt.Sprintf("pause:%s:gateway_requests", orgID)
	totalSpendPauseKey := fmt.Sprintf("pause:%s:total_spend", orgID)

	ctx, cancel := context.WithTimeout(context.Background(), redisCmdTimeout)
	defer cancel()

	pipe := p.rdb.Pipeline()
	quotaCmd := pipe.Get(ctx, quotaKey)
	usageCmd := pipe.Get(ctx, usageKey)
	pauseCmd := pipe.Get(ctx, pauseKey)
	totalSpendPauseCmd := pipe.Get(ctx, totalSpendPauseKey)
	if err := readPauses(ctx, pipe, pauseCmd, totalSpendPauseCmd); err != nil {
		slog.Warn("quota redis pipeline error, failing closed", "error", err, "org_id", orgID)
		return pipeline.ResultError(&models.APIError{
			Status:     http.StatusServiceUnavailable,
			Type:       models.ErrTypeServer,
			Code:       "budget_state_unavailable",
			Message:    StateUnavailableMessage,
			RetryAfter: "1",
		})
	}

	if pauseVal, _ := pauseCmd.Result(); pauseVal != "" {
		return pipeline.ResultError(&models.APIError{
			Status:  http.StatusTooManyRequests,
			Type:    models.ErrTypeRateLimit,
			Code:    "usage_paused",
			Message: "Gateway requests paused — budget limit reached. Adjust your budget or contact support.",
		})
	}
	if totalPauseVal, _ := totalSpendPauseCmd.Result(); totalPauseVal != "" {
		return pipeline.ResultError(&models.APIError{
			Status:  http.StatusTooManyRequests,
			Type:    models.ErrTypeRateLimit,
			Code:    "usage_paused",
			Message: TotalSpendPausedMessage,
		})
	}

	// The published limit expires an hour after the org's last usage event, for
	// paid plans too, so a missing one says nothing about the plan. Admit the
	// request: metering it publishes the limit again.
	limit, known := parseCount(quotaCmd)
	if !known || limit < 0 {
		return pipeline.ResultContinue()
	}

	// The limit is a monthly allowance, so only this month's requests count.
	current, _ := parseCount(usageCmd)

	if current >= limit {
		return pipeline.ResultError(&models.APIError{
			Status:  http.StatusTooManyRequests,
			Type:    models.ErrTypeRateLimit,
			Code:    "quota_exceeded",
			Message: fmt.Sprintf("Free tier gateway request limit reached (%d / %d). Upgrade to a paid plan to continue.", current, limit),
		})
	}

	return pipeline.ResultContinue()
}

// parseCount reads a whole number that the billing service stores as a float
// string ("100000.0"). ok is false for a missing or unreadable value.
func parseCount(cmd *redis.StringCmd) (count int64, ok bool) {
	raw, err := cmd.Result()
	if err != nil {
		return 0, false
	}
	f, err := strconv.ParseFloat(strings.TrimSpace(raw), 64)
	if err != nil || math.IsNaN(f) || math.IsInf(f, 0) {
		return 0, false
	}
	return int64(f), true
}

func (p *Plugin) ProcessResponse(_ context.Context, _ *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}
