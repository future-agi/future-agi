package pipeline

import (
	"context"
	"slices"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

type preCommitMockPlugin struct {
	mockPlugin
	onCommit func(ctx context.Context, rc *models.RequestContext) PluginResult
}

func (m *preCommitMockPlugin) CommitRequest(ctx context.Context, rc *models.RequestContext) PluginResult {
	if m.onCommit != nil {
		return m.onCommit(ctx, rc)
	}
	return ResultContinue()
}

func TestRequestCommit_RunsAfterPrePluginsAndBeforeProvider(t *testing.T) {
	var order []string
	p1 := &preCommitMockPlugin{
		mockPlugin: mockPlugin{
			name:     "p1",
			priority: 10,
			onReq: func(context.Context, *models.RequestContext) PluginResult {
				order = append(order, "pre:p1")
				return ResultContinue()
			},
			onResp: func(context.Context, *models.RequestContext) PluginResult {
				order = append(order, "post:p1")
				return ResultContinue()
			},
		},
		onCommit: func(context.Context, *models.RequestContext) PluginResult {
			order = append(order, "commit:p1")
			return ResultContinue()
		},
	}
	p2 := &mockPlugin{
		name:     "p2",
		priority: 20,
		onReq: func(context.Context, *models.RequestContext) PluginResult {
			order = append(order, "pre:p2")
			return ResultContinue()
		},
	}

	eng := NewEngine(p1, p2)
	rc := models.AcquireRequestContext()
	defer rc.Release()

	err := eng.ProcessWithRequestCommit(
		context.Background(),
		rc,
		func(context.Context, *models.RequestContext) error {
			order = append(order, "provider")
			rc.Response = &models.ChatCompletionResponse{ID: "ok"}
			return nil
		},
		func(context.Context, *models.RequestContext) *models.APIError {
			order = append(order, "commit:handler")
			return nil
		},
	)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}

	want := []string{"pre:p1", "pre:p2", "commit:p1", "commit:handler", "provider", "post:p1"}
	if !slices.Equal(order, want) {
		t.Fatalf("order = %v, want %v", order, want)
	}
}

func TestRequestCommit_SkippedOnPrePluginErrorOrShortCircuit(t *testing.T) {
	for _, tc := range []struct {
		name  string
		onReq func(context.Context, *models.RequestContext) PluginResult
	}{
		{
			name: "pre error",
			onReq: func(context.Context, *models.RequestContext) PluginResult {
				return ResultError(models.ErrGuardrailBlocked("content_blocked", "blocked"))
			},
		},
		{
			name: "short circuit",
			onReq: func(context.Context, *models.RequestContext) PluginResult {
				return ResultShortCircuit(&models.ChatCompletionResponse{ID: "cached"})
			},
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			commitPluginCalled := false
			handlerCommitCalled := false
			providerCalled := false

			p1 := &preCommitMockPlugin{
				mockPlugin: mockPlugin{name: "p1", priority: 10},
				onCommit: func(context.Context, *models.RequestContext) PluginResult {
					commitPluginCalled = true
					return ResultContinue()
				},
			}
			p2 := &mockPlugin{name: "p2", priority: 20, onReq: tc.onReq}

			eng := NewEngine(p1, p2)
			rc := models.AcquireRequestContext()
			defer rc.Release()

			_ = eng.ProcessWithRequestCommit(
				context.Background(),
				rc,
				func(context.Context, *models.RequestContext) error {
					providerCalled = true
					return nil
				},
				func(context.Context, *models.RequestContext) *models.APIError {
					handlerCommitCalled = true
					return nil
				},
			)

			if commitPluginCalled || handlerCommitCalled || providerCalled {
				t.Fatalf("commit/provider must not run: plugin=%v handler=%v provider=%v", commitPluginCalled, handlerCommitCalled, providerCalled)
			}
		})
	}
}

func TestRequestCommit_FailureStopsProviderAndRunsPostPlugins(t *testing.T) {
	providerCalled := false
	postCalled := false

	p := &mockPlugin{
		name:     "obs",
		priority: 10,
		onResp: func(context.Context, *models.RequestContext) PluginResult {
			postCalled = true
			return ResultContinue()
		},
	}
	eng := NewEngine(p)
	rc := models.AcquireRequestContext()
	defer rc.Release()

	commitErr := models.ErrInternal("commit failed")
	err := eng.ProcessWithRequestCommit(
		context.Background(),
		rc,
		func(context.Context, *models.RequestContext) error {
			providerCalled = true
			return nil
		},
		func(context.Context, *models.RequestContext) *models.APIError {
			return commitErr
		},
	)
	if err != commitErr {
		t.Fatalf("err = %v, want %v", err, commitErr)
	}
	if providerCalled {
		t.Fatal("provider must not be called when request commit fails")
	}
	if !postCalled {
		t.Fatal("post plugins must still run when request commit fails")
	}
}
