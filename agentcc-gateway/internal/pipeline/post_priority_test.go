package pipeline

import (
	"context"
	"net/http"
	"slices"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

type latePostPlugin struct {
	mockPlugin
	post int
}

func (p *latePostPlugin) PostPriority() int { return p.post }

// A plugin with a PostPriority keeps its place among the request-side checks
// and moves among the response-side work: budgets check before guardrails and
// record after the cost plugin.
func TestPostPriorityMovesOnlyTheResponseSideWork(t *testing.T) {
	var pre, post []string
	plugin := func(name string, priority int) mockPlugin {
		return mockPlugin{name: name, priority: priority,
			onReq: func(context.Context, *models.RequestContext) PluginResult {
				pre = append(pre, name)
				return ResultContinue()
			},
			onResp: func(context.Context, *models.RequestContext) PluginResult {
				post = append(post, name)
				return ResultContinue()
			},
		}
	}
	budget := &latePostPlugin{mockPlugin: plugin("budget", 40), post: 505}
	guardrails, cost, credits := plugin("guardrails", 50), plugin("cost", 500), plugin("credits", 510)
	engine := NewEngine(&credits, &cost, &guardrails, budget)

	rc := models.AcquireRequestContext()
	defer rc.Release()
	if err := engine.Process(context.Background(), rc, func(context.Context, *models.RequestContext) error { return nil }); err != nil {
		t.Fatal(err)
	}
	if want := []string{"budget", "guardrails", "cost", "credits"}; !slices.Equal(pre, want) {
		t.Errorf("request side ran %v, want %v", pre, want)
	}
	if want := []string{"guardrails", "cost", "budget", "credits"}; !slices.Equal(post, want) {
		t.Errorf("response side ran %v, want %v", post, want)
	}
}

// parallelPlugin is a mockPlugin whose response side runs in the parallel
// phase, as the request log, trace and metrics plugins do.
type parallelPlugin struct {
	mockPlugin
}

func (p *parallelPlugin) IsPostParallel() bool { return true }

// When the provider call fails, the client gets the provider's error, so that
// is what the request is recorded as: a response-side error that follows it
// (an output guardrail that finds no output to inspect, and refuses) does not
// replace it. The plugins that read the outcome, sequential or parallel, see
// the provider's error as the request's first and last error.
func TestProviderFailureStaysTheRecordedError(t *testing.T) {
	failure := &models.APIError{Status: http.StatusBadGateway, Code: "upstream_error", Message: "the upstream's response could not be read as JSON"}
	refusal := &models.APIError{Status: http.StatusForbidden, Code: "output_guardrail_unsupported", Message: "refused"}
	type seen struct{ first, last error }
	var sequential, parallel seen
	look := func(rc *models.RequestContext) seen {
		if len(rc.Errors) == 0 {
			return seen{}
		}
		return seen{rc.Errors[0], rc.Errors[len(rc.Errors)-1]}
	}
	guardrail := &mockPlugin{name: "guardrails", priority: 50,
		onResp: func(context.Context, *models.RequestContext) PluginResult { return ResultError(refusal) }}
	logger := &mockPlugin{name: "logging", priority: 900,
		onResp: func(_ context.Context, rc *models.RequestContext) PluginResult {
			sequential = look(rc)
			return ResultContinue()
		}}
	observer := &parallelPlugin{mockPlugin: mockPlugin{name: "otel", priority: 950,
		onResp: func(_ context.Context, rc *models.RequestContext) PluginResult {
			parallel = look(rc)
			return ResultContinue()
		}}}
	engine := NewEngine(guardrail, logger, observer)

	rc := models.AcquireRequestContext()
	defer rc.Release()
	err := engine.Process(context.Background(), rc, func(context.Context, *models.RequestContext) error { return failure })
	if err != failure {
		t.Fatalf("Process returned %v, want the provider's error", err)
	}
	for name, got := range map[string]seen{"sequential": sequential, "parallel": parallel} {
		if got.first != failure || got.last != failure {
			t.Errorf("%s plugin saw first=%v last=%v, want the provider's error as both", name, got.first, got.last)
		}
	}

	// A response-side block after a provider call that succeeded is still
	// what the request fails with.
	rc2 := models.AcquireRequestContext()
	defer rc2.Release()
	if err := engine.Process(context.Background(), rc2, func(context.Context, *models.RequestContext) error { return nil }); err != refusal {
		t.Fatalf("Process returned %v, want the block", err)
	}
	if sequential.last != refusal || parallel.last != refusal {
		t.Fatalf("plugins saw %v and %v last, want the block", sequential.last, parallel.last)
	}
}

// A stream the relay ended with the provider's failure is marked
// (Flags.ProviderFailed): RunPostPlugins then keeps that failure as the
// request's recorded error, as Process does after a failed provider call. An
// unmarked stream records the response-side error as before.
func TestRunPostPluginsKeepsAMarkedProviderFailure(t *testing.T) {
	failure := &models.APIError{Status: http.StatusBadGateway, Code: "upstream_error", Message: "the upstream's final stream event carried no data"}
	refusal := &models.APIError{Status: http.StatusForbidden, Code: "output_guardrail_unsupported", Message: "refused"}
	var seenLast error
	guardrail := &mockPlugin{name: "guardrails", priority: 50,
		onResp: func(context.Context, *models.RequestContext) PluginResult { return ResultError(refusal) }}
	logger := &mockPlugin{name: "logging", priority: 900,
		onResp: func(_ context.Context, rc *models.RequestContext) PluginResult {
			seenLast = rc.Errors[len(rc.Errors)-1]
			return ResultContinue()
		}}
	engine := NewEngine(guardrail, logger)

	for _, marked := range []bool{true, false} {
		rc := models.AcquireRequestContext()
		rc.IsStream = true
		rc.AddError(failure)
		rc.Flags.ProviderFailed = marked
		engine.RunPostPlugins(context.Background(), rc)
		want := error(refusal)
		if marked {
			want = failure
		}
		if last := rc.Errors[len(rc.Errors)-1]; last != want || seenLast != want {
			t.Errorf("marked=%v: last error %v, logging saw %v; want %v", marked, last, seenLast, want)
		}
		rc.Release()
	}
}

// A response-side block, as an output guardrail's, refuses a non-streamed
// response: Process returns it for the handler to write, and the plugins after
// it see the request as failed. A streamed response is already sent, so
// Process does not run the response side for it.
func TestProcessReturnsAResponseSideBlock(t *testing.T) {
	block := &models.APIError{Status: http.StatusForbidden, Code: "content_blocked", Message: "blocked"}
	var errorsSeenAfter int
	guardrail := &mockPlugin{name: "guardrails", priority: 50,
		onResp: func(context.Context, *models.RequestContext) PluginResult { return ResultError(block) }}
	logger := &mockPlugin{name: "logging", priority: 900,
		onResp: func(_ context.Context, rc *models.RequestContext) PluginResult {
			errorsSeenAfter = len(rc.Errors)
			return ResultContinue()
		}}
	engine := NewEngine(guardrail, logger)

	for _, stream := range []bool{false, true} {
		rc := models.AcquireRequestContext()
		rc.IsStream = stream
		errorsSeenAfter = -1
		err := engine.Process(context.Background(), rc, func(context.Context, *models.RequestContext) error { return nil })
		if stream {
			if err != nil || errorsSeenAfter != -1 {
				t.Errorf("stream: err = %v, response side ran = %v; want nil and not run", err, errorsSeenAfter != -1)
			}
		} else if err != block || errorsSeenAfter != 1 {
			t.Errorf("non-streamed: err = %v, errors seen after the block = %d; want the block and 1", err, errorsSeenAfter)
		}
		rc.Release()
	}
}
