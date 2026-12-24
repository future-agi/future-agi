package accountpool

import (
	"bytes"
	"encoding/json"
	"errors"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// captureDefaultLog sends the default logger to the returned buffer for one test.
func captureDefaultLog(t *testing.T) *bytes.Buffer {
	t.Helper()
	logs := &bytes.Buffer{}
	previous := slog.Default()
	slog.SetDefault(slog.New(slog.NewJSONHandler(logs, nil)))
	t.Cleanup(func() { slog.SetDefault(previous) })
	return logs
}

// poolErrorOf decodes the error body every account pool route answers with.
func poolErrorOf(t *testing.T, w *httptest.ResponseRecorder) (code, message string) {
	t.Helper()
	var body struct {
		Error struct {
			Code    string `json:"code"`
			Message string `json:"message"`
		} `json:"error"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &body); err != nil {
		t.Fatalf("decoding error body %q: %v", w.Body.String(), err)
	}
	return body.Error.Code, body.Error.Message
}

// TestUnwritableStoreAnswers503AndLogsTheCause: a gateway started without Redis
// and GATEWAY_POOL_STORE_PATH keeps its store in the working directory, which
// the image's user cannot write. "Connect via OAuth" was then a 500 "Internal
// account pool error" and nothing was logged.
func TestUnwritableStoreAnswers503AndLogsTheCause(t *testing.T) {
	vault, err := NewVault("test-master-key-unwritable-store-32bytes")
	if err != nil {
		t.Fatalf("NewVault: %v", err)
	}
	// A file where the store's directory should be fails for every user, root too.
	blocked := filepath.Join(t.TempDir(), "pools")
	store, err := NewFileStore(filepath.Join(blocked, "account-pools.json"))
	if err != nil {
		t.Fatalf("NewFileStore: %v", err)
	}
	if err := os.WriteFile(blocked, nil, 0o600); err != nil {
		t.Fatalf("blocking the store directory: %v", err)
	}
	mgr, err := NewManager(vault, store, nil, nil)
	if err != nil {
		t.Fatalf("NewManager: %v", err)
	}
	h := NewHTTPHandler(mgr, func(_ *http.Request) (Caller, error) {
		return Caller{WorkspaceID: "ws-1", UserID: "u-1", IsAdmin: true}, nil
	})

	cases := []struct {
		name     string
		handler  http.HandlerFunc
		body     string
		status   int
		code     string
		wantsLog bool
	}{
		{
			name:     "sign-in with the built-in app",
			handler:  h.StartOAuth,
			body:     `{"provider":"anthropic-oauth","scope":"personal","client_secret":"cs-not-in-the-log"}`,
			status:   http.StatusServiceUnavailable,
			code:     "pool_store_unavailable",
			wantsLog: true,
		},
		{
			name:     "saving an OAuth app",
			handler:  h.SaveOAuthClientConfig,
			body:     `{"provider":"google-oauth","client_id":"app-1","client_secret":"cs-not-in-the-log"}`,
			status:   http.StatusServiceUnavailable,
			code:     "pool_store_unavailable",
			wantsLog: true,
		},
		{
			name:    "a provider whose OAuth app is not set up",
			handler: h.StartOAuth,
			body:    `{"provider":"google-oauth","scope":"personal"}`,
			status:  http.StatusBadRequest,
			code:    "oauth_client_not_configured",
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			logs := captureDefaultLog(t)
			w := httptest.NewRecorder()
			tc.handler(w, httptest.NewRequest(http.MethodPost, "/", strings.NewReader(tc.body)))

			code, message := poolErrorOf(t, w)
			if w.Code != tc.status || code != tc.code {
				t.Fatalf("got %d %q, want %d %q; body=%s", w.Code, code, tc.status, tc.code, w.Body.String())
			}
			if strings.Contains(w.Body.String(), blocked) {
				t.Errorf("the answer names a path of the gateway's host: %s", w.Body.String())
			}
			if tc.wantsLog && !strings.Contains(message, "GATEWAY_POOL_STORE_PATH") {
				t.Errorf("the answer does not name what is missing: %q", message)
			}
			if got := strings.Contains(logs.String(), "not a directory"); got != tc.wantsLog {
				t.Errorf("cause logged = %v, want %v; log=%q", got, tc.wantsLog, logs.String())
			}
			if strings.Contains(logs.String(), "cs-not-in-the-log") {
				t.Errorf("the log holds the client secret: %s", logs.String())
			}
		})
	}
	if pending := mgr.OAuth().PendingCount(); pending != 0 {
		t.Errorf("a sign-in that could not be saved stays pending: %d", pending)
	}
}

// TestUnexpectedPoolErrorIsLoggedWithoutCredentials: the 500 fallback keeps the
// cause from the caller, so the log has to have it.
func TestUnexpectedPoolErrorIsLoggedWithoutCredentials(t *testing.T) {
	logs := captureDefaultLog(t)
	w := httptest.NewRecorder()

	writeMappedError(w, errors.New(`Get "https://models.example.com/v1/models?key=not-for-the-log": connection refused`))

	if code, message := poolErrorOf(t, w); w.Code != http.StatusInternalServerError || code != "internal_error" || message != "Internal account pool error" {
		t.Fatalf("unexpected answer %d: %s", w.Code, w.Body.String())
	}
	if !strings.Contains(logs.String(), "connection refused") {
		t.Errorf("the cause is not logged: %q", logs.String())
	}
	if strings.Contains(logs.String(), "not-for-the-log") {
		t.Errorf("the log holds a credential: %s", logs.String())
	}
}
