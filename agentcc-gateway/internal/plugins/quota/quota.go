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

const (
	defaultFreeGatewayLimit = 100000
	// Allow enough headroom for a cold/new Redis connection (handshake + pipeline
	// command) when Redis answers slowly, while still failing closed promptly if
	// Redis hangs.
	redisCmdTimeout = 1 * time.Second
)

type RedisClient interface {
	Get(ctx context.Context, key string) *redis.StringCmd
	Pipeline() redis.Pipeliner
}

type Plugin struct {
	rdb     RedisClient
	enabled bool
	timeout time.Duration
}

func New(rdb RedisClient, enabled bool) *Plugin {
	return &Plugin{rdb: rdb, enabled: enabled, timeout: redisCmdTimeout}
}

func (p *Plugin) cmdTimeout() time.Duration {
	if p.timeout > 0 {
		return p.timeout
	}
	return redisCmdTimeout
}

func (p *Plugin) Name() string { return "quota" }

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
	// The non-expiring Developer lifetime counter EE writes (OME-1595).
	lifetimeKey := fmt.Sprintf("usage:%s:gateway_requests:lifetime", orgID)
	pauseKey := fmt.Sprintf("pause:%s:gateway_requests", orgID)
	totalSpendPauseKey := fmt.Sprintf("pause:%s:total_spend", orgID)

	ctx, cancel := context.WithTimeout(context.Background(), p.cmdTimeout())
	defer cancel()

	pipe := p.rdb.Pipeline()
	quotaCmd := pipe.Get(ctx, quotaKey)
	usageCmd := pipe.Get(ctx, usageKey)
	lifetimeCmd := pipe.Get(ctx, lifetimeKey)
	pauseCmd := pipe.Get(ctx, pauseKey)
	totalSpendPauseCmd := pipe.Get(ctx, totalSpendPauseKey)
	_, err := pipe.Exec(ctx)
	if err != nil && err != redis.Nil {
		slog.Warn("quota redis pipeline error, failing closed", "error", err, "org_id", orgID)
		return pipeline.ResultError(&models.APIError{
			Status:     http.StatusServiceUnavailable,
			Type:       models.ErrTypeServer,
			Code:       "budget_state_unavailable",
			Message:    "Unable to verify organization quota and spend-cap state. Retry shortly.",
			RetryAfter: "1",
		})
	}

	if pauseVal, _ := pauseCmd.Result(); pauseVal != "" {
		return pipeline.ResultError((&models.APIError{
			Status:  http.StatusTooManyRequests,
			Type:    models.ErrTypeRateLimit,
			Code:    "usage_paused",
			Message: "Gateway requests paused — budget limit reached. Adjust your budget or contact support.",
		}).MarkLimitRefusal())
	}
	if totalPauseVal, _ := totalSpendPauseCmd.Result(); totalPauseVal != "" {
		return pipeline.ResultError((&models.APIError{
			Status:  http.StatusTooManyRequests,
			Type:    models.ErrTypeRateLimit,
			Code:    "usage_paused",
			Message: "Gateway requests paused — monthly total spend cap reached. Adjust your spend limit or contact support.",
		}).MarkLimitRefusal())
	}

	limit := int64(defaultFreeGatewayLimit)
	if quotaVal, err := quotaCmd.Result(); err == nil {
		if f, parseErr := strconv.ParseFloat(strings.TrimSpace(quotaVal), 64); parseErr == nil && !math.IsNaN(f) && !math.IsInf(f, 0) {
			parsed := int64(f)
			if parsed < 0 {
				return pipeline.ResultContinue()
			}
			limit = parsed
		}
	}

	var current int64
	// Prefer the lifetime counter over the monthly key when EE has written it,
	// so a Developer org's allowance does not reset at the month boundary.
	if lifetimeVal, err := lifetimeCmd.Result(); err == nil && strings.TrimSpace(lifetimeVal) != "" {
		if f, parseErr := strconv.ParseFloat(strings.TrimSpace(lifetimeVal), 64); parseErr == nil && !math.IsNaN(f) && !math.IsInf(f, 0) {
			current = int64(f)
		}
	} else if usageVal, err := usageCmd.Result(); err == nil {
		if f, parseErr := strconv.ParseFloat(strings.TrimSpace(usageVal), 64); parseErr == nil && !math.IsNaN(f) && !math.IsInf(f, 0) {
			current = int64(f)
		}
	}

	if current >= limit {
		return pipeline.ResultError((&models.APIError{
			Status:  http.StatusTooManyRequests,
			Type:    models.ErrTypeRateLimit,
			Code:    "quota_exceeded",
			Message: fmt.Sprintf("Free tier gateway request limit reached (%d / %d). Upgrade to a paid plan or add credits to continue.", current, limit),
		}).MarkLimitRefusal())
	}

	return pipeline.ResultContinue()
}

func (p *Plugin) ProcessResponse(_ context.Context, _ *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}
