package cache

import (
	"context"
	"encoding/json"
	"testing"
	"time"

	cachepkg "github.com/futureagi/agentcc-gateway/internal/cache"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestWorkspaceScopeIsolation_T5(t *testing.T) {
	rcWS1 := &models.RequestContext{
		Metadata: map[string]string{
			tenant.MetadataKeyOrgID: "org-shared",
			"key_workspace_id":      "ws-alpha",
		},
	}
	rcWS2 := &models.RequestContext{
		Metadata: map[string]string{
			tenant.MetadataKeyOrgID: "org-shared",
			"key_workspace_id":      "ws-beta",
		},
	}
	rcOrgOnly := &models.RequestContext{
		Metadata: map[string]string{
			tenant.MetadataKeyOrgID: "org-shared",
		},
	}

	s1 := orgScope(rcWS1)
	s2 := orgScope(rcWS2)
	sOrg := orgScope(rcOrgOnly)

	if s1 == s2 {
		t.Fatalf("workspaces in the same org must not share cache scope: ws1=%q ws2=%q", s1, s2)
	}
	if s1 == sOrg || s2 == sOrg {
		t.Fatalf("workspace-scoped keys must not share cache scope with org-only key: ws1=%q ws2=%q org=%q", s1, s2, sOrg)
	}
	if want := cachepkg.OrgScope("org-shared\x00ws-alpha"); s1 != want {
		t.Fatalf("orgScope(ws-alpha) = %q, want %q", s1, want)
	}

	// End-to-end exact cache isolation check through Plugin.
	store := cachepkg.NewStore(100)
	p := NewFromStore(store, time.Minute)

	makeReq := func(ws string) *models.RequestContext {
		msgContent, _ := json.Marshal("secret workspace prompt")
		return &models.RequestContext{
			Model: "gpt-4o-mini",
			Request: &models.ChatCompletionRequest{
				Model: "gpt-4o-mini",
				Messages: []models.Message{
					{Role: "user", Content: msgContent},
				},
			},
			Metadata: map[string]string{
				tenant.MetadataKeyOrgID: "org-shared",
				"key_workspace_id":      ws,
			},
		}
	}

	// Populate cache from ws-alpha.
	req1 := makeReq("ws-alpha")
	if res := p.ProcessRequest(context.Background(), req1); res.Action != pipeline.Continue {
		t.Fatalf("initial ws-alpha request expected MISS/Continue, got %+v", res)
	}
	ansContent, _ := json.Marshal("ws-alpha confidential answer")
	req1.Response = &models.ChatCompletionResponse{
		ID:      "chatcmpl-ws1",
		Object:  "chat.completion",
		Model:   "gpt-4o-mini",
		Choices: []models.Choice{{Index: 0, Message: models.Message{Role: "assistant", Content: ansContent}, FinishReason: "stop"}},
	}
	p.ProcessResponse(context.Background(), req1)

	// Same workspace ws-alpha hits the cache.
	req1Again := makeReq("ws-alpha")
	if res := p.ProcessRequest(context.Background(), req1Again); res.Action != pipeline.ShortCircuit || !req1Again.Flags.CacheHit {
		t.Fatalf("same workspace expected HIT/ShortCircuit, got action=%v hit=%v", res.Action, req1Again.Flags.CacheHit)
	}

	// Different workspace ws-beta in the SAME org MUST NOT hit ws-alpha's cached completion.
	req2 := makeReq("ws-beta")
	if res := p.ProcessRequest(context.Background(), req2); res.Action != pipeline.Continue || req2.Flags.CacheHit {
		t.Fatalf("cross-workspace request leaked cached response from ws-alpha! action=%v hit=%v", res.Action, req2.Flags.CacheHit)
	}
}
