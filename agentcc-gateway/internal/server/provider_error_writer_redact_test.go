package server

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/a2a"
	"github.com/futureagi/agentcc-gateway/internal/anthropicfmt"
	"github.com/futureagi/agentcc-gateway/internal/async"
	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/batch"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/genaifmt"
	"github.com/futureagi/agentcc-gateway/internal/logredact"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/providers/openai"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/scheduled"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
	anthxlat "github.com/futureagi/agentcc-gateway/internal/translation/anthropic"
	gemxlat "github.com/futureagi/agentcc-gateway/internal/translation/gemini"
)

const (
	pewOrg    = "org-pew-917"
	pewKey    = "sk-pew-test-917"
	pewHost   = "api.provider.invalid"
	pewURLKey = "SYNTHURLKEY917WRITER"
	pewBearer = "SYNTHBEARER917WRITER"
	pewText   = "upstream rejected https://" + pewHost + "/v1/chat?alt=sse&key=" + pewURLKey + " with Authorization: Bearer " + pewBearer
)

func pewAssertClean(t *testing.T, sink, text string) {
	t.Helper()
	for _, secret := range []string{pewURLKey, pewBearer} {
		if strings.Contains(text, secret) {
			t.Errorf("%s leaked %q:\n%s", sink, secret, text)
		}
	}
	for _, bad := range []string{"REDACTEDREDACTED", "[redacted][redacted]", "REDACTED[redacted]", "[redacted]REDACTED"} {
		if strings.Contains(text, bad) {
			t.Errorf("%s contains repeated redaction marker %q:\n%s", sink, bad, text)
		}
	}
	if !strings.Contains(text, pewHost) {
		t.Errorf("%s lost diagnostic host %q:\n%s", sink, pewHost, text)
	}
}

func pewUpstreamJSONBody(t *testing.T) string {
	t.Helper()
	var buf bytes.Buffer
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	if err := enc.Encode(map[string]any{
		"error": map[string]any{
			"message": pewText,
			"type":    pewText,
			"code":    pewText,
		},
	}); err != nil {
		t.Fatal(err)
	}
	return buf.String()
}

func pewParseViaOpenAIProvider(t *testing.T, status int, body string) *models.APIError {
	t.Helper()
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		w.WriteHeader(status)
		_, _ = io.WriteString(w, body)
	}))
	t.Cleanup(up.Close)

	p, err := openai.New("openai-pew-test", config.ProviderConfig{
		BaseURL:   up.URL,
		APIKey:    "test-key",
		APIFormat: "openai",
	})
	if err != nil {
		t.Fatalf("openai.New: %v", err)
	}
	t.Cleanup(func() { _ = p.Close() })

	_, callErr := p.ChatCompletion(context.Background(), &models.ChatCompletionRequest{
		Model:    "gpt-4o",
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
	})
	var apiErr *models.APIError
	if !errors.As(callErr, &apiErr) {
		t.Fatalf("ChatCompletion error = %T (%v), want *models.APIError", callErr, callErr)
	}
	return apiErr
}

// TestProviderErrorWritersRedactURLKeyAndBearerToken parses a real provider
// error through the OpenAI adapter and feeds it into every gateway error writer
// path, verifying that both the URL query key and bearer token are redacted and
// already-redacting writers do not repeat or corrupt placeholders.
func TestProviderErrorWritersRedactURLKeyAndBearerToken(t *testing.T) {
	cases := []struct {
		name   string
		status int
		body   string
	}{
		{"json_error", http.StatusBadRequest, pewUpstreamJSONBody(t)},
		{"raw_fallback", http.StatusBadGateway, "<html>" + pewText + "</html>"},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			apiErr := pewParseViaOpenAIProvider(t, tc.status, tc.body)
			attributed := attributeProviderFailure(apiErr, "openai", credentialOrg)

			t.Run("openai_http", func(t *testing.T) {
				rec := httptest.NewRecorder()
				models.WriteError(rec, apiErr)
				pewAssertClean(t, "models.WriteError", rec.Body.String())
			})

			t.Run("openai_attributed_http", func(t *testing.T) {
				rec := httptest.NewRecorder()
				models.WriteError(rec, attributed)
				pewAssertClean(t, "models.WriteError(attributed)", rec.Body.String())
			})

			t.Run("openai_sse", func(t *testing.T) {
				rec := httptest.NewRecorder()
				sse := streaming.NewSSEWriter(rec, streaming.Stream{})
				if sse == nil {
					t.Fatal("NewSSEWriter returned nil")
				}
				if err := sse.WriteError(apiErr); err != nil {
					t.Fatalf("SSEWriter.WriteError: %v", err)
				}
				pewAssertClean(t, "SSEWriter.WriteError", rec.Body.String())
			})

			t.Run("anthropic_http", func(t *testing.T) {
				rec := httptest.NewRecorder()
				anthropicfmt.WriteAPIError(rec, apiErr)
				pewAssertClean(t, "anthropicfmt.WriteAPIError", rec.Body.String())
			})

			t.Run("anthropic_attributed_http", func(t *testing.T) {
				rec := httptest.NewRecorder()
				anthropicfmt.WriteAPIError(rec, attributed)
				pewAssertClean(t, "anthropicfmt.WriteAPIError(attributed)", rec.Body.String())
			})

			t.Run("anthropic_stream_event", func(t *testing.T) {
				frame := string(anthropicfmt.StreamErrorEvent(apiErr))
				pewAssertClean(t, "anthropicfmt.StreamErrorEvent", frame)
			})

			t.Run("anthropic_translator", func(t *testing.T) {
				_, body, _ := anthxlat.New().ErrorFromCanonical(apiErr)
				pewAssertClean(t, "translation/anthropic.ErrorFromCanonical", string(body))
			})

			t.Run("genai_http", func(t *testing.T) {
				rec := httptest.NewRecorder()
				genaifmt.WriteAPIError(rec, apiErr)
				pewAssertClean(t, "genaifmt.WriteAPIError", rec.Body.String())
			})

			t.Run("genai_attributed_http", func(t *testing.T) {
				rec := httptest.NewRecorder()
				genaifmt.WriteAPIError(rec, attributed)
				pewAssertClean(t, "genaifmt.WriteAPIError(attributed)", rec.Body.String())
			})

			t.Run("genai_stream_event", func(t *testing.T) {
				frame := string(genaifmt.StreamErrorEvent(apiErr))
				pewAssertClean(t, "genaifmt.StreamErrorEvent", frame)
			})

			t.Run("genai_translator", func(t *testing.T) {
				_, body, _ := gemxlat.New().ErrorFromCanonical(apiErr)
				pewAssertClean(t, "translation/gemini.ErrorFromCanonical", string(body))
			})

			t.Run("responses_stream_event", func(t *testing.T) {
				frame := string(responsesStreamErrorEvent(apiErr))
				pewAssertClean(t, "responsesStreamErrorEvent", frame)
			})

			t.Run("logged_error_chat", func(t *testing.T) {
				pewAssertClean(t, "models.LoggedError(chat)", models.LoggedError("chat", apiErr))
			})

			t.Run("logged_error_decision", func(t *testing.T) {
				got := models.LoggedError("decision", apiErr)
				for _, secret := range []string{pewURLKey, pewBearer} {
					if strings.Contains(got, secret) {
						t.Errorf("models.LoggedError(decision) leaked %q: %q", secret, got)
					}
				}
			})

			t.Run("logredact_slog", func(t *testing.T) {
				var logBuf bytes.Buffer
				logger := slog.New(logredact.NewHandler(slog.NewJSONHandler(&logBuf, nil)))
				logger.Warn("provider error", "error", apiErr)
				pewAssertClean(t, "logredact.NewHandler", logBuf.String())
			})

			t.Run("routing_attempt_message", func(t *testing.T) {
				got := routing.AttemptErrorMessage(apiErr)
				pewAssertClean(t, "routing.AttemptErrorMessage", got)
			})

			t.Run("routing_health_monitor", func(t *testing.T) {
				hm := routing.NewHealthMonitor(nil, nil)
				hm.RecordError("openai", apiErr)
				pewAssertClean(t, "routing.HealthMonitor", hm.GetHealth("openai").LastError)
			})

			t.Run("routing_shadow_flusher", func(t *testing.T) {
				var mu sync.Mutex
				var flushed string
				wh := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					b, _ := io.ReadAll(r.Body)
					mu.Lock()
					flushed = string(b)
					mu.Unlock()
					w.WriteHeader(http.StatusOK)
				}))
				defer wh.Close()

				store := routing.NewShadowStore(8)
				store.Add(routing.ShadowResult{
					RequestID:   "req-pew-shadow",
					SourceModel: "gpt-4o",
					ShadowModel: "gpt-4o",
					ShadowError: apiErr.Error(),
					CreatedAt:   time.Now().UTC(),
				})
				flusher := routing.NewShadowFlusher(store, wh.URL, "", time.Hour)
				ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
				defer cancel()
				flusher.Close(ctx)

				mu.Lock()
				got := flushed
				mu.Unlock()
				pewAssertClean(t, "routing.ShadowFlusher", got)
			})

			t.Run("async_job_response", func(t *testing.T) {
				jr := (&async.Job{
					ID:           "async-pew-1",
					Status:       async.StatusFailed,
					EndpointType: "chat",
					Error:        apiErr,
				}).ToResponse()
				data, err := json.Marshal(jr)
				if err != nil {
					t.Fatal(err)
				}
				pewAssertClean(t, "async.Job.ToResponse", string(data))
			})

			t.Run("batch_item_error", func(t *testing.T) {
				proc := batch.NewProcessor(func(context.Context, *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
					return nil, nil, apiErr
				})
				defer proc.Stop()

				b := proc.Submit([]*models.ChatCompletionRequest{{Model: "gpt-4o"}}, 1)
				deadline := time.Now().Add(5 * time.Second)
				for b.GetStatus() == "processing" && time.Now().Before(deadline) {
					time.Sleep(5 * time.Millisecond)
				}
				results := resultsOf(t, b)
				if len(results) != 1 || !strings.Contains(results[0], `"status":"error"`) {
					t.Fatalf("batch results = %s, want 1 error result", results)
				}
				pewAssertClean(t, "batch.Processor", results[0])
			})

			t.Run("scheduled_job_error", func(t *testing.T) {
				store := scheduled.NewMemoryStore(10)
				sched := scheduled.NewScheduler(store, func(json.RawMessage) (json.RawMessage, error) {
					return nil, apiErr
				}, time.Minute, time.Millisecond, 1, false)
				defer sched.Stop()

				now := time.Now().Add(-time.Second)
				if err := store.Create(&scheduled.ScheduledJob{
					ID:          "sched-pew-1",
					Status:      scheduled.StatusPending,
					ScheduledAt: now,
					CreatedAt:   now,
					UpdatedAt:   now,
					Request:     json.RawMessage(`{"model":"gpt-4o"}`),
					Model:       "gpt-4o",
					MaxAttempts: 1,
				}); err != nil {
					t.Fatalf("store.Create: %v", err)
				}

				deadline := time.Now().Add(5 * time.Second)
				var job *scheduled.ScheduledJob
				for time.Now().Before(deadline) {
					j, err := store.Get("sched-pew-1")
					if err == nil && j.Status == scheduled.StatusFailed {
						job = j
						break
					}
					time.Sleep(25 * time.Millisecond)
				}
				if job == nil {
					t.Fatal("scheduled job did not reach failed status")
				}
				pewAssertClean(t, "scheduled.Scheduler", job.Error)
			})

			t.Run("a2a_task_error", func(t *testing.T) {
				reg, err := providers.NewRegistry(config.DefaultConfig())
				if err != nil {
					t.Fatal(err)
				}
				defer func() { _ = reg.Close() }()

				a2aSrv := a2a.NewServer(
					a2a.CardConfig{Name: "gw"},
					a2a.NewRegistry(nil),
					a2a.WithPipeline(pipeline.NewEngine(), reg),
					a2a.WithChatCompletionExecutor(func(context.Context, string, *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
						return nil, apiErr
					}),
				)
				defer a2aSrv.Close()

				params, err := json.Marshal(a2a.MessageSendParams{
					Message:  a2a.Message{Role: "user", Parts: []a2a.MessagePart{{Type: "text", Text: "hi"}}},
					Metadata: json.RawMessage(`{"model":"gpt-4o"}`),
				})
				if err != nil {
					t.Fatal(err)
				}
				body, err := json.Marshal(&mcp.Message{
					JSONRPC: "2.0",
					ID:      json.RawMessage(`1`),
					Method:  a2a.MethodMessageSend,
					Params:  params,
				})
				if err != nil {
					t.Fatal(err)
				}
				rec := httptest.NewRecorder()
				a2aSrv.HandleMessage(rec, httptest.NewRequest(http.MethodPost, "/a2a", bytes.NewReader(body)))
				if rec.Code != http.StatusOK {
					t.Fatalf("a2a status = %d: %s", rec.Code, rec.Body.String())
				}
				pewAssertClean(t, "a2a.Server", rec.Body.String())
			})
		})
	}
}

// TestProviderErrorGatewayRoutesRedactURLKeyAndBearerToken drives the full
// gateway HTTP stack against an OpenAI upstream returning a provider error with
// both a URL query key and a bearer token, proving each HTTP/SSE dialect route
// returns redacted text without repeated placeholders.
func TestProviderErrorGatewayRoutesRedactURLKeyAndBearerToken(t *testing.T) {
	var script atomic.Pointer[string]
	var streamMode atomic.Bool

	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		if r.Method != http.MethodPost {
			w.Header().Set("Content-Type", "application/json")
			_, _ = io.WriteString(w, `{"object":"list","data":[]}`)
			return
		}
		if streamMode.Load() {
			w.Header().Set("Content-Type", "text/event-stream")
			w.WriteHeader(http.StatusOK)
			_, _ = io.WriteString(w, "data: {\"id\":\"chatcmpl-pew\",\"object\":\"chat.completion.chunk\",\"model\":\"gpt-4o\",\"choices\":[{\"index\":0,\"delta\":{\"role\":\"assistant\",\"content\":\"hi\"}}]}\n\n")
			if fl, ok := w.(http.Flusher); ok {
				fl.Flush()
			}
			time.Sleep(50 * time.Millisecond)
			errEvent, _ := json.Marshal(map[string]any{
				"error": map[string]any{"message": pewText, "code": 502},
			})
			_, _ = io.WriteString(w, "data: "+string(errEvent)+"\n\n")
			if fl, ok := w.(http.Flusher); ok {
				fl.Flush()
			}
			return
		}
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusBadRequest)
		if s := script.Load(); s != nil {
			_, _ = io.WriteString(w, *s)
		}
	}))
	t.Cleanup(up.Close)

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{
		Name: "pew", Key: pewKey, Owner: "t", KeyType: "byok",
		Metadata: map[string]string{"org_id": pewOrg},
	}}
	off := false
	cfg.Providers["openai"] = config.ProviderConfig{
		BaseURL: up.URL, APIKey: "config-file-key", APIFormat: "openai",
		Models: []string{"gpt-4o"}, AutoDiscover: &off,
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("registry: %v", err)
	}
	tenants := tenant.NewStore()
	tenants.Set(pewOrg, &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{
		"openai": {APIKey: "org-key", Enabled: true, Models: []string{"gpt-4o"}},
	}})
	ks := auth.NewKeyStore(cfg.Auth)
	engine := pipeline.NewEngine(authplugin.New(ks, true))
	srv := New(cfg, "", registry, engine, ks, nil, nil, nil, testModelDBPtr(), tenants, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)

	payloads := []struct {
		name string
		body string
	}{
		{"json_error", pewUpstreamJSONBody(t)},
		{"raw_fallback", "<html>" + pewText + "</html>"},
	}

	routes := []struct {
		name string
		path string
		body string
	}{
		{"chat_completions", "/v1/chat/completions", `{"model":"gpt-4o","messages":[{"role":"user","content":"hi"}]}`},
		{"messages", "/v1/messages", `{"model":"gpt-4o","max_tokens":16,"messages":[{"role":"user","content":"hi"}]}`},
		{"genai", "/v1beta/models/gpt-4o:generateContent", `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`},
		{"responses", "/v1/responses", `{"model":"gpt-4o","input":"hi"}`},
	}

	for _, payload := range payloads {
		bodyCopy := payload.body
		script.Store(&bodyCopy)
		streamMode.Store(false)
		for _, route := range routes {
			t.Run(payload.name+"/"+route.name, func(t *testing.T) {
				w := objCall(t, srv, http.MethodPost, route.path, pewKey, route.body, nil)
				if w.Code < 400 {
					t.Fatalf("status = %d, want error status: %s", w.Code, w.Body.String())
				}
				pewAssertClean(t, route.name, w.Body.String())
			})
		}
	}

	t.Run("chat_completions_stream", func(t *testing.T) {
		streamMode.Store(true)
		w := objCall(t, srv, http.MethodPost, "/v1/chat/completions", pewKey,
			`{"model":"gpt-4o","stream":true,"messages":[{"role":"user","content":"hi"}]}`, nil)
		if w.Code != http.StatusOK {
			t.Fatalf("stream status = %d, want 200: %s", w.Code, w.Body.String())
		}
		pewAssertClean(t, "chat_completions_stream", w.Body.String())
	})
}
