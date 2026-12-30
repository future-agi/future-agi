package quota

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"math"
	"net/http"
	"strconv"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
	"github.com/redis/go-redis/v9"
)

// Allow enough headroom for a cold/new Redis connection (handshake + pipeline
// command) when Redis answers slowly, while still failing closed promptly if
// Redis hangs.
const redisCmdTimeout = 1 * time.Second

// What a refused caller is told, on the model routes and for a tool call.
const (
	TotalSpendPausedMessage = "Gateway requests paused — monthly total spend cap reached. Adjust your spend limit or contact support."
	PaymentPausedMessage    = "Gateway requests paused — unpaid invoice requires payment. Update your payment method or contact support."
	StateUnavailableMessage = "Unable to verify organization quota and spend-cap state. Retry shortly."
)

type RedisClient interface {
	redis.Scripter
	Get(ctx context.Context, key string) *redis.StringCmd
	Pipeline() redis.Pipeliner
}

// ResilientRunner executes Redis work through a circuit breaker. The callback
// receives the underlying client and must return any transport error.
type ResilientRunner interface {
	Run(func(redis.UniversalClient) error) error
}

type Plugin struct {
	rdb     RedisClient
	runner  ResilientRunner
	enabled bool
	timeout time.Duration
	places  *places // set by TakePlaces; nil when requests take none
	turn    func(context.Context) (done func(), err error)
	now     func() time.Time // defaults to time.Now; overridable in tests
}

func New(rdb RedisClient, enabled bool) *Plugin {
	return &Plugin{rdb: rdb, enabled: enabled, timeout: redisCmdTimeout}
}

// NewResilient is New with all request quota reads guarded by the shared Redis
// circuit breaker. The runner must also expose Redis() (as redisstate.Client
// does); that keeps place bookkeeping on the same connection pool.
func NewResilient(client ResilientRunner, enabled bool) *Plugin {
	p := &Plugin{runner: client, enabled: enabled, timeout: redisCmdTimeout}
	if provider, ok := client.(interface{ Redis() redis.UniversalClient }); ok {
		p.rdb, _ = provider.Redis().(RedisClient)
	}
	return p
}

// WaitForTurn makes the check of a request wait for take before it asks Redis. Its time
// limit starts after that wait. It must be called before the first request.
func (p *Plugin) WaitForTurn(take func(context.Context) (done func(), err error)) { p.turn = take }

func (p *Plugin) cmdTimeout() time.Duration {
	if p.timeout > 0 {
		return p.timeout
	}
	return redisCmdTimeout
}

func (p *Plugin) Name() string { return "quota" }

// Check reads the Redis as a request does: nil when it answers.
func (p *Plugin) Check(ctx context.Context) error {
	if err := p.rdb.Get(ctx, "quota:check").Err(); err != nil && err != redis.Nil {
		return err
	}
	return nil
}

// Value is what a key of the Redis holds that this plugin reads the pauses
// from, empty when it holds none.
func (p *Plugin) Value(ctx context.Context, key string) (string, error) {
	ctx, cancel := context.WithTimeout(ctx, redisCmdTimeout)
	defer cancel()
	value, err := p.rdb.Get(ctx, key).Result()
	if err == redis.Nil {
		return "", nil
	}
	return value, err
}

func (p *Plugin) currentPeriod() string {
	if p != nil && p.now != nil {
		return p.now().UTC().Format("2006-01")
	}
	return time.Now().UTC().Format("2006-01")
}

// isYearMonth reports whether s has the exact "YYYY-MM" format.
func isYearMonth(s string) bool {
	if len(s) != 7 || s[4] != '-' {
		return false
	}
	for i, c := range s {
		if i == 4 {
			continue
		}
		if c < '0' || c > '9' {
			return false
		}
	}
	return true
}

// isMonthlyPauseActive reports whether a monthly pause key value is active for
// currentPeriod ("YYYY-MM"). A "YYYY-MM" value from an earlier UTC month is a
// stale flag left behind before month-close and does not block. Legacy values
// (such as "1") remain active.
func isMonthlyPauseActive(val, currentPeriod string) bool {
	v := strings.TrimSpace(val)
	if v == "" {
		return false
	}
	if isYearMonth(v) && v < currentPeriod {
		return false
	}
	return true
}

// SpendPaused reports whether the platform has paused what the org spends: its
// model credits (managed_spend), monthly total spend (total_spend), or an
// unpaid invoice (payment). Payment pauses never auto-clear on month roll.
func (p *Plugin) SpendPaused(ctx context.Context, orgID string) (bool, error) {
	ctx, cancel := context.WithTimeout(ctx, redisCmdTimeout)
	defer cancel()

	period := p.currentPeriod()
	pipe := p.rdb.Pipeline()
	credits := pipe.Get(ctx, fmt.Sprintf("pause:%s:managed_spend", orgID))
	total := pipe.Get(ctx, fmt.Sprintf("pause:%s:total_spend", orgID))
	payment := pipe.Get(ctx, fmt.Sprintf("pause:%s:payment", orgID))
	if err := readPauses(ctx, pipe, credits, total, payment); err != nil {
		return false, err
	}
	return isMonthlyPauseActive(credits.Val(), period) ||
		isMonthlyPauseActive(total.Val(), period) ||
		strings.TrimSpace(payment.Val()) != "", nil
}

// TotalSpendPause is what the platform wrote when it paused everything an org spends:
// the month of the total-spend pause ("2026-12"), whether an unpaid-invoice payment
// pause is active, and Err when the keys could not be read. A pause of the org's
// model credits alone is not one.
type TotalSpendPause struct {
	Month   string
	Payment bool
	Err     error
}

// TotalSpendPauses asks rdb for the total-spend and payment pauses of all orgIDs in one round trip.
func TotalSpendPauses(ctx context.Context, rdb RedisClient, orgIDs []string) []TotalSpendPause {
	pipe := rdb.Pipeline()
	months := make([]*redis.StringCmd, len(orgIDs))
	payments := make([]*redis.StringCmd, len(orgIDs))
	for i, orgID := range orgIDs {
		months[i] = pipe.Get(ctx, fmt.Sprintf("pause:%s:total_spend", orgID))
		payments[i] = pipe.Get(ctx, fmt.Sprintf("pause:%s:payment", orgID))
	}
	_, err := pipe.Exec(ctx)
	pauses := make([]TotalSpendPause, len(orgIDs))
	for i := range orgIDs {
		pauses[i] = TotalSpendPause{
			Month:   months[i].Val(),
			Payment: strings.TrimSpace(payments[i].Val()) != "",
			Err:     pausesRead(err, months[i], payments[i]),
		}
	}
	return pauses
}

// readPauses runs pipe and fails when one of the pauses in it was not read. Another
// command of pipe may fail, such as a place that this Redis may not keep. Exec
// returns the first error only: redis.Nil for a missing key, what the Redis answered
// to one command, or why it sent none. A refused login is such an answer too, and
// then no command has an error of its own.
func readPauses(ctx context.Context, pipe redis.Pipeliner, pauses ...*redis.StringCmd) error {
	_, err := pipe.Exec(ctx)
	return pausesRead(err, pauses...)
}

// pausesRead is readPauses after Exec, which returned err.
func pausesRead(err error, pauses ...*redis.StringCmd) error {
	if err == redis.Nil {
		err = nil
	}
	var answer redis.Error
	if err != nil && !errors.As(err, &answer) {
		return err
	}
	for _, pause := range pauses {
		switch {
		case pause.Err() == redis.Nil: // there is none
		case pause.Err() != nil:
			return pause.Err()
		case pause.Val() == "" && err != nil: // it was not asked for
			return err
		}
	}
	return nil
}

// Priority 33: after auth (20), whose org it reads, and RBAC (30); before the
// guardrails (34), the response cache (35) and the budget (40). An org the
// quota refuses (its free-tier request limit reached, or paused when its
// budget limit is reached) is refused before any check reads its requests:
// a check would spend its work, and an external or FutureAGI check its call,
// on a request that is not served, and a request both refused here and
// blocked by a check gets this 429, which says why the org is refused.
func (p *Plugin) Priority() int { return 33 }

// ProcessRequest runs the quota pipeline through the breaker when configured.
// An open circuit returns immediately with the same fail-closed 503 as a timed
// out Redis read.
func (p *Plugin) ProcessRequest(callCtx context.Context, rc *models.RequestContext) pipeline.PluginResult {
	if !p.enabled || (p.runner == nil && p.rdb == nil) {
		return pipeline.ResultContinue()
	}
	orgID := rc.Metadata[tenant.MetadataKeyOrgID]
	if orgID == "" {
		return pipeline.ResultContinue()
	}

	// Acquire the request turn before entering the shared Redis breaker. Local
	// semaphore contention and caller cancellation are request-local conditions;
	// they must not consume or trip the gateway-wide breaker.
	endTurn := func() {}
	if p.turn != nil {
		var err error
		if endTurn, err = p.turn(callCtx); err != nil {
			if callCtx.Err() != nil {
				return pipeline.ResultError(models.ErrEndedBeforeCall(callCtx))
			}
			return stateUnavailable(orgID, err)
		}
	}
	defer endTurn()

	if p.runner == nil {
		result, _ := p.processRequestDirect(callCtx, rc, p.rdb)
		return result
	}
	var result pipeline.PluginResult
	err := p.runner.Run(func(client redis.UniversalClient) error {
		var innerErr error
		result, innerErr = p.processRequestDirect(callCtx, rc, client)
		// A caller deadline/cancellation is not a Redis transport failure. Do not
		// feed it back into the shared circuit breaker.
		if callCtx.Err() != nil {
			return nil
		}
		return innerErr
	})
	if callCtx.Err() != nil {
		return pipeline.ResultError(models.ErrEndedBeforeCall(callCtx))
	}
	if errors.Is(err, redisstate.ErrCircuitOpen) {
		return stateUnavailable(orgID, err)
	}
	if err != nil {
		return stateUnavailable(orgID, err)
	}
	return result
}

func (p *Plugin) processRequestDirect(callCtx context.Context, rc *models.RequestContext, rdb RedisClient) (pipeline.PluginResult, error) {
	if !p.enabled || rdb == nil {
		return pipeline.ResultContinue(), nil
	}

	orgID := rc.Metadata[tenant.MetadataKeyOrgID]
	if orgID == "" {
		return pipeline.ResultContinue(), nil
	}

	period := p.currentPeriod()
	quotaKey := fmt.Sprintf("quota:%s:gateway_requests", orgID)
	usageKey := fmt.Sprintf("usage:%s:gateway_requests:%s", orgID, period)
	// The non-expiring Developer lifetime counter EE writes (OME-1595).
	lifetimeKey := fmt.Sprintf("usage:%s:gateway_requests:lifetime", orgID)
	pauseKey := fmt.Sprintf("pause:%s:gateway_requests", orgID)
	totalSpendPauseKey := fmt.Sprintf("pause:%s:total_spend", orgID)
	paymentPauseKey := fmt.Sprintf("pause:%s:payment", orgID)

	ctx, cancel := context.WithTimeout(callCtx, p.cmdTimeout())
	defer cancel()

	pipe := rdb.Pipeline()
	quotaCmd := pipe.Get(ctx, quotaKey)
	usageCmd := pipe.Get(ctx, usageKey)
	lifetimeCmd := pipe.Get(ctx, lifetimeKey)
	pauseCmd := pipe.Get(ctx, pauseKey)
	totalSpendPauseCmd := pipe.Get(ctx, totalSpendPauseKey)
	paymentPauseCmd := pipe.Get(ctx, paymentPauseKey)
	// The last one: what goes wrong with it does not hide a pause.
	placeCmd := p.places.ask(ctx, pipe, rc, orgID, usageKey, pauseKey, totalSpendPauseKey, paymentPauseKey)
	if err := readPauses(ctx, pipe, pauseCmd, totalSpendPauseCmd, paymentPauseCmd); err != nil {
		return stateUnavailable(orgID, err), err
	}

	// Payment pause never auto-clears on month roll — only on payment.
	if paymentPauseVal, _ := paymentPauseCmd.Result(); strings.TrimSpace(paymentPauseVal) != "" {
		return pipeline.ResultError((&models.APIError{
			Status:  http.StatusPaymentRequired,
			Type:    models.ErrTypePaymentRequired,
			Code:    "payment_paused",
			Message: PaymentPausedMessage,
		}).MarkLimitRefusal()), nil
	}
	if pauseVal, _ := pauseCmd.Result(); isMonthlyPauseActive(pauseVal, period) {
		return pipeline.ResultError(limitReached()), nil
	}
	if totalPauseVal, _ := totalSpendPauseCmd.Result(); isMonthlyPauseActive(totalPauseVal, period) {
		return pipeline.ResultError((&models.APIError{
			Status:  http.StatusTooManyRequests,
			Type:    models.ErrTypeRateLimit,
			Code:    "usage_paused",
			Message: TotalSpendPausedMessage,
		}).MarkLimitRefusal()), nil
	}

	// No published limit means no limit. The billing service publishes one with
	// every usage it counts and lets it expire while an organization is idle, so
	// a guess here refused paying organizations on their first calls after that.
	placed := p.places.taken(placeCmd, rc, orgID)
	if limit, published := readNumber(quotaCmd); published && limit >= 0 {
		// Prefer the lifetime counter over the monthly key when EE has written it,
		// so a Developer org's allowance does not reset at the month boundary.
		current, counted := readNumber(lifetimeCmd)
		if !counted {
			current, _ = readNumber(usageCmd)
		}

		if current >= limit {
			p.places.giveBack(rc)
			return pipeline.ResultError((&models.APIError{
				Status:  http.StatusTooManyRequests,
				Type:    models.ErrTypeRateLimit,
				Code:    "quota_exceeded",
				Message: fmt.Sprintf("Free tier gateway request limit reached (%d / %d). Upgrade to a paid plan or add credits to continue.", current, limit),
			}).MarkLimitRefusal()), nil
		}
	}

	return placed, nil
}

// stateUnavailable refuses a request whose check got no answer because of err.
func stateUnavailable(orgID string, err error) pipeline.PluginResult {
	slog.Warn("quota redis pipeline error, failing closed", "error", err, "org_id", orgID)
	return pipeline.ResultError(&models.APIError{
		Status:     http.StatusServiceUnavailable,
		Type:       models.ErrTypeServer,
		Code:       "budget_state_unavailable",
		Message:    StateUnavailableMessage,
		RetryAfter: "1",
	})
}

// readNumber is the whole number a key holds, false when it holds none.
func readNumber(cmd *redis.StringCmd) (int64, bool) {
	f, err := strconv.ParseFloat(strings.TrimSpace(cmd.Val()), 64)
	if err != nil || math.IsNaN(f) || math.IsInf(f, 0) {
		return 0, false
	}
	return int64(f), true
}

func (p *Plugin) ProcessResponse(callCtx context.Context, rc *models.RequestContext) pipeline.PluginResult {
	p.places.end(callCtx, rc)
	return pipeline.ResultContinue()
}
