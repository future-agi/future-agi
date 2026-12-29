package budget

import (
	"net/http"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func budgetResetAt(period string, start time.Time) time.Time {
	if !start.IsZero() {
		start = start.UTC()
		switch period {
		case "daily":
			return start.AddDate(0, 0, 1)
		case "weekly":
			return start.AddDate(0, 0, 7)
		case "monthly":
			return start.AddDate(0, 1, 0)
		}
	}
	return time.Time{}
}

// orgBudgetBlock uses the effective period and the start of the checked bucket.
// scope names the budget that is spent ("org", "team 'eng'").
func orgBudgetBlock(scope, detail, period string, start, now time.Time) *models.APIError {
	reset := budgetResetAt(period, start)
	var recovery string
	switch {
	case !reset.IsZero():
		recovery = "The budget is exhausted until it resets at " + reset.Format(time.RFC3339) + " or is raised."
	case period == "total":
		recovery = "The budget never resets and is exhausted until it is raised."
	default:
		recovery = "The budget is exhausted until it resets or is raised. The reset time is unknown."
	}
	return withBudgetRefusal(orgBudgetExceeded(scope, period, detail+". "+recovery), budgetRefusalCause, period, reset, now)
}

// orgEstimateBlock is orgBudgetBlock for a limit that still has money left,
// which the call's estimate alone would pass.
func orgEstimateBlock(scope, detail string, longPrompt bool, period string, start, now time.Time) *models.APIError {
	reset := budgetResetAt(period, start)
	recovery := "The budget never resets."
	if !reset.IsZero() {
		recovery = "The budget resets at " + reset.Format(time.RFC3339) + "."
	}
	return withBudgetRefusal(orgBudgetExceeded(scope, period, detail+"."+longPromptReason(longPrompt)+" "+recovery), estimateRefusalCause, period, reset, now)
}

// longPromptReason is the sentence, after a space, that says why an estimate is
// high.
func longPromptReason(longPrompt bool) string {
	if !longPrompt {
		return ""
	}
	return " " + billing.LongPromptReason
}

// budgetBlockMessage is the message of every budget block: the first
// sentence names the budget and how to raise it, the detail follows. A total
// budget never resets, so it does not tell the client to wait.
func budgetBlockMessage(scope, period, detail string) string {
	first := "Budget exceeded for " + scope + ". Raise the limit in Gateway > Budgets or wait for the period to reset."
	if period == "total" {
		first = "Budget exceeded for " + scope + ". Raise the limit in Gateway > Budgets; this budget never resets."
	}
	return first + " " + detail
}

// orgBudgetExceeded is an org-level budget block: HTTP 429 of type
// insufficient_quota, as OpenAI answers an exhausted quota. It carries no
// Retry-After: waiting is not the only way out, and a client that retries
// blindly only spends its retries.
func orgBudgetExceeded(scope, period, detail string) *models.APIError {
	return &models.APIError{
		Status:  http.StatusTooManyRequests,
		Type:    models.ErrTypeInsufficientQuota,
		Code:    "org_budget_exceeded",
		Message: budgetBlockMessage(scope, period, detail),
	}
}

// RefusalCodeBudgetExhausted is the refusal code of every budget block: a
// gateway spending budget or daily model-spend cap does not cover the
// request, so it was not sent. The OpenAI-compatible type is insufficient_quota and
// the code budget_exceeded or org_budget_exceeded; this rides beside them as
// error.refusal.
const RefusalCodeBudgetExhausted = "GATEWAY_BUDGET_EXHAUSTED"

// The causes name no level, key, team, user, tag or model: those are the
// tenant's own names, and the message already carries them.
const (
	budgetRefusalCause   = "The gateway did not send this request because a spending budget that covers it is used up."
	estimateRefusalCause = "The gateway did not send this request because its estimated cost is more than what is left of a spending budget that covers it."
	dailyCapRefusalCause = "The gateway did not send this request because the daily model-spend cap cannot cover it."
)

// withBudgetRefusal marks a budget block as the gateway's own limit refusal:
// the cause, the next step and error.refusal, with the reset time when the
// period is known. A total budget never resets, so it is not retryable.
func withBudgetRefusal(err *models.APIError, cause, period string, reset, now time.Time) *models.APIError {
	refusal := &models.Refusal{Kind: models.RefusalKindLimit, Code: RefusalCodeBudgetExhausted, Retryable: period != "total"}
	var next string
	switch {
	case !reset.IsZero() && reset.After(now):
		refusal.ResetsAt = reset.UTC().Format(time.RFC3339)
		next = "Wait for the budget to reset at " + refusal.ResetsAt + ", or ask an Owner or Admin to raise it in Gateway > Budgets."
	case !reset.IsZero():
		refusal.ResetsAt = reset.UTC().Format(time.RFC3339)
		next = "Retry the request, since the budget period reset at " + refusal.ResetsAt + ", or ask an Owner or Admin to raise it in Gateway > Budgets."
	case period == "total":
		next = "Ask an Owner or Admin to raise the budget in Gateway > Budgets, since this budget never resets."
	default:
		next = "Wait for the budget period to reset, or ask an Owner or Admin to raise it in Gateway > Budgets."
	}
	err.Refusal, err.Cause, err.Next = refusal, cause, next
	return err
}

// trackerBudgetBlock is the config-file tracker's budget block
// (budget_exceeded), with the blocked level's period and its start. scope
// names the budget that is spent and detail is the tracker's spend sentence.
func trackerBudgetBlock(scope, detail, period string, start, now time.Time) *models.APIError {
	return withBudgetRefusal(&models.APIError{
		Status:  http.StatusTooManyRequests,
		Type:    models.ErrTypeInsufficientQuota,
		Code:    "budget_exceeded",
		Message: budgetBlockMessage(scope, period, detail),
	}, budgetRefusalCause, period, budgetResetAt(period, start), now)
}

// trackerEstimateBlock is trackerBudgetBlock for a limit that still has money
// left (CheckResult.OnEstimate), which the call's estimate usd would pass.
func trackerEstimateBlock(scope, detail string, usd, left float64, longPrompt bool, period string, start, now time.Time) *models.APIError {
	cost := "$" + usdAmount(usd) + " is more than what is left"
	if left >= 0 {
		cost = exceedsLeft(usd, left)
	}
	detail += "; this request's worst-case cost " + cost + "." + longPromptReason(longPrompt)
	err := trackerBudgetBlock(scope, detail, period, start, now)
	err.Cause = estimateRefusalCause
	return err
}

// trackerScope names the budget the tracker blocked on from its BlockedBy
// ("team:eng", "key:ci:model:gpt-4o", "org:org"): "team 'eng'", "org".
func trackerScope(blockedBy string) string {
	level, key, _ := strings.Cut(blockedBy, ":")
	if i := strings.Index(key, ":model:"); i >= 0 {
		key = key[:i]
	}
	return orgScope(level, key)
}

// orgScope names a budget level as the tenant sees it: "org", or the level
// and its key ("team 'eng'").
func orgScope(level, key string) string {
	if level == "org" || key == "" {
		return level
	}
	return level + " '" + key + "'"
}
