package a2a

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

type a2aProviderLogBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (b *a2aProviderLogBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.Write(p)
}

func (b *a2aProviderLogBuffer) String() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.String()
}

// TestProviderAndServerHideUpstreamErrorTextAndRedactLogs exercises upstream
// A2A HTTP, JSON-RPC, and failed-task errors through both Provider.ChatCompletion
// and Server.HandleMessage (WithPipeline), verifying callers get fixed error
// text without upstream markers while operator logs use class/status and full
// RedactSecrets.
func TestProviderAndServerHideUpstreamErrorTextAndRedactLogs(t *testing.T) {
	const (
		marker       = "a2a-upstream-marker-7741"
		shapedSecret = "sk-proj-ZxYwVu9876543210ZxYwVu9876543210"
		bearerSecret = "a2a-upstream-bearer-secret-6612"
	)

	cases := []struct {
		name         string
		status       int
		body         string
		wantClass    string
		wantLogExtra string
	}{
		{
			name:         "http 500 body",
			status:       http.StatusInternalServerError,
			body:         fmt.Sprintf("internal trace %s key=%s Authorization: Bearer %s", marker, shapedSecret, bearerSecret),
			wantClass:    "error_class=http_status",
			wantLogExtra: "status=500",
		},
		{
			name:         "json-rpc error",
			status:       http.StatusOK,
			body:         fmt.Sprintf(`{"jsonrpc":"2.0","id":1,"error":{"code":-32603,"message":"rpc detail %s key=%s Authorization: Bearer %s"}}`, marker, shapedSecret, bearerSecret),
			wantClass:    "error_class=rpc_error",
			wantLogExtra: "rpc_code=-32603",
		},
		{
			name:         "failed task status",
			status:       http.StatusOK,
			body:         fmt.Sprintf(`{"jsonrpc":"2.0","id":1,"result":{"id":"remote-task-1","status":{"state":"failed","message":[{"type":"text","text":"task detail %s key=%s Authorization: Bearer %s"}]}}}`, marker, shapedSecret, bearerSecret),
			wantClass:    "error_class=task_failed",
			wantLogExtra: "task_id=remote-task-1",
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(tc.status)
				_, _ = fmt.Fprint(w, tc.body)
			}))
			defer upstream.Close()

			logs := &a2aProviderLogBuffer{}
			prev := slog.Default()
			slog.SetDefault(slog.New(slog.NewTextHandler(logs, &slog.HandlerOptions{Level: slog.LevelDebug})))
			t.Cleanup(func() { slog.SetDefault(prev) })

			a2aReg := NewRegistry(map[string]AgentConfig{
				"remote": {URL: upstream.URL},
			})
			a2aProvider := NewProvider(a2aReg)

			// 1. Direct Provider.ChatCompletion call (used by streaming/async/non-stream routes).
			contentJSON, _ := json.Marshal("hello remote")
			_, err := a2aProvider.ChatCompletion(context.Background(), &models.ChatCompletionRequest{
				Model:    "a2a/remote",
				Messages: []models.Message{{Role: "user", Content: contentJSON}},
			})
			if err == nil {
				t.Fatal("ChatCompletion succeeded against failing upstream agent")
			}
			if !strings.Contains(err.Error(), upstreamFailureDetail) {
				t.Errorf("ChatCompletion error = %q, want fixed detail %q", err.Error(), upstreamFailureDetail)
			}
			if strings.Contains(err.Error(), marker) || strings.Contains(err.Error(), shapedSecret) || strings.Contains(err.Error(), bearerSecret) {
				t.Errorf("ChatCompletion error leaked upstream detail or secret: %q", err.Error())
			}

			// 2. Real A2A JSON-RPC HTTP server (POST /a2a message/send + tasks/get via pipeline).
			provReg, regErr := providers.NewRegistry(config.DefaultConfig())
			if regErr != nil {
				t.Fatalf("providers.NewRegistry: %v", regErr)
			}
			provReg.RegisterProvider("a2a", a2aProvider, []string{"a2a/remote"})
			srv := NewServer(CardConfig{Name: "gw"}, a2aReg, WithPipeline(pipeline.NewEngine(), provReg))
			defer srv.Close()

			sendBody := `{"jsonrpc":"2.0","id":1,"method":"message/send","params":{"message":{"role":"user","parts":[{"type":"text","text":"hi"}]},"metadata":{"model":"a2a/remote"}}}`
			rec := httptest.NewRecorder()
			srv.HandleMessage(rec, httptest.NewRequest(http.MethodPost, "/a2a", strings.NewReader(sendBody)))
			respBody := rec.Body.String()
			if !strings.Contains(respBody, upstreamFailureDetail) {
				t.Errorf("POST /a2a body = %s, want fixed detail %q", respBody, upstreamFailureDetail)
			}
			if strings.Contains(respBody, marker) || strings.Contains(respBody, shapedSecret) || strings.Contains(respBody, bearerSecret) {
				t.Errorf("POST /a2a response leaked upstream detail or secret: %s", respBody)
			}

			var rpcResp mcp.Message
			if err := json.Unmarshal(rec.Body.Bytes(), &rpcResp); err != nil {
				t.Fatalf("decode /a2a response: %v", err)
			}
			var task Task
			if err := json.Unmarshal(rpcResp.Result, &task); err != nil {
				t.Fatalf("decode /a2a task: %v", err)
			}
			if task.Status.State != TaskStatusFailed {
				t.Fatalf("task state = %q, want %q", task.Status.State, TaskStatusFailed)
			}

			// Verify stored task returned by tasks/get also omits upstream marker/secrets.
			getBody := fmt.Sprintf(`{"jsonrpc":"2.0","id":2,"method":"tasks/get","params":{"id":%q}}`, task.ID)
			getRec := httptest.NewRecorder()
			srv.HandleMessage(getRec, httptest.NewRequest(http.MethodPost, "/a2a", strings.NewReader(getBody)))
			if strings.Contains(getRec.Body.String(), marker) || strings.Contains(getRec.Body.String(), shapedSecret) {
				t.Errorf("tasks/get leaked upstream detail or secret: %s", getRec.Body.String())
			}

			// 3. Operator log assertions: class/status logged, full RedactSecrets applied,
			// and whole HTTP error bodies never logged.
			logOut := logs.String()
			if !strings.Contains(logOut, tc.wantClass) || !strings.Contains(logOut, tc.wantLogExtra) {
				t.Errorf("operator log missing %q / %q:\n%s", tc.wantClass, tc.wantLogExtra, logOut)
			}
			if strings.Contains(logOut, shapedSecret) || strings.Contains(logOut, bearerSecret) {
				t.Errorf("operator log leaked secret:\n%s", logOut)
			}
			if tc.status != http.StatusOK && strings.Contains(logOut, marker) {
				t.Errorf("operator log dumped whole HTTP error body:\n%s", logOut)
			}
			if tc.status == http.StatusOK && !strings.Contains(logOut, "REDACTED") {
				t.Errorf("operator log missing REDACTED replacement:\n%s", logOut)
			}
		})
	}
}
