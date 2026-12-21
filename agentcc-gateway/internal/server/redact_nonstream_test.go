package server

// A non-stream answer carries the upstream's failure as a field of the object
// it returns: a stored or non-stream response's error.message (POST and GET
// /v1/responses), an Assistants run's or run step's last_error.message, and a
// vector store file's last_error.message. A URL credential in that text must
// not reach the client, also for a response that was stored before the
// gateway redacted it: the redaction happens when the body is served. Every
// other byte (status, object type, ids, the error's code, the diagnostic
// text) stays as the upstream sent it, and an answer without a credential is
// relayed byte for byte.

import (
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const (
	rnsPrefix = "upstream rejected the call to "
	rnsSuffix = ": permission denied"
	// rnsControl is an error text with a URL but no credential.
	rnsControl = "upstream overloaded, retry later (https://provider.invalid/v1/messages)"
)

// rnsCase is one error text the upstream reports.
type rnsCase struct {
	name    string
	message string
	secret  bool
}

// rnsCases are the synthetic credential forms (reAsstCases) and a control.
func rnsCases() []rnsCase {
	var cases []rnsCase
	for _, c := range reAsstCases {
		cases = append(cases, rnsCase{c.name, rnsPrefix + c.url + rnsSuffix, true})
	}
	return append(cases, rnsCase{"control", rnsControl, false})
}

// rnsWant is what the client must get for body, an upstream answer that
// carries message: body with only message's credentials removed, by the one
// URL rule set (models.RedactCredentials). Without a credential, body itself.
func rnsWant(body, message string) string {
	return strings.ReplaceAll(body, reRespJSONString(message), reRespJSONString(models.RedactCredentials(message)))
}

// rnsCheck checks a client-facing answer: status 200, no credential, and every
// byte but the redacted credential as the upstream sent it.
func rnsCheck(t *testing.T, what string, w *httptest.ResponseRecorder, upstream string, tc rnsCase) {
	t.Helper()
	got := w.Body.String()
	if w.Code != http.StatusOK {
		t.Fatalf("%s: status %d, want 200: %s", what, w.Code, got)
	}
	if strings.Contains(got, "SYNTH") {
		t.Errorf("%s: the upstream's credential reached the client:\n%s", what, got)
	}
	want := rnsWant(upstream, tc.message)
	if !tc.secret && want != upstream {
		t.Fatalf("control %q is redacted by the rule set itself", tc.message)
	}
	if got != want {
		t.Errorf("%s: answer changed beyond the credential:\n got: %s\nwant: %s", what, got, want)
	}
	if tc.secret {
		for _, keep := range []string{"upstream rejected the call to", "permission denied", "provider.invalid"} {
			if !strings.Contains(got, keep) {
				t.Errorf("%s: lost %q, which is diagnostic, not secret:\n%s", what, keep, got)
			}
		}
	}
}

// rnsFailedResponse is a Responses API object that failed with message.
func rnsFailedResponse(id, message string) string {
	return `{"id":"` + id + `","object":"response","created_at":1700000000,"status":"failed","model":"gpt-4o","error":{"code":"server_error","message":` +
		reRespJSONString(message) + `},"incomplete_details":null,"output":[],"usage":{"input_tokens":1,"output_tokens":0,"total_tokens":1}}`
}

// rnsResponsesGateway is the whole gateway (newStoredObjectsServer) in front
// of a Responses upstream that answers each create with what script holds.
func rnsResponsesGateway(t *testing.T, script *atomic.Pointer[string]) *Server {
	t.Helper()
	mock := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		w.Header().Set("Content-Type", "application/json")
		if r.Method == http.MethodPost && r.URL.Path == "/v1/responses" {
			if s := script.Load(); s != nil {
				io.WriteString(w, *s)
				return
			}
		}
		io.WriteString(w, `{"object":"list","data":[]}`)
	}))
	t.Cleanup(mock.Close)

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{Name: "org-a", Key: objKeyA, Owner: "a", KeyType: "byok", Metadata: map[string]string{"org_id": objOrgA}},
	}
	off := false
	cfg.Providers["openai"] = config.ProviderConfig{
		BaseURL: mock.URL, APIKey: "platform-openai-key", APIFormat: "openai",
		Models: []string{"gpt-4o"}, AutoDiscover: &off,
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	tenants := tenant.NewStore()
	tenants.Set(objOrgA, &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{
		"openai": {Enabled: true, APIKey: "org-openai-key", Models: []string{"gpt-4o"}},
	}})
	srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), tenants, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)
	return srv
}

func TestRedactNonstreamResponsesFailedObject(t *testing.T) {
	var script atomic.Pointer[string]
	srv := rnsResponsesGateway(t, &script)

	for i, tc := range rnsCases() {
		t.Run("created_then_read/"+tc.name, func(t *testing.T) {
			id := fmt.Sprintf("resp_rns_new_%d", i)
			upstream := rnsFailedResponse(id, tc.message)
			script.Store(&upstream)

			created := objCall(t, srv, http.MethodPost, "/v1/responses", objKeyA, `{"model":"gpt-4o","input":"hi"}`, nil)
			rnsCheck(t, "POST /v1/responses", created, upstream, tc)

			read := objCall(t, srv, http.MethodGet, "/v1/responses/"+id, objKeyA, "", nil)
			rnsCheck(t, "GET /v1/responses/"+id, read, upstream, tc)
		})
	}

	// A row stored before the fix holds the upstream's text as it was, raw
	// credential included; reading it must not return the credential.
	for i, tc := range rnsCases() {
		t.Run("stored_before_the_fix/"+tc.name, func(t *testing.T) {
			id := fmt.Sprintf("resp_rns_old_%d", i)
			stored := rnsFailedResponse(id, tc.message)
			if !srv.handlers.responsesStore.Put(id, objOrgA, []byte(stored)) {
				t.Fatalf("seeding the stored response %s failed", id)
			}
			read := objCall(t, srv, http.MethodGet, "/v1/responses/"+id, objKeyA, "", nil)
			rnsCheck(t, "GET /v1/responses/"+id, read, stored, tc)
		})
	}
}

const (
	rnsAsstOrg = "org-rns-asst"
	rnsAsstKey = "sk-rns-asst"
)

// rnsAssistantsGateway is the whole gateway in front of an OpenAI upstream
// whose Assistants and vector store answers are what answer returns.
func rnsAssistantsGateway(t *testing.T, answer func(r *http.Request) string) *Server {
	t.Helper()
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		w.Header().Set("Content-Type", "application/json")
		io.WriteString(w, answer(r))
	}))
	t.Cleanup(up.Close)
	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{
		Name: "rns-asst", Key: rnsAsstKey, Owner: "t", KeyType: "byok",
		Metadata: map[string]string{"org_id": rnsAsstOrg},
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
	tenants.Set(rnsAsstOrg, &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{
		"openai": {APIKey: "org-key", Enabled: true, Models: []string{"gpt-4o"}},
	}})
	ks := auth.NewKeyStore(cfg.Auth)
	engine := pipeline.NewEngine(authplugin.New(ks, true))
	srv := New(cfg, "", registry, engine, ks, nil, nil, nil, testModelDBPtr(), tenants, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)
	return srv
}

// rnsFailedRun is a run that failed with message.
func rnsFailedRun(message string) string {
	return `{"id":"run_rns","object":"thread.run","created_at":1700000000,"thread_id":"thread_rns","assistant_id":"asst_rns","status":"failed","model":"gpt-4o","last_error":{"code":"server_error","message":` +
		reRespJSONString(message) + `},"usage":null}`
}

// rnsFailedStep is a run step that failed with message.
func rnsFailedStep(message string) string {
	return `{"id":"step_rns","object":"thread.run.step","created_at":1700000000,"run_id":"run_rns","thread_id":"thread_rns","assistant_id":"asst_rns","type":"message_creation","status":"failed","last_error":{"code":"server_error","message":` +
		reRespJSONString(message) + `},"usage":null}`
}

// rnsList is an OpenAI list of one object.
func rnsList(object string) string {
	return `{"object":"list","data":[` + object + `],"first_id":"x","last_id":"x","has_more":false}`
}

// rnsAsstAnswer is the upstream's answer to an Assistants call, by path.
func rnsAsstAnswer(message string) func(r *http.Request) string {
	return func(r *http.Request) string {
		p := r.URL.Path
		switch {
		case strings.Contains(p, "/assistants/"):
			return `{"id":"asst_rns","object":"assistant","created_at":1700000000,"model":"gpt-4o","tools":[]}`
		case strings.HasSuffix(p, "/steps"):
			return rnsList(rnsFailedStep(message))
		case strings.Contains(p, "/steps/"):
			return rnsFailedStep(message)
		case strings.HasSuffix(p, "/runs") && r.Method == http.MethodGet:
			return rnsList(rnsFailedRun(message))
		default:
			return rnsFailedRun(message)
		}
	}
}

func TestRedactNonstreamAssistantsRunLastError(t *testing.T) {
	calls := []struct {
		name, method, path, body string
		answer                   func(message string) string
	}{
		{"create_run", http.MethodPost, "/v1/threads/thread_rns/runs", `{"assistant_id":"asst_rns"}`, rnsFailedRun},
		{"create_thread_and_run", http.MethodPost, "/v1/threads/runs", `{"assistant_id":"asst_rns"}`, rnsFailedRun},
		{"get_run", http.MethodGet, "/v1/threads/thread_rns/runs/run_rns", "", rnsFailedRun},
		{"list_runs", http.MethodGet, "/v1/threads/thread_rns/runs", "", func(m string) string { return rnsList(rnsFailedRun(m)) }},
		{"cancel_run", http.MethodPost, "/v1/threads/thread_rns/runs/run_rns/cancel", "", rnsFailedRun},
		{"submit_tool_outputs", http.MethodPost, "/v1/threads/thread_rns/runs/run_rns/submit_tool_outputs", `{"tool_outputs":[]}`, rnsFailedRun},
		{"get_run_step", http.MethodGet, "/v1/threads/thread_rns/runs/run_rns/steps/step_rns", "", rnsFailedStep},
		{"list_run_steps", http.MethodGet, "/v1/threads/thread_rns/runs/run_rns/steps", "", func(m string) string { return rnsList(rnsFailedStep(m)) }},
	}
	for _, call := range calls {
		t.Run(call.name, func(t *testing.T) {
			for _, tc := range rnsCases() {
				t.Run(tc.name, func(t *testing.T) {
					srv := rnsAssistantsGateway(t, rnsAsstAnswer(tc.message))
					w := objCall(t, srv, call.method, call.path, rnsAsstKey, call.body, nil)
					rnsCheck(t, call.method+" "+call.path, w, call.answer(tc.message), tc)
				})
			}
		})
	}
}

// rnsFailedVectorStoreFile is a vector store file whose ingestion failed with
// message.
func rnsFailedVectorStoreFile(message string) string {
	return `{"id":"file_rns","object":"vector_store.file","usage_bytes":0,"created_at":1700000000,"vector_store_id":"vs_rns","status":"failed","last_error":{"code":"server_error","message":` +
		reRespJSONString(message) + `},"chunking_strategy":{"type":"static","static":{"max_chunk_size_tokens":800,"chunk_overlap_tokens":400}}}`
}

func TestRedactNonstreamVectorStoreFileLastError(t *testing.T) {
	calls := []struct {
		name, method, path, body string
		answer                   func(message string) string
	}{
		{"create_file", http.MethodPost, "/v1/vector_stores/vs_rns/files", `{"file_id":"file_rns"}`, rnsFailedVectorStoreFile},
		{"list_files", http.MethodGet, "/v1/vector_stores/vs_rns/files", "", func(m string) string { return rnsList(rnsFailedVectorStoreFile(m)) }},
	}
	for _, call := range calls {
		t.Run(call.name, func(t *testing.T) {
			for _, tc := range rnsCases() {
				t.Run(tc.name, func(t *testing.T) {
					upstream := call.answer(tc.message)
					srv := rnsAssistantsGateway(t, func(*http.Request) string { return upstream })
					w := objCall(t, srv, call.method, call.path, rnsAsstKey, call.body, nil)
					rnsCheck(t, call.method+" "+call.path, w, upstream, tc)
				})
			}
		})
	}
}
