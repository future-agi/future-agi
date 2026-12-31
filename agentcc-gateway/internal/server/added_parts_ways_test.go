package server

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/providers/gemini"
	openaiprov "github.com/futureagi/agentcc-gateway/internal/providers/openai"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const citySchema = `{"type":"object","properties":{"city":{"type":"string"}},"required":["city"]}`

// citiesFor is a Messages request, or a Gemini one, that asks for JSON of a shape.
func citiesFor(client, model, question string, stream bool) (path, body string) {
	if client == "GenAI" {
		path = "/v1beta/models/" + model + ":generateContent"
		if stream {
			path = "/v1beta/models/" + model + ":streamGenerateContent?alt=sse"
		}
		return path, `{"contents":[{"role":"user","parts":[{"text":"` + question + `"}]}],"generationConfig":{"responseMimeType":"application/json","responseJsonSchema":` + citySchema + `}}`
	}
	body = `{"model":"` + model + `","max_tokens":20,"messages":[{"role":"user","content":"` + question + `"}],"output_config":{"format":{"type":"json_schema","schema":` + citySchema + `}}`
	if stream {
		body += `,"stream":true`
	}
	return "/v1/messages", body + `}`
}

// schemaServer answers as an OpenAI server, or Gemini's, and lets with say what comes
// of a request that has a schema. It keeps the bodies it got.
type schemaServer struct {
	*httptest.Server
	bodies chan string
}

func newSchemaServer(t *testing.T, answer, stream string, with func(w http.ResponseWriter, streamed bool) (answered bool)) *schemaServer {
	s := &schemaServer{bodies: make(chan string, 100)}
	s.Server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		raw, _ := io.ReadAll(r.Body)
		body := string(raw)
		s.bodies <- body
		streamed := strings.Contains(body, `"stream":true`) || strings.Contains(r.URL.Path, "stream")
		if hasSchema(body) && with(w, streamed) {
			return
		}
		if streamed {
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = io.WriteString(w, stream)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, answer)
	}))
	t.Cleanup(s.Server.Close)
	return s
}

func hasSchema(body string) bool {
	return strings.Contains(body, "Schema") || strings.Contains(body, "json_schema")
}

// calls says of each request since the last look whether it had a schema.
func (s *schemaServer) calls() (schemas []bool, last string) {
	for {
		select {
		case last = <-s.bodies:
			schemas = append(schemas, hasSchema(last))
		default:
			return schemas, last
		}
	}
}

func (s *schemaServer) wantCalls(t *testing.T, want ...bool) string {
	t.Helper()
	got, last := s.calls()
	if len(got) != len(want) {
		t.Fatalf("calls with a schema = %v, want %v", got, want)
	}
	for i := range want {
		if got[i] != want[i] {
			t.Fatalf("calls with a schema = %v, want %v", got, want)
		}
	}
	return last
}

func gatewayTo(t *testing.T, s *schemaServer, model string, org *tenant.OrgConfig) *Server {
	t.Helper()
	cfg := config.ProviderConfig{BaseURL: s.URL, APIKey: "test-key"}
	var p providers.Provider
	var err error
	if strings.HasPrefix(model, "gemini") {
		p, err = gemini.New("gemini", cfg)
	} else {
		p, err = openaiprov.New("openai", cfg)
	}
	if err != nil {
		t.Fatal(err)
	}
	srv := newSchemaBridge(t)
	srv.registry.RegisterProvider(p.ID(), p, []string{model})
	if org != nil {
		srv.handlers.tenantStore.Set("org-cache", org)
	}
	return srv
}

// Not every provider refuses a schema with a 400. A 500, and an error event before
// any output, is the same: the request goes out as before, and the next one at once.
func TestASchemaIsAlsoRefusedWithA500OrAnErrorEvent(t *testing.T) {
	respond := func(status int, contentType, body string) func(http.ResponseWriter, bool) bool {
		return func(w http.ResponseWriter, _ bool) bool {
			w.Header().Set("Content-Type", contentType)
			w.WriteHeader(status)
			_, _ = io.WriteString(w, body)
			return true
		}
	}
	const event = "text/event-stream"
	for _, tc := range []struct {
		name, model string
		streams     []bool
		with        func(http.ResponseWriter, bool) bool
	}{
		{"500", "gpt-4o", []bool{false, true}, respond(500, "application/json", `{"error":{"message":"The server had an error","type":"server_error"}}`)},
		{"Gemini's 500", "gemini-3.5-flash", []bool{false, true}, respond(500, "application/json", `{"error":{"code":500,"message":"An internal error has occurred.","status":"INTERNAL"}}`)},
		{"Gemini's error with the status of an answer", "gemini-3.5-flash", []bool{false}, respond(200, "application/json", `{"error":{"code":400,"message":"Invalid schema","status":"INVALID_ARGUMENT"}}`)},
		{"an error event with a status", "gpt-4o", []bool{true}, respond(200, event, "data: {\"error\":{\"message\":\"Grammar error\",\"type\":\"BadRequestError\",\"code\":400}}\n\ndata: [DONE]\n\n")},
		{"an error event without one", "gpt-4o", []bool{true}, respond(200, event, "data: {\"error\":{\"message\":\"Grammar error\"}}\n\n")},
		{"an error event after the role", "gpt-4o", []bool{true}, respond(200, event, "data: {\"id\":\"c\",\"object\":\"chat.completion.chunk\",\"model\":\"m\",\"choices\":[{\"index\":0,\"delta\":{\"role\":\"assistant\",\"content\":\"\"}}]}\n\ndata: {\"error\":{\"message\":\"Grammar error\",\"code\":400}}\n\n")},
	} {
		for _, client := range []string{"Messages", "GenAI"} {
			if client == "GenAI" && strings.HasPrefix(tc.model, "gemini") {
				continue // its own API
			}
			for _, stream := range tc.streams {
				t.Run(tc.name+", "+client, func(t *testing.T) {
					upstream := newSchemaServer(t, chatAnswer, chatStream, tc.with)
					if strings.HasPrefix(tc.model, "gemini") {
						upstream = newSchemaServer(t, geminiAnswer, geminiStream, tc.with)
					}
					srv := gatewayTo(t, upstream, tc.model, nil)
					path, body := citiesFor(client, tc.model, "where?", stream)
					w := askBridge(srv, path, body)
					if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), "ok") {
						t.Fatalf("status %d: %s", w.Code, w.Body)
					}
					upstream.wantCalls(t, true, false)
					if got := w.Header().Get("x-agentcc-translation-drops"); !strings.HasPrefix(got, "response_schema_unsupported") {
						t.Errorf("named %q", got)
					}
					path, body = citiesFor(client, tc.model, "and now?", stream)
					if w = askBridge(srv, path, body); w.Code != http.StatusOK {
						t.Fatalf("status %d: %s", w.Code, w.Body)
					}
					upstream.wantCalls(t, false)
				})
			}
		}
	}
}

// A limit or an overload can be the added part's doing, too: what follows goes out as
// before, a retry when there is one, and else one call at once. It says nothing about the
// schema, so the next request has it again.
func TestAfterAnOverloadTheRequestGoesOutAsBefore(t *testing.T) {
	overloaded := func(status int) func(http.ResponseWriter, bool) bool {
		return func(w http.ResponseWriter, _ bool) bool {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(status)
			_, _ = io.WriteString(w, `{"error":{"message":"overloaded","type":"server_error"}}`)
			return true
		}
	}
	retries := func(n int) *tenant.OrgConfig {
		return &tenant.OrgConfig{Routing: &tenant.RoutingConfig{Retry: &tenant.RetryConfig{Enabled: n > 0, MaxRetries: n, InitialDelay: "1ms", MaxDelay: "1ms", OnStatusCodes: []int{429, 503, 529}}}}
	}
	for _, status := range []int{429, 503, 529} {
		for _, stream := range []bool{false, true} {
			upstream := newSchemaServer(t, chatAnswer, chatStream, overloaded(status))
			for _, client := range []string{"Messages", "GenAI"} { // a Gemini client has no retries
				for _, tries := range []int{0, 2} {
					srv := gatewayTo(t, upstream, "gpt-4o", retries(tries))
					path, body := citiesFor(client, "gpt-4o", "where?", stream)
					for range 2 {
						w := askBridge(srv, path, body)
						if named := w.Header().Get("x-agentcc-translation-drops"); w.Code != http.StatusOK || !strings.HasPrefix(named, "response_schema_unsupported") {
							t.Fatalf("%d, %s, stream %t, %d retries: status %d, named %q: %s", status, client, stream, tries, w.Code, named, w.Body)
						}
						upstream.wantCalls(t, true, false)
					}
				}
			}
		}
	}
}

// A provider that refused the schema once in a request is not asked with it again there,
// also when what follows fails for another reason.
func TestARetryDoesNotRepeatARefusedForm(t *testing.T) {
	var asked atomic.Int32
	upstream := newSchemaServer(t, chatAnswer, chatStream, func(w http.ResponseWriter, _ bool) bool {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusBadRequest)
		_, _ = io.WriteString(w, `{"error":{"message":"no schemas"}}`)
		return true
	})
	flaky := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		raw, _ := io.ReadAll(r.Body)
		if !hasSchema(string(raw)) && asked.Add(1) == 1 {
			upstream.bodies <- string(raw)
			w.WriteHeader(http.StatusServiceUnavailable)
			return
		}
		r.Body = io.NopCloser(strings.NewReader(string(raw)))
		upstream.Config.Handler.ServeHTTP(w, r)
	}))
	t.Cleanup(flaky.Close)
	org := &tenant.OrgConfig{Routing: &tenant.RoutingConfig{Retry: &tenant.RetryConfig{Enabled: true, MaxRetries: 3, InitialDelay: "1ms", MaxDelay: "1ms", OnStatusCodes: []int{503}}}}
	for _, stream := range []bool{false, true} {
		asked.Store(0)
		srv := gatewayTo(t, &schemaServer{Server: flaky}, "gpt-4o", org)
		path, body := citiesFor("Messages", "gpt-4o", "where?", stream)
		if w := askBridge(srv, path, body); w.Code != http.StatusOK {
			t.Fatalf("status %d: %s", w.Code, w.Body)
		}
		upstream.wantCalls(t, true, false, false)
	}
}

// A request with a schema has the time of any other. A model that is only slow answers
// it, whoever set the limit, and is asked once.
func TestASlowModelIsAskedOnce(t *testing.T) {
	const limit, slow = "1200ms", 800 * time.Millisecond
	slowly := func(w http.ResponseWriter, _ bool) bool {
		time.Sleep(slow)
		return false
	}
	for name, org := range map[string]*tenant.OrgConfig{
		"the model's":  {Routing: &tenant.RoutingConfig{ModelTimeouts: map[string]string{"gpt-4o": limit}}},
		"the caller's": nil,
	} {
		for _, client := range []string{"Messages", "GenAI"} {
			for _, stream := range []bool{false, true} {
				t.Run(name+", "+client, func(t *testing.T) {
					t.Parallel()
					upstream := newSchemaServer(t, chatAnswer, chatStream, slowly)
					srv := gatewayTo(t, upstream, "gpt-4o", org)
					path, body := citiesFor(client, "gpt-4o", "where?", stream)
					req := bridgeRequest(path, body)
					if org == nil {
						req.Header.Set("x-agentcc-timeout", limit)
					}
					w := httptest.NewRecorder()
					srv.httpServer.Handler.ServeHTTP(w, req)
					if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), "ok") {
						t.Fatalf("status %d: %s", w.Code, w.Body)
					}
					upstream.wantCalls(t, true)
				})
			}
		}
	}
}

// A provider that is silent for as long as it has costs one request its time, as it
// does without a schema, and the next one goes out as before. So does one that refuses
// a schema when there is no time left for the answer.
func TestASchemaThatTakesAllTheTimeIsTriedOnce(t *testing.T) {
	const limit = 500 * time.Millisecond
	timeouts := &tenant.OrgConfig{Routing: &tenant.RoutingConfig{ModelTimeouts: map[string]string{"gpt-4o": limit.String()}}}
	silent := func(w http.ResponseWriter, _ bool) bool {
		time.Sleep(3 * limit)
		return true
	}
	headers := func(w http.ResponseWriter, streamed bool) bool {
		if streamed {
			w.Header().Set("Content-Type", "text/event-stream")
		}
		w.WriteHeader(http.StatusOK)
		w.(http.Flusher).Flush()
		time.Sleep(4 * limit)
		return true
	}
	for name, with := range map[string]func(http.ResponseWriter, bool) bool{"no answer": silent, "headers and then nothing": headers} {
		for _, client := range []string{"Messages", "GenAI"} {
			for _, stream := range []bool{false, true} {
				t.Run(name+", "+client, func(t *testing.T) {
					t.Parallel()
					upstream := newSchemaServer(t, chatAnswer, chatStream, with)
					srv := gatewayTo(t, upstream, "gpt-4o", timeouts)
					path, body := citiesFor(client, "gpt-4o", "where?", stream)
					if w := askBridge(srv, path, body); w.Code != http.StatusGatewayTimeout {
						t.Fatalf("status %d: %s", w.Code, w.Body)
					}
					upstream.wantCalls(t, true)
					for _, next := range []string{body, strings.ReplaceAll(body, "city", "town")} { // also another schema
						w := askBridge(srv, path, next)
						if w.Code != http.StatusOK || !strings.HasPrefix(w.Header().Get("x-agentcc-translation-drops"), "response_schema_unsupported") {
							t.Fatalf("status %d, named %q: %s", w.Code, w.Header().Get("x-agentcc-translation-drops"), w.Body)
						}
						upstream.wantCalls(t, false)
					}
				})
			}
		}
	}
	t.Run("a late refusal", func(t *testing.T) {
		t.Parallel()
		upstream := newSchemaServer(t, chatAnswer, chatStream, func(w http.ResponseWriter, _ bool) bool {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusBadRequest)
			_, _ = io.WriteString(w, `{"error":{"message":"schema is too complex"}}`)
			return true
		})
		slowly := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			time.Sleep(limit * 3 / 5)
			upstream.Config.Handler.ServeHTTP(w, r)
		}))
		t.Cleanup(slowly.Close)
		srv := gatewayTo(t, &schemaServer{Server: slowly}, "gpt-4o", timeouts)
		path, body := citiesFor("Messages", "gpt-4o", "where?", false)
		if w := askBridge(srv, path, body); w.Code != http.StatusGatewayTimeout {
			t.Fatalf("status %d: %s", w.Code, w.Body)
		}
		if w := askBridge(srv, path, body); w.Code != http.StatusOK {
			t.Fatalf("status %d: %s", w.Code, w.Body)
		}
	})
}

// What a model did not get done in time is remembered for the organization, the provider's
// name and address, and the model: a call with a key of its own gets an adapter of its
// own. It holds for the requests that have no more time.
func TestWhatIsRememberedOfATimeOut(t *testing.T) {
	adapter := func(address string) providers.Provider {
		p, err := openaiprov.New("openai", config.ProviderConfig{BaseURL: address, APIKey: "test-key"})
		if err != nil {
			t.Fatal(err)
		}
		return p
	}
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Metadata["org_id"] = "a"
	of := func(address, model string) schemaSent {
		return schemaSentOf(rc, adapter(address), &models.ChatCompletionRequest{Model: model})
	}
	const here, elsewhere = "https://api.openai.com/v1", "https://llm.example.invalid/v1"
	first := of(here, "gpt-4o")
	if first != of(here, "gpt-4o") {
		t.Error("another adapter for the same address is asked anew")
	}
	if first == of(elsewhere, "gpt-4o") || first == of(here, "gpt-4.1") {
		t.Error("another address or model counts as the same")
	}
	h := &Handlers{}
	forms := func(within, took time.Duration) attemptForms {
		return attemptForms{asked: first, schema: true, within: within, started: time.Now().Add(-took)}
	}
	h.tookTooLong(forms(30*time.Millisecond, 30*time.Millisecond), schemaKept)
	if !h.schemas.refused(first, 29*time.Millisecond) || h.schemas.refused(first, time.Minute) {
		t.Error("one caller's limit of 30 ms decides for the others, or not for itself")
	}
	h.tookTooLong(forms(time.Minute, time.Minute), schemaKept)
	if !h.schemas.refused(first, 61*time.Second) || h.schemas.refused(first, 10*time.Minute) {
		t.Error("a minute without an answer")
	}
	h.tookTooLong(forms(10*time.Minute, 30*time.Second), schemaKept) // the provider's own limit
	if !h.schemas.refused(first, unlimited) {
		t.Error("a provider that gives up by itself after 30 seconds is asked again")
	}
}

// Nobody says what a server of one's own, or an unknown one, does with a schema: it is
// sent the request as before, and the answer names what is missing.
func TestAnUnknownServerGetsTheRequestAsBefore(t *testing.T) {
	upstream := newSchemaServer(t, chatAnswer, chatStream, func(w http.ResponseWriter, _ bool) bool {
		w.WriteHeader(http.StatusInternalServerError)
		return true
	})
	for _, client := range []string{"Messages", "GenAI"} {
		for _, stream := range []bool{false, true} {
			srv := gatewayTo(t, upstream, "gpt-4o", nil)
			srv.handlers.schemas.documented = nil
			path, body := citiesFor(client, "gpt-4o", "where?", stream)
			w := askBridge(srv, path, body)
			if w.Code != http.StatusOK || !strings.HasPrefix(w.Header().Get("x-agentcc-translation-drops"), "response_schema_unsupported") {
				t.Fatalf("%s: status %d, named %q: %s", client, w.Code, w.Header().Get("x-agentcc-translation-drops"), w.Body)
			}
			got := upstream.wantCalls(t, false)
			plain := strings.NewReplacer(`,"output_config":{"format":{"type":"json_schema","schema":`+citySchema+`}}`, "", `,"responseJsonSchema":`+citySchema, "").Replace(body)
			askBridge(srv, path, plain)
			if before := upstream.wantCalls(t, false); got != before {
				t.Errorf("%s: sent %s\nbefore %s", client, got, before)
			}
		}
	}
}

// What went out before stays: a Gemini client's responseSchema that is no object, and
// one that a provider refuses in the words of JSON Schema only.
func TestAGeminiSchemaIsNeverLessThanBefore(t *testing.T) {
	list := func(question string) string {
		return `{"contents":[{"role":"user","parts":[{"text":"` + question + `"}]}],"generationConfig":{"responseMimeType":"application/json","responseSchema":{"type":"array","items":{"type":"string","nullable":true}}}}`
	}
	const path, before = "/v1beta/models/own-model:generateContent", `"json_schema":{"name":"response","schema":{"type":"array","items":{"type":"string","nullable":true}}}`
	upstream := newSchemaServer(t, chatAnswer, chatStream, func(http.ResponseWriter, bool) bool { return false })
	if w := askBridge(gatewayTo(t, upstream, "own-model", nil), path, list("where?")); w.Code != http.StatusOK || w.Header().Get("x-agentcc-translation-drops") != "" {
		t.Fatalf("status %d, named %q: %s", w.Code, w.Header().Get("x-agentcc-translation-drops"), w.Body)
	}
	upstream.wantCalls(t, true)

	// One that refuses what the gateway writes differently now.
	strict := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		raw, _ := io.ReadAll(r.Body)
		upstream.bodies <- string(raw)
		w.Header().Set("Content-Type", "application/json")
		if strings.Contains(string(raw), `"strict"`) {
			w.WriteHeader(http.StatusBadRequest)
			_, _ = io.WriteString(w, `{"error":{"message":"strict must be true"}}`)
			return
		}
		_, _ = io.WriteString(w, chatAnswer)
	}))
	t.Cleanup(strict.Close)
	srv := gatewayTo(t, &schemaServer{Server: strict}, "own-model", nil)
	for i, calls := range [][]bool{{true, true}, {true}, {true}} {
		w := askBridge(srv, path, list(strings.Repeat("where? ", i+1)))
		if w.Code != http.StatusOK || w.Header().Get("x-agentcc-translation-drops") != "" {
			t.Fatalf("request %d: status %d, named %q: %s", i+1, w.Code, w.Header().Get("x-agentcc-translation-drops"), w.Body)
		}
		if last := upstream.wantCalls(t, calls...); !strings.Contains(last, before) {
			t.Errorf("request %d was answered to %s\nwant the schema as before: %s", i+1, last, before)
		}
	}
}

// The stream that has begun is the provider's own: an error that is queued behind its
// first output is seen at once, so that a routed request can go to another provider.
func TestAStreamInTwoFormsHandsOnTheProvidersOwnChannels(t *testing.T) {
	provider, err := openaiprov.New("openai", config.ProviderConfig{BaseURL: "https://api.openai.com/v1", APIKey: "test-key"})
	if err != nil {
		t.Fatal(err)
	}
	h := &Handlers{}
	h.schemas.documented = func(providers.Provider) bool { return true }
	req := &models.ChatCompletionRequest{Model: "gpt-4o", TranslatedFrom: "google",
		ResponseFormat: &models.ResponseFormat{Type: "json_schema", JSONSchema: []byte(`{"name":"response","schema":` + citySchema + `}`)},
		FormatBefore:   &models.ResponseFormat{Type: "json_schema", JSONSchema: []byte(`{"name":"response","schema":{"type":"OBJECT"}}`)}}
	for _, refuse := range []bool{false, true} {
		var opened []<-chan models.StreamChunk
		var got <-chan models.StreamChunk
		var gotErrs <-chan error
		text := "ok"
		err := h.startStream(t.Context(), t.Context(), nil, provider, req, func(context.Context, *models.ChatCompletionRequest) (<-chan models.StreamChunk, <-chan error) {
			chunks, errs := make(chan models.StreamChunk, 1), make(chan error, 1)
			opened = append(opened, chunks)
			if refuse && len(opened) == 1 {
				errs <- &models.APIError{Status: 400, ProviderStatus: 400}
				close(chunks)
				return chunks, errs
			}
			chunks <- models.StreamChunk{Choices: []models.StreamChoice{{Delta: models.Delta{Content: &text}}}}
			errs <- models.ErrUpstreamProvider(503, "broke off")
			close(chunks)
			return chunks, errs
		}, func(ctx context.Context, chunks <-chan models.StreamChunk, errs <-chan error) error {
			got, gotErrs = chunks, errs
			_, _, err := waitForManagedStreamStart(ctx, chunks, errs, false)
			return err
		})
		if err != nil || got != opened[len(opened)-1] || (len(opened) == 2) != refuse {
			t.Fatalf("refused %t: %d streams, error %v, the last one's channels handed on: %t", refuse, len(opened), err, got == opened[len(opened)-1])
		}
		if pendingStreamOutcome(gotErrs) == nil {
			t.Error("the error behind the first output is not there yet")
		}
	}
}

// The schema of a function reaches Gemini with what a reference and a const say. When
// that is refused, the function goes out as before, and the next time at once.
func TestAFunctionsSchemaForGeminiHasTwoForms(t *testing.T) {
	body := func(question string) string {
		return `{"model":"gemini-3.5-flash","messages":[{"role":"user","content":"` + question + `"}],"tools":[{"type":"function","function":{"name":"put","parameters":
			{"type":"object","properties":{"day":{"$ref":"#/$defs/day"}},"$defs":{"day":{"type":"string","enum":["mon","tue"]}}}}}]}`
	}
	const fuller, before = `"parametersJsonSchema":{"$defs":{"day":{"enum":["mon","tue"],"type":"string"}},"properties":{"day":{"$ref":"#/$defs/day"}},"type":"object"}`, `"parametersJsonSchema":{"properties":{"day":{}},"type":"object"}`
	refuse := false
	bodies := make(chan string, 10)
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		raw, _ := io.ReadAll(r.Body)
		bodies <- string(raw)
		w.Header().Set("Content-Type", "application/json")
		if refuse && strings.Contains(string(raw), `"enum"`) {
			w.WriteHeader(http.StatusBadRequest)
			_, _ = io.WriteString(w, `{"error":{"code":400,"message":"schema too complex","status":"INVALID_ARGUMENT"}}`)
			return
		}
		_, _ = io.WriteString(w, geminiAnswer)
	}))
	t.Cleanup(upstream.Close)
	srv := gatewayTo(t, &schemaServer{Server: upstream}, "gemini-3.5-flash", nil)
	for _, tc := range []struct {
		refuse bool
		want   []string
		drops  string
	}{
		{false, []string{fuller}, ""},
		{true, []string{fuller, before}, "tool_schema_unsupported"},
		{true, []string{before}, "tool_schema_unsupported"},
	} {
		refuse = tc.refuse
		w := askBridge(srv, "/v1/chat/completions", body("where "+strings.Repeat("?", len(bodies)+len(tc.want)+len(tc.drops)*map[bool]int{false: 1, true: 2}[len(tc.want) == 1])))
		if w.Code != http.StatusOK || w.Header().Get("x-agentcc-translation-drops") != tc.drops {
			t.Fatalf("status %d, named %q, want %q: %s", w.Code, w.Header().Get("x-agentcc-translation-drops"), tc.drops, w.Body)
		}
		for i, want := range tc.want {
			if got := <-bodies; !strings.Contains(got, want) {
				t.Errorf("call %d: %s\nwant %s", i+1, got, want)
			}
		}
		if len(bodies) != 0 {
			t.Errorf("%d more calls", len(bodies))
		}
	}
}

// A hold counts the functions as they go out: the adapter says how, and not the name of the
// model. A tuned model of Gemini has any name, and OpenRouter gets a Gemini model's
// functions as they are, as an address does that nobody knows, and Google after a refusal.
func TestToolsAreHeldAsTheAdapterSendsThem(t *testing.T) {
	const written = `{"type":"object","properties":{"a":{"const":"x"}}}`
	for _, client := range []string{"", "anthropic"} {
		f := newFormsFor(t)
		known := true
		f.handlers.schemas.documented = func(providers.Provider) bool { return known }
		g, err := gemini.New("tuned", config.ProviderConfig{BaseURL: "http://127.0.0.1:1", APIKey: "test-key"})
		if err != nil {
			t.Fatal(err)
		}
		f.registry.RegisterProvider("tuned", g, nil)
		f.registry.RegisterProvider("own", mustOpenAI(t), nil)
		request := func(model string) *models.ChatCompletionRequest {
			return &models.ChatCompletionRequest{Model: model, TranslatedFrom: client, Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
				Tools: []models.Tool{{Type: "function", Function: models.ToolFunction{Name: "f", Parameters: json.RawMessage(written)}}}}
		}
		held := func(name, provider, model string, longer bool) {
			t.Helper()
			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.Metadata["org_id"], rc.Provider, rc.Model, rc.Request = "a", provider, model, request(model)
			if f.handlers.tellsTools(rc); client != "" {
				f.handlers.tellsFirstForm(t.Context(), rc)
			}
			if got := rc.FirstForm(provider, model).Tools[0].Function.Parameters; (len(got) > len(written)) != longer {
				t.Errorf("client %q, %s: held as %s", client, name, got)
			}
		}
		held("a tuned model", "tuned", "our-shop-model", true)
		held("a listed model", "tuned", "gemini-3.5-flash", true)
		held("OpenAI's format", "own", "google/gemini-3.5-flash", false)
		held("a provider that nobody has", "nobody", "gemini-3.5-flash", false)
		known = false
		held("an address that nobody knows", "tuned", "gemini-3.5-flash", false)
		known = true
		f.rc.Metadata["org_id"] = "a"
		f.handlers.schemas.refuse(functionsSentOf(f.rc, g, request("gemini-3.5-flash")), schemaKept, unlimited)
		held("after a refusal", "tuned", "gemini-3.5-flash", false)
		held("another model after it", "tuned", "our-shop-model", true)
	}
}

// What functions did says nothing about the schema of an answer, and the other way round.
// So a time-out of one agent's functions leaves the others their answers in JSON.
func TestFunctionsAndAnswersAreRememberedApart(t *testing.T) {
	const limit = 300 * time.Millisecond
	const functions = `{"model":"gemini-3.5-flash","messages":[{"role":"user","content":"QUESTION"}],"tools":[{"type":"function","function":{"name":"put","parameters":{"type":"object","properties":{"day":{"$ref":"#/$defs/day"}},"$defs":{"day":{"type":"string"}}}}}]}`
	timeouts := &tenant.OrgConfig{Routing: &tenant.RoutingConfig{ModelTimeouts: map[string]string{"gemini-3.5-flash": limit.String()}}}
	for name, tooSlow := range map[string]func(http.ResponseWriter){
		"the provider says 504": func(w http.ResponseWriter) { w.WriteHeader(http.StatusGatewayTimeout) },
		"no answer in time":     func(http.ResponseWriter) { time.Sleep(2 * limit) },
	} {
		for _, first := range []string{"functions", "an answer"} {
			t.Run(name+", "+first, func(t *testing.T) {
				t.Parallel()
				var slow atomic.Bool
				bodies := make(chan string, 10)
				upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					raw, _ := io.ReadAll(r.Body)
					bodies <- string(raw)
					if slow.Load() {
						tooSlow(w)
						return
					}
					w.Header().Set("Content-Type", "application/json")
					_, _ = io.WriteString(w, geminiAnswer)
				}))
				t.Cleanup(upstream.Close)
				srv := gatewayTo(t, &schemaServer{Server: upstream}, "gemini-3.5-flash", timeouts)
				path, answer := citiesFor("Messages", "gemini-3.5-flash", "where?", false)
				ask := map[string]func(question string) string{
					"functions": func(question string) string {
						askBridge(srv, "/v1/chat/completions", strings.Replace(functions, "QUESTION", question, 1))
						return `"$ref"`
					},
					"an answer": func(question string) string {
						askBridge(srv, path, strings.Replace(answer, "where?", question, 1))
						return `"city"`
					},
				}
				slow.Store(true)
				ask[first]("slow")
				slow.Store(false)
				for len(bodies) > 0 {
					<-bodies
				}
				for what, send := range ask {
					want := send("and now")
					if sent := <-bodies; strings.Contains(sent, want) != (what != first) {
						t.Errorf("after a time-out of %s, %s went out as %s", first, what, sent)
					}
				}
			})
		}
	}
}

// Only what can be a refusal of a function asks once more without it. After anything else
// the attempt ends as before.
func TestAFailureThatIsNoRefusalAsksOnce(t *testing.T) {
	for status, want := range map[int]int{400: 2, 422: 2, 500: 2, 401: 1, 403: 1, 404: 1, 408: 1, 413: 1, 429: 1, 503: 1, 504: 1} {
		for _, stream := range []bool{false, true} {
			calls := 0
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
				calls++
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(status)
				_, _ = io.WriteString(w, `{"error":{"code":1,"message":"no","status":"X"}}`)
			}))
			t.Cleanup(upstream.Close)
			srv := gatewayTo(t, &schemaServer{Server: upstream}, "gemini-3.5-flash", nil)
			askBridge(srv, "/v1/chat/completions", fmt.Sprintf(`{"model":"gemini-3.5-flash","stream":%t,"messages":[{"role":"user","content":"hi"}],"tools":[{"type":"function","function":{"name":"put","parameters":{"type":"object","properties":{"day":{"const":"x"}}}}}]}`, stream))
			if calls != want {
				t.Errorf("%d, stream %t: %d calls, want %d", status, stream, calls, want)
			}
		}
	}
}

// Whole, streamed and out of the cache: a refused call costs nothing, the answer says what
// was left out, and what one address of Google refused is asked anew at another one. A
// function without a reference goes out as the client wrote it.
func TestAReferenceThatGeminiRefusesCostsNothing(t *testing.T) {
	const plain, answer = `{"type":"object","properties":{"day":{"type":"string"}}}`, `{"candidates":[{"content":{"role":"model","parts":[{"text":"ok"}]},"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":1000,"candidatesTokenCount":100,"totalTokenCount":1100}}`
	const reference = `{"type":"object","properties":{"day":{"$ref":"#/$defs/day"}},"$defs":{"day":{"type":"string","enum":["mon"]}}}`
	for _, stream := range []bool{false, true} {
		calls, refuse := []string(nil), true
		up := answering(t, func(w http.ResponseWriter, r *http.Request) {
			raw, _ := io.ReadAll(r.Body)
			calls = append(calls, string(raw))
			switch {
			case refuse && strings.Contains(string(raw), `"$ref"`):
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusBadRequest)
				_, _ = io.WriteString(w, `{"error":{"code":400,"message":"no references","status":"INVALID_ARGUMENT"}}`)
			case stream:
				w.Header().Set("Content-Type", "text/event-stream")
				_, _ = io.WriteString(w, "data: "+answer+"\n\n")
			default:
				w.Header().Set("Content-Type", "application/json")
				_, _ = io.WriteString(w, answer)
			}
		})
		srv, run := maxRunGateway(t, up, maxOptions{cost: true})
		srv.handlers.schemas.documented = func(providers.Provider) bool { return true } // as Google's own address
		for _, id := range []string{"gemini", "vertex"} {
			p, err := gemini.New(id, config.ProviderConfig{BaseURL: up.URL + "/" + id, APIKey: "dummy"})
			if err != nil {
				t.Fatal(err)
			}
			srv.handlers.registry.RegisterProvider(id, p, []string{map[string]string{"gemini": "gemini-3.5-flash", "vertex": "gemini-3.1-pro-preview"}[id]})
		}
		ask := func(run, model, schema string) string {
			t.Helper()
			w := maxCall(srv, "/v1/chat/completions", maxBody(model, "where?", `,"max_tokens":200,"tools":[{"type":"function","function":{"name":"put","parameters":`+schema+`}}]`, stream), "x-agentcc-run-id", run)
			if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), "ok") {
				t.Fatalf("stream %t: status %d: %s", stream, w.Code, w.Body)
			}
			return w.Header().Get("x-agentcc-translation-drops")
		}
		if named := ask("plain", "gemini-3.5-flash", plain); named != "" || len(calls) != 1 || !strings.Contains(calls[0], `"parametersJsonSchema":`+plain) {
			t.Fatalf("stream %t: without a reference named %q, sent %s", stream, named, calls)
		}
		calls = nil
		if named := ask("refused", "gemini-3.5-flash", reference); named != "tool_schema_unsupported" || len(calls) != 2 {
			t.Fatalf("stream %t: named %q after %d calls", stream, named, len(calls))
		}
		if one, two := run("plain").SpentMicros, run("refused").SpentMicros; one == 0 || one != two || run("refused").HeldMicros != 0 {
			t.Errorf("stream %t: %d micros for one call, %d for one beside a refused one, %d still held", stream, one, two, run("refused").HeldMicros)
		}
		calls = nil
		if ask("again", "gemini-3.5-flash", reference); len(calls) != 1 || strings.Contains(calls[0], `"$ref"`) {
			t.Errorf("stream %t: the refused form was sent again: %s", stream, calls)
		}
		calls, refuse = nil, false
		if named := ask("elsewhere", "gemini-3.1-pro-preview", reference); named != "" || len(calls) != 1 || !strings.Contains(calls[0], `"$ref"`) {
			t.Errorf("stream %t: another address of Google: named %q, sent %s", stream, named, calls)
		}
	}
}

// The answer out of the cache, which has whole ones only, names what is missing as the
// first one did.
func TestTheCacheKnowsWhatAFunctionLacks(t *testing.T) {
	calls := 0
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		calls++
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, geminiAnswer)
	}))
	t.Cleanup(upstream.Close)
	p, err := gemini.New("gemini", config.ProviderConfig{BaseURL: upstream.URL, APIKey: "test-key"})
	if err != nil {
		t.Fatal(err)
	}
	srv, _ := newCachedResponsesBridgeServer(t)
	srv.handlers.schemas.documented = func(providers.Provider) bool { return true }
	srv.registry.RegisterProvider(p.ID(), p, []string{"gemini-3.5-flash"})
	for _, tc := range []struct{ said, named string }{{`"$ref":"#/$defs/day"`, ""}, {`"$ref":"#/$defs/night"`, "tool_schema_unsupported"}} {
		calls = 0
		for range 2 {
			w := postCachedBridge(t, srv, "/v1/chat/completions", fmt.Sprintf(`{"model":"gemini-3.5-flash","messages":[{"role":"user","content":"where?"}],"tools":[{"type":"function","function":{"name":"put","parameters":{"type":"object","properties":{"day":{%s}},"$defs":{"day":{"type":"string"}}}}}]}`, tc.said))
			if got := w.Header().Get("x-agentcc-translation-drops"); w.Code != http.StatusOK || got != tc.named || !strings.Contains(w.Body.String(), "ok") {
				t.Errorf("%s: status %d, named %q, want %q: %s", tc.said, w.Code, got, tc.named, w.Body)
			}
		}
		if calls != 1 {
			t.Errorf("%s: %d calls for one question asked twice", tc.said, calls)
		}
	}
}
