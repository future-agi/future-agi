package pipeline

import (
	"context"
	"errors"
	"net/http"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/routing"
)

type capturePostPlugin struct {
	seenErr    error
	seenStatus int
}

func (p *capturePostPlugin) Name() string  { return "capture_post" }
func (p *capturePostPlugin) Priority() int { return 900 }
func (p *capturePostPlugin) ProcessRequest(context.Context, *models.RequestContext) PluginResult {
	return ResultContinue()
}
func (p *capturePostPlugin) ProcessResponse(_ context.Context, rc *models.RequestContext) PluginResult {
	if len(rc.Errors) > 0 {
		p.seenErr = rc.Errors[len(rc.Errors)-1]
	}
	p.seenStatus = models.ResponseStatus(rc)
	return ResultContinue()
}

func TestEngineProcessResolvesBudgetHopRefusalBeforePostPlugins(t *testing.T) {
	refusal := &models.APIError{
		Status:        http.StatusTooManyRequests,
		Type:          models.ErrTypeRateLimit,
		Code:          "budget_throttled",
		Message:       "the requests in flight hold what is left",
		RetryAfterSec: 1,
	}

	for _, stream := range []bool{false, true} {
		post := &capturePostPlugin{}
		eng := NewEngine(post)
		rc := &models.RequestContext{
			RequestID: "req-budget-hop",
			Model:     "gpt-4o",
			IsStream:  stream,
			Metadata:  map[string]string{},
		}
		rc.BudgetHopRefusal = refusal

		err := eng.Process(context.Background(), rc, func(context.Context, *models.RequestContext) error {
			return routing.SkipHop(nil, models.ReasonSkippedBudget)
		})
		var apiErr *models.APIError
		if !errors.As(err, &apiErr) || apiErr.Status != http.StatusTooManyRequests || apiErr.Code != "budget_throttled" {
			t.Fatalf("stream=%t: err=%v, want 429 budget_throttled", stream, err)
		}
		var postErr *models.APIError
		if !errors.As(post.seenErr, &postErr) || postErr.Status != http.StatusTooManyRequests || postErr.Code != "budget_throttled" {
			t.Fatalf("stream=%t: post plugin saw %v, want 429 budget_throttled", stream, post.seenErr)
		}
		if post.seenStatus != http.StatusTooManyRequests {
			t.Fatalf("stream=%t: ResponseStatus=%d, want 429", stream, post.seenStatus)
		}
	}
}
