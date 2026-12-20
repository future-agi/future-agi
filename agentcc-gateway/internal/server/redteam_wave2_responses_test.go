package server

import (
	"bytes"
	"context"
	"fmt"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	costplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	creditsplugin "github.com/futureagi/agentcc-gateway/internal/plugins/credits"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/requestview"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestWave2_P0_02_ResponsesStreamOutputTracksHiddenWork(t *testing.T) {
	stream := "" +
		"event: response.created\ndata: {\"type\":\"response.created\",\"response\":{\"id\":\"r1\",\"model\":\"o3\"}}\n\n" +
		"event: response.output_item.added\ndata: {\"type\":\"response.output_item.added\",\"item\":{\"id\":\"rs_1\",\"type\":\"reasoning\",\"encrypted_content\":\"enc_abc\"}}\n\n" +
		"event: response.web_search_call.in_progress\ndata: {\"type\":\"response.web_search_call.in_progress\",\"item_id\":\"ws_1\"}\n\n" +
		"event: response.web_search_call.searching\ndata: {\"type\":\"response.web_search_call.searching\",\"item_id\":\"ws_1\"}\n\n" +
		"event: response.web_search_call.completed\ndata: {\"type\":\"response.web_search_call.completed\",\"item_id\":\"ws_1\"}\n\n" +
		"event: response.web_search_call.completed\ndata: {\"type\":\"response.web_search_call.completed\",\"item_id\":\"ws_2\"}\n\n" +
		"event: response.file_search_call.completed\ndata: {\"type\":\"response.file_search_call.completed\",\"item_id\":\"fs_1\"}\n\n" +
		"event: response.image_generation_call.partial_image\ndata: {\"type\":\"response.image_generation_call.partial_image\",\"partial_image_b64\":\"iVBORw0KGgo=\"}\n\n"

	var out responsesStreamOutput
	out.Write([]byte(stream))

	if out.chars != 0 {
		t.Fatalf("expected 0 visible text chars, got %d", out.chars)
	}
	if !out.hasHiddenWork() || !out.hasAnyOutput() {
		t.Fatalf("expected hasHiddenWork/hasAnyOutput to be true: %+v", out)
	}
	if out.reasoningEvents == 0 {
		t.Fatalf("expected reasoningEvents > 0")
	}
	if out.webSearches != 2 {
		t.Fatalf("expected 2 deduplicated webSearches, got %d", out.webSearches)
	}
	if out.toolEvents == 0 || out.partialImages == 0 {
		t.Fatalf("expected toolEvents > 0 and partialImages > 0, got toolEvents=%d partialImages=%d", out.toolEvents, out.partialImages)
	}

	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Response = &models.ChatCompletionResponse{Model: "o3"}
	rc.PassThrough = requestview.Responses([]byte(`{"model":"o3","input":"search web","stream":true}`))
	estimateBudgetedResponsesStream(context.Background(), rc, &out)
	if rc.Response.Usage == nil || rc.Response.Usage.ServerToolUse == nil || rc.Response.Usage.ServerToolUse.WebSearchRequests != 2 {
		t.Fatalf("expected estimated usage to preserve 2 web searches, got %+v", rc.Response.Usage)
	}
}

func TestWave2_P0_02_ResponsesMidStreamAbortBeforeTextNeverVoidsHold(t *testing.T) {
	// Upstream emits only response.created + hidden reasoning item, then blocks until client aborts.
	upstreamStarted := make(chan struct{}, 1)
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		flusher := w.(http.Flusher)
		fmt.Fprint(w, "event: response.created\ndata: {\"type\":\"response.created\",\"response\":{\"id\":\"resp_abort\",\"object\":\"response\",\"status\":\"in_progress\",\"model\":\"gpt-4o\",\"output\":[],\"usage\":null}}\n\n")
		fmt.Fprint(w, "event: response.output_item.added\ndata: {\"type\":\"response.output_item.added\",\"item\":{\"id\":\"rs_1\",\"type\":\"reasoning\",\"encrypted_content\":\"hidden_chain\"}}\n\n")
		flusher.Flush()
		select {
		case upstreamStarted <- struct{}{}:
		default:
		}
		<-r.Context().Done()
	}))
	defer up.Close()

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{Name: "managed", Key: respManagedKey, Owner: "o", KeyType: "managed", CreditBalance: 1,
			Metadata: map[string]string{"org_id": respOrg}},
	}
	cfg.Providers["openai"] = config.ProviderConfig{BaseURL: up.URL, APIFormat: "openai", Models: []string{"gpt-4o"}}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	tenants := tenant.NewStore()
	tenants.Set(respOrg, &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{
		"openai": {Enabled: true, APIKey: "org-key", Models: []string{"gpt-4o"}},
	}})
	ks := auth.NewKeyStore(cfg.Auth)
	mdb := testModelDBPtr()
	probe := &costProbe{}
	engine := pipeline.NewEngine(authplugin.New(ks, true), costplugin.New(true, mdb.Load, tenants, nil),
		creditsplugin.New(true, ks), probe)
	srv := New(cfg, "", registry, engine, ks, nil, nil, nil, mdb, tenants, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)

	var managedKey *auth.APIKey
	for _, k := range ks.List() {
		if k.Name == "managed" {
			managedKey = k
			break
		}
	}
	if managedKey == nil {
		t.Fatal("managed key missing")
	}
	before := managedKey.BalanceMicros()

	reqCtx, cancel := context.WithCancel(context.Background())
	req := httptest.NewRequest(http.MethodPost, "/v1/responses", bytes.NewBufferString(`{"model":"gpt-4o","stream":true,"max_output_tokens":200,"input":"think deeply"}`))
	req.Header.Set("Authorization", "Bearer "+respManagedKey)
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()

	done := make(chan struct{})
	go func() {
		defer close(done)
		srv.httpServer.Handler.ServeHTTP(w, req.WithContext(reqCtx))
	}()

	select {
	case <-upstreamStarted:
	case <-time.After(5 * time.Second):
		cancel()
		t.Fatal("timed out waiting for upstream SSE start")
	}
	// Give the gateway a moment to read the initial SSE events, then abort mid-stream before any text delta!
	time.Sleep(40 * time.Millisecond)
	cancel()

	select {
	case <-done:
	case <-time.After(5 * time.Second):
		t.Fatal("handler did not finish after client abort")
	}

	run := probe.last(t, 1)
	debit := before - managedKey.BalanceMicros()
	if debit <= 0 {
		t.Fatalf("P0-02 free-ride regression: mid-stream SSE abort before text deltas debited %d micros (want > 0 hold charge)", debit)
	}
	if run.usageUnreadable != creditsplugin.UsageDispatchedWithoutUsage {
		t.Fatalf("expected usage_unreadable=%q, got %q", creditsplugin.UsageDispatchedWithoutUsage, run.usageUnreadable)
	}
	if run.usage == nil || run.usage.CompletionTokens != 200 {
		t.Fatalf("expected hold usage (200 completion tokens), got %+v", run.usage)
	}
}
