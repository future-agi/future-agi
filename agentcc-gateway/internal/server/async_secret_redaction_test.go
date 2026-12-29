package server

import (
	"bytes"
	"encoding/json"
	"errors"
	"log/slog"
	"net/http"
	"os"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/batch/batchtest"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

type lockedAsyncLogBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (b *lockedAsyncLogBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.Write(p)
}

func (b *lockedAsyncLogBuffer) String() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.String()
}

func waitAsyncLogContains(t *testing.T, buf *lockedAsyncLogBuffer, substr string) string {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for {
		logs := buf.String()
		if strings.Contains(logs, substr) {
			return logs
		}
		if time.Now().After(deadline) {
			t.Fatalf("async worker log missing %q within timeout: %q", substr, logs)
		}
		time.Sleep(5 * time.Millisecond)
	}
}

func captureServerDebugLog(t *testing.T) *lockedAsyncLogBuffer {
	t.Helper()
	var buf lockedAsyncLogBuffer
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&buf, &slog.HandlerOptions{
		Level: slog.LevelDebug,
	})))
	t.Cleanup(func() { slog.SetDefault(prev) })
	return &buf
}

func runAsyncOrgSecretRedactionFlow(t *testing.T, redisClient *redisstate.Client, prefix, orgSecret string, provErr error, wantDiag string) {
	t.Helper()
	const orgID = "org-async-secret"

	buf := captureServerDebugLog(t)

	cfg := config.DefaultConfig()
	cfg.Redis.Prefix = prefix
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{
			Name:     "ops",
			Key:      asyncRedactKey,
			Owner:    "ops",
			KeyType:  "internal",
			Metadata: map[string]string{"org_id": orgID},
		},
	}

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("NewRegistry: %v", err)
	}
	registry.RegisterProvider("redact-fixture", unreachableProvider{id: "redact-fixture", err: provErr}, []string{asyncRedactModel})

	orgs := tenant.NewStore()
	orgs.Set(orgID, &tenant.OrgConfig{
		Providers: map[string]*tenant.ProviderConfig{
			"custom": {Enabled: true, APIKey: orgSecret},
		},
	})

	keyStore := auth.NewKeyStore(cfg.Auth)
	var srv *Server
	if redisClient != nil {
		srv = New(cfg, "", registry, pipeline.NewEngine(authplugin.New(keyStore, true)), keyStore, nil, nil, nil, testModelDBPtr(), orgs, nil, redisClient)
	} else {
		srv = New(cfg, "", registry, pipeline.NewEngine(authplugin.New(keyStore, true)), keyStore, nil, nil, nil, testModelDBPtr(), orgs, nil)
	}
	releaseTestServer(t, srv)
	srv.ready.Store(true)

	w := objCall(t, srv, http.MethodPost, "/v1/chat/completions", asyncRedactKey, chatBody(asyncRedactModel),
		map[string]string{"x-agentcc-async": "true"})
	if w.Code != http.StatusAccepted {
		t.Fatalf("POST /v1/chat/completions status = %d, want 202; body = %s", w.Code, w.Body.String())
	}
	var accepted struct {
		JobID string `json:"job_id"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &accepted); err != nil || accepted.JobID == "" {
		t.Fatalf("decode accepted response: %v body=%s", err, w.Body.String())
	}

	if done := waitAsyncJob(t, srv, asyncRedactKey, accepted.JobID); done["status"] != "failed" {
		t.Fatalf("job %s status = %v, want failed; payload=%v", accepted.JobID, done["status"], done)
	}

	res := objCall(t, srv, http.MethodGet, "/v1/async/"+accepted.JobID, asyncRedactKey, "", nil)
	if res.Code != http.StatusOK {
		t.Fatalf("GET /v1/async/%s status = %d; body=%s", accepted.JobID, res.Code, res.Body.String())
	}
	body := res.Body.String()
	if strings.Contains(body, orgSecret) {
		t.Fatalf("GET /v1/async/%s leaked request-scoped org secret: %s", accepted.JobID, body)
	}
	var payload struct {
		Error *struct {
			Message string `json:"message"`
		} `json:"error"`
	}
	if err := json.Unmarshal(res.Body.Bytes(), &payload); err != nil || payload.Error == nil {
		t.Fatalf("decode failed job error: %v body=%s", err, body)
	}
	if !strings.Contains(payload.Error.Message, wantDiag) {
		t.Errorf("stored job error lost diagnosis %q: %q", wantDiag, payload.Error.Message)
	}

	logs := waitAsyncLogContains(t, buf, "async job failed")
	if strings.Contains(logs, orgSecret) {
		t.Fatalf("async worker log leaked request-scoped org secret: %q", logs)
	}
	if _, isAPI := provErr.(*models.APIError); !isAPI && !strings.Contains(logs, wantDiag) {
		t.Errorf("async worker failure log lost diagnosis %q: %q", wantDiag, logs)
	}
}

func TestAsyncInMemoryExecutorRedactsOrgSecret(t *testing.T) {
	orgSecret := "org-async-inmem-unshaped-" + strings.Repeat("m", 16)
	t.Run("plain error", func(t *testing.T) {
		runAsyncOrgSecretRedactionFlow(t, nil, "", orgSecret,
			errors.New("upstream rejected credential "+orgSecret), "upstream rejected credential")
	})
	t.Run("api error", func(t *testing.T) {
		runAsyncOrgSecretRedactionFlow(t, nil, "", orgSecret,
			&models.APIError{
				Status:  http.StatusUnauthorized,
				Type:    models.ErrTypeAuthentication,
				Code:    "invalid_api_key",
				Message: "invalid org credential: " + orgSecret,
			}, "invalid org credential")
	})
}

func TestAsyncSharedRedisExecutorRedactsOrgSecret(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR not set")
	}
	orgSecret := "org-async-redis-unshaped-" + strings.Repeat("r", 16)
	t.Run("plain error", func(t *testing.T) {
		client, prefix := batchtest.RedisNamespace(t, addr)
		runAsyncOrgSecretRedactionFlow(t, client, prefix, orgSecret,
			errors.New("upstream rejected shared credential "+orgSecret), "upstream rejected shared credential")
	})
	t.Run("api error", func(t *testing.T) {
		client, prefix := batchtest.RedisNamespace(t, addr)
		runAsyncOrgSecretRedactionFlow(t, client, prefix, orgSecret,
			&models.APIError{
				Status:  http.StatusUnauthorized,
				Type:    models.ErrTypeAuthentication,
				Code:    "invalid_api_key",
				Message: "invalid shared credential: " + orgSecret,
			}, "invalid shared credential")
	})
}
