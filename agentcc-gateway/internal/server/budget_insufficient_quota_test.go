package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func budgetBlockAPIError() *models.APIError {
	return &models.APIError{Status: 429, Type: "insufficient_quota", Code: "budget_exceeded", Message: "Budget exceeded for key 'k'."}
}

// A budget block is HTTP 429 of type insufficient_quota, code budget_exceeded,
// with no Retry-After, on the OpenAI shape (/v1/chat/completions) and the
// Anthropic shape (/v1/messages), streamed or not: a stream request is
// refused before the stream starts, with the same body.

func budgetBlockedGateway(t *testing.T) (*ome1005Gateway, string) {
	t.Helper()
	const keyName = "quota-key"
	keys := []config.AuthKeyConfig{ome1005Key(keyName, nil)}
	cfg := config.BudgetsConfig{Enabled: true, DefaultPeriod: "total",
		Keys: map[string]config.BudgetLevelConfig{keyName: {Limit: 1}}}
	g := newOME1005Gateway(t, bedrockAliasMechanisms[0].configure, ome1005Setup{keys: keys, budget: &cfg})
	g.tracker.RecordSpendUsers("", []string{"fixture-owner"}, keyName, bedrockAliasNew, nil, 5)
	return g, "fixture-" + keyName
}

func budgetBlockPost(g *ome1005Gateway, path, key, body string, anthropic bool) *httptest.ResponseRecorder {
	r := httptest.NewRequest(http.MethodPost, path, strings.NewReader(body))
	r.Header.Set("Content-Type", "application/json")
	r.Header.Set("Authorization", "Bearer "+key)
	if anthropic {
		r.Header.Set("anthropic-version", "2023-06-01")
	}
	w := httptest.NewRecorder()
	g.srv.httpServer.Handler.ServeHTTP(w, r)
	return w
}

func assertBudgetQuotaBody(t *testing.T, w *httptest.ResponseRecorder, wantRefusal bool) {
	t.Helper()
	if w.Code != http.StatusTooManyRequests {
		t.Fatalf("status = %d, want 429: %s", w.Code, w.Body)
	}
	if got := w.Header().Get("Retry-After"); got != "" {
		t.Errorf("Retry-After = %q, want none on a budget block", got)
	}
	var body struct {
		Error map[string]any `json:"error"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &body); err != nil {
		t.Fatalf("body is not JSON: %v: %s", err, w.Body)
	}
	if body.Error["type"] != "insufficient_quota" || body.Error["code"] != "budget_exceeded" {
		t.Errorf("error.type/code = %v/%v, want insufficient_quota/budget_exceeded: %s", body.Error["type"], body.Error["code"], w.Body)
	}
	if msg, _ := body.Error["message"].(string); !strings.HasPrefix(msg, "Budget exceeded for ") || !strings.Contains(msg, "Gateway > Budgets") {
		t.Errorf("error.message = %q, want \"Budget exceeded for ...\" naming Gateway > Budgets", msg)
	}
	if strings.Contains(strings.ToLower(w.Body.String()), "rate limit") || strings.Contains(w.Body.String(), "rate_limit_error") {
		t.Errorf("a budget block reads as a rate limit: %s", w.Body)
	}
	if wantRefusal {
		ref, _ := body.Error["refusal"].(map[string]any)
		if ref["code"] != "GATEWAY_BUDGET_EXHAUSTED" || body.Error["cause"] == nil || body.Error["next"] == nil {
			t.Errorf("refusal envelope missing: %s", w.Body)
		}
	}
}

func TestBudgetExceededChatCompletionsIsInsufficientQuota(t *testing.T) {
	for _, stream := range []string{"false", "true"} {
		t.Run("stream_"+stream, func(t *testing.T) {
			g, key := budgetBlockedGateway(t)
			body := `{"model":"` + bedrockAliasNew + `","stream":` + stream + `,"messages":[{"role":"user","content":"hi"}]}`
			w := budgetBlockPost(g, "/v1/chat/completions", key, body, false)
			assertBudgetQuotaBody(t, w, true)
			if calls, _ := g.up.calls(); len(calls) != 0 {
				t.Errorf("a budget block reached the upstream %d times", len(calls))
			}
		})
	}
}

func TestBudgetExceededMessagesIsInsufficientQuota(t *testing.T) {
	for _, stream := range []string{"false", "true"} {
		t.Run("stream_"+stream, func(t *testing.T) {
			g, key := budgetBlockedGateway(t)
			body := `{"model":"` + bedrockAliasNew + `","max_tokens":16,"stream":` + stream + `,"messages":[{"role":"user","content":"hi"}]}`
			w := budgetBlockPost(g, "/v1/messages", key, body, true)
			assertBudgetQuotaBody(t, w, false)
			var env struct{ Type string }
			if err := json.Unmarshal(w.Body.Bytes(), &env); err != nil || env.Type != "error" {
				t.Errorf("Anthropic envelope type = %q: %s", env.Type, w.Body)
			}
		})
	}
}

// The Responses stream's error event carries the error's own type and code.
func TestBudgetExceededResponsesStreamEventIsInsufficientQuota(t *testing.T) {
	ev := string(responsesStreamErrorEvent(budgetBlockAPIError()))
	if !strings.Contains(ev, `"type":"insufficient_quota"`) || !strings.Contains(ev, `"code":"budget_exceeded"`) || strings.Contains(ev, "rate_limit_error") {
		t.Errorf("event = %s", ev)
	}
}
