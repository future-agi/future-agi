package accountpool

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A Codex 429 that says the plan is used up rests the whole account. A limit of
// one model, and any other 429, rests the model.
func TestCodexPlanLimitRestsTheAccount(t *testing.T) {
	const planUsedUp = `{"error":{"type":"usage_limit_reached","message":"private","plan_type":"plus"}}`
	for name, tc := range map[string]struct {
		body, limit, code, rests string
	}{
		"plan":                 {planUsedUp, "", "codex_quota_exceeded", ""},
		"plan, named":          {planUsedUp, "codex", "codex_quota_exceeded", ""},
		"plan, unknown limit":  {planUsedUp, "something", "codex_quota_exceeded", ""},
		"limit of one model":   {planUsedUp, "codex_other", "codex_upstream_error", "m"},
		"the same with dashes": {planUsedUp, "Codex-Other", "codex_upstream_error", "m"},
		"another 429":          {`{"error":{"type":"rate_limit_exceeded"}}`, "", "codex_upstream_error", "m"},
		"no body":              {"", "", "codex_upstream_error", "m"},
		"error without fields": {`{"error":"usage_limit_reached"}`, "", "codex_upstream_error", "m"},
	} {
		t.Run(name, func(t *testing.T) {
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
				if tc.limit != "" {
					w.Header().Set("x-codex-active-limit", tc.limit)
				}
				w.WriteHeader(http.StatusTooManyRequests)
				_, _ = w.Write([]byte(tc.body))
			}))
			defer srv.Close()
			provider := NewCodexUpstreamProvider("tok", "acct", "",
				&http.Client{Transport: rewriteHostTransport{targetURL: srv.URL, base: srv.Client().Transport}})
			_, err := provider.ChatCompletion(context.Background(), codexChatRequest(t, `{"model":"gpt-5.3-codex","messages":[{"role":"user","content":"hi"}]}`))
			var apiErr *models.APIError
			if !errors.As(err, &apiErr) || apiErr.Status != http.StatusTooManyRequests || apiErr.Code != tc.code ||
				apiErr.Message != "OpenAI Codex upstream returned HTTP 429" {
				t.Fatalf("error = %+v, want a 429 %s without the provider's text", err, tc.code)
			}
			if got := RestingModel("m", err); got != tc.rests {
				t.Fatalf("rests %q, want %q", got, tc.rests)
			}
		})
	}
}
