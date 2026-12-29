package server

import (
	"context"
	"encoding/json"
	"errors"
	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	"github.com/futureagi/agentcc-gateway/internal/plugins/credits"
	"github.com/futureagi/agentcc-gateway/internal/plugins/logging"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/scheduled"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

type metadataObserver struct {
	pre, post int
	reason    string
	status    int
}

func (*metadataObserver) Name() string  { return "metadata-observer" }
func (*metadataObserver) Priority() int { return 999 }
func (o *metadataObserver) ProcessRequest(context.Context, *models.RequestContext) pipeline.PluginResult {
	o.pre++
	return pipeline.ResultContinue()
}
func (o *metadataObserver) ProcessResponse(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	o.post++
	o.reason = rc.Metadata[metadataErrorKey]
	if len(rc.Errors) > 0 {
		if e, ok := rc.Errors[0].(*models.APIError); ok {
			o.status = e.Status
		}
	}
	return pipeline.ResultContinue()
}

func TestMetadataEnforcementRoutes(t *testing.T) {
	routes := []struct{ path, body string }{
		{"/v1/chat/completions", `{"model":"gpt-5.5","messages":[{"role":"user","content":"hello"}]}`},
		{"/v1/messages", `{"model":"gpt-5.5","max_tokens":16,"messages":[{"role":"user","content":"hello"}]}`},
		{"/v1/responses", `{"model":"gpt-5.5","input":"hello"}`},
		{"/v1/embeddings", `{"model":"text-embedding-3-small","input":"hello"}`},
		{"/v1/audio/speech", `{"model":"tts-1","input":"hello","voice":"alloy"}`},
	}
	for _, model := range []string{"gemini-3.8-flash", "google_fixture/gemini-3.8-flash", "google_fixture/team/gemini-3.8-flash:next"} {
		for _, action := range []string{"generateContent", "streamGenerateContent", "embedContent"} {
			body := `{"contents":[{"role":"user","parts":[{"text":"hello"}]}]}`
			if action == "embedContent" {
				body = `{"content":{"parts":[{"text":"hello"}]}}`
			}
			routes = append(routes, struct{ path, body string }{
				"/v1beta/models/" + model + ":" + action,
				body,
			})
		}
	}
	for _, route := range routes {
		for _, mode := range []string{"off", "log_only", "reject"} {
			for _, failure := range []struct{ name, header string }{
				{"missing", "{}"}, {"empty", `{"application":" "}`}, {"wrong-type", `{"application":3}`}, {"malformed", "oops"}, {"array", "[]"}, {"valid", `{"application":"payments","unknown":true}`},
			} {
				t.Run(route.path+"/"+mode+"/"+failure.name, func(t *testing.T) {
					srv, wire, _ := routeR2Server(t, routeR2Options{nativeGenAI: strings.HasPrefix(route.path, "/v1beta/")})
					defer srv.asyncWorker.Stop()
					key, _ := srv.keyStore.Update("cfg_1", nil, nil, nil, nil, map[string]string{"application": "key-default"}, mode)
					key.SetBalanceMicros(1_000_000)
					srv.TenantStore.Set("org-r2", &tenant.OrgConfig{MetadataSchema: &tenant.MetadataSchema{Properties: []tenant.MetadataPropertySchema{{Name: "application", PropertyType: "string", Required: true}}}})
					observer := &metadataObserver{}
					engine := pipeline.NewEngine(srv.engine.Plugin("auth"), observer)
					srv.engine, srv.handlers.engine = engine, engine
					srv.router.configureInspection(engine, srv.keyStore, srv.cfg.IPACL, srv.TenantStore, srv.cfg.Server.MaxRequestBodySize)
					req := httptest.NewRequest(http.MethodPost, route.path, strings.NewReader(route.body))
					req.Header.Set("Authorization", "Bearer sk-agentcc-r2-a")
					req.Header.Set("Content-Type", "application/json")
					req.Header.Set("x-agentcc-metadata", failure.header)
					w := httptest.NewRecorder()
					srv.httpServer.Handler.ServeHTTP(w, req)
					paths, _ := wire.snapshot()
					if mode == "reject" && failure.name != "valid" {
						if w.Code != 400 || !strings.Contains(w.Body.String(), `"code":"metadata_required"`) || len(paths) != 0 || observer.pre != 0 || observer.post != 1 || observer.reason == "" || key.BalanceMicros() != 1_000_000 {
							t.Fatalf("status=%d body=%s upstream=%v observer=%+v balance=%d", w.Code, w.Body.String(), paths, observer, key.BalanceMicros())
						}
					} else {
						if len(paths) != 1 || w.Code != 200 {
							t.Fatalf("status=%d body=%s upstream=%v", w.Code, w.Body.String(), paths)
						}
						if mode == "log_only" && failure.name != "valid" && (observer.reason == "" || w.Header().Get("x-agentcc-metadata-error") == "") {
							t.Fatalf("missing log-only diagnostics: %+v headers=%v", observer, w.Header())
						}
					}
				})
			}
		}
	}
}

func TestMetadataEnforcementAdditionalInferenceRoutes(t *testing.T) {
	for _, path := range []string{"/v1/decisions", "/v1/systemone", "/v1/ocr", "/v1/search", "/v1/threads/runs", "/v1/threads/thread-fixture/runs"} {
		t.Run(path, func(t *testing.T) {
			srv, wire, _ := routeR2Server(t, routeR2Options{})
			defer srv.asyncWorker.Stop()
			srv.keyStore.Update("cfg_1", nil, nil, nil, nil, nil, "reject")
			srv.TenantStore.Set("org-r2", &tenant.OrgConfig{MetadataSchema: &tenant.MetadataSchema{Properties: []tenant.MetadataPropertySchema{{Name: "application", Required: true}}}})
			w := routeR2Send(srv, path, `{}`, "a")
			paths, _ := wire.snapshot()
			if w.Code != http.StatusBadRequest || !strings.Contains(w.Body.String(), `"code":"metadata_required"`) || len(paths) != 0 {
				t.Fatalf("status=%d body=%s upstream=%v", w.Code, w.Body.String(), paths)
			}
		})
	}
}

func TestScheduledReplayMetadataRefusalIsTerminal(t *testing.T) {
	f := newScheduledExecutionFixture(t, nil)
	id := f.submit(t, scheduledCreator, time.Hour)
	org := *f.srv.TenantStore.Get("alpha")
	org.MetadataSchema = &tenant.MetadataSchema{Properties: []tenant.MetadataPropertySchema{{Name: "application", Required: true}}}
	f.srv.TenantStore.Set("alpha", &org)
	if _, err := f.srv.keyStore.Update("fixture-id", nil, nil, nil, nil, nil, "reject"); err != nil {
		t.Fatalf("scheduled key update failed: %v", err)
	}
	store := f.srv.handlers.scheduledStore
	job, err := store.Get(id)
	if err != nil {
		t.Fatal(err)
	}
	job.ScheduledAt = time.Now()
	if err := store.Update(job); err != nil {
		t.Fatal(err)
	}
	f.wait(t)
	job, err = store.Get(id)
	if err != nil {
		t.Fatal(err)
	}
	if job.Status != scheduled.StatusFailed || job.Attempts != 1 || !strings.Contains(job.Error, "application") || f.calls.Load() != 0 {
		t.Fatalf("status=%s attempts=%d error=%q upstream=%d", job.Status, job.Attempts, job.Error, f.calls.Load())
	}
}

func TestScheduledReplayDoesNotTrustUpstreamMetadataError(t *testing.T) {
	var calls atomic.Int32
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			io.WriteString(w, `{"data":[]}`)
			return
		}
		calls.Add(1)
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusBadRequest)
		io.WriteString(w, `{"error":{"code":"metadata_required","type":"invalid_request_error","message":"provider-supplied detail"}}`)
	}))
	defer upstream.Close()
	f := newScheduledExecutionFixture(t, func(cfg *config.Config) {
		provider := cfg.Providers["openai"]
		provider.BaseURL = upstream.URL
		cfg.Providers["openai"] = provider
	})
	_, err := f.srv.executeScheduled(scheduledInternalJob(t, f, "gpt-4o", []string{"openai"}))
	var apiErr *models.APIError
	if err == nil || errors.As(err, &apiErr) || strings.Contains(err.Error(), "provider-supplied") || calls.Load() == 0 {
		t.Fatalf("upstream error must remain a generic retryable failure: err=%v upstream=%d", err, calls.Load())
	}
}

func TestMetadataPrecedenceStreamingAndSync(t *testing.T) {
	srv, wire, _ := routeR2Server(t, routeR2Options{})
	defer srv.asyncWorker.Stop()
	srv.keyStore.Update("cfg_1", nil, nil, nil, nil, nil, "reject")
	send := func(header string) *httptest.ResponseRecorder {
		r := httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(`{"model":"gpt-5.5","stream":true,"messages":[{"role":"user","content":"hello"}],"metadata":{"application":"body"}}`))
		r.Header.Set("Authorization", "Bearer sk-agentcc-r2-a")
		if header != "" {
			r.Header.Set("x-agentcc-metadata", header)
		}
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, r)
		return w
	}
	// Missing synced schema fails open.
	if w := send(`{"application":42}`); w.Code != 200 || w.Header().Get("x-agentcc-metadata-error") == "" {
		t.Fatalf("missing schema: %d %s", w.Code, w.Body.String())
	}
	schema := &tenant.MetadataSchema{Properties: []tenant.MetadataPropertySchema{{Name: "application", Required: true, PropertyType: "string"}}}
	srv.TenantStore.MergeBulk(map[string]*tenant.OrgConfig{"org-r2": {MetadataSchema: schema}}, map[string]struct{}{"org-r2": {}})
	before, _ := wire.snapshot()
	if w := send(`{"application":42}`); w.Code != 400 || strings.Contains(w.Header().Get("Content-Type"), "event-stream") {
		t.Fatalf("stream opened: %d %s", w.Code, w.Body.String())
	}
	after, _ := wire.snapshot()
	if len(after) != len(before) {
		t.Fatal("rejected stream reached provider")
	}
	if w := send(""); w.Code != 200 {
		t.Fatalf("body metadata ignored: %d %s", w.Code, w.Body.String())
	}
	// A schema update takes effect without restarting the handler.
	srv.TenantStore.MergeBulk(map[string]*tenant.OrgConfig{"org-r2": {MetadataSchema: &tenant.MetadataSchema{Properties: []tenant.MetadataPropertySchema{{Name: "service", Required: true, PropertyType: "string"}}}}}, map[string]struct{}{"org-r2": {}})
	if w := send(""); w.Code != 400 || !strings.Contains(w.Body.String(), "service") {
		t.Fatalf("stale schema: %d %s", w.Code, w.Body.String())
	}
	srv.keyStore.Update("cfg_1", nil, nil, nil, nil, nil, "off")
	if w := send(""); w.Code != 200 {
		t.Fatalf("stale mode: %d %s", w.Code, w.Body.String())
	}
}

func TestMetadataValidationParity(t *testing.T) {
	data, err := os.ReadFile("../../../api_contracts/gateway/metadata-validation-fixtures.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixtures []struct {
		Name       string
		Properties []tenant.MetadataPropertySchema
		Metadata   map[string]json.RawMessage
		Errors     []string
	}
	if err = json.Unmarshal(data, &fixtures); err != nil {
		t.Fatal(err)
	}
	for _, f := range fixtures {
		t.Run(f.Name, func(t *testing.T) {
			got := validateCallerMetadata(f.Metadata, f.Properties)
			if strings.Join(got, "|") != strings.Join(f.Errors, "|") {
				t.Fatalf("got %v want %v", got, f.Errors)
			}
		})
	}
}

// Exercise actual cost/credit/logging plugins: a refusal must produce one 400
// trace without consuming credit or entering the request plugin pipeline.
func TestMetadataRejectionAccountingAndLog(t *testing.T) {
	srv, wire, _ := routeR2Server(t, routeR2Options{})
	defer srv.asyncWorker.Stop()
	key, _ := srv.keyStore.Update("cfg_1", nil, nil, nil, nil, nil, "reject")
	key.KeyType = "managed"
	key.SetBalanceMicros(10_000_000)
	srv.TenantStore.Set("org-r2", &tenant.OrgConfig{MetadataSchema: &tenant.MetadataSchema{Properties: []tenant.MetadataPropertySchema{{Name: "application", PropertyType: "string", Required: true}}}})
	logs := &safeBuffer{}
	previous := slog.Default()
	slog.SetDefault(slog.New(slog.NewJSONHandler(logs, nil)))
	defer slog.SetDefault(previous)
	logger := logging.New(config.RequestLoggingConfig{Enabled: true, Workers: 1, BufferSize: 10}, srv.TenantStore)
	defer logger.Close()
	observer := &metadataObserver{}
	db := testModelDBPtr()
	engine := pipeline.NewEngine(srv.engine.Plugin("auth"), cost.New(true, db.Load, srv.TenantStore, nil), credits.New(true, srv.keyStore), logger, observer)
	srv.engine, srv.handlers.engine = engine, engine
	srv.router.configureInspection(engine, srv.keyStore, srv.cfg.IPACL, srv.TenantStore, srv.cfg.Server.MaxRequestBodySize)
	w := routeR2Send(srv, "/v1/chat/completions", `{"model":"gpt-5.5","messages":[{"role":"user","content":"hello"}]}`, "a")
	logger.Close()
	paths, _ := wire.snapshot()
	if w.Code != 400 || len(paths) != 0 || observer.pre != 0 || observer.post != 1 || key.BalanceMicros() != 10_000_000 {
		t.Fatalf("status=%d calls=%v observer=%+v balance=%d", w.Code, paths, observer, key.BalanceMicros())
	}
	traces := 0
	for _, line := range strings.Split(strings.TrimSpace(logs.String()), "\n") {
		var trace map[string]any
		if err := json.Unmarshal([]byte(line), &trace); err != nil {
			t.Fatal(err)
		}
		if trace["msg"] != "request.trace" {
			continue
		}
		traces++
		if trace["status_code"] != float64(400) || trace["error_code"] != "metadata_required" || trace["auth_key_id"] != "cfg_1" {
			t.Fatalf("trace=%v", trace)
		}
	}
	if traces != 1 {
		t.Fatalf("expected one trace: %s", logs.String())
	}
}

type metadataBrokenReader struct{}

func (metadataBrokenReader) Read(p []byte) (int, error) { return copy(p, `{}`), io.ErrUnexpectedEOF }
func (metadataBrokenReader) Close() error               { return nil }

func TestMetadataBodyErrorsCannotBypassEnforcement(t *testing.T) {
	store := tenant.NewStore()
	store.Set("test-org", &tenant.OrgConfig{MetadataSchema: &tenant.MetadataSchema{Properties: []tenant.MetadataPropertySchema{{Name: "application", Required: true, PropertyType: "string"}}}})
	key := &auth.APIKey{MetadataEnforcement: "reject", Metadata: map[string]string{"org_id": "test-org"}}
	for _, tc := range []struct {
		name   string
		body   io.ReadCloser
		status int
	}{
		{"truncated", metadataBrokenReader{}, 400},
		{"oversized", io.NopCloser(strings.NewReader(strings.Repeat(" ", 20))), 413},
	} {
		t.Run(tc.name, func(t *testing.T) {
			r := httptest.NewRequest("POST", "/v1/chat/completions", tc.body)
			rc := models.AcquireRequestContext()
			defer rc.Release()
			_, err := enforceCallerMetadata(r, RouteInspection{Pattern: "/v1/chat/completions"}, key, store, rc, 10)
			if err == nil || err.Status != tc.status {
				t.Fatalf("expected %d got %v", tc.status, err)
			}
		})
	}
}

func TestMetadataScopeExcludesManagementOperations(t *testing.T) {
	for _, path := range []string{"/v1/files", "/v1/vector_stores", "/v1/videos/{video_id}/cancel", "/v1/messages/count_tokens", "/mcp", "/a2a"} {
		t.Run(path, func(t *testing.T) {
			r := httptest.NewRequest("POST", "/test", nil)
			if metadataInferenceRequest(r, RouteInspection{Pattern: path}) {
				t.Fatal("management operation must not require inference metadata")
			}
		})
	}
}

func TestScheduledMetadataUsesInferenceEnvelope(t *testing.T) {
	store := tenant.NewStore()
	store.Set("org", &tenant.OrgConfig{MetadataSchema: &tenant.MetadataSchema{Properties: []tenant.MetadataPropertySchema{{Name: "application", PropertyType: "string", Required: true}}}})
	key := &auth.APIKey{MetadataEnforcement: "reject", Metadata: map[string]string{"org_id": "org"}}
	for _, valid := range []bool{true, false} {
		body := `{"metadata":{"application":"job-label"},"request":{"model":"gpt-5.5"}}`
		if valid {
			body = `{"request":{"model":"gpt-5.5","metadata":{"application":"inference"}}}`
		}
		r := httptest.NewRequest("POST", "/v1/scheduled", strings.NewReader(body))
		rc := models.AcquireRequestContext()
		_, err := enforceCallerMetadata(r, RouteInspection{Pattern: "/v1/scheduled"}, key, store, rc, 1024)
		rc.Release()
		if (err == nil) != valid {
			t.Fatalf("valid=%v err=%v", valid, err)
		}
	}
}

func TestMetadataSchemaHiddenFromNetworkDeniedCaller(t *testing.T) {
	srv, wire, _ := routeR2Server(t, routeR2Options{})
	defer srv.asyncWorker.Stop()
	srv.keyStore.Update("cfg_1", nil, nil, nil, nil, nil, "reject")
	srv.TenantStore.Set("org-r2", &tenant.OrgConfig{MetadataSchema: &tenant.MetadataSchema{Properties: []tenant.MetadataPropertySchema{{Name: "private_dimension", Required: true}}}})
	cfg := config.IPACLConfig{Enabled: true, Allow: []string{"192.0.2.10"}}
	srv.router.configureInspection(srv.engine, srv.keyStore, cfg, srv.TenantStore, srv.cfg.Server.MaxRequestBodySize)
	r := httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(`{"model":"gpt-5.5","messages":[]}`))
	r.RemoteAddr = "198.51.100.10:1234"
	r.Header.Set("Authorization", "Bearer sk-agentcc-r2-a")
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, r)
	paths, _ := wire.snapshot()
	if w.Code != 403 || strings.Contains(w.Body.String(), "private_dimension") || w.Header().Get("x-agentcc-metadata-error") != "" || len(paths) != 0 {
		t.Fatalf("network denial leaked schema: status=%d body=%s", w.Code, w.Body.String())
	}
}
