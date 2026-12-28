package agentbudget

import (
	"fmt"
	"net/http"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/billing/mediabound"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Error codes of the run-budget refusals (error-402-v1),
// and the 503 a run budget fails closed with.
const (
	CodeBudgetExhausted        = "agent_budget_exhausted"
	CodeCallCapExceeded        = "agent_call_cap_exceeded"
	CodeCallCapUnenforceable   = "call_cap_unenforceable"
	CodeRunStopped             = "agent_run_stopped"
	CodeBudgetStateUnavailable = "budget_state_unavailable"
)

// Remedy hints of the refusals.
const (
	remedyRaiseBudget = "raise_run_budget"
	remedyLowerTokens = "lower_max_tokens"
	remedyPricedModel = "use_priced_model"
	remedyStartNewRun = "start_new_run"
	remedyRetry       = "retry"
)

// Every run-budget limit refusal names the run scope, run:<scope>, and lifts
// only on a new run or a higher budget: resets_at is null. A call outside any
// run (scope "") has no scope to name: metadata.scope is left out.
func runMeta(source, remedy, scope string) models.PaymentMeta {
	meta := models.PaymentMeta{LimitSource: source, RemedyHint: remedy}
	if scope != "" {
		meta.Scope = models.ScopeRun(scope)
	}
	return meta
}

func usdPtr(micros int64) *float64 {
	v := billing.MicrosToUSD(micros)
	return &v
}

// ErrBudgetExhausted is the 402 for a call the run's budget cannot hold:
// requiredMicros is the call's worst case (negative when it is not known
// yet, and then not sent), availableMicros what the scope can still hold
// (limit - spent - held, floored at 0).
func ErrBudgetExhausted(scope string, requiredMicros, availableMicros int64) *models.APIError {
	meta := runMeta(models.LimitSourceAgentBudget, remedyRaiseBudget, scope)
	meta.AvailableUSD = usdPtr(max(availableMicros, 0))
	msg := fmt.Sprintf("The run budget for %s is spent. Raise the run's budget or start a new run.", scope)
	if requiredMicros >= 0 {
		meta.RequiredUSD = usdPtr(requiredMicros)
		msg = fmt.Sprintf("The run budget for %s has $%.6f left, which does not cover this call's worst-case cost ($%.6f). "+
			"Raise the run's budget or start a new run.", scope, *meta.AvailableUSD, *meta.RequiredUSD)
	}
	return models.ErrPaymentRequired(models.ErrTypePaymentRequired, CodeBudgetExhausted, msg, meta)
}

// errCallBudgetExhausted is ErrBudgetExhausted for a call that sent a budget and
// no run id. lowerTokens is as in ErrCallCapExceeded.
func errCallBudgetExhausted(requiredMicros, availableMicros int64, lowerTokens bool) *models.APIError {
	err := ErrBudgetExhausted("", requiredMicros, availableMicros)
	advice := "Raise the budget or choose a cheaper model."
	if lowerTokens {
		advice = "Raise the budget, lower max_tokens or choose a cheaper model."
	}
	err.Message = fmt.Sprintf("This call's budget (x-agentcc-budget-usd, $%.6f; it sent no run id, so the budget covers this call alone) "+
		"does not cover its worst-case cost ($%.6f). %s", billing.MicrosToUSD(availableMicros), billing.MicrosToUSD(requiredMicros), advice)
	return err
}

// ErrCallCapExceeded is the 402 for a call whose worst case is over its
// per-call cap (max-cost-usd, budget-remaining-usd or the org's
// managed_models.max_call_cost_usd) even with max_tokens clamped to 256.
// lowerTokens says that a lower max_tokens can still fit the call; the remedy
// hint is the same without it, as clients accept only that one.
func ErrCallCapExceeded(scope string, requiredMicros, capMicros int64, lowerTokens bool) *models.APIError {
	meta := runMeta(models.LimitSourceCallCap, remedyLowerTokens, scope)
	meta.RequiredUSD, meta.AvailableUSD = usdPtr(max(requiredMicros, 0)), usdPtr(max(capMicros, 0))
	advice := "Choose a cheaper model or raise the cap."
	if lowerTokens {
		advice = "Lower max_tokens, choose a cheaper model or raise the cap."
	}
	return models.ErrPaymentRequired(models.ErrTypePaymentRequired, CodeCallCapExceeded,
		fmt.Sprintf("This call's worst-case cost ($%.6f) is over its per-call cap ($%.6f). %s",
			*meta.RequiredUSD, *meta.AvailableUSD, advice), meta)
}

// explain adds to a refusal on the estimate e why e is high. With nothing
// left (leftMicros) the estimate is not the reason, so it adds nothing.
func (e estimate) explain(refusal *models.APIError, leftMicros int64) *models.APIError {
	if refusal != nil && e.longPrompt && leftMicros > 0 && (refusal.Code == CodeBudgetExhausted || refusal.Code == CodeCallCapExceeded) {
		refusal.Message = strings.TrimSuffix(refusal.Message, ".") + ". " + billing.LongPromptReason
	}
	return refusal
}

// uncountedText says why a call counts the fee for reading the most pages of a file,
// and what helps for each kind.
func uncountedText(kinds map[models.FileKind]bool) string {
	text := ""
	if kinds[models.UnreadPDF] {
		text += fmt.Sprintf(" The pages of a PDF in this request could not be counted, so the fee for reading it counts for %d pages. A PDF that can be read counts its own pages.", mediabound.ReadingPages)
	}
	if kinds[models.UnnamedFile] {
		text += fmt.Sprintf(" A file in this request does not say what it is, so the fee for reading a PDF of %d pages counts for it. Send the file with its media type.", mediabound.ReadingPages)
	}
	if kinds[models.LinkedFile] {
		text += fmt.Sprintf(" The fee for reading a PDF by link or file ID counts for %d pages. Inside the request a PDF counts its own pages.", mediabound.ReadingPages)
	}
	if text != "" {
		text += " A model that takes files has no such fee."
	}
	return text
}

const orgSetsCap = " Your organization sets this cap (managed_models.max_call_cost_usd)."

// maximumRefusal is the 402 of an attempt that can cost required, with available left of
// the call's maximum. orgLimit says that the org's limit for credits is the one.
func maximumRefusal(m *models.CallMaximum, required, available int64, orgLimit, lowerTokens bool) *models.APIError {
	switch {
	case orgLimit:
		err := ErrCallCapExceeded(m.Scope, required, available, lowerTokens)
		err.Message += orgSetsCap
		return err
	case !m.FromBudget:
		return ErrCallCapExceeded(m.Scope, required, available, lowerTokens)
	case m.Scope == "":
		return errCallBudgetExhausted(required, available, lowerTokens)
	}
	return ErrBudgetExhausted(m.Scope, required, available)
}

// unknownSearches is what errCallCapUnknown names for a model that searches as often
// as it wants.
const unknownSearches = "number of searches"

// errCallCapUnknown is ErrCallCapUnenforceable for a model with a price, when
// what is not known is another part of the most that the call can cost.
func errCallCapUnknown(scope, model, what string) *models.APIError {
	err := ErrCallCapUnenforceable(scope, model)
	err.Message = fmt.Sprintf("The %s of model %q is not known, so the most that this call can cost is not known either, "+
		"and its cost cap cannot be kept. Choose another model, or send the call without the cap.", what, model)
	if what == unknownSearches {
		err.Message = fmt.Sprintf("Model %q has no published number of searches, so its price has no upper limit. "+
			"Send the call without a maximum, or use another sonar model.", model)
	}
	return err
}

// ErrCallCapUnenforceable is the 402 for a call to a model with no price
// under a cap: its worst case cannot be known
// (routing.agents.unpriced_under_cap=allow admits it).
func ErrCallCapUnenforceable(scope, model string) *models.APIError {
	limit := "this run's budget or per-call cap"
	if scope == "" {
		limit = "this call's cost cap"
	}
	return models.ErrPaymentRequired(models.ErrTypePaymentRequired, CodeCallCapUnenforceable,
		fmt.Sprintf("Model %q has no price, so its cost cannot be held under %s. "+
			"Choose a priced model.", model, limit), runMeta(models.LimitSourceCallCap, remedyPricedModel, scope))
}

// RunResumePath is the Owner or Admin resume route for a run scope, the path
// the Console posts to: the scope goes as one path segment encoded as
// encodeURIComponent does (so "/", "?", "#" and "%" cannot move the request
// to another path or run), and a scope of exactly "." or ".." goes as the
// "~." or "~.." alias the Django view maps back.
func RunResumePath(scope string) string {
	segment := scope
	if scope == "." || scope == ".." {
		segment = "~" + scope
	}
	return "/agentcc/mcp/runs/" + encodeURIComponent(segment) + "/resume/"
}

// encodeURIComponent percent-encodes every byte of s but A-Z a-z 0-9 and
// - _ . ! ~ * ' ( ), as JavaScript's encodeURIComponent does for UTF-8.
func encodeURIComponent(s string) string {
	const hex = "0123456789ABCDEF"
	var b strings.Builder
	for i := 0; i < len(s); i++ {
		c := s[i]
		if 'a' <= c && c <= 'z' || 'A' <= c && c <= 'Z' || '0' <= c && c <= '9' || strings.IndexByte("-_.!~*'()", c) >= 0 {
			b.WriteByte(c)
			continue
		}
		b.WriteByte('%')
		b.WriteByte(hex[c>>4])
		b.WriteByte(hex[c&15])
	}
	return b.String()
}

// ErrRunStopped is the 402 for a call in a run that was stopped; reason is
// the stop marker's value (the tool-call guard writes tool_call_blocked:<tool>).
func ErrRunStopped(scope, reason string) *models.APIError {
	meta := runMeta(models.LimitSourceRunStop, remedyStartNewRun, scope)
	meta.Reason = reason
	return models.ErrPaymentRequired(models.ErrTypePaymentRequired, CodeRunStopped,
		"This run was stopped ("+reason+"). An Owner or Admin can resume it in AI Gateway > Runs, in Connectors & MCP > Analytics & tool calls > Call log, or with POST "+RunResumePath(scope)+". "+
			"Or start a new run in a new run scope: a new x-agentcc-budget-scope if the run sends one, "+
			"else a new x-agentcc-run-id (a runtime token pins the scope, so it needs a new token with a new budget_scope).", meta)
}

// ErrBudgetStateUnavailable is the 503 a call in a run scope gets when the
// scope's budget cannot be read or held and budgets.fail_mode is closed (the
// default): a run budget fails closed.
func ErrBudgetStateUnavailable(scope string) *models.APIError {
	return models.ErrLimit(http.StatusServiceUnavailable, models.ErrTypeServer, CodeBudgetStateUnavailable,
		"The run budget for "+scope+" cannot be checked right now. Retry shortly.",
		models.PaymentMeta{RemedyHint: remedyRetry, Scope: models.ScopeRun(scope), Reason: models.ReasonRedisUnavailable})
}
