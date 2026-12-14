package pipeline

import (
	"context"
	"net/http"
	"slices"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// commitPublisher stands in for the cache: a PostCommit plugin.
type commitPublisher struct {
	order *[]string
}

func (p *commitPublisher) Name() string       { return "publisher" }
func (p *commitPublisher) Priority() int      { return 35 }
func (p *commitPublisher) IsPostCommit() bool { return true }
func (p *commitPublisher) ProcessRequest(context.Context, *models.RequestContext) PluginResult {
	return ResultContinue()
}
func (p *commitPublisher) ProcessResponse(context.Context, *models.RequestContext) PluginResult {
	*p.order = append(*p.order, "publish")
	return ResultContinue()
}

// commitObserver stands in for the request log and trace exporters: a
// PostParallel plugin. It only reads rc, and keeps what it saw on itself.
type commitObserver struct {
	order  *[]string
	errors int
	usage  *models.Usage
	body   bool
}

func (o *commitObserver) Name() string         { return "observer" }
func (o *commitObserver) Priority() int        { return 900 }
func (o *commitObserver) IsPostParallel() bool { return true }
func (o *commitObserver) ProcessRequest(context.Context, *models.RequestContext) PluginResult {
	return ResultContinue()
}
func (o *commitObserver) ProcessResponse(_ context.Context, rc *models.RequestContext) PluginResult {
	*o.order = append(*o.order, "observe")
	o.errors = len(rc.Errors)
	if rc.Response != nil {
		o.usage = rc.Response.Usage
		o.body = len(rc.Response.Choices) > 0
	}
	return ResultContinue()
}

// commitFixture is an engine with one late sequential check, a publisher and
// an observer, each recording when its response-side work ran.
func commitFixture(refuse *models.APIError) (*Engine, *commitObserver, *[]string) {
	order := &[]string{}
	check := &latePostPlugin{post: 505, mockPlugin: mockPlugin{name: "budget", priority: 40,
		onResp: func(context.Context, *models.RequestContext) PluginResult {
			*order = append(*order, "check")
			if refuse != nil {
				return ResultError(refuse)
			}
			return ResultContinue()
		}}}
	observer := &commitObserver{order: order}
	return NewEngine(observer, &commitPublisher{order: order}, check), observer, order
}

func answer(calls *int) ProviderFunc {
	return func(_ context.Context, rc *models.RequestContext) error {
		*calls++
		rc.Response = &models.ChatCompletionResponse{
			Model:   "fixture-model",
			Choices: []models.Choice{{Message: models.Message{Role: "assistant"}}},
			Usage:   &models.Usage{PromptTokens: 3, CompletionTokens: 4, TotalTokens: 7},
		}
		return nil
	}
}

// The commit runs after every sequential check, publishers after the commit,
// and observers last, whatever the plugins' priorities.
func TestResponseCommitRunsBetweenChecksAndPublication(t *testing.T) {
	engine, _, order := commitFixture(nil)
	rc := models.AcquireRequestContext()
	defer rc.Release()

	calls := 0
	err := engine.ProcessWithResponseCommit(context.Background(), rc, answer(&calls),
		func(context.Context, *models.RequestContext) *models.APIError {
			*order = append(*order, "commit")
			return nil
		})
	if err != nil || calls != 1 {
		t.Fatalf("err = %v, provider calls = %d; want nil and 1", err, calls)
	}
	if want := []string{"check", "commit", "publish", "observe"}; !slices.Equal(*order, want) {
		t.Errorf("response side ran %v, want %v", *order, want)
	}
}

// A commit that fails refuses the response: the provider is not called again,
// nothing publishes it, the observers see the error and the usage but not the
// content, and the handler gets the commit's error.
func TestFailedResponseCommitRefusesTheResponse(t *testing.T) {
	engine, observer, order := commitFixture(nil)
	rc := models.AcquireRequestContext()
	defer rc.Release()

	failure := &models.APIError{Status: http.StatusServiceUnavailable, Type: models.ErrTypeServer,
		Code: "response_storage_unavailable", Message: "Response could not be stored"}
	calls, commits := 0, 0
	err := engine.ProcessWithResponseCommit(context.Background(), rc, answer(&calls),
		func(context.Context, *models.RequestContext) *models.APIError {
			commits++
			return failure
		})
	if err != failure {
		t.Fatalf("err = %v, want the commit's error", err)
	}
	if calls != 1 || commits != 1 {
		t.Fatalf("provider calls = %d, commits = %d; want 1 and 1", calls, commits)
	}
	if slices.Contains(*order, "publish") {
		t.Errorf("a response whose commit failed was published: %v", *order)
	}
	if observer.errors != 1 || observer.body {
		t.Errorf("observer saw %d errors, content kept = %v; want 1 and false", observer.errors, observer.body)
	}
	if observer.usage == nil || observer.usage.TotalTokens != 7 {
		t.Errorf("observer usage = %+v, want the provider's 7 tokens", observer.usage)
	}
}

// A response a sequential check refuses, including a check that runs after
// the output guardrails, is neither committed nor published.
func TestRefusedResponseIsNeitherCommittedNorPublished(t *testing.T) {
	refusal := models.ErrForbidden("refused after the output checks")
	engine, observer, order := commitFixture(refusal)
	rc := models.AcquireRequestContext()
	defer rc.Release()

	calls, commits := 0, 0
	err := engine.ProcessWithResponseCommit(context.Background(), rc, answer(&calls),
		func(context.Context, *models.RequestContext) *models.APIError {
			commits++
			return nil
		})
	if err != refusal || calls != 1 {
		t.Fatalf("err = %v, provider calls = %d; want the refusal and 1", err, calls)
	}
	if commits != 0 || slices.Contains(*order, "publish") {
		t.Errorf("refused response: commits = %d, ran %v; want no commit and no publish", commits, *order)
	}
	if observer.errors != 1 {
		t.Errorf("observer saw %d errors, want 1", observer.errors)
	}
}

// Process and RunPostPlugins publish under the same rule: never after a
// refusal, whichever sequential plugin made it.
func TestPublishersRunOnlyForAcceptedResponses(t *testing.T) {
	for _, tc := range []struct {
		name      string
		refuse    *models.APIError
		published bool
	}{
		{"accepted", nil, true},
		{"refused late", models.ErrForbidden("refused"), false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			engine, _, order := commitFixture(tc.refuse)
			rc := models.AcquireRequestContext()
			defer rc.Release()

			calls := 0
			err := engine.Process(context.Background(), rc, answer(&calls))
			if (err == nil) != tc.published {
				t.Fatalf("err = %v", err)
			}
			if got := slices.Contains(*order, "publish"); got != tc.published {
				t.Errorf("published = %v, want %v (ran %v)", got, tc.published, *order)
			}
		})
	}
}

// Short-circuited and streamed requests have no accepted provider response
// at this point, so the commit never runs for them.
func TestResponseCommitSkipsShortCircuitAndStream(t *testing.T) {
	short := &mockPlugin{name: "short", priority: 10,
		onReq: func(context.Context, *models.RequestContext) PluginResult {
			return ResultShortCircuit(&models.ChatCompletionResponse{ID: "precomputed"})
		}}
	for _, tc := range []struct {
		name   string
		engine *Engine
		stream bool
	}{
		{"short-circuit", NewEngine(short), false},
		{"stream", NewEngine(), true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.IsStream = tc.stream

			commits := 0
			err := tc.engine.ProcessWithResponseCommit(context.Background(), rc,
				func(context.Context, *models.RequestContext) error { return nil },
				func(context.Context, *models.RequestContext) *models.APIError {
					commits++
					return nil
				})
			if err != nil || commits != 0 {
				t.Fatalf("err = %v, commits = %d; want nil and 0", err, commits)
			}
		})
	}
}
