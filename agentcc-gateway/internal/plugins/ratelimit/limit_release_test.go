package ratelimit

import (
	"encoding/json"
	"fmt"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Under an enforced guardrail a rate limit keeps its message, its Retry-After
// and its counts, and loses the user or model name the request sent.
func TestRateLimitRefusalIsReleasedWithoutTheRequestsNames(t *testing.T) {
	const name = "name-from-the-request"
	for _, tc := range []struct {
		name       string
		err        *models.APIError
		code       string
		retryAfter int
		count      string
	}{
		{"user", rateLimitExceeded(limitPerUser, "user:"+name, dimRPM, 5, 0, 7), "rate_limit_exceeded", 7, "x-ratelimit-limit-requests"},
		{"model", rateLimitExceeded(limitPerModel, "model:"+name, dimRPM, 5, 0, 7), "rate_limit_exceeded", 7, "x-ratelimit-limit-requests"},
		{"key tokens", keyTokenLimitExceeded("key:key_1", 5, 0, 7), "token_rate_limit_exceeded", 7, "x-ratelimit-limit-tokens"},
		{"request over the limit", oversizedTokenLimitExceeded(limitUserTPM, "user:"+name, 5, 9, false), "rate_limit_exceeded", 0, "x-ratelimit-limit-tokens"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			got := tc.err.InspectedLimitRefusal()
			if got == nil {
				t.Fatal("the rate limit is not marked as the gateway's own refusal")
			}
			if got.Status != 429 || got.Code != tc.code || got.Message != tc.err.Message || got.RetryAfterSec != tc.retryAfter || got.Headers[tc.count] != "5" {
				t.Errorf("released %+v", got)
			}
			meta, _ := json.Marshal(got.Metadata)
			if text := got.Message + *got.Param + string(meta) + fmt.Sprint(got.Headers); strings.Contains(text, name) {
				t.Errorf("released the request's own name: %s", text)
			}
		})
	}
}
