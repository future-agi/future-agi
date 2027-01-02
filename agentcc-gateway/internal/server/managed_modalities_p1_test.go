package server

import (
	"bytes"
	"context"
	"encoding/binary"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	videoprov "github.com/futureagi/agentcc-gateway/internal/providers/video"
	"github.com/futureagi/agentcc-gateway/internal/providers/video/videotest"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
	"github.com/futureagi/agentcc-gateway/internal/video"
	"github.com/futureagi/agentcc-gateway/internal/video/artifacts"
	"github.com/futureagi/agentcc-gateway/internal/video/capability"
	"github.com/futureagi/agentcc-gateway/internal/video/lifecycle"
)

// P1-1: Saving a dummy BYOK key for a video provider MUST NOT bypass managed
// billing on platform-key video adapters.
func TestP1_1_VideoPlatformAdapterIgnoresDummyBYOKKey(t *testing.T) {
	setupVideoGW := func(t *testing.T, orgCfg *tenant.OrgConfig) *managedTestGateway {
		t.Helper()
		g := newManagedTestGatewayWith(t, orgCfg, managedGatewayOptions{})
		g.ledger.SetMicros("org-m", auth.USDToMicros(50))

		vc := config.DefaultConfig().Video
		vc.Enabled = true
		vc.Store = "memory"
		vc.AllowNonDurableStore = true
		vc.Submit.SyncWait = 0
		vc.Limits.OrgMaxActiveJobs = 100
		vc.Providers = map[string]config.VideoProviderConfig{
			"byteplus": {
				Enabled:        true,
				Models:         []string{"dreamina-seedance-2-5-260628"},
				Region:         "ap-southeast-1",
				AccountRef:     "acct-test",
				TariffRevision: capability.BytePlusRevision,
				Limits:         config.VideoProviderLimits{SubmitRPM: 100, PollQPS: 100, MaxActiveTasks: 100},
				Deadlines:      config.VideoProviderDeadlines{Submit: time.Minute, Read: time.Second, Run: time.Hour, Reconcile: time.Second},
				Poll:           config.VideoProviderPoll{BaseInterval: time.Second},
			},
		}
		fake := videotest.NewFakeProvider(videotest.Script{
			Capabilities: capability.BytePlus(),
			Submit: videotest.JSONReply(videoprov.SubmitResult{
				ProviderJobID: "bp-1",
				ProviderState: "queued",
				Normalized:    videoprov.StateQueued,
			}),
		})
		t.Cleanup(fake.Close)
		adapters := videoprov.NewRegistry()
		if err := adapters.Register(fake.Adapter()); err != nil {
			t.Fatal(err)
		}
		blobs, err := artifacts.NewDisk(t.TempDir(), vc.Artifacts.MaxBytes)
		if err != nil {
			t.Fatal(err)
		}
		st := video.NewMemoryStore()
		svc, err := lifecycle.New(lifecycle.Options{
			Config:                vc,
			Store:                 st,
			Adapters:              adapters,
			Artifacts:             blobs,
			Engine:                pipeline.NewEngine(),
			ManagedLedger:         g.ledger,
			RequireManagedCredits: true,
			ManagedMarkupBps:      500,
		})
		if err != nil {
			t.Fatal(err)
		}
		g.srv.handlers.videoStore = st
		g.srv.handlers.videoService = svc
		return g
	}

	postVid := func(g *managedTestGateway, idem string) *httptest.ResponseRecorder {
		body := `{"model":"byteplus/dreamina-seedance-2-5-260628","prompt":"ocean wave","duration_seconds":5,"resolution":"720p","aspect_ratio":"16:9"}`
		req := httptest.NewRequest(http.MethodPost, "/v1/videos", strings.NewReader(body))
		req.Header.Set("Authorization", "Bearer "+managedOrgKey)
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("Idempotency-Key", idem)
		w := httptest.NewRecorder()
		g.srv.httpServer.Handler.ServeHTTP(w, req)
		return w
	}

	// Case A: Org has dummy BYOK key for "byteplus" AND managed credits OFF -> MUST get 403 future_agi_credits_off!
	gOff := setupVideoGW(t, &tenant.OrgConfig{
		Providers: map[string]*tenant.ProviderConfig{
			"byteplus": {Enabled: true, APIKey: "sk-dummy-unused-byok-key"},
		},
	})
	wOff := postVid(gOff, "p1-1-off")
	if wOff.Code != http.StatusForbidden || !strings.Contains(wOff.Body.String(), "future_agi_credits_off") {
		t.Fatalf("P1-1: org with dummy BYOK byteplus key and credits off got status=%d body=%s, want 403 future_agi_credits_off", wOff.Code, wOff.Body.String())
	}

	// Case B: Org has dummy BYOK key for "byteplus" AND managed credits ON -> MUST reserve managed credits (HeldMicros > 0)!
	gOn := setupVideoGW(t, &tenant.OrgConfig{
		ManagedModels: &tenant.ManagedModelsConfig{Enabled: true},
		Providers: map[string]*tenant.ProviderConfig{
			"byteplus": {Enabled: true, APIKey: "sk-dummy-unused-byok-key"},
		},
	})
	wOn := postVid(gOn, "p1-1-on")
	if wOn.Code != http.StatusOK && wOn.Code != http.StatusAccepted {
		t.Fatalf("P1-1: org with dummy BYOK byteplus key and credits on got status=%d body=%s", wOn.Code, wOn.Body.String())
	}
	if acct := gOn.account(t, "org-m"); acct.HeldMicros <= 0 {
		t.Fatalf("P1-1: platform video adapter billed $0 (HeldMicros=%d) because org saved dummy BYOK key!", acct.HeldMicros)
	}
}

// P1-2: Token-priced image response with OpenAI metadata fields (background, quality, size)
// and NO usage MUST charge hold (not mistake background/quality/size for reported cost!).
func TestP1_2_TokenPricedImageWithMetadataExtrasChargesHold(t *testing.T) {
	upstream := newModalityUpstream(t, func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"created":1700000000,"data":[{"b64_json":"AA=="}],"background":"opaque","quality":"high","size":"1024x1024","output_format":"png"}`))
	})
	catModels := map[string]*catalog.Model{
		"openai/gpt-image-token": {
			ID:               "openai/gpt-image-token",
			Mode:             modeldb.ModeImageGeneration,
			OutputModalities: []string{"image"},
			Prices:           catalog.Prices{Prompt: 0.000005, Completion: 0.00004},
			Endpoints:        []catalog.Endpoint{{Source: catalog.SourcePriceCard, DataCollection: catalog.DataCollectionDeny, Prices: catalog.Prices{Prompt: 0.000005, Completion: 0.00004}}},
		},
	}
	orgCfg := &tenant.OrgConfig{ManagedModels: &tenant.ManagedModelsConfig{Enabled: true}}
	g := newModalitiesTestGateway(t, orgCfg, upstream, "managed-img", "openai", catalog.SourcePriceCard, catModels)
	g.ledger.SetMicros("org-m", auth.USDToMicros(10))

	req := httptest.NewRequest(http.MethodPost, "/v1/images/generations", strings.NewReader(`{"model":"openai/gpt-image-token","prompt":"a red cube"}`))
	req.Header.Set("Authorization", "Bearer "+managedOrgKey)
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	g.srv.httpServer.Handler.ServeHTTP(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("image status=%d body=%s", w.Code, w.Body.String())
	}
	acct := g.account(t, "org-m")
	if acct.HeldMicros != 0 {
		t.Fatalf("HeldMicros=%d want 0", acct.HeldMicros)
	}
	if acct.SpentMicros <= 0 {
		t.Fatalf("P1-2: token-priced image with background/quality/size extras and no usage voided to $0 (SpentMicros=%d)!", acct.SpentMicros)
	}
}

// P1-3: Managed native /v1/responses MUST inject max_output_tokens matching the reserved ceiling
// when caller omits max_output_tokens (preventing unbounded output exploit on disconnect).
func TestP1_3_ManagedResponsesInjectsReservedMaxOutputTokens(t *testing.T) {
	upstream := newModalityUpstream(t, func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"id":"resp_p1_3","object":"response","status":"completed","model":"openai/gpt-4o","output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"ok"}]}],"usage":{"input_tokens":10,"output_tokens":5,"total_tokens":15}}`))
	})
	catModels := map[string]*catalog.Model{
		"openai/gpt-4o": {
			ID:        "openai/gpt-4o",
			Mode:      modeldb.ModeChat,
			Prices:    catalog.Prices{Prompt: 0.0000025, Completion: 0.00001},
			Endpoints: []catalog.Endpoint{{Source: catalog.SourceVercel, DataCollection: catalog.DataCollectionDeny, Prices: catalog.Prices{Prompt: 0.0000025, Completion: 0.00001}}},
		},
	}
	orgCfg := &tenant.OrgConfig{ManagedModels: &tenant.ManagedModelsConfig{Enabled: true}}
	g := newModalitiesTestGateway(t, orgCfg, upstream, "vercel", "openai", catalog.SourceVercel, catModels)
	g.ledger.SetMicros("org-m", auth.USDToMicros(10))

	req := httptest.NewRequest(http.MethodPost, "/v1/responses", strings.NewReader(`{"model":"openai/gpt-4o","input":"hello"}`))
	req.Header.Set("Authorization", "Bearer "+managedOrgKey)
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	g.srv.httpServer.Handler.ServeHTTP(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("responses status=%d body=%s", w.Code, w.Body.String())
	}
	rawBody, _ := upstream.body.Load().(string)
	var wire map[string]any
	if err := json.Unmarshal([]byte(rawBody), &wire); err != nil {
		t.Fatalf("wire body invalid JSON: %v (%s)", err, rawBody)
	}
	v, ok := wire["max_output_tokens"].(float64)
	if !ok || v <= 0 || v > 4096 {
		t.Fatalf("P1-3: managed /v1/responses without max_output_tokens did not inject reserved max_output_tokens (<=4096); wire=%s", rawBody)
	}
}

// P1-4: Managed native /v1/responses failover MUST call reserveAdd so a dearer failover hop
// exceeding remaining balance is skipped (insufficient credits) rather than dispatched uncovered.
func TestP1_4_ManagedResponsesFailoverCallsReserveAdd(t *testing.T) {
	cheapUpstream := newModalityUpstream(t, func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusServiceUnavailable)
		_, _ = w.Write([]byte(`{"error":{"message":"cheap busy","type":"server_error"}}`))
	})
	var dearRespCalls atomic.Int64
	dearUpstream := newModalityUpstream(t, func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodPost {
			dearRespCalls.Add(1)
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"id":"resp_dear","object":"response","status":"completed","model":"openai/cheap-model","output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"expensive"}]}],"usage":{"input_tokens":10,"output_tokens":10,"total_tokens":20}}`))
	})

	orgCfg := &tenant.OrgConfig{
		ManagedModels: &tenant.ManagedModelsConfig{Enabled: true},
		Routing:       &tenant.RoutingConfig{FallbackEnabled: true},
	}
	off := false
	g := newManagedTestGatewayWith(t, orgCfg, managedGatewayOptions{
		configure: func(cfg *config.Config) {
			cfg.Routing.DefaultStrategy = "weighted"
			cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{
				"openai/cheap-model": {
					{Provider: "cheap-managed", Weight: 1000000},
					{Provider: "dear-managed", Weight: 1},
				},
			}
			cfg.Routing.Failover.Enabled = true
			cfg.Routing.Failover.MaxAttempts = 2
			cfg.Providers["cheap-managed"] = config.ProviderConfig{
				Type: catalog.SourceVercel, APIFormat: "openai", APIKey: "vk-cheap", BaseURL: cheapUpstream.server.URL,
				Managed: true, Models: []string{"openai/cheap-model"}, AutoDiscover: &off,
			}
			cfg.Providers["dear-managed"] = config.ProviderConfig{
				Type: catalog.SourcePriceCard, APIFormat: "openai", APIKey: "vk-dear", BaseURL: dearUpstream.server.URL,
				Managed: true, Models: []string{"openai/cheap-model"}, AutoDiscover: &off,
			}
		},
	})
	g.srv.handlers.catalog.Put(&catalog.Snapshot{
		ProviderID: "cheap-managed", CatalogSource: catalog.SourceVercel, Source: catalog.OriginPriceCard, FetchedAt: time.Now(),
		Models: map[string]*catalog.Model{
			"openai/cheap-model": {
				ID:        "openai/cheap-model",
				Mode:      modeldb.ModeChat,
				Prices:    catalog.Prices{Prompt: 0.000001, Completion: 0.000001},
				Endpoints: []catalog.Endpoint{{Source: catalog.SourceVercel, DataCollection: catalog.DataCollectionDeny, Prices: catalog.Prices{Prompt: 0.000001, Completion: 0.000001}}},
			},
		},
	})
	g.srv.handlers.catalog.Put(&catalog.Snapshot{
		ProviderID: "dear-managed", CatalogSource: catalog.SourcePriceCard, Source: catalog.OriginPriceCard, FetchedAt: time.Now(),
		Models: map[string]*catalog.Model{
			// $1.00 per output token -> 100 tokens = $100 >> $0.05 balance!
			"openai/cheap-model": {
				ID:        "openai/cheap-model",
				Mode:      modeldb.ModeChat,
				Prices:    catalog.Prices{Prompt: 0.000001, Completion: 1.0},
				Endpoints: []catalog.Endpoint{{Source: catalog.SourcePriceCard, DataCollection: catalog.DataCollectionDeny, Prices: catalog.Prices{Prompt: 0.000001, Completion: 1.0}}},
			},
		},
	})
	// Balance covers cheap-model (micro-pennies) but CANNOT cover dear-managed ($100+).
	g.ledger.SetMicros("org-m", auth.USDToMicros(0.05))

	req := httptest.NewRequest(http.MethodPost, "/v1/responses", strings.NewReader(`{"model":"openai/cheap-model","input":"hello","max_output_tokens":100}`))
	req.Header.Set("Authorization", "Bearer "+managedOrgKey)
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	g.srv.httpServer.Handler.ServeHTTP(w, req)
	if cheapUpstream.calls.Load() == 0 {
		t.Fatalf("cheap primary was never called: status=%d body=%s", w.Code, w.Body.String())
	}
	if dearRespCalls.Load() != 0 {
		t.Fatalf("P1-4: dear failover hop was dispatched uncovered (%d POST calls) without reserveAdd! status=%d body=%s", dearRespCalls.Load(), w.Code, w.Body.String())
	}
}

// P1-5: Managed native /v1/responses failing over to org's OWN BYOK provider key
// MUST NOT bill managed credits (non-stream & stream).
func TestP1_5_ManagedResponsesFailoverToOrgOwnedKeyNotBilledToCredits(t *testing.T) {
	managedUpstream := newModalityUpstream(t, func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusServiceUnavailable)
		_, _ = w.Write([]byte(`{"error":{"message":"managed unavailable","type":"server_error"}}`))
	})
	byokUpstream := newModalityUpstream(t, func(w http.ResponseWriter, r *http.Request) {
		raw, _ := p1ReadBody(r)
		if strings.Contains(raw, `"stream":true`) {
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = w.Write([]byte("event: response.completed\ndata: {\"type\":\"response.completed\",\"response\":{\"id\":\"resp_byok_s\",\"object\":\"response\",\"status\":\"completed\",\"model\":\"openai/gpt-4o\",\"output\":[{\"type\":\"message\",\"role\":\"assistant\",\"content\":[{\"type\":\"output_text\",\"text\":\"byok stream\"}]}],\"usage\":{\"input_tokens\":1000,\"output_tokens\":500,\"total_tokens\":1500}}}\n\n"))
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"id":"resp_byok_ns","object":"response","status":"completed","model":"openai/gpt-4o","output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"byok"}]}],"usage":{"input_tokens":1000,"output_tokens":500,"total_tokens":1500}}`))
	})

	orgCfg := &tenant.OrgConfig{
		ManagedModels: &tenant.ManagedModelsConfig{Enabled: true},
		Routing:       &tenant.RoutingConfig{FallbackEnabled: true},
		Providers: map[string]*tenant.ProviderConfig{
			"byok-alt": {Enabled: true, APIKey: "sk-org-byok-secret", APIFormat: "openai", Models: []string{"gpt-4o-byok"}},
		},
	}
	off := false
	g := newManagedTestGatewayWith(t, orgCfg, managedGatewayOptions{
		configure: func(cfg *config.Config) {
			cfg.Routing.DefaultStrategy = "weighted"
			cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{
				"openai/gpt-4o": {
					{Provider: "vercel-managed", Weight: 1000000},
					{Provider: "byok-alt", Weight: 1},
				},
			}
			cfg.Routing.Failover.Enabled = true
			cfg.Routing.Failover.MaxAttempts = 2
			cfg.Providers["vercel-managed"] = config.ProviderConfig{
				Type: catalog.SourceVercel, APIFormat: "openai", APIKey: "vk-managed", BaseURL: managedUpstream.server.URL,
				Managed: true, Models: []string{"openai/gpt-4o"}, AutoDiscover: &off,
			}
			cfg.Providers["byok-alt"] = config.ProviderConfig{
				Type: "openai", APIFormat: "openai", APIKey: "sk-platform-unused", BaseURL: byokUpstream.server.URL,
				Models: []string{"openai/gpt-4o"}, AutoDiscover: &off,
			}
		},
	})
	g.srv.handlers.catalog.Put(&catalog.Snapshot{
		ProviderID: "vercel-managed", CatalogSource: catalog.SourceVercel, Source: catalog.OriginPriceCard, FetchedAt: time.Now(),
		Models: map[string]*catalog.Model{
			"openai/gpt-4o": {
				ID:        "openai/gpt-4o",
				Mode:      modeldb.ModeChat,
				Prices:    catalog.Prices{Prompt: 0.001, Completion: 0.002},
				Endpoints: []catalog.Endpoint{{Source: catalog.SourceVercel, DataCollection: catalog.DataCollectionDeny, Prices: catalog.Prices{Prompt: 0.001, Completion: 0.002}}},
			},
		},
	})
	g.ledger.SetMicros("org-m", auth.USDToMicros(100))

	for _, tc := range []struct {
		name string
		body string
	}{
		{"non_stream", `{"model":"openai/gpt-4o","input":"hello","max_output_tokens":64}`},
		{"stream", `{"model":"openai/gpt-4o","input":"hello","max_output_tokens":64,"stream":true}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			before := g.account(t, "org-m").SpentMicros
			req := httptest.NewRequest(http.MethodPost, "/v1/responses", strings.NewReader(tc.body))
			req.Header.Set("Authorization", "Bearer "+managedOrgKey)
			req.Header.Set("Content-Type", "application/json")
			w := httptest.NewRecorder()
			g.srv.httpServer.Handler.ServeHTTP(w, req)
			if w.Code != http.StatusOK {
				t.Fatalf("%s status=%d body=%s", tc.name, w.Code, w.Body.String())
			}
			if managedUpstream.calls.Load() == 0 {
				t.Fatalf("%s did not hit managed primary before failing over to BYOK!", tc.name)
			}
			if gotAuth, _ := byokUpstream.auth.Load().(string); gotAuth != "Bearer sk-org-byok-secret" {
				t.Fatalf("%s did not hit org BYOK provider, auth=%q", tc.name, gotAuth)
			}
			acct := g.account(t, "org-m")
			if acct.HeldMicros != 0 {
				t.Fatalf("%s HeldMicros=%d want 0", tc.name, acct.HeldMicros)
			}
			if acct.SpentMicros != before {
				t.Fatalf("P1-5 (%s): failover to org BYOK key was billed to managed credits! spent delta=%d", tc.name, acct.SpentMicros-before)
			}
		})
	}
}

func p1ReadBody(r *http.Request) (string, error) {
	if r.Body == nil {
		return "", nil
	}
	var buf bytes.Buffer
	_, err := buf.ReadFrom(r.Body)
	return buf.String(), err
}

// P1-6: Post-dispatch errors (HTTP 200 unreadable body / upstream timeout / connection drop)
// on managed embedding, image, speech, transcription, translation, rerank MUST charge hold (NOT void to $0).
func TestP1_6_NonChatPostDispatchErrorsChargeHold(t *testing.T) {
	var mode atomic.Value
	mode.Store("malformed200")
	upstream := newModalityUpstream(t, func(w http.ResponseWriter, r *http.Request) {
		switch mode.Load().(string) {
		case "malformed200":
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(`{not valid json`))
		case "timeout":
			select {
			case <-r.Context().Done():
			case <-time.After(2 * time.Second):
			}
		case "speech_read_drop":
			w.Header().Set("Content-Type", "audio/mpeg")
			w.Header().Set("Content-Length", "1000")
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte("abcd"))
			if f, ok := w.(http.Flusher); ok {
				f.Flush()
			}
			if hj, ok := w.(http.Hijacker); ok {
				if conn, _, err := hj.Hijack(); err == nil {
					_ = conn.Close()
				}
			}
		}
	})

	mkModel := func(id string, m modeldb.ModelMode, pr catalog.Prices) *catalog.Model {
		return &catalog.Model{
			ID:        id,
			Mode:      m,
			Prices:    pr,
			Endpoints: []catalog.Endpoint{{Source: catalog.SourcePriceCard, DataCollection: catalog.DataCollectionDeny, Prices: pr}},
		}
	}
	catModels := map[string]*catalog.Model{
		"openai/text-embedding-3-small": mkModel("openai/text-embedding-3-small", modeldb.ModeEmbedding, catalog.Prices{Prompt: 0.001}),
		"bfl/flux-3-image":              {ID: "bfl/flux-3-image", Mode: modeldb.ModeImageGeneration, OutputModalities: []string{"image"}, Prices: catalog.Prices{Image: 0.04}, Endpoints: []catalog.Endpoint{{Source: catalog.SourcePriceCard, DataCollection: catalog.DataCollectionDeny, Prices: catalog.Prices{Image: 0.04}}}},
		"openai/tts-1":                  mkModel("openai/tts-1", modeldb.ModeAudioSpeech, catalog.Prices{Prompt: 0.001}),
		"openai/whisper-1":              mkModel("openai/whisper-1", modeldb.ModeAudioTranscription, catalog.Prices{Audio: 0.01}),
		"cohere/rerank-v3":              mkModel("cohere/rerank-v3", modeldb.ModeRerank, catalog.Prices{Request: 0.02}),
	}
	orgCfg := &tenant.OrgConfig{ManagedModels: &tenant.ManagedModelsConfig{Enabled: true}}
	g := newModalitiesTestGateway(t, orgCfg, upstream, "managed-p1-6", "openai", catalog.SourcePriceCard, catModels)
	g.ledger.SetMicros("org-m", auth.USDToMicros(100))

	// 1. Embedding malformed 200 -> charges hold!
	mode.Store("malformed200")
	before := g.account(t, "org-m").SpentMicros
	req := httptest.NewRequest(http.MethodPost, "/v1/embeddings", strings.NewReader(`{"model":"openai/text-embedding-3-small","input":"charge me on unreadable 200"}`))
	req.Header.Set("Authorization", "Bearer "+managedOrgKey)
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	g.srv.httpServer.Handler.ServeHTTP(w, req)
	if g.account(t, "org-m").SpentMicros <= before {
		t.Fatalf("P1-6: embedding unreadable 200 voided to $0 (status=%d spent=%d)", w.Code, g.account(t, "org-m").SpentMicros-before)
	}

	// 2. Image timeout -> charges hold!
	mode.Store("timeout")
	before = g.account(t, "org-m").SpentMicros
	tctx, cancel := context.WithTimeout(context.Background(), 60*time.Millisecond)
	defer cancel()
	req = httptest.NewRequest(http.MethodPost, "/v1/images/generations", strings.NewReader(`{"model":"bfl/flux-3-image","prompt":"timeout test"}`)).WithContext(tctx)
	req.Header.Set("Authorization", "Bearer "+managedOrgKey)
	req.Header.Set("Content-Type", "application/json")
	w = httptest.NewRecorder()
	g.srv.httpServer.Handler.ServeHTTP(w, req)
	if g.account(t, "org-m").SpentMicros <= before {
		t.Fatalf("P1-6: image post-dispatch timeout voided to $0 (status=%d spent=%d body=%s)", w.Code, g.account(t, "org-m").SpentMicros-before, w.Body.String())
	}

	// 3. Speech mid-body read drop -> charges hold!
	mode.Store("speech_read_drop")
	before = g.account(t, "org-m").SpentMicros
	req = httptest.NewRequest(http.MethodPost, "/v1/audio/speech", strings.NewReader(`{"model":"openai/tts-1","input":"hello truncated speech","voice":"alloy"}`))
	req.Header.Set("Authorization", "Bearer "+managedOrgKey)
	req.Header.Set("Content-Type", "application/json")
	w = httptest.NewRecorder()
	g.srv.httpServer.Handler.ServeHTTP(w, req)
	if g.account(t, "org-m").SpentMicros <= before {
		t.Fatalf("P1-6: speech mid-body read error voided to $0 (status=%d spent=%d)", w.Code, g.account(t, "org-m").SpentMicros-before)
	}

	// 4. Transcription timeout -> charges hold!
	mode.Store("timeout")
	before = g.account(t, "org-m").SpentMicros
	tctx2, cancel2 := context.WithTimeout(context.Background(), 60*time.Millisecond)
	defer cancel2()
	mp, ct := makeMultipartAudio(t, "openai/whisper-1", makeModalitiesWAV(2), "clip.wav")
	req = httptest.NewRequest(http.MethodPost, "/v1/audio/transcriptions", mp).WithContext(tctx2)
	req.Header.Set("Authorization", "Bearer "+managedOrgKey)
	req.Header.Set("Content-Type", ct)
	w = httptest.NewRecorder()
	g.srv.httpServer.Handler.ServeHTTP(w, req)
	if g.account(t, "org-m").SpentMicros <= before {
		t.Fatalf("P1-6: transcription post-dispatch timeout voided to $0 (status=%d spent=%d)", w.Code, g.account(t, "org-m").SpentMicros-before)
	}

	// 5. Rerank malformed 200 -> charges hold! (Cohere adapter implements RerankProvider)
	mode.Store("malformed200")
	gCohere := newModalitiesTestGateway(t, orgCfg, upstream, "managed-cohere-p1-6", "cohere", catalog.SourcePriceCard, map[string]*catalog.Model{
		"cohere/rerank-v3": mkModel("cohere/rerank-v3", modeldb.ModeRerank, catalog.Prices{Request: 0.02}),
	})
	gCohere.ledger.SetMicros("org-m", auth.USDToMicros(100))
	before = gCohere.account(t, "org-m").SpentMicros
	req = httptest.NewRequest(http.MethodPost, "/v1/rerank", strings.NewReader(`{"model":"cohere/rerank-v3","query":"q","documents":["a","b"]}`))
	req.Header.Set("Authorization", "Bearer "+managedOrgKey)
	req.Header.Set("Content-Type", "application/json")
	w = httptest.NewRecorder()
	gCohere.srv.httpServer.Handler.ServeHTTP(w, req)
	if gCohere.account(t, "org-m").SpentMicros <= before {
		t.Fatalf("P1-6: rerank unreadable 200 voided to $0 (status=%d spent=%d body=%s)", w.Code, gCohere.account(t, "org-m").SpentMicros-before, w.Body.String())
	}
}

// P1-8: Managed OpenRouter native /v1/responses MUST send provider.data_collection="deny",
// allow_fallbacks=false, and usage.include=true (and NEVER leak Vercel providerOptions).
func TestP1_8_ManagedOpenRouterResponsesPinsDataCollectionDeny(t *testing.T) {
	upstream := newModalityUpstream(t, func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"id":"resp_or_1","object":"response","status":"completed","model":"openai/gpt-4o","output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"ok"}]}],"usage":{"input_tokens":10,"output_tokens":5,"total_tokens":15}}`))
	})
	catModels := map[string]*catalog.Model{
		"openai/gpt-4o": {
			ID:        "openai/gpt-4o",
			Mode:      modeldb.ModeChat,
			Prices:    catalog.Prices{Prompt: 0.0000025, Completion: 0.00001},
			Endpoints: []catalog.Endpoint{{Source: catalog.SourceOpenRouter, DataCollection: catalog.DataCollectionDeny, Prices: catalog.Prices{Prompt: 0.0000025, Completion: 0.00001}}},
		},
	}
	orgCfg := &tenant.OrgConfig{ManagedModels: &tenant.ManagedModelsConfig{Enabled: true}}
	g := newModalitiesTestGateway(t, orgCfg, upstream, "openrouter-managed", "openai", catalog.SourceOpenRouter, catModels)
	g.ledger.SetMicros("org-m", auth.USDToMicros(10))

	req := httptest.NewRequest(http.MethodPost, "/v1/responses", strings.NewReader(`{"model":"openai/gpt-4o","input":"hello","max_output_tokens":64}`))
	req.Header.Set("Authorization", "Bearer "+managedOrgKey)
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	g.srv.httpServer.Handler.ServeHTTP(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("status=%d body=%s", w.Code, w.Body.String())
	}
	rawBody, _ := upstream.body.Load().(string)
	var wire struct {
		Provider *struct {
			AllowFallbacks *bool  `json:"allow_fallbacks"`
			DataCollection string `json:"data_collection"`
		} `json:"provider"`
		ProviderOptions json.RawMessage `json:"providerOptions"`
		Usage           *struct {
			Include bool `json:"include"`
		} `json:"usage"`
	}
	if err := json.Unmarshal([]byte(rawBody), &wire); err != nil {
		t.Fatalf("unmarshal wire: %v (%s)", err, rawBody)
	}
	if wire.Provider == nil || wire.Provider.DataCollection != "deny" || wire.Provider.AllowFallbacks == nil || *wire.Provider.AllowFallbacks {
		t.Fatalf("P1-8: managed OpenRouter /v1/responses missing provider.data_collection=deny / allow_fallbacks=false; wire=%s", rawBody)
	}
	if len(wire.ProviderOptions) != 0 {
		t.Fatalf("P1-8: managed OpenRouter /v1/responses leaked providerOptions; wire=%s", rawBody)
	}
	if wire.Usage == nil || !wire.Usage.Include {
		t.Fatalf("P1-8: managed OpenRouter /v1/responses missing usage.include=true; wire=%s", rawBody)
	}
}

// P1-9 + P2-2: Spoofed trailing 2-byte WAV data chunk AND out-of-range reported cost
// on managed audio transcription MUST NEVER under-bill or void to $0.
func TestP1_9_And_P2_2_AudioSpoofedWAVAndOutOfRangeReportedCost(t *testing.T) {
	var respJSON atomic.Value
	respJSON.Store(`{"text":"hello world"}`)
	upstream := newModalityUpstream(t, func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(respJSON.Load().(string)))
	})
	catModels := map[string]*catalog.Model{
		"openai/whisper-1": {
			ID:        "openai/whisper-1",
			Mode:      modeldb.ModeAudioTranscription,
			Prices:    catalog.Prices{Audio: 0.01},
			Endpoints: []catalog.Endpoint{{Source: catalog.SourceOpenRouter, DataCollection: catalog.DataCollectionDeny, Prices: catalog.Prices{Audio: 0.01}}},
		},
	}
	orgCfg := &tenant.OrgConfig{ManagedModels: &tenant.ManagedModelsConfig{Enabled: true}}
	g := newModalitiesTestGateway(t, orgCfg, upstream, "openrouter-managed", "openai", catalog.SourceOpenRouter, catModels)
	g.ledger.SetMicros("org-m", auth.USDToMicros(100))

	t.Run("P1_9_spoofed_WAV", func(t *testing.T) {
		// P1-9: 5-second WAV (160,000 bytes) + trailing 2-byte spoofed "data" chunk.
		wav := makeModalitiesWAV(5)
		trailing := make([]byte, 10)
		copy(trailing[0:4], "data")
		binary.LittleEndian.PutUint32(trailing[4:8], 2)
		spoofed := append(wav, trailing...)
		binary.LittleEndian.PutUint32(spoofed[4:8], uint32(len(spoofed)-8))

		before := g.account(t, "org-m").SpentMicros
		mp, ct := makeMultipartAudio(t, "openai/whisper-1", spoofed, "spoof.wav")
		req := httptest.NewRequest(http.MethodPost, "/v1/audio/transcriptions", mp)
		req.Header.Set("Authorization", "Bearer "+managedOrgKey)
		req.Header.Set("Content-Type", ct)
		w := httptest.NewRecorder()
		g.srv.httpServer.Handler.ServeHTTP(w, req)
		if w.Code != http.StatusOK {
			t.Fatalf("spoof WAV status=%d body=%s", w.Code, w.Body.String())
		}
		spent := g.account(t, "org-m").SpentMicros - before
		if spent < 50_000 {
			t.Fatalf("P1-9: spoofed trailing 2-byte WAV chunk under-billed! spent=%d micros, want >=50000", spent)
		}

	})
	t.Run("P2_2_out_of_range_cost", func(t *testing.T) {
		// P2-2: Out-of-range reported cost (>MaxReportedCostUSD) on unmeasured non-WAV audio MUST charge hold (NOT $0).
		respJSON.Store(`{"text":"hello","usage":{"cost":99999}}`)
		before := g.account(t, "org-m").SpentMicros
		mp2, ct2 := makeMultipartAudio(t, "openai/whisper-1", bytes.Repeat([]byte("a"), 5000), "clip.mp3")
		req2 := httptest.NewRequest(http.MethodPost, "/v1/audio/transcriptions", mp2)
		req2.Header.Set("Authorization", "Bearer "+managedOrgKey)
		req2.Header.Set("Content-Type", ct2)
		w2 := httptest.NewRecorder()
		g.srv.httpServer.Handler.ServeHTTP(w2, req2)
		if w2.Code != http.StatusOK {
			t.Fatalf("out-of-range cost status=%d body=%s", w2.Code, w2.Body.String())
		}
		if spent2 := g.account(t, "org-m").SpentMicros - before; spent2 <= 0 {
			t.Fatalf("P2-2: out-of-range reported cost (>MaxReportedCostUSD) voided to $0! spent=%d", spent2)
		}
	})
}

// P2-4: Embedding input_type_unsupported error MUST NOT leak managed internal provider ID.
func TestP2_4_EmbeddingInputTypeErrorRedactsManagedProviderName(t *testing.T) {
	upstream := newModalityUpstream(t, func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
	})
	catModels := map[string]*catalog.Model{
		"openai/text-embedding-3-small": {
			ID:        "openai/text-embedding-3-small",
			Mode:      modeldb.ModeEmbedding,
			Prices:    catalog.Prices{Prompt: 0.000001},
			Endpoints: []catalog.Endpoint{{Source: catalog.SourceVercel, DataCollection: catalog.DataCollectionDeny, Prices: catalog.Prices{Prompt: 0.000001}}},
		},
	}
	orgCfg := &tenant.OrgConfig{ManagedModels: &tenant.ManagedModelsConfig{Enabled: true, AllowDataCollection: true}}
	g := newModalitiesTestGateway(t, orgCfg, upstream, "vercel", "openai", catalog.SourceVercel, catModels)
	g.ledger.SetMicros("org-m", auth.USDToMicros(10))

	req := httptest.NewRequest(http.MethodPost, "/v1/embeddings", strings.NewReader(`{"model":"openai/text-embedding-3-small","input":"hi","input_type":"query"}`))
	req.Header.Set("Authorization", "Bearer "+managedOrgKey)
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	g.srv.httpServer.Handler.ServeHTTP(w, req)
	if w.Code != http.StatusBadRequest {
		t.Fatalf("status=%d body=%s, want 400", w.Code, w.Body.String())
	}
	bodyLower := strings.ToLower(w.Body.String())
	if strings.Contains(bodyLower, "vercel") {
		t.Fatalf("P2-4: embedding input_type_unsupported leaked managed provider ID: %s", w.Body.String())
	}
}

// Managed video MUST still honor org ProviderLock and DataPolicy (ZDR / data_collection)
// when Routing.ProviderRulesAllEndpoints is enabled.
func TestP1_1b_ManagedVideoEnforcesOrgProviderLockAndDataPolicy(t *testing.T) {
	setupVideoGW := func(t *testing.T, orgCfg *tenant.OrgConfig) *managedTestGateway {
		t.Helper()
		g := newManagedTestGatewayWith(t, orgCfg, managedGatewayOptions{})
		g.ledger.SetMicros("org-m", auth.USDToMicros(50))

		vc := config.DefaultConfig().Video
		vc.Enabled = true
		vc.Store = "memory"
		vc.AllowNonDurableStore = true
		vc.Submit.SyncWait = 0
		vc.Limits.OrgMaxActiveJobs = 100
		vc.Providers = map[string]config.VideoProviderConfig{
			"byteplus": {
				Enabled:        true,
				Models:         []string{"dreamina-seedance-2-5-260628"},
				Region:         "ap-southeast-1",
				AccountRef:     "acct-test",
				TariffRevision: capability.BytePlusRevision,
				Limits:         config.VideoProviderLimits{SubmitRPM: 100, PollQPS: 100, MaxActiveTasks: 100},
				Deadlines:      config.VideoProviderDeadlines{Submit: time.Minute, Read: time.Second, Run: time.Hour, Reconcile: time.Second},
				Poll:           config.VideoProviderPoll{BaseInterval: time.Second},
			},
		}
		fake := videotest.NewFakeProvider(videotest.Script{
			Capabilities: capability.BytePlus(),
			Submit: videotest.JSONReply(videoprov.SubmitResult{
				ProviderJobID: "bp-zdr-1",
				ProviderState: "queued",
				Normalized:    videoprov.StateQueued,
			}),
		})
		t.Cleanup(fake.Close)
		adapters := videoprov.NewRegistry()
		if err := adapters.Register(fake.Adapter()); err != nil {
			t.Fatal(err)
		}
		blobs, err := artifacts.NewDisk(t.TempDir(), vc.Artifacts.MaxBytes)
		if err != nil {
			t.Fatal(err)
		}
		st := video.NewMemoryStore()
		svc, err := lifecycle.New(lifecycle.Options{
			Config:                vc,
			Store:                 st,
			Adapters:              adapters,
			Artifacts:             blobs,
			Engine:                pipeline.NewEngine(),
			ManagedLedger:         g.ledger,
			RequireManagedCredits: true,
			ManagedMarkupBps:      500,
		})
		if err != nil {
			t.Fatal(err)
		}
		g.srv.handlers.videoStore = st
		g.srv.handlers.videoService = svc
		return g
	}

	postVid := func(g *managedTestGateway, idem string) *httptest.ResponseRecorder {
		body := `{"model":"byteplus/dreamina-seedance-2-5-260628","prompt":"ocean wave","duration_seconds":5,"resolution":"720p","aspect_ratio":"16:9"}`
		req := httptest.NewRequest(http.MethodPost, "/v1/videos", strings.NewReader(body))
		req.Header.Set("Authorization", "Bearer "+managedOrgKey)
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("Idempotency-Key", idem)
		w := httptest.NewRecorder()
		g.srv.httpServer.Handler.ServeHTTP(w, req)
		return w
	}

	yes := true
	// Case A: DataPolicy.ZDR + ProviderRulesAllEndpoints=true -> MUST refuse managed video with 403 & 0 hold!
	gZDR := setupVideoGW(t, &tenant.OrgConfig{
		ManagedModels: &tenant.ManagedModelsConfig{Enabled: true},
		Routing: &tenant.RoutingConfig{
			ProviderRulesAllEndpoints: &yes,
			DataPolicy:                &tenant.DataPolicyConfig{ZDR: true},
		},
	})
	wZDR := postVid(gZDR, "p1-1b-zdr")
	if wZDR.Code != http.StatusForbidden {
		t.Fatalf("managed video bypassed DataPolicy.ZDR: status=%d body=%s, want 403", wZDR.Code, wZDR.Body.String())
	}
	if acct := gZDR.account(t, "org-m"); acct.HeldMicros != 0 || acct.SpentMicros != 0 {
		t.Fatalf("refused ZDR managed video leaked hold/spend: %+v", acct)
	}

	// Case B: ProviderLock denying byteplus + ProviderRulesAllEndpoints=true -> MUST refuse managed video with 403 & 0 hold!
	gLock := setupVideoGW(t, &tenant.OrgConfig{
		ManagedModels: &tenant.ManagedModelsConfig{Enabled: true},
		Routing: &tenant.RoutingConfig{
			ProviderRulesAllEndpoints: &yes,
			ProviderLock:              &tenant.ProviderLockConfig{Enabled: true, DenyProviders: []string{"byteplus"}},
		},
	})
	wLock := postVid(gLock, "p1-1b-lock")
	if wLock.Code != http.StatusForbidden {
		t.Fatalf("managed video bypassed ProviderLock: status=%d body=%s, want 403", wLock.Code, wLock.Body.String())
	}
	if acct := gLock.account(t, "org-m"); acct.HeldMicros != 0 || acct.SpentMicros != 0 {
		t.Fatalf("refused ProviderLock managed video leaked hold/spend: %+v", acct)
	}
}

// P1-A: When the admitted cheap provider's circuit is open so executeProviderFailover
// sends the FIRST hop (AttemptPrimary) directly to an expensive provider on a $0.05
// balance, reserveAdd MUST still run and refuse/skip the uncovered expensive hop with
// 0 upstream POSTs (both non-stream and stream). Also verifies a clean same-provider
// retry after 503 does not take a redundant second hold.
func TestP1_A_ManagedResponsesPrimaryOnDifferentProviderCallsReserveAdd(t *testing.T) {
	cheapUpstream := newModalityUpstream(t, func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusServiceUnavailable)
		_, _ = w.Write([]byte(`{"error":{"message":"cheap down","type":"server_error"}}`))
	})
	var dearRespCalls atomic.Int64
	dearUpstream := newModalityUpstream(t, func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodPost {
			dearRespCalls.Add(1)
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"id":"resp_dear","object":"response","status":"completed","model":"openai/cheap-model","output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"expensive"}]}],"usage":{"input_tokens":10,"output_tokens":10,"total_tokens":20}}`))
	})

	orgCfg := &tenant.OrgConfig{
		ManagedModels: &tenant.ManagedModelsConfig{Enabled: true},
		Routing:       &tenant.RoutingConfig{FallbackEnabled: true},
	}
	off := false
	g := newManagedTestGatewayWith(t, orgCfg, managedGatewayOptions{
		configure: func(cfg *config.Config) {
			cfg.Routing.DefaultStrategy = "weighted"
			cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{
				"openai/cheap-model": {
					{Provider: "cheap-managed", Weight: 1000000},
					{Provider: "dear-managed", Weight: 1},
				},
			}
			cfg.Routing.Failover.Enabled = true
			cfg.Routing.Failover.MaxAttempts = 2
			cfg.Routing.CircuitBreaker.Enabled = true
			cfg.Routing.CircuitBreaker.FailureThreshold = 1
			cfg.Routing.CircuitBreaker.Cooldown = time.Minute
			cfg.Providers["cheap-managed"] = config.ProviderConfig{
				Type: catalog.SourcePriceCard, APIFormat: "openai", APIKey: "vk-cheap", BaseURL: cheapUpstream.server.URL,
				Managed: true, Models: []string{"openai/cheap-model"}, AutoDiscover: &off,
			}
			cfg.Providers["dear-managed"] = config.ProviderConfig{
				Type: catalog.SourcePriceCard, APIFormat: "openai", APIKey: "vk-dear", BaseURL: dearUpstream.server.URL,
				Managed: true, Models: []string{"openai/cheap-model"}, AutoDiscover: &off,
			}
		},
	})
	g.srv.handlers.catalog.Put(&catalog.Snapshot{
		ProviderID: "cheap-managed", CatalogSource: catalog.SourcePriceCard, Source: catalog.OriginPriceCard, FetchedAt: time.Now(),
		Models: map[string]*catalog.Model{
			"openai/cheap-model": {
				ID:        "openai/cheap-model",
				Mode:      modeldb.ModeChat,
				Prices:    catalog.Prices{Prompt: 0.000001, Completion: 0.000001},
				Endpoints: []catalog.Endpoint{{Source: catalog.SourcePriceCard, DataCollection: catalog.DataCollectionDeny, Prices: catalog.Prices{Prompt: 0.000001, Completion: 0.000001}}},
			},
		},
	})
	g.srv.handlers.catalog.Put(&catalog.Snapshot{
		ProviderID: "dear-managed", CatalogSource: catalog.SourcePriceCard, Source: catalog.OriginPriceCard, FetchedAt: time.Now(),
		Models: map[string]*catalog.Model{
			// $1.00 per output token -> 100 tokens = $100 >> $0.05 balance.
			"openai/cheap-model": {
				ID:        "openai/cheap-model",
				Mode:      modeldb.ModeChat,
				Prices:    catalog.Prices{Prompt: 0.000001, Completion: 1.0},
				Endpoints: []catalog.Endpoint{{Source: catalog.SourcePriceCard, DataCollection: catalog.DataCollectionDeny, Prices: catalog.Prices{Prompt: 0.000001, Completion: 1.0}}},
			},
		},
	})
	g.ledger.SetMicros("org-m", auth.USDToMicros(0.05))

	// Warm-up request trips cheap-managed's circuit breaker (FailureThreshold=1).
	warmReq := httptest.NewRequest(http.MethodPost, "/v1/responses", strings.NewReader(`{"model":"openai/cheap-model","input":"trip","max_output_tokens":100}`))
	warmReq.Header.Set("Authorization", "Bearer "+managedOrgKey)
	warmReq.Header.Set("Content-Type", "application/json")
	g.srv.httpServer.Handler.ServeHTTP(httptest.NewRecorder(), warmReq)
	if cheapUpstream.calls.Load() == 0 {
		t.Fatalf("warm-up did not hit cheap-managed to trip circuit")
	}

	// Now cheap-managed's circuit is OPEN: router sends the FIRST hop (AttemptPrimary)
	// directly to dear-managed. Both non-stream and stream MUST refuse via reserveAdd
	// with 0 upstream POSTs to dear-managed and 0 spend.
	for _, tc := range []struct {
		name string
		body string
	}{
		{"non_stream", `{"model":"openai/cheap-model","input":"hello","max_output_tokens":100}`},
		{"stream", `{"model":"openai/cheap-model","input":"hello","max_output_tokens":100,"stream":true}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			g.ledger.SetMicros("org-m", auth.USDToMicros(0.05))
			cheapUpstream.calls.Store(0)
			dearRespCalls.Store(0)
			before := g.account(t, "org-m").SpentMicros
			req := httptest.NewRequest(http.MethodPost, "/v1/responses", strings.NewReader(tc.body))
			req.Header.Set("Authorization", "Bearer "+managedOrgKey)
			req.Header.Set("Content-Type", "application/json")
			w := httptest.NewRecorder()
			g.srv.httpServer.Handler.ServeHTTP(w, req)
			if cheapUpstream.calls.Load() != 0 {
				t.Fatalf("%s: expected cheap-managed circuit to stay open (0 calls), got %d", tc.name, cheapUpstream.calls.Load())
			}
			if dearRespCalls.Load() != 0 {
				t.Fatalf("P1-A (%s): dear-managed first hop was dispatched uncovered (%d POSTs) when cheap circuit was open! status=%d body=%s", tc.name, dearRespCalls.Load(), w.Code, w.Body.String())
			}
			acct := g.account(t, "org-m")
			if acct.HeldMicros != 0 || acct.SpentMicros != before {
				t.Fatalf("P1-A (%s): expected 0 held and 0 spent delta, got held=%d spent_delta=%d", tc.name, acct.HeldMicros, acct.SpentMicros-before)
			}
		})
	}

	// Clean same-provider retry after 503 MUST NOT take a redundant second hold.
	t.Run("clean_same_provider_retry_no_double_hold", func(t *testing.T) {
		var retryCalls atomic.Int64
		flakyUpstream := newModalityUpstream(t, func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			if r.Method == http.MethodPost && retryCalls.Add(1) == 1 {
				w.WriteHeader(http.StatusServiceUnavailable)
				_, _ = w.Write([]byte(`{"error":{"message":"transient 503","type":"server_error"}}`))
				return
			}
			_, _ = w.Write([]byte(`{"id":"resp_retry_ok","object":"response","status":"completed","model":"openai/retry-model","output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"ok"}]}],"usage":{"input_tokens":10,"output_tokens":5,"total_tokens":15}}`))
		})
		orgCfgRetry := &tenant.OrgConfig{ManagedModels: &tenant.ManagedModelsConfig{Enabled: true}}
		gRetry := newManagedTestGatewayWith(t, orgCfgRetry, managedGatewayOptions{
			configure: func(cfg *config.Config) {
				cfg.Routing.DefaultStrategy = "weighted"
				cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{
					"openai/retry-model": {
						{Provider: "a-flaky-managed", Weight: 1000000},
						{Provider: "z-backup-managed", Weight: 1},
					},
				}
				cfg.Routing.Failover.Enabled = true
				cfg.Routing.Failover.MaxAttempts = 1
				cfg.Routing.Retry.Enabled = true
				cfg.Routing.Retry.MaxRetries = 1
				cfg.Routing.Retry.InitialDelay = time.Millisecond
				cfg.Routing.Retry.MaxDelay = 5 * time.Millisecond
				cfg.Routing.Retry.OnStatusCodes = []int{503}
				cfg.Providers["a-flaky-managed"] = config.ProviderConfig{
					Type: catalog.SourcePriceCard, APIFormat: "openai", APIKey: "vk-flaky", BaseURL: flakyUpstream.server.URL,
					Managed: true, Models: []string{"openai/retry-model"}, AutoDiscover: &off,
				}
				cfg.Providers["z-backup-managed"] = config.ProviderConfig{
					Type: catalog.SourcePriceCard, APIFormat: "openai", APIKey: "vk-backup", BaseURL: dearUpstream.server.URL,
					Managed: true, Models: []string{"openai/retry-model"}, AutoDiscover: &off,
				}
			},
		})
		price := catalog.Prices{Prompt: 0.0001, Completion: 0.01} // 100 output tokens -> ~$1.05 hold with markup
		for _, pid := range []string{"a-flaky-managed", "z-backup-managed"} {
			gRetry.srv.handlers.catalog.Put(&catalog.Snapshot{
				ProviderID: pid, CatalogSource: catalog.SourcePriceCard, Source: catalog.OriginPriceCard, FetchedAt: time.Now(),
				Models: map[string]*catalog.Model{
					"openai/retry-model": {
						ID:        "openai/retry-model",
						Mode:      modeldb.ModeChat,
						Prices:    price,
						Endpoints: []catalog.Endpoint{{Source: catalog.SourcePriceCard, DataCollection: catalog.DataCollectionDeny, Prices: price}},
					},
				},
			})
		}
		// Balance covers ONE hold (~$1.05) comfortably ($1.50), but NOT TWO holds ($2.10).
		gRetry.ledger.SetMicros("org-m", auth.USDToMicros(1.50))
		dearRespCalls.Store(0)
		req := httptest.NewRequest(http.MethodPost, "/v1/responses", strings.NewReader(`{"model":"openai/retry-model","input":"hello","max_output_tokens":100}`))
		req.Header.Set("Authorization", "Bearer "+managedOrgKey)
		req.Header.Set("Content-Type", "application/json")
		w := httptest.NewRecorder()
		gRetry.srv.httpServer.Handler.ServeHTTP(w, req)
		if w.Code != http.StatusOK {
			t.Fatalf("clean same-provider retry failed (redundant second hold?): status=%d calls=%d body=%s", w.Code, retryCalls.Load(), w.Body.String())
		}
		if retryCalls.Load() != 2 || dearRespCalls.Load() != 0 {
			t.Fatalf("expected 2 calls on flaky-managed and 0 on backup-managed, got flaky=%d backup=%d", retryCalls.Load(), dearRespCalls.Load())
		}
	})
}

// P1-B: Unsent calls (local pre-send validation refusal like Gemini speech unsupported
// response_format, provider_busy full queue before dial, and refused dial on managed
// /v1/responses non-stream & stream) MUST void their hold to $0, while post-dispatch
// timeouts on /v1/responses STILL charge the hold.
func TestP1_B_UnsentNonChatAndResponsesCallsVoidHoldToZero(t *testing.T) {
	orgCfg := &tenant.OrgConfig{ManagedModels: &tenant.ManagedModelsConfig{Enabled: true}}

	// 1. Local pre-send refusal: Gemini CreateSpeech rejects response_format="mp3"
	// locally before dialing upstream -> MUST void hold to $0.
	t.Run("gemini_speech_local_validation_refusal", func(t *testing.T) {
		upstream := newModalityUpstream(t, func(w http.ResponseWriter, r *http.Request) {
			w.WriteHeader(http.StatusOK)
		})
		g := newModalitiesTestGateway(t, orgCfg, upstream, "managed-gemini-p1b", "gemini", catalog.SourcePriceCard, map[string]*catalog.Model{
			"gemini/gemini-2.5-flash-tts": {
				ID:        "gemini/gemini-2.5-flash-tts",
				Mode:      modeldb.ModeAudioSpeech,
				Prices:    catalog.Prices{Prompt: 0.001},
				Endpoints: []catalog.Endpoint{{Source: catalog.SourcePriceCard, DataCollection: catalog.DataCollectionDeny, Prices: catalog.Prices{Prompt: 0.001}}},
			},
		})
		g.ledger.SetMicros("org-m", auth.USDToMicros(100))
		upstream.calls.Store(0)
		before := g.account(t, "org-m").SpentMicros

		req := httptest.NewRequest(http.MethodPost, "/v1/audio/speech", strings.NewReader(`{"model":"gemini/gemini-2.5-flash-tts","input":"hello local refusal","voice":"alloy","response_format":"mp3"}`))
		req.Header.Set("Authorization", "Bearer "+managedOrgKey)
		req.Header.Set("Content-Type", "application/json")
		w := httptest.NewRecorder()
		g.srv.httpServer.Handler.ServeHTTP(w, req)
		if w.Code != http.StatusBadRequest {
			t.Fatalf("status=%d body=%s, want 400", w.Code, w.Body.String())
		}
		if upstream.calls.Load() != 0 {
			t.Fatalf("expected 0 upstream calls on local validation error, got %d", upstream.calls.Load())
		}
		acct := g.account(t, "org-m")
		if acct.HeldMicros != 0 || acct.SpentMicros != before {
			t.Fatalf("P1-B: local Gemini speech refusal charged hold! held=%d spent_delta=%d", acct.HeldMicros, acct.SpentMicros-before)
		}
	})

	// 2. provider_busy (full semaphore queue before dial) on Cohere rerank -> MUST void to $0.
	t.Run("cohere_rerank_provider_busy", func(t *testing.T) {
		entered := make(chan struct{}, 1)
		release := make(chan struct{})
		upstream := newModalityUpstream(t, func(w http.ResponseWriter, r *http.Request) {
			if r.Method == http.MethodPost {
				select {
				case entered <- struct{}{}:
				default:
				}
				<-release
				// Definitive upstream 503 voids request 1 too so total spent delta stays 0.
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusServiceUnavailable)
				_, _ = w.Write([]byte(`{"message":"busy upstream"}`))
				return
			}
			w.WriteHeader(http.StatusOK)
		})
		off := false
		g := newManagedTestGatewayWith(t, orgCfg, managedGatewayOptions{
			configure: func(cfg *config.Config) {
				cfg.Providers["managed-cohere-p1b"] = config.ProviderConfig{
					Type:          catalog.SourcePriceCard,
					APIFormat:     "cohere",
					APIKey:        "cohere-key",
					BaseURL:       upstream.server.URL,
					Managed:       true,
					MaxConcurrent: 1,
					QueueTimeout:  25 * time.Millisecond,
					Models:        []string{"cohere/rerank-v3"},
					AutoDiscover:  &off,
				}
			},
		})
		g.srv.handlers.catalog.Put(&catalog.Snapshot{
			ProviderID: "managed-cohere-p1b", CatalogSource: catalog.SourcePriceCard, Source: catalog.OriginPriceCard, FetchedAt: time.Now(),
			Models: map[string]*catalog.Model{
				"cohere/rerank-v3": {
					ID:        "cohere/rerank-v3",
					Mode:      modeldb.ModeRerank,
					Prices:    catalog.Prices{Request: 0.05},
					Endpoints: []catalog.Endpoint{{Source: catalog.SourcePriceCard, DataCollection: catalog.DataCollectionDeny, Prices: catalog.Prices{Request: 0.05}}},
				},
			},
		})
		g.ledger.SetMicros("org-m", auth.USDToMicros(100))
		before := g.account(t, "org-m").SpentMicros

		done1 := make(chan struct{})
		go func() {
			defer close(done1)
			r1 := httptest.NewRequest(http.MethodPost, "/v1/rerank", strings.NewReader(`{"model":"cohere/rerank-v3","query":"q1","documents":["a"]}`))
			r1.Header.Set("Authorization", "Bearer "+managedOrgKey)
			r1.Header.Set("Content-Type", "application/json")
			g.srv.httpServer.Handler.ServeHTTP(httptest.NewRecorder(), r1)
		}()
		select {
		case <-entered:
		case <-time.After(3 * time.Second):
			close(release)
			t.Fatal("blocker request never reached upstream")
		}

		// Request 2 hits the full MaxConcurrent=1 queue -> 503 provider_busy before dial!
		r2 := httptest.NewRequest(http.MethodPost, "/v1/rerank", strings.NewReader(`{"model":"cohere/rerank-v3","query":"q2","documents":["b"]}`))
		r2.Header.Set("Authorization", "Bearer "+managedOrgKey)
		r2.Header.Set("Content-Type", "application/json")
		w2 := httptest.NewRecorder()
		g.srv.httpServer.Handler.ServeHTTP(w2, r2)

		close(release)
		<-done1

		if w2.Code != http.StatusServiceUnavailable || !strings.Contains(w2.Body.String(), "provider_busy") {
			t.Fatalf("expected 503 provider_busy, got status=%d body=%s", w2.Code, w2.Body.String())
		}
		acct := g.account(t, "org-m")
		if acct.HeldMicros != 0 || acct.SpentMicros != before {
			t.Fatalf("P1-B: Cohere provider_busy charged hold! held=%d spent_delta=%d", acct.HeldMicros, acct.SpentMicros-before)
		}
	})

	// 3. Refused dial / connection-refused on managed /v1/responses (non-stream & stream)
	// MUST void hold to $0, while post-dispatch timeout STILL charges hold.
	t.Run("responses_refused_dial_voids_and_post_dispatch_timeout_charges", func(t *testing.T) {
		deadSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {}))
		deadURL := deadSrv.URL
		deadSrv.Close() // Guaranteed connection refused before WroteRequest.

		off := false
		gDead := newManagedTestGatewayWith(t, orgCfg, managedGatewayOptions{
			configure: func(cfg *config.Config) {
				cfg.Providers["managed-dead-p1b"] = config.ProviderConfig{
					Type: catalog.SourcePriceCard, APIFormat: "openai", APIKey: "sk-dead", BaseURL: deadURL,
					Managed: true, Models: []string{"openai/gpt-4o"}, AutoDiscover: &off,
				}
			},
		})
		price := catalog.Prices{Prompt: 0.00001, Completion: 0.0001}
		gDead.srv.handlers.catalog.Put(&catalog.Snapshot{
			ProviderID: "managed-dead-p1b", CatalogSource: catalog.SourcePriceCard, Source: catalog.OriginPriceCard, FetchedAt: time.Now(),
			Models: map[string]*catalog.Model{
				"openai/gpt-4o": {
					ID:        "openai/gpt-4o",
					Mode:      modeldb.ModeChat,
					Prices:    price,
					Endpoints: []catalog.Endpoint{{Source: catalog.SourcePriceCard, DataCollection: catalog.DataCollectionDeny, Prices: price}},
				},
			},
		})
		gDead.ledger.SetMicros("org-m", auth.USDToMicros(100))

		for _, tc := range []struct {
			name string
			body string
		}{
			{"non_stream", `{"model":"openai/gpt-4o","input":"hello","max_output_tokens":64}`},
			{"stream", `{"model":"openai/gpt-4o","input":"hello","max_output_tokens":64,"stream":true}`},
		} {
			before := gDead.account(t, "org-m").SpentMicros
			req := httptest.NewRequest(http.MethodPost, "/v1/responses", strings.NewReader(tc.body))
			req.Header.Set("Authorization", "Bearer "+managedOrgKey)
			req.Header.Set("Content-Type", "application/json")
			w := httptest.NewRecorder()
			gDead.srv.httpServer.Handler.ServeHTTP(w, req)
			if w.Code < 500 {
				t.Fatalf("refused dial (%s): status=%d body=%s, want 5xx", tc.name, w.Code, w.Body.String())
			}
			acct := gDead.account(t, "org-m")
			if acct.HeldMicros != 0 || acct.SpentMicros != before {
				t.Fatalf("P1-B: refused dial on /v1/responses (%s) charged hold! held=%d spent_delta=%d", tc.name, acct.HeldMicros, acct.SpentMicros-before)
			}
		}

		// Guard: post-dispatch timeout on /v1/responses (request written, then timed out) MUST still charge hold!
		hangUpstream := newModalityUpstream(t, func(w http.ResponseWriter, r *http.Request) {
			if r.Method == http.MethodPost {
				select {
				case <-r.Context().Done():
				case <-time.After(2 * time.Second):
				}
				return
			}
			w.WriteHeader(http.StatusOK)
		})
		gHang := newModalitiesTestGateway(t, orgCfg, hangUpstream, "managed-hang-p1b", "openai", catalog.SourcePriceCard, map[string]*catalog.Model{
			"openai/gpt-4o": {
				ID:        "openai/gpt-4o",
				Mode:      modeldb.ModeChat,
				Prices:    price,
				Endpoints: []catalog.Endpoint{{Source: catalog.SourcePriceCard, DataCollection: catalog.DataCollectionDeny, Prices: price}},
			},
		})
		gHang.ledger.SetMicros("org-m", auth.USDToMicros(100))

		for _, tc := range []struct {
			name string
			body string
		}{
			{"non_stream", `{"model":"openai/gpt-4o","input":"hello","max_output_tokens":64}`},
			{"stream", `{"model":"openai/gpt-4o","input":"hello","max_output_tokens":64,"stream":true}`},
		} {
			before := gHang.account(t, "org-m").SpentMicros
			tctx, cancel := context.WithTimeout(context.Background(), 60*time.Millisecond)
			req := httptest.NewRequest(http.MethodPost, "/v1/responses", strings.NewReader(tc.body)).WithContext(tctx)
			req.Header.Set("Authorization", "Bearer "+managedOrgKey)
			req.Header.Set("Content-Type", "application/json")
			w := httptest.NewRecorder()
			gHang.srv.httpServer.Handler.ServeHTTP(w, req)
			cancel()
			acct := gHang.account(t, "org-m")
			if acct.HeldMicros != 0 || acct.SpentMicros <= before {
				t.Fatalf("P1-B guard: post-dispatch timeout on /v1/responses (%s) voided to $0! held=%d spent_delta=%d", tc.name, acct.HeldMicros, acct.SpentMicros-before)
			}
		}
	})
}

// When an org has Future AGI models enabled AND its own key saved under a managed
// provider ID (e.g. "openrouter") whose model list omits the requested non-chat
// model, the request must still go out on the org's own key (overrideWithOrgKey),
// spending 0 Future AGI credits and succeeding even at $0 credit balance.
func TestP1_OrgOwnKeyUnderManagedProviderIDNeverBillsCreditsOnNonChat(t *testing.T) {
	var lastAuth atomic.Value
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if strings.HasSuffix(r.URL.Path, "/embeddings") {
			lastAuth.Store(r.Header.Get("Authorization"))
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"object":"list","data":[{"object":"embedding","index":0,"embedding":[0.1,0.2]}],"model":"openai/text-embedding-3-small","usage":{"prompt_tokens":10,"total_tokens":10}}`))
			return
		}
		w.WriteHeader(http.StatusOK)
	}))
	defer upstream.Close()

	orgCfg := orgKeyUnderFutureAGIID()
	off := false
	g := newManagedTestGatewayWith(t, orgCfg, managedGatewayOptions{
		configure: func(cfg *config.Config) {
			cfg.Providers["openrouter"] = config.ProviderConfig{
				BaseURL:      upstream.URL,
				APIKey:       "fagi-openrouter-key",
				APIFormat:    "openai",
				Type:         "openrouter",
				Managed:      true,
				AutoDiscover: &off,
			}
		},
	})
	g.srv.handlers.catalog.Put(&catalog.Snapshot{
		ProviderID:    "openrouter",
		Source:        catalog.OriginPriceCard,
		CatalogSource: catalog.SourceOpenRouter,
		FetchedAt:     time.Now(),
		Models: map[string]*catalog.Model{
			"openai/text-embedding-3-small": {
				ID:        "openai/text-embedding-3-small",
				Mode:      modeldb.ModeEmbedding,
				Prices:    catalog.Prices{Prompt: 0.001},
				Endpoints: []catalog.Endpoint{{Source: catalog.SourceOpenRouter, DataCollection: catalog.DataCollectionDeny, Prices: catalog.Prices{Prompt: 0.001}}},
			},
		},
	})
	g.srv.RefreshModelDB()

	for _, tc := range []struct {
		name    string
		balance int64
	}{
		{"funded_balance_spends_zero_credits", auth.USDToMicros(10)},
		{"zero_balance_succeeds_on_org_key", 0},
	} {
		t.Run(tc.name, func(t *testing.T) {
			lastAuth.Store("")
			g.ledger.SetMicros("org-m", tc.balance)
			before := g.account(t, "org-m").SpentMicros

			req := httptest.NewRequest(http.MethodPost, "/v1/embeddings", strings.NewReader(`{"model":"openai/text-embedding-3-small","input":"use my own openrouter key"}`))
			req.Header.Set("Authorization", "Bearer "+managedOrgKey)
			req.Header.Set("Content-Type", "application/json")
			w := httptest.NewRecorder()
			g.srv.httpServer.Handler.ServeHTTP(w, req)

			if w.Code != http.StatusOK {
				t.Fatalf("%s: status=%d body=%s, want 200", tc.name, w.Code, w.Body.String())
			}
			gotAuth, _ := lastAuth.Load().(string)
			if gotAuth != "Bearer org-or-key" {
				t.Fatalf("%s: upstream Authorization = %q, want %q", tc.name, gotAuth, "Bearer org-or-key")
			}
			acct := g.account(t, "org-m")
			if acct.HeldMicros != 0 || acct.SpentMicros != before {
				t.Fatalf("%s: org's own key billed Future AGI credits! held=%d spent_delta=%d", tc.name, acct.HeldMicros, acct.SpentMicros-before)
			}
		})
	}
}
