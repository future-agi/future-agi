package server

import (
	"context"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

// TestOME1057ResolutionFallbackBooksJudgedName: a resolution-time fallback
// entry "anthropic/claude-x" is sent as "claude-x" (the adapter strips its
// prefix), and is judged on "anthropic/claude-x": its spend must be booked
// under that judged name once it serves, never under the bare upstream id
// no check judged (review finding, alias-target-guard).
func TestOME1057ResolutionFallbackBooksJudgedName(t *testing.T) {
	cfg := config.DefaultConfig()
	off := false
	cfg.Providers["anthropic"] = config.ProviderConfig{BaseURL: "http://127.0.0.1:1", APIFormat: "anthropic", APIKey: "fixture",
		Models: []string{"claude-x"}, AutoDiscover: &off, Local: &off}
	cfg.Providers["openai"] = config.ProviderConfig{BaseURL: "http://127.0.0.1:1", APIFormat: "openai", APIKey: "fixture",
		Models: []string{"gpt-4o"}, AutoDiscover: &off, Local: &off}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	releaseTestServer(t, srv)
	h := srv.handlers

	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Model = "o1057-unserved"
	rc.Request = &models.ChatCompletionRequest{Model: rc.Model}
	rc.Routing.Models = []string{"anthropic/claude-x"}
	p, sent, err := h.resolveProvider(context.Background(), rc, rc.Model)
	if err != nil || p == nil || p.ID() != "anthropic" {
		t.Fatalf("resolution-time fallback: provider %v, err %v; want anthropic", p, err)
	}
	if sent != "claude-x" {
		t.Fatalf("fallback sent %q, want the adapter's bare id claude-x", sent)
	}
	recordServedBy(rc, p) // the fallback served
	if got := rc.SpendModel(); got != "anthropic/claude-x" {
		t.Errorf("spend booked under %q, want the judged name anthropic/claude-x", got)
	}
	if got := rc.PolicyModels(); len(got) != 2 || got[1] != "anthropic/claude-x" {
		t.Errorf("PolicyModels %q, want the requested model and anthropic/claude-x", got)
	}
}
