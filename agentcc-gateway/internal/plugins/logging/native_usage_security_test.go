package logging

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"sync"
	"testing"
	"time"

	alertpkg "github.com/futureagi/agentcc-gateway/internal/alerting"
	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/metrics"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	alertPlugin "github.com/futureagi/agentcc-gateway/internal/plugins/alerting"
	costPlugin "github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	creditsPlugin "github.com/futureagi/agentcc-gateway/internal/plugins/credits"
	otelPlugin "github.com/futureagi/agentcc-gateway/internal/plugins/otel"
	promPlugin "github.com/futureagi/agentcc-gateway/internal/plugins/prometheus"
	ratePlugin "github.com/futureagi/agentcc-gateway/internal/plugins/ratelimit"
	tracepb "go.opentelemetry.io/proto/otlp/trace/v1"
	"google.golang.org/protobuf/encoding/protojson"
	"google.golang.org/protobuf/proto"
)

type clearNativeResult struct{ field string }

func (*clearNativeResult) Name() string      { return "owned-native-clear" }
func (*clearNativeResult) Priority() int     { return 850 }
func (*clearNativeResult) PostPriority() int { return 0 }
func (*clearNativeResult) ProcessRequest(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}
func (p *clearNativeResult) ProcessResponse(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	field := reflect.ValueOf(rc).Elem().FieldByName(p.field)
	field.Set(reflect.Zero(field.Type()))
	rc.AddError(models.ErrGuardrailBlocked("content_blocked", "owned native rejection"))
	return pipeline.ResultContinue()
}

type blockPostGuardrail struct{}

func (*blockPostGuardrail) Name() string            { return "always-block-post" }
func (*blockPostGuardrail) Stage() guardrails.Stage { return guardrails.StagePost }
func (*blockPostGuardrail) Check(context.Context, *guardrails.CheckInput) *guardrails.CheckResult {
	return &guardrails.CheckResult{Pass: false, Score: 1, Action: guardrails.ActionBlock, Message: "blocked"}
}

type testAlertChannel struct {
	mu     sync.Mutex
	alerts []alertpkg.Alert
}

func (c *testAlertChannel) Send(a alertpkg.Alert) error {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.alerts = append(c.alerts, a)
	return nil
}

func (c *testAlertChannel) Count() int {
	c.mu.Lock()
	defer c.mu.Unlock()
	return len(c.alerts)
}

func TestObservedPayloadModelFallbackSurvivesNativeAndCachedRemoval(t *testing.T) {
	for _, entry := range []struct{ field, endpoint string }{
		{"Response", "chat"}, {"EmbeddingResponse", "embedding"}, {"ImageResponse", "image"},
		{"TranscriptionResp", "transcription"}, {"TranslationResp", "translation"},
		{"RerankResponse", "rerank"}, {"SearchResponse", "search"}, {"OCRResponse", "ocr"},
		{"DecisionResponse", "decision"},
	} {
		for _, cached := range []bool{false, true} {
			name := entry.endpoint + "/fresh"
			if cached {
				name = entry.endpoint + "/cached"
			}
			t.Run(name, func(t *testing.T) {
				rc := models.AcquireRequestContext()
				defer rc.Release()
				rc.Model, rc.EndpointType = "owned-native-model", entry.endpoint
				field := reflect.ValueOf(rc).Elem().FieldByName(entry.field)
				field.Set(reflect.New(field.Type().Elem()))
				rc.Flags.CacheHit, rc.Flags.ShortCircuited = cached, cached
				if cached {
					rc.Metadata["cache_status"] = "hit_exact"
				}
				prior := buildRecord(rc, config.RequestLoggingConfig{})
				pipeline.NewEngine(&clearNativeResult{field: entry.field}).RunPostPlugins(context.Background(), rc)
				current := buildRecord(rc, config.RequestLoggingConfig{IncludeBodies: true})
				if current.ResolvedModel != prior.ResolvedModel || current.ResolvedModel != rc.Model || current.StatusCode != 403 {
					t.Fatalf("removal changed the prior model fallback: before=%q after=%q status=%d", prior.ResolvedModel, current.ResolvedModel, current.StatusCode)
				}
				if cached && rc.ProviderUsage != nil {
					t.Fatal("observed cached payload became newly executed provider usage")
				}
			})
		}
	}
}

func TestPayloadFreeConditionalHitAndPoolResetDoNotInventModelFallback(t *testing.T) {
	rc := models.AcquireRequestContext()
	rc.Model = "owned-model"
	rc.Flags.CacheHit, rc.Flags.ShortCircuited = true, true
	rc.Metadata["cache_status"] = "hit_conditional"
	pipeline.NewEngine().RunPostPlugins(context.Background(), rc)
	if buildRecord(rc, config.RequestLoggingConfig{}).ResolvedModel != "" || rc.ProviderUsage != nil {
		t.Fatal("payload-free hit acquired response metadata")
	}
	rc.Flags.CacheHit, rc.Flags.ShortCircuited = false, false
	rc.Response = &models.ChatCompletionResponse{Usage: &models.Usage{PromptTokens: 10, CompletionTokens: 5, TotalTokens: 15}}
	pipeline.NewEngine(&clearNativeResult{field: "Response"}).RunPostPlugins(context.Background(), rc)
	if rc.ProviderUsage == nil || rc.ProviderUsage.PromptTokens != 10 {
		t.Fatalf("expected ProviderUsage snapshot before release, got %+v", rc.ProviderUsage)
	}
	rc.Release()
	if rc.Flags.ResponsePayloadObserved {
		t.Fatal("released context retained payload-observation metadata")
	}
	if rc.ProviderUsage != nil {
		t.Fatal("released context retained ProviderUsage")
	}
}

func TestEmbeddingHTTPUsageSurvivesPayloadRemovalAndExportsNoVectors(t *testing.T) {
	provider := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"object":"list","model":"owned-embedding","data":[{"object":"embedding","index":0,"embedding":[987654.321,123456.789]}],"usage":{"prompt_tokens":100,"total_tokens":100}}`)
	}))
	defer provider.Close()

	var mu sync.Mutex
	var records []logEntry
	var spans []*tracepb.Span
	collector := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		raw, _ := io.ReadAll(io.LimitReader(r.Body, 1<<20))
		mu.Lock()
		defer mu.Unlock()
		if r.URL.Path == "/logs" {
			var payload logFlushPayload
			if err := json.Unmarshal(raw, &payload); err != nil {
				t.Error(err)
			}
			records = append(records, payload.Logs...)
		} else {
			var data tracepb.TracesData
			if err := proto.Unmarshal(raw, &data); err != nil {
				t.Error(err)
			}
			for _, resource := range data.ResourceSpans {
				for _, scope := range resource.ScopeSpans {
					spans = append(spans, scope.Spans...)
				}
			}
		}
		w.WriteHeader(200)
	}))
	defer collector.Close()

	keys := auth.NewKeyStore(config.AuthConfig{Keys: []config.AuthKeyConfig{{Key: "owned-key", KeyType: "managed", CreditBalance: 1, RateLimitTPM: 100}}})
	key := keys.List()[0]
	db := modeldb.New(map[string]*modeldb.ModelInfo{"owned-embedding": {ID: "owned-embedding", Mode: modeldb.ModeEmbedding, Pricing: modeldb.PricingInfo{InputPerToken: .001}}}, nil)
	logger := New(config.RequestLoggingConfig{Enabled: true, IncludeBodies: true, Workers: 1}, nil)
	logger.SetFlusher(NewLogFlusher(collector.URL+"/logs", "owned-hook", time.Hour, 10))
	tracer := otelPlugin.New(config.OTelConfig{Enabled: true, Exporter: "otlp", Endpoint: collector.URL, SampleRate: 1, IncludeBodies: true})
	registry := metrics.NewRegistry()
	limiter := ratePlugin.New(config.RateLimitConfig{Enabled: true}, keys, nil)
	alertCh := &testAlertChannel{}
	alertRule := alertpkg.NewRule("high-tokens", "tokens_total", ">", 50, time.Minute, 0, []string{"test"})
	alertMgr := alertpkg.NewManagerWithChannels([]*alertpkg.Rule{alertRule}, map[string]alertpkg.Channel{"test": alertCh})
	alerts := alertPlugin.New(alertMgr, true, nil, nil)
	engine := pipeline.NewEngine(
		limiter,
		costPlugin.New(true, func() *modeldb.ModelDB { return db }, nil, nil),
		creditsPlugin.New(true, keys),
		&clearNativeResult{field: "EmbeddingResponse"},
		logger,
		tracer,
		promPlugin.New(registry, true),
		alerts,
	)

	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.RequestID, rc.Model, rc.Provider, rc.EndpointType = "owned-native", "owned-embedding", "owned-provider", "embedding"
	rc.EmbeddingRequest = &models.EmbeddingRequest{Model: rc.Model}
	rc.Metadata["auth_key_id"], rc.Metadata["key_type"] = key.ID, "managed"
	if err := engine.Process(context.Background(), rc, func(context.Context, *models.RequestContext) error {
		response, err := (&http.Client{Timeout: 2 * time.Second}).Get(provider.URL)
		if err != nil {
			return err
		}
		defer response.Body.Close()
		return json.NewDecoder(response.Body).Decode(&rc.EmbeddingResponse)
	}); err != nil {
		t.Fatal(err)
	}
	logger.Close()
	tracer.Close()

	if rc.EmbeddingResponse != nil || key.BalanceUSD() != .9 {
		t.Fatalf("accounting or removed payload changed: resp=%v balance=%v", rc.EmbeddingResponse, key.BalanceUSD())
	}
	if next := limiter.ProcessRequest(context.Background(), rc); next.Error == nil || next.Error.Status != 429 {
		t.Fatal("native token window was not charged")
	}
	if alertCh.Count() == 0 {
		t.Fatal("alerting plugin lost detached embedding tokens")
	}
	mu.Lock()
	defer mu.Unlock()
	if len(records) != 1 || records[0].PromptTokens != 100 || records[0].TotalTokens != 100 || records[0].Cost != .1 || records[0].ResolvedModel != rc.Model || len(records[0].ResponseBody) != 0 {
		t.Fatalf("native log usage/model lost or body restored: %+v", records)
	}
	if len(spans) != 1 {
		t.Fatalf("span count=%d", len(spans))
	}
	var input int64
	var cost float64
	for _, attr := range spans[0].Attributes {
		if attr.Key == "gen_ai.usage.input_tokens" {
			input = attr.Value.GetIntValue()
		}
		if attr.Key == "gen_ai.cost.total" {
			cost = attr.Value.GetDoubleValue()
		}
	}
	if input != 100 || cost != .1 || !strings.Contains(registry.Render(), `agentcc_tokens_input_total{model="owned-embedding",provider="owned-provider"} 100`) {
		t.Fatalf("native numeric observers lost usage/cost: input=%d cost=%v prom=%s", input, cost, registry.Render())
	}
	raw, _ := protojson.Marshal(spans[0])
	if strings.Contains(string(raw), "987654.321") || strings.Contains(string(raw), "output.value") {
		t.Fatal("rejected embedding payload reappeared in OTLP")
	}
}

func TestGuardrailWithheldChatUsagePreservedForFreshAndZeroForCached(t *testing.T) {
	for _, cached := range []bool{false, true} {
		name := "fresh"
		if cached {
			name = "cached"
		}
		t.Run(name, func(t *testing.T) {
			cfg := config.GuardrailsConfig{
				Enabled: true, FailOpen: true, DefaultTimeout: 5 * time.Second,
				Rules: []config.GuardrailRuleConfig{{Name: "always-block-post", Stage: "post", Mode: "sync", Action: "block", Threshold: 0.5}},
			}
			reg := map[string]guardrails.Guardrail{"always-block-post": &blockPostGuardrail{}}
			gp := guardrails.NewPlugin(guardrails.NewEngine(cfg, reg), reg, nil, nil, nil)
			registry := metrics.NewRegistry()
			prom := promPlugin.New(registry, true)
			alertCh := &testAlertChannel{}
			alertRule := alertpkg.NewRule("high-tokens", "tokens_total", ">", 10, time.Minute, 0, []string{"test"})
			alertMgr := alertpkg.NewManagerWithChannels([]*alertpkg.Rule{alertRule}, map[string]alertpkg.Channel{"test": alertCh})
			alerts := alertPlugin.New(alertMgr, true, nil, nil)
			engine := pipeline.NewEngine(gp, prom, alerts)

			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.Model, rc.Provider = "gpt-5.5", "openai"
			rc.Response = &models.ChatCompletionResponse{
				Model:   "gpt-5.5",
				Choices: []models.Choice{{Message: models.Message{Role: "assistant", Content: []byte(`"blocked text"`)}}},
				Usage:   &models.Usage{PromptTokens: 20, CompletionTokens: 10, TotalTokens: 30},
			}
			if cached {
				rc.Flags.CacheHit = true
				rc.Flags.ShortCircuited = true
				rc.Metadata["cache_status"] = "hit_exact"
			}
			engine.RunPostPlugins(context.Background(), rc)
			// Alerts are sent in the background: wait for them before counting.
			ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
			defer cancel()
			if n := alerts.Close(ctx); n != 0 {
				t.Fatalf("%d alerts were not sent", n)
			}

			rec := buildRecord(rc, config.RequestLoggingConfig{IncludeBodies: true})
			if rec.StatusCode != 403 || rec.ResolvedModel != "gpt-5.5" || rec.ResponseBody != nil {
				t.Fatalf("unexpected record: %+v", rec)
			}
			if cached {
				if rc.ProviderUsage != nil || rc.WithheldUsage != nil {
					t.Fatalf("cached withheld answer invented provider usage: provider=%+v withheld=%+v", rc.ProviderUsage, rc.WithheldUsage)
				}
				if strings.Contains(registry.Render(), "agentcc_tokens_input_total") {
					t.Fatalf("cached withheld answer incremented token counter: %s", registry.Render())
				}
				if alertCh.Count() != 0 {
					t.Fatal("cached withheld answer fired token alert")
				}
			} else {
				if rec.PromptTokens != 20 || rec.CompletionTokens != 10 || rec.TotalTokens != 30 {
					t.Fatalf("fresh withheld answer lost log tokens: %+v", rec)
				}
				if !strings.Contains(registry.Render(), `agentcc_tokens_input_total{model="gpt-5.5",provider="openai"} 20`) ||
					!strings.Contains(registry.Render(), `agentcc_tokens_output_total{model="gpt-5.5",provider="openai"} 10`) {
					t.Fatalf("fresh withheld answer lost prometheus tokens: %s", registry.Render())
				}
				if alertCh.Count() == 0 {
					t.Fatal("fresh withheld answer lost alerting tokens")
				}
			}
		})
	}
}
