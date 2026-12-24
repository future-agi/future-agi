package server

import (
	"slices"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestFailoverHopsHopNamesUsesHopRouted(t *testing.T) {
	tests := []struct {
		name       string
		requested  string
		providerID string
		model      string
		judged     *judgedTarget
		want       []string
	}{
		{
			name:       "prefixed request to bare model on matching provider",
			requested:  "openai/gpt-5",
			providerID: "openai",
			model:      "gpt-5",
			want:       nil,
		},
		{
			name:       "bare request to prefixed model on matching provider",
			requested:  "gpt-5",
			providerID: "openai",
			model:      "openai/gpt-5",
			want:       nil,
		},
		{
			name:       "prefixed request to bare model on different provider still judged",
			requested:  "openai/gpt-5",
			providerID: "anthropic",
			model:      "gpt-5",
			want:       []string{"gpt-5"},
		},
		{
			name:       "override to another model still judged",
			requested:  "openai/gpt-5",
			providerID: "openai",
			model:      "gpt-4o",
			want:       []string{"gpt-4o"},
		},
		{
			name:       "model already judged by routing returns nil",
			requested:  "team-model",
			providerID: "anthropic",
			model:      "claude-sonnet",
			judged:     &judgedTarget{provider: "anthropic", model: "claude-sonnet"},
			want:       nil,
		},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			rc := &models.RequestContext{Model: tc.requested}
			hops := failoverHops{judged: tc.judged}
			got := hops.hopNames(rc, tc.providerID, tc.model)
			if !slices.Equal(got, tc.want) {
				t.Fatalf("hopNames(%q, %q, %q) = %v, want %v", tc.requested, tc.providerID, tc.model, got, tc.want)
			}
		})
	}
}
