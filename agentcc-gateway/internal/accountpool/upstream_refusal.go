package accountpool

import (
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"strings"
	"time"
)

// upstreamRefusal is a provider's refusal of a call that the gateway makes for
// an account itself: its model list or its usage. Its text is safe to show. It
// has the HTTP status, a code and a reason of the gateway's own, and never the
// provider's message, which can name the account or hold a part of its token.
type upstreamRefusal struct {
	status int
	code   string // "" when the provider gave none that is known
	reason string // "" when the code says all there is

	retryAfter time.Duration // as the provider asked for, else 0
}

func (e *upstreamRefusal) Error() string {
	text := fmt.Sprintf("HTTP %d", e.status)
	if e.code != "" {
		text += " " + e.code
	}
	if e.reason != "" {
		text += ": " + e.reason
	}
	return text
}

// knownRefusalTypes are the error types and codes of providers that are shown as
// they are.
var knownRefusalTypes = map[string]bool{
	"api_error": true, "authentication_error": true, "billing_error": true, "insufficient_permissions": true,
	"insufficient_quota": true, "invalid_api_key": true, "invalid_request_error": true, "not_found_error": true,
	"overloaded_error": true, "permission_denied": true, "permission_error": true, "rate_limit_error": true,
	"rate_limit_exceeded": true, "token_expired": true, "token_invalidated": true, "token_revoked": true,
}

// refusalOf reads why a provider refused a call for account acct. call names it
// in the log, for the operator.
func refusalOf(acct *Account, call string, resp *http.Response) *upstreamRefusal {
	body, _ := io.ReadAll(io.LimitReader(resp.Body, 64<<10))
	var answer struct {
		Error struct {
			Type    any    `json:"type"`
			Code    any    `json:"code"`
			Message string `json:"message"`
		} `json:"error"`
	}
	_ = json.Unmarshal(body, &answer)
	e := &upstreamRefusal{status: resp.StatusCode}
	e.retryAfter, _ = parseRetryAfter(resp.Header.Get("Retry-After"), time.Now())
	for _, v := range []any{answer.Error.Code, answer.Error.Type} {
		if s, _ := v.(string); knownRefusalTypes[strings.ToLower(s)] {
			e.code = strings.ToLower(s)
			break
		}
	}
	message := strings.ToLower(answer.Error.Message)
	switch {
	case resp.StatusCode == http.StatusForbidden && strings.Contains(message, "not allowed for this organization"):
		e.code = "oauth_org_not_allowed"
		e.reason = "the provider does not accept a subscription sign-in for this account's organization; check its plan and billing"
	case resp.StatusCode == http.StatusForbidden && strings.Contains(message, "scope requirement"):
		e.code = "oauth_scope_missing"
		e.reason = "the sign-in lacks a permission; connect the account again"
	case resp.StatusCode == http.StatusUnauthorized:
		e.reason = "the provider no longer accepts the sign-in; connect the account again"
	}
	slog.Warn("provider refused a connected account's call", "account_id", acct.ID, "provider", acct.Provider,
		"call", call, "status", e.status, "code", e.code)
	return e
}
