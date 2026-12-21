package server

import (
	"context"
	"net/http"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
)

// TestCleanupDeletesPassSpendLimits: a key out of budget must still be able
// to delete what it pays to keep. Deletes still run the pipeline, so they are
// authenticated and logged.
func TestCleanupDeletesPassSpendLimits(t *testing.T) {
	t.Run("a spent budget stops a write, not a delete", func(t *testing.T) {
		g := newAsstGateway(t, asstKeyOpts{}, false, spendLimitPlugin{})
		for _, path := range []string{"/v1/vector_stores/vs_1", "/v1/vector_stores/vs_1/files/file_1"} {
			if w := g.do(http.MethodDelete, path, "", ""); w.Code != http.StatusOK {
				t.Errorf("DELETE %s: %d %s", path, w.Code, w.Body)
			}
		}
		if w := g.do(http.MethodPost, "/v1/vector_stores/vs_1/search", `{"query":"q"}`, ""); w.Code != http.StatusTooManyRequests {
			t.Errorf("search: status = %d, want the spend limit's 429", w.Code)
		}
		if entries := g.logged(t); len(entries) != 3 {
			t.Errorf("post-plugins logged %d calls, want 3: deletes are logged too", len(entries))
		}
	})
	// The gateway's own file store: a delete reaches the store (a missing
	// file answers 404) rather than the spend limit's 429.
	t.Run("a spent budget does not stop a file delete", func(t *testing.T) {
		g := newAsstGateway(t, asstKeyOpts{}, false, spendLimitPlugin{})
		if w := g.do(http.MethodDelete, "/v1/files/file-missing", "", ""); w.Code != http.StatusNotFound {
			t.Errorf("DELETE /v1/files/file-missing: %d %s, want the store's 404", w.Code, w.Body)
		}
		if w := g.do(http.MethodGet, "/v1/files", "", ""); w.Code != http.StatusTooManyRequests {
			t.Errorf("files list: status = %d, want the spend limit's 429", w.Code)
		}
	})
}

// spendLimitPlugin refuses every call that could spend, as a spent budget
// does.
type spendLimitPlugin struct{}

func (spendLimitPlugin) Name() string  { return "spend_limit" }
func (spendLimitPlugin) Priority() int { return 10 }
func (spendLimitPlugin) ProcessRequest(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	if rc.Flags.NoSpend {
		return pipeline.ResultContinue()
	}
	return pipeline.ResultError(&models.APIError{Status: http.StatusTooManyRequests, Type: models.ErrTypeRateLimit, Code: "budget_exceeded", Message: "budget exceeded"})
}
func (spendLimitPlugin) ProcessResponse(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}

// Key model lists name models as clients request them, provider prefix and
// all. A run's model used to reach the auth plugin with the prefix stripped,
// so a key allowed "openai/gpt-4o" could not start a run on it.
func TestRunCreationChecksTheModelAsRequested(t *testing.T) {
	for _, route := range []struct{ name, path string }{
		{"create a run", "/v1/threads/thread_1/runs"},
		{"create a thread and run", "/v1/threads/runs"},
	} {
		t.Run(route.name, func(t *testing.T) {
			g := newAsstGateway(t, asstKeyOpts{models: []string{"openai/gpt-4o"}}, false)
			if w := g.do(http.MethodPost, route.path, `{"assistant_id":"asst_1","model":"openai/gpt-4o"}`, ""); w.Code != http.StatusOK {
				t.Errorf("a model the key may use: %d %s", w.Code, w.Body)
			}
			if w := g.do(http.MethodPost, route.path, `{"assistant_id":"asst_1","model":"openai/gpt-4o-mini"}`, ""); w.Code != http.StatusForbidden {
				t.Errorf("a model the key may not use: status = %d, want 403", w.Code)
			}
		})
	}
}
