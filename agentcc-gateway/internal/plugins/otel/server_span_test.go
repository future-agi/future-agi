package otel

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	otelpkg "github.com/futureagi/agentcc-gateway/internal/otel"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
)

// TH-15426: a SERVER span per request with its HTTP status, a CLIENT child
// per upstream attempt, a span for requests refused before tracing ran, span
// names by call type, and a per-span cache-hit attribute.

// refusingAt refuses every request with err at the given priority, standing
// in for the IP ACL (10), auth (20) and RBAC (30) plugins that run before
// tracing (34).
type refusingAt struct {
	name     string
	priority int
	err      *models.APIError
}

func (r refusingAt) Name() string  { return r.name }
func (r refusingAt) Priority() int { return r.priority }
func (r refusingAt) ProcessRequest(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultError(r.err)
}
func (refusingAt) ProcessResponse(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}

// semanticHitCache answers every request as a semantic cache hit.
type semanticHitCache struct{}

func (semanticHitCache) Name() string  { return "cache" }
func (semanticHitCache) Priority() int { return 35 }
func (semanticHitCache) ProcessRequest(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	resp := &models.ChatCompletionResponse{Model: "gpt-4o", Usage: &models.Usage{PromptTokens: 3, CompletionTokens: 2}}
	rc.Response = resp
	rc.Flags.CacheHit = true
	rc.Metadata["cache_status"] = "hit_semantic"
	rc.Metadata["cache_similarity"] = "0.9731"
	return pipeline.ResultShortCircuit(resp)
}
func (semanticHitCache) ProcessResponse(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}

// missCache records a cache miss and lets the request through.
type missCache struct{}

func (missCache) Name() string  { return "cache" }
func (missCache) Priority() int { return 35 }
func (missCache) ProcessRequest(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	rc.Metadata["cache_status"] = "miss"
	return pipeline.ResultContinue()
}
func (missCache) ProcessResponse(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}

type engineRun struct {
	spans []*otelpkg.Span
	rc    *models.RequestContext
	err   error
}

// runTraced sends rc through a real pipeline engine with the otel plugin and
// extra plugins, on a context carrying the matched route, as the router sets
// it.
func runTraced(t *testing.T, rc *models.RequestContext, method, route string, provider pipeline.ProviderFunc, extra ...pipeline.Plugin) engineRun {
	t.Helper()
	exp := &captureExporter{}
	p := NewWithExporter(exp, 1.0, true)
	e := pipeline.NewEngine(append([]pipeline.Plugin{p}, extra...)...)
	if provider == nil {
		provider = func(context.Context, *models.RequestContext) error { return nil }
	}
	ctx := models.WithHTTPRoute(context.Background(), method, route)
	err := e.Process(ctx, rc, provider)
	spans := exp.Spans()
	for _, s := range spans {
		logSpan(t, s)
	}
	return engineRun{spans: spans, rc: rc, err: err}
}

// logSpan prints the span as the stdout exporter would, for the test log.
func logSpan(t *testing.T, s *otelpkg.Span) {
	t.Helper()
	b, err := json.Marshal(s)
	if err != nil {
		t.Fatalf("marshal span: %v", err)
	}
	t.Logf("exported span: %s", b)
}

func embeddingRC() *models.RequestContext {
	rc := newTestRC()
	rc.RequestID = "req-embed"
	rc.EndpointType = "embedding"
	rc.Model = "text-embedding-3-small"
	rc.Request = nil
	rc.Response = nil
	rc.EmbeddingResponse = &models.EmbeddingResponse{Model: "text-embedding-3-small"}
	return rc
}

func onlySpan(t *testing.T, run engineRun) *otelpkg.Span {
	t.Helper()
	if len(run.spans) != 1 {
		t.Fatalf("exported %d spans, want 1", len(run.spans))
	}
	return run.spans[0]
}

func TestTH15426_SpanNamePerCallType(t *testing.T) {
	chat := newTestRC()
	chat.EndpointType = "chat"
	chat.Model = "gpt-4o"
	chatSpan := onlySpan(t, runTraced(t, chat, "POST", "/v1/chat/completions", nil))
	if chatSpan.Name != "chat gpt-4o" {
		t.Fatalf("chat span name = %q, want %q", chatSpan.Name, "chat gpt-4o")
	}
	assertAttr(t, chatSpan, "gen_ai.operation.name", "chat")
	assertAttr(t, chatSpan, "http.route", "/v1/chat/completions")

	embedSpan := onlySpan(t, runTraced(t, embeddingRC(), "POST", "/v1/embeddings", nil))
	if embedSpan.Name != "embeddings text-embedding-3-small" {
		t.Fatalf("embeddings span name = %q, want %q", embedSpan.Name, "embeddings text-embedding-3-small")
	}
	assertAttr(t, embedSpan, "gen_ai.operation.name", "embeddings")
	assertAttr(t, embedSpan, "gen_ai.span.kind", "embedding")
	assertAttr(t, embedSpan, "http.route", "/v1/embeddings")

	for _, tc := range []struct{ endpoint, model, want string }{
		{"responses", "gpt-4o", "chat gpt-4o"},
		{"anthropic_messages", "claude-sonnet-4", "chat claude-sonnet-4"},
		{"completion", "gpt-3.5-turbo-instruct", "text_completion gpt-3.5-turbo-instruct"},
		{"rerank", "rerank-v3.5", "rerank rerank-v3.5"},
		{"image", "gpt-image-1", "image gpt-image-1"},
		{"chat", "", "chat"},
	} {
		_, op := classifyEndpoint(tc.endpoint)
		if got := spanName(op, tc.model); got != tc.want {
			t.Errorf("spanName(%s, %q) = %q, want %q", tc.endpoint, tc.model, got, tc.want)
		}
	}
}

func TestTH15426_CacheHitAttribute(t *testing.T) {
	exact := onlySpan(t, runTraced(t, newTestRC(), "POST", "/v1/chat/completions", func(context.Context, *models.RequestContext) error {
		t.Fatal("provider called on a cache hit")
		return nil
	}, exactHitCache{}))
	assertAttr(t, exact, "agentcc.cache_hit", true)
	assertAttr(t, exact, "agentcc.cache_type", "exact")
	assertAttr(t, exact, "agentcc.cache_status", "hit_exact")
	assertAttr(t, exact, "http.response.status_code", 200)

	semantic := onlySpan(t, runTraced(t, newTestRC(), "POST", "/v1/chat/completions", nil, semanticHitCache{}))
	assertAttr(t, semantic, "agentcc.cache_hit", true)
	assertAttr(t, semantic, "agentcc.cache_type", "semantic")
	assertAttr(t, semantic, "agentcc.cache_similarity", 0.9731)

	miss := onlySpan(t, runTraced(t, newTestRC(), "POST", "/v1/chat/completions", nil, missCache{}))
	assertAttr(t, miss, "agentcc.cache_hit", false)
	assertAttr(t, miss, "agentcc.cache_status", "miss")
	if _, ok := miss.Attributes["agentcc.cache_type"]; ok {
		t.Fatalf("a miss carries agentcc.cache_type = %v", miss.Attributes["agentcc.cache_type"])
	}
}

func TestTH15426_ServerSpanCarriesHTTPStatus(t *testing.T) {
	s := onlySpan(t, runTraced(t, newTestRC(), "POST", "/v1/chat/completions", nil))
	if s.Kind != otelpkg.KindServer {
		t.Fatalf("kind = %q, want SERVER", s.Kind)
	}
	if s.Status != "OK" {
		t.Fatalf("status = %q, want OK", s.Status)
	}
	assertAttr(t, s, "http.request.method", "POST")
	assertAttr(t, s, "http.route", "/v1/chat/completions")
	assertAttr(t, s, "http.response.status_code", 200)
	if _, ok := s.Attributes["error.type"]; ok {
		t.Fatalf("a 200 carries error.type")
	}
}

// A request that fails upstream exports the SERVER span and a CLIENT child
// per attempt, both with their HTTP status, and the parent is ERROR.
func TestTH15426_UpstreamFailureParentAndChild(t *testing.T) {
	rc := newTestRC()
	rc.Model = "gpt-4o"
	run := runTraced(t, rc, "POST", "/v1/chat/completions", func(_ context.Context, rc *models.RequestContext) error {
		rc.AddAttempt(models.Attempt{
			Kind: models.AttemptPrimary, Provider: "openai", Model: "gpt-4o",
			StatusCode: 503, Outcome: models.OutcomeError, ErrorClass: "upstream_5xx",
			ErrorMessage: "upstream said: the prompt was <secret>",
			StartedAt:    time.Now().Add(-40 * time.Millisecond), LatencyMs: 30,
		})
		return models.ErrUpstreamProvider(503, "provider unavailable")
	})
	if run.err == nil {
		t.Fatal("engine returned no error")
	}
	if len(run.spans) != 2 {
		t.Fatalf("exported %d spans, want 2 (server + client)", len(run.spans))
	}
	parent, child := run.spans[0], run.spans[1]

	if parent.Kind != otelpkg.KindServer || parent.Status != "ERROR" {
		t.Fatalf("parent kind/status = %s/%s, want SERVER/ERROR", parent.Kind, parent.Status)
	}
	assertAttr(t, parent, "http.response.status_code", 502)
	assertAttr(t, parent, "error.type", "502")

	if child.Kind != otelpkg.KindClient {
		t.Fatalf("child kind = %q, want CLIENT", child.Kind)
	}
	if child.ParentID != parent.SpanID || child.TraceID != parent.TraceID {
		t.Fatalf("child parent/trace = %s/%s, want %s/%s", child.ParentID, child.TraceID, parent.SpanID, parent.TraceID)
	}
	if child.Name != "chat gpt-4o" {
		t.Fatalf("child name = %q, want %q", child.Name, "chat gpt-4o")
	}
	if child.Status != "ERROR" {
		t.Fatalf("child status = %q, want ERROR", child.Status)
	}
	assertAttr(t, child, "http.response.status_code", 503)
	assertAttr(t, child, "gen_ai.provider.name", "openai")
	assertAttr(t, child, "gen_ai.request.model", "gpt-4o")
	assertAttr(t, child, "error.type", "upstream_5xx")
	assertAttr(t, child, "agentcc.attempt.kind", "primary")
	for _, key := range []string{"error.message", "gen_ai.usage.input_tokens", "gen_ai.cost.total"} {
		if v, ok := child.Attributes[key]; ok {
			t.Errorf("child carries %s = %v", key, v)
		}
	}
	if child.Duration != 30*time.Millisecond {
		t.Errorf("child duration = %v, want 30ms", child.Duration)
	}
}

// A retried request that succeeds: the parent is OK and each attempt that
// was sent has its own child; an attempt never sent has none.
func TestTH15426_RetriedRequestChildPerAttempt(t *testing.T) {
	rc := newTestRC()
	rc.Model = "gpt-4o"
	run := runTraced(t, rc, "POST", "/v1/chat/completions", func(_ context.Context, rc *models.RequestContext) error {
		now := time.Now()
		rc.AddAttempt(models.Attempt{Kind: models.AttemptPrimary, Provider: "openai", Model: "gpt-4o", StatusCode: 429, Outcome: models.OutcomeError, ErrorClass: "rate_limit", StartedAt: now, LatencyMs: 5})
		rc.AddAttempt(models.Attempt{Kind: models.AttemptFailover, Provider: "azure", Model: "gpt-4o", Outcome: models.OutcomeCircuitOpen, StartedAt: now})
		rc.AddAttempt(models.Attempt{Kind: models.AttemptModelFallback, Reason: "rate_limited", Provider: "anthropic", Model: "claude-sonnet-4", ServedModel: "claude-sonnet-4-20250514", StatusCode: 200, Outcome: models.OutcomeSuccess, StartedAt: now, LatencyMs: 12})
		return nil
	})
	if len(run.spans) != 3 {
		t.Fatalf("exported %d spans, want 3 (server + 2 sent attempts)", len(run.spans))
	}
	parent := run.spans[0]
	if parent.Status != "OK" {
		t.Fatalf("parent status = %q, want OK", parent.Status)
	}
	assertAttr(t, parent, "http.response.status_code", 200)

	first, second := run.spans[1], run.spans[2]
	if first.Status != "ERROR" || second.Status != "OK" {
		t.Fatalf("child statuses = %s, %s; want ERROR, OK", first.Status, second.Status)
	}
	assertAttr(t, first, "http.response.status_code", 429)
	assertAttr(t, first, "gen_ai.provider.name", "openai")
	assertAttr(t, second, "http.response.status_code", 200)
	assertAttr(t, second, "gen_ai.provider.name", "anthropic")
	assertAttr(t, second, "gen_ai.response.model", "claude-sonnet-4-20250514")
	assertAttr(t, second, "agentcc.attempt.kind", "model_fallback")
	assertAttr(t, second, "agentcc.attempt.index", 3)
	if second.Name != "chat claude-sonnet-4" {
		t.Fatalf("fallback child name = %q", second.Name)
	}
}

// Requests refused by plugins that run before tracing (IP ACL, auth, RBAC)
// still export a SERVER span with the refusal's status, and nothing the
// caller sent beyond the model.
func TestTH15426_EarlyRefusalExportsSpan(t *testing.T) {
	for _, tc := range []struct {
		name   string
		plugin refusingAt
		status int
	}{
		{"ipacl", refusingAt{"ipacl", 10, models.ErrForbidden("ip not allowed")}, 403},
		{"auth", refusingAt{"auth", 20, models.ErrUnauthorized("invalid api key")}, 401},
		{"rbac", refusingAt{"rbac", 30, models.ErrForbidden("model not permitted for this key")}, 403},
	} {
		t.Run(tc.name, func(t *testing.T) {
			rc := newTestRC()
			rc.Model = "gpt-4o"
			rc.Metadata["tenant_note"] = "caller-dimension"
			rc.CustomMetadataKeys = []string{"tenant_note"}
			run := runTraced(t, rc, "POST", "/v1/chat/completions", func(context.Context, *models.RequestContext) error {
				t.Fatal("provider called")
				return nil
			}, tc.plugin)
			s := onlySpan(t, run)
			if s.Kind != otelpkg.KindServer || s.Status != "ERROR" {
				t.Fatalf("kind/status = %s/%s, want SERVER/ERROR", s.Kind, s.Status)
			}
			if s.Name != "chat gpt-4o" {
				t.Fatalf("name = %q", s.Name)
			}
			assertAttr(t, s, "http.response.status_code", tc.status)
			assertAttr(t, s, "http.request.method", "POST")
			assertAttr(t, s, "http.route", "/v1/chat/completions")
			assertAttr(t, s, "agentcc.request_id", "req-123")
			if !s.StartTime.Equal(rc.StartTime) {
				t.Errorf("start = %v, want the request's start %v", s.StartTime, rc.StartTime)
			}
			for _, key := range []string{"user.id", "session.id", "agentcc.metadata.tenant_note", "metadata", "gen_ai.request.max_tokens"} {
				if v, ok := s.Attributes[key]; ok {
					t.Errorf("refused-before-trace span carries %s = %v", key, v)
				}
			}
		})
	}
}

// A refusal after tracing started keeps its one span: no second span is
// built for it.
func TestTH15426_LaterRefusalSingleSpan(t *testing.T) {
	run := runTraced(t, newTestRC(), "POST", "/v1/chat/completions", nil, refusingValidator{})
	s := onlySpan(t, run)
	assertAttr(t, s, "http.response.status_code", 400)
	assertAttr(t, s, "user.id", "user-1")
	if s.Status != "ERROR" {
		t.Fatalf("status = %q, want ERROR", s.Status)
	}
}

// An unsampled request refused before tracing exports nothing.
func TestTH15426_EarlyRefusalHonoursSampling(t *testing.T) {
	exp := &captureExporter{}
	p := NewWithExporter(exp, 0.0001, true)
	e := pipeline.NewEngine(p, refusingAt{"auth", 20, models.ErrUnauthorized("invalid api key")})
	exported := 0
	for i := 0; i < 20; i++ {
		rc := newTestRC()
		rc.RequestID = "req-unsampled-" + string(rune('a'+i))
		if p.shouldSample(rc.RequestID) {
			exported++
		}
		_ = e.Process(context.Background(), rc, func(context.Context, *models.RequestContext) error { return nil })
	}
	if got := len(exp.Spans()); got != exported {
		t.Fatalf("exported %d spans, want %d (the sampled ones)", got, exported)
	}
}

// A pass-through endpoint that relays a provider's 5xx records no error but
// is still a failed server span.
func TestTH15426_PassThrough5xxIsError(t *testing.T) {
	rc := newTestRC()
	rc.EndpointType = "assistants"
	rc.Response = nil
	rc.Metadata[models.ResponseStatusMetadataKey] = "503"
	s := onlySpan(t, runTraced(t, rc, "POST", "/v1/assistants", nil))
	assertAttr(t, s, "http.response.status_code", 503)
	if s.Status != "ERROR" {
		t.Fatalf("status = %q, want ERROR", s.Status)
	}
}

// A request the key gate refused with 403 (before routing and the pipeline)
// exports a SERVER span with status code 403, and nothing the caller sent
// beyond the method and path.
func TestTH15426_GateRefusalExportsSpan(t *testing.T) {
	exp := &captureExporter{}
	p := NewWithExporter(exp, 1.0, true)
	ctx, _ := models.WithRequestScope(context.Background(), "req-gate-1")
	r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{"model":"gpt-4o","messages":[{"role":"user","content":"secret prompt"}]}`)).WithContext(ctx)
	r.Header.Set("Authorization", "Bearer sk-agentcc-should-not-appear")
	r.Header.Set("x-agentcc-session-id", "caller-session")

	p.ObserveGateRefusal(r, "01TRACEGATE", models.ErrForbidden("Access denied by IP ACL policy"))

	s := onlySpan(t, engineRun{spans: exp.Spans()})
	logSpan(t, s)
	if s.Kind != otelpkg.KindServer || s.Status != "ERROR" {
		t.Fatalf("kind/status = %s/%s, want SERVER/ERROR", s.Kind, s.Status)
	}
	if s.Name != "POST" {
		t.Fatalf("name = %q, want POST", s.Name)
	}
	if s.TraceID != "01TRACEGATE" {
		t.Fatalf("trace id = %q", s.TraceID)
	}
	assertAttr(t, s, "http.response.status_code", 403)
	assertAttr(t, s, "error.type", "403")
	assertAttr(t, s, "error.message", "permission_denied")
	assertAttr(t, s, "http.request.method", "POST")
	assertAttr(t, s, "url.path", "/v1/chat/completions")
	assertAttr(t, s, "agentcc.request_id", "req-gate-1")
	b, _ := json.Marshal(s)
	for _, leak := range []string{"secret prompt", "sk-agentcc-should-not-appear", "caller-session", "IP ACL"} {
		if strings.Contains(string(b), leak) {
			t.Errorf("gate refusal span carries %q", leak)
		}
	}

	// Disabled or unsampled: nothing.
	exp2 := &captureExporter{}
	NewWithExporter(exp2, 1.0, false).ObserveGateRefusal(r, "t", models.ErrUnauthorized("x"))
	if len(exp2.Spans()) != 0 {
		t.Fatal("disabled plugin exported a gate refusal span")
	}
}
