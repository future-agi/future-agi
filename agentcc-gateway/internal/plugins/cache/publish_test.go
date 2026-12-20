package cache

import (
	"context"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
)

// lateResponseCheck is a sequential response-side check that runs after the
// output guardrails, where the budget and credit plugins record spend.
type lateResponseCheck struct {
	refuse *models.APIError
}

func (c *lateResponseCheck) Name() string      { return "late-check" }
func (c *lateResponseCheck) Priority() int     { return 40 }
func (c *lateResponseCheck) PostPriority() int { return 505 }
func (c *lateResponseCheck) ProcessRequest(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}
func (c *lateResponseCheck) ProcessResponse(context.Context, *models.RequestContext) pipeline.PluginResult {
	if c.refuse != nil {
		return pipeline.ResultError(c.refuse)
	}
	return pipeline.ResultContinue()
}

// The cache stores a response only once every response-side check has
// accepted it, including the checks that run after the output guardrails, so
// the next identical request is never served a response one of them refused.
func TestCacheStoresOnlyResponsesEveryCheckAccepted(t *testing.T) {
	for _, tc := range []struct {
		name   string
		refuse *models.APIError
		stored bool
	}{
		{"accepted", nil, true},
		{"refused after the output checks", models.ErrForbidden("refused"), false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p, store := newTestPlugin()
			engine := pipeline.NewEngine(p, &lateResponseCheck{refuse: tc.refuse})

			send := func() (int, error) {
				rc := models.AcquireRequestContext()
				defer rc.Release()
				rc.Request = makeReq("gpt-4o", "hello")
				rc.Model = "gpt-4o"
				calls := 0
				err := engine.Process(context.Background(), rc, func(_ context.Context, rc *models.RequestContext) error {
					calls++
					rc.Response = makeResp("fresh")
					return nil
				})
				return calls, err
			}

			calls, err := send()
			if calls != 1 || (err == nil) != tc.stored {
				t.Fatalf("first request: provider calls = %d, err = %v", calls, err)
			}
			if got := store.Len() > 0; got != tc.stored {
				t.Fatalf("stored = %v, want %v", got, tc.stored)
			}

			// An accepted response serves the repeat; a refused one does not.
			wantCalls := 1
			if tc.stored {
				wantCalls = 0
			}
			if calls, _ := send(); calls != wantCalls {
				t.Errorf("repeat request: provider calls = %d, want %d", calls, wantCalls)
			}
		})
	}
}
