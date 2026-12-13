package server

import (
	"encoding/json"
	"errors"
	"net/http"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

const (
	asyncRedactKey   = "sk-agentcc-async-redact-ops" // an internal key, which may queue async jobs
	asyncRedactModel = "async-redact-model"
	asyncRedactHost  = "provider.invalid"
)

// asyncRedactForms are transport failures whose URL carries a synthetic
// credential, one per URL shape a credential can take.
var asyncRedactForms = []struct {
	name, secret, text string
}{
	{"query key", "SYNTHQK0001", `Post "https://provider.invalid/v1/chat?alt=sse&key=SYNTHQK0001": dial tcp 10.0.0.1:443: connect: connection refused`},
	{"query access_token", "SYNTHAT0002", `Post "https://provider.invalid/v1/chat?access_token=SYNTHAT0002": dial tcp 10.0.0.1:443: connect: connection refused`},
	{"userinfo user and password", "SYNTHPW0003", `Post "https://svc-acct:SYNTHPW0003@provider.invalid/v1/chat": dial tcp 10.0.0.1:443: connect: connection refused`},
	{"userinfo token only", "SYNTHUT0004", `Post "https://SYNTHUT0004@provider.invalid/v1/chat": dial tcp 10.0.0.1:443: connect: connection refused`},
	{"query with bad escape", "SYNTHBE0005", `Post "https://provider.invalid/v1/chat?q=SYNTHBE0005%zz": dial tcp 10.0.0.1:443: connect: connection refused`},
}

// asyncRedactControls carry no credential and must come out unchanged.
var asyncRedactControls = []struct{ name, text string }{
	{"provider rate limit text", "provider error (HTTP 429): rate limit reached, retry in 30s"},
	{"url without credentials", `Post "https://provider.invalid/v1/chat": EOF`},
}

// newAsyncRedactServer is the whole gateway, with key auth, whose only chat
// model is served by a provider that fails every call with err.
func newAsyncRedactServer(t *testing.T, err error) *Server {
	t.Helper()
	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{Name: "ops", Key: asyncRedactKey, Owner: "ops", KeyType: "internal"}}
	registry, regErr := providers.NewRegistry(cfg)
	if regErr != nil {
		t.Fatalf("creating registry: %v", regErr)
	}
	registry.RegisterProvider("redact-fixture", unreachableProvider{id: "redact-fixture", err: err}, []string{asyncRedactModel})
	keyStore := auth.NewKeyStore(cfg.Auth)
	srv := New(cfg, "", registry, pipeline.NewEngine(authplugin.New(keyStore, true)), keyStore, nil, nil, nil, testModelDBPtr(), nil, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)
	return srv
}

// asyncFailedJobBody queues an async chat completion on a server whose
// provider fails with err, waits for the job to fail, and returns the body
// GET /v1/async/{job_id} answers and the error message in it.
func asyncFailedJobBody(t *testing.T, err error) (string, string) {
	t.Helper()
	srv := newAsyncRedactServer(t, err)
	w := objCall(t, srv, "POST", "/v1/chat/completions", asyncRedactKey, chatBody(asyncRedactModel),
		map[string]string{"x-agentcc-async": "true"})
	if w.Code != http.StatusAccepted {
		t.Fatalf("async request: status %d, want 202; body %s", w.Code, w.Body.String())
	}
	var accepted struct {
		JobID string `json:"job_id"`
	}
	if jErr := json.Unmarshal(w.Body.Bytes(), &accepted); jErr != nil || accepted.JobID == "" {
		t.Fatalf("no job id: %v; body %s", jErr, w.Body.String())
	}
	if done := waitAsyncJob(t, srv, asyncRedactKey, accepted.JobID); done["status"] != "failed" {
		t.Fatalf("job status %v, want failed; job %v", done["status"], done)
	}
	w = objCall(t, srv, "GET", "/v1/async/"+accepted.JobID, asyncRedactKey, "", nil)
	if w.Code != http.StatusOK {
		t.Fatalf("GET /v1/async/%s: status %d body %s", accepted.JobID, w.Code, w.Body.String())
	}
	var job struct {
		Error *struct {
			Message string `json:"Message"`
		} `json:"error"`
	}
	if jErr := json.Unmarshal(w.Body.Bytes(), &job); jErr != nil || job.Error == nil {
		t.Fatalf("job body has no error: %v; body %s", jErr, w.Body.String())
	}
	return w.Body.String(), job.Error.Message
}

func expectAsyncBodyRedacted(t *testing.T, body, message, secret string) {
	t.Helper()
	if strings.Contains(body, secret) {
		t.Errorf("GET /v1/async body holds the credential %q: %s", secret, body)
	}
	if !strings.Contains(message, asyncRedactHost) {
		t.Errorf("job error message lost the host %q: %s", asyncRedactHost, message)
	}
}

// GET /v1/async/{job_id} encodes the stored job's *models.APIError as-is,
// not through models.WriteError. A provider that fails with a plain transport
// error becomes the worker's models.ErrInternal, whose constructor redacts;
// this pins that the URL credential in that error never reaches the body.
func TestAsyncJobResult_PlainProviderErrorHoldsNoURLCredential(t *testing.T) {
	for _, tc := range asyncRedactForms {
		t.Run(tc.name, func(t *testing.T) {
			body, message := asyncFailedJobBody(t, errors.New(tc.text))
			expectAsyncBodyRedacted(t, body, message, tc.secret)
		})
	}
	for _, tc := range asyncRedactControls {
		t.Run("control "+tc.name, func(t *testing.T) {
			_, message := asyncFailedJobBody(t, errors.New(tc.text))
			if message != tc.text {
				t.Errorf("job error message %q, want it unchanged: %q", message, tc.text)
			}
		})
	}
}

// A provider that fails with an *models.APIError built as a struct literal
// (as adapters build one from a parsed provider body) never passes through
// newAPIError's redaction. The worker stores it as-is and GET
// /v1/async/{job_id} encodes it as-is, so a credential-bearing URL in its
// Message reaches the client.
func TestAsyncJobResult_APIProviderErrorHoldsNoURLCredential(t *testing.T) {
	literal := func(text string) error {
		return &models.APIError{
			Status:  http.StatusBadGateway,
			Type:    models.ErrTypeUpstream,
			Code:    "provider_502",
			Message: text,
		}
	}
	for _, tc := range asyncRedactForms {
		t.Run(tc.name, func(t *testing.T) {
			body, message := asyncFailedJobBody(t, literal(tc.text))
			expectAsyncBodyRedacted(t, body, message, tc.secret)
		})
	}
	for _, tc := range asyncRedactControls {
		t.Run("control "+tc.name, func(t *testing.T) {
			_, message := asyncFailedJobBody(t, literal(tc.text))
			if message != tc.text {
				t.Errorf("job error message %q, want it unchanged: %q", message, tc.text)
			}
		})
	}
}
