package routing

import (
	"context"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// checkedMirror builds a mirror with one rule for gpt-4o onto target, whose
// lookups are counted and whose calls are sent to called.
func checkedMirror(targetModel string, lookups *int, called chan string) *Mirror {
	provider := &mockMirrorProvider{
		fn: func(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
			called <- req.Model
			return &models.ChatCompletionResponse{ID: "mirror-resp"}, nil
		},
	}
	cfg := config.MirrorConfig{
		Enabled: true,
		Rules: []config.MirrorRule{
			{SourceModel: "gpt-4o", TargetProvider: "target", TargetModel: targetModel, SampleRate: 1.0},
		},
	}
	return NewMirror(cfg, func(id string) (MirrorProvider, bool) {
		*lookups++
		if id == "target" {
			return provider, true
		}
		return nil, false
	})
}

// A check that refuses the rule's target stops the mirror before the target
// provider is even looked up.
func TestMirror_ExecuteAsyncChecked_RefusedTargetIsNotCalled(t *testing.T) {
	for _, tc := range []struct {
		name, targetModel, wantModel string
	}{
		{"rule-target-model", "target-model", "target-model"},
		{"request-model", "", "gpt-4o"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			lookups := 0
			called := make(chan string, 1)
			m := checkedMirror(tc.targetModel, &lookups, called)
			var gotProvider, gotModel string
			m.ExecuteAsyncChecked(&models.ChatCompletionRequest{Model: "gpt-4o"}, "openai", "gpt-4o", nil, func(provider, model string) bool {
				gotProvider, gotModel = provider, model
				return false
			})
			if gotProvider != "target" || gotModel != tc.wantModel {
				t.Fatalf("check got provider=%q model=%q, want target/%s", gotProvider, gotModel, tc.wantModel)
			}
			if lookups != 0 {
				t.Fatalf("target provider looked up %d times after the check refused it", lookups)
			}
			select {
			case model := <-called:
				t.Fatalf("refused target was called with model %q", model)
			case <-time.After(200 * time.Millisecond):
			}
		})
	}
}

// When the rule names no target model, the check is asked about the source
// model, the one the calling key was checked for, even when routing has since
// renamed the request's model; with no source model it falls back to the
// request's model.
func TestMirror_ExecuteAsyncChecked_NoTargetModelChecksSourceModel(t *testing.T) {
	for _, tc := range []struct {
		name, sourceModel, wantModel string
	}{
		{"source-model", "synthetic-caller-model", "synthetic-caller-model"},
		{"no-source-model", "", "gpt-4o"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			lookups := 0
			called := make(chan string, 1)
			m := checkedMirror("", &lookups, called)
			var gotModel string
			m.ExecuteAsyncChecked(&models.ChatCompletionRequest{Model: "gpt-4o"}, "openai", tc.sourceModel, nil, func(provider, model string) bool {
				gotModel = model
				return false
			})
			if gotModel != tc.wantModel {
				t.Fatalf("check got model %q, want %q", gotModel, tc.wantModel)
			}
			if lookups != 0 {
				t.Fatalf("target provider looked up %d times after the check refused it", lookups)
			}
		})
	}
}

// A check that allows the rule's target leaves the mirror as it was.
func TestMirror_ExecuteAsyncChecked_AllowedTargetIsCalled(t *testing.T) {
	lookups := 0
	called := make(chan string, 1)
	m := checkedMirror("target-model", &lookups, called)
	m.ExecuteAsyncChecked(&models.ChatCompletionRequest{Model: "gpt-4o"}, "openai", "gpt-4o", nil, func(provider, model string) bool {
		return provider == "target" && model == "target-model"
	})
	select {
	case model := <-called:
		if model != "target-model" {
			t.Fatalf("mirror sent model %q, want target-model", model)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("allowed mirror target was not called within timeout")
	}
}
