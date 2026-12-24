package server

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/accountpool"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

// poolProbe is one gateway with one Claude account and a mock provider that
// answers every test run with answer.
type poolProbe struct {
	srv       *Server
	key       string
	accountID string
	logs      *bytes.Buffer
	answer    func(w http.ResponseWriter)
	request   string // the last request: line, sorted headers, body
}

type poolProbeAnswer struct {
	Error struct {
		Code    string `json:"code"`
		Message string `json:"message"`
	} `json:"error"`
	UpstreamStatus    int    `json:"upstream_status"`
	ProviderErrorType string `json:"provider_error_type"`
	RetryAfterSeconds int    `json:"retry_after_seconds"`
	raw               string
}

func newPoolProbe(t *testing.T, answer func(w http.ResponseWriter)) *poolProbe {
	t.Helper()
	p := &poolProbe{srv: newKeyAuthRouteServer(t), logs: &bytes.Buffer{}, answer: answer}

	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		// The body length differs with the length of the model name.
		r.Header.Del("Content-Length")
		body, _ := io.ReadAll(r.Body)
		p.request = fmt.Sprintf("%s %s %v %s", r.Method, r.URL, r.Header, body)
		w.Header().Set("Content-Type", "application/json")
		p.answer(w)
	}))
	t.Cleanup(upstream.Close)
	orgCache := providers.NewOrgProviderCache(map[string]config.ProviderConfig{
		"anthropic": {BaseURL: upstream.URL, APIFormat: "anthropic"},
	}, false)
	t.Cleanup(orgCache.EvictAll)
	p.srv.handlers.orgProviderCache = orgCache
	p.srv.handlers.allowConfigBaseURLForOAuth = true

	_, p.key = p.srv.keyStore.Create("probe", "bob", nil, nil, map[string]string{"org_id": "org-probe", "user_id": "bob"})
	p.accountID = p.connect(t, "first")

	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewJSONHandler(p.logs, nil)))
	t.Cleanup(func() { slog.SetDefault(prev) })
	return p
}

// connect adds a Claude account to the workspace and returns its ID.
func (p *poolProbe) connect(t *testing.T, label string) string {
	t.Helper()
	w := p.do("/v1/account-pools", `{"provider":"anthropic","label":"`+label+`","auth_type":"oauth2","scope":"personal",`+
		`"oauth_access_token":"sk-ant-oat01-probe-secret-`+label+`","models":["claude-haiku-5-5","claude-haiku-4-5","claude-sonnet-5-5"]}`)
	var created struct {
		ID string `json:"id"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &created); err != nil || created.ID == "" {
		t.Fatalf("create account = %d; body=%s", w.Code, w.Body.String())
	}
	return created.ID
}

func (p *poolProbe) do(path, body string) *httptest.ResponseRecorder {
	req := httptest.NewRequest(http.MethodPost, path, strings.NewReader(body))
	req.Header.Set("Authorization", "Bearer "+p.key)
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	p.srv.httpServer.Handler.ServeHTTP(w, req)
	return w
}

func (p *poolProbe) run(t *testing.T, model string) poolProbeAnswer {
	t.Helper()
	w := p.do("/v1/account-pools/test", `{"model":"`+model+`","provider":"anthropic","prompt":"ping"}`)
	out := poolProbeAnswer{raw: w.Body.String()}
	if err := json.Unmarshal(w.Body.Bytes(), &out); err != nil {
		t.Fatalf("decode: %v; body=%s", err, out.raw)
	}
	if w.Code != http.StatusBadGateway || out.Error.Code != "upstream_error" {
		t.Fatalf("test run = %d %q, want 502 upstream_error; body=%s", w.Code, out.Error.Code, out.raw)
	}
	return out
}

func (p *poolProbe) logLine(t *testing.T) map[string]any {
	t.Helper()
	for _, line := range strings.Split(p.logs.String(), "\n") {
		if strings.Contains(line, "accountpool.test_probe") {
			var fields map[string]any
			if err := json.Unmarshal([]byte(line), &fields); err != nil {
				t.Fatalf("log line: %v", err)
			}
			return fields
		}
	}
	t.Fatal("no accountpool.test_probe log line")
	return nil
}

func providerError(status int, errType, retryAfter string) func(http.ResponseWriter) {
	return func(w http.ResponseWriter) {
		if retryAfter != "" {
			w.Header().Set("Retry-After", retryAfter)
		}
		w.WriteHeader(status)
		_ = json.NewEncoder(w).Encode(map[string]any{"type": "error", "error": map[string]any{
			"type": errType, "message": "free text that quotes sk-leak-text-0001",
		}})
	}
}

func TestAccountPoolTestNamesTheProvidersReason(t *testing.T) {
	const keyLike = "sk_live_abcdefghijklmnop"
	inAnHour := time.Now().Add(time.Hour).UTC().Format(http.TimeFormat)
	for _, tc := range []struct {
		name       string
		status     int
		errType    string
		retryAfter string
		wantType   string
		wantMin    int // retry_after_seconds
		wantMax    int
		wantText   string
		wantPart   string // when the time in the text depends on the clock
	}{
		{name: "a rate limit with a time", status: 429, errType: "rate_limit_error", retryAfter: "40", wantType: "rate_limit_error",
			wantMin: 40, wantMax: 40, wantText: "The provider answered 429 (rate_limit_error). Try again in 40 seconds."},
		{name: "a long time", status: 429, errType: "rate_limit_error", retryAfter: "10800", wantType: "rate_limit_error",
			wantMin: 10800, wantMax: 10800, wantText: "The provider answered 429 (rate_limit_error). Try again in 3 hours."},
		{name: "a date", status: 429, errType: "rate_limit_error", retryAfter: inAnHour, wantType: "rate_limit_error", wantMin: 3500, wantMax: 3600},
		// The account rests 15 seconds after a failed test: a retry before that is refused.
		{name: "a time shorter than the account's rest", status: 429, errType: "rate_limit_error", retryAfter: "2", wantType: "rate_limit_error", wantMin: 10, wantMax: 15},
		{name: "no time", status: 429, errType: "rate_limit_error", wantType: "rate_limit_error", wantMin: 10, wantMax: 15,
			wantPart: "(rate_limit_error). The next test of this account can run in 1"},
		{name: "a time that is not one", status: 429, errType: "rate_limit_error", retryAfter: keyLike, wantType: "rate_limit_error", wantMin: 10, wantMax: 15},
		{name: "31 days", status: 429, errType: "rate_limit_error", retryAfter: "2678400", wantType: "rate_limit_error",
			wantMin: 2678400, wantMax: 2678400, wantText: "The provider answered 429 (rate_limit_error). Try again in 744 hours."},
		{name: "the last date there is", status: 429, errType: "rate_limit_error", retryAfter: "Fri, 31 Dec 9999 23:59:59 GMT", wantType: "rate_limit_error", wantMin: 10, wantMax: 15},
		{name: "the largest integer", status: 429, errType: "rate_limit_error", retryAfter: "9223372036854775807", wantType: "rate_limit_error", wantMin: 10, wantMax: 15},
		{name: "a type that looks like a key", status: 429, errType: keyLike, retryAfter: "40",
			wantMin: 40, wantMax: 40, wantText: "The provider answered 429. Try again in 40 seconds."},
		{name: "an overloaded provider", status: 529, errType: "overloaded_error", wantType: "overloaded_error", wantMin: 10, wantMax: 15},
		{name: "refused credentials", status: 401, errType: "authentication_error", wantType: "authentication_error",
			wantText: "The provider answered 401 (authentication_error). It rejected this connected account's credentials. Reconnect the account and try again."},
		{name: "an unknown model", status: 404, errType: "not_found_error", wantType: "not_found_error",
			wantText: "The provider answered 404 (not_found_error). This model is not available on the connected account."},
		// Google's name. The Anthropic adapter does not know it, so the tracker gets a 502 here.
		{name: "an unknown model in Google's words", status: 404, errType: "NOT_FOUND", wantType: "NOT_FOUND", wantMin: 10, wantMax: 15,
			wantText: "The provider answered 404 (NOT_FOUND). This model is not available on the connected account."},
		// The tracker still gets a 502 for a type that the adapter does not know, and rests the account.
		{name: "a 404 that names no model", status: 404, errType: keyLike, wantMin: 10, wantMax: 15,
			wantPart: "The provider answered 404. The next test of this account can run in 1"},
		{name: "a refused permission", status: 403, errType: "permission_error", wantType: "permission_error",
			wantText: "The provider answered 403 (permission_error)."},
		{name: "a refused request", status: 400, errType: "invalid_request_error", wantType: "invalid_request_error",
			wantText: "The provider answered 400 (invalid_request_error)."},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p := newPoolProbe(t, providerError(tc.status, tc.errType, tc.retryAfter))
			out := p.run(t, "claude-haiku-5-5")

			if out.UpstreamStatus != tc.status || out.ProviderErrorType != tc.wantType {
				t.Errorf("answer names %d %q, want %d %q", out.UpstreamStatus, out.ProviderErrorType, tc.status, tc.wantType)
			}
			if out.RetryAfterSeconds < tc.wantMin || out.RetryAfterSeconds > tc.wantMax {
				t.Errorf("retry_after_seconds = %d, want %d to %d", out.RetryAfterSeconds, tc.wantMin, tc.wantMax)
			}
			if tc.wantText != "" && out.Error.Message != tc.wantText {
				t.Errorf("message = %q, want %q", out.Error.Message, tc.wantText)
			}
			if !strings.Contains(out.Error.Message, tc.wantPart) {
				t.Errorf("message = %q, want it to contain %q", out.Error.Message, tc.wantPart)
			}
			line := p.logLine(t)
			if line["upstream_status"] != float64(tc.status) || line["provider_error_type"] != tc.wantType {
				t.Errorf("log names %v %q, want %d %q", line["upstream_status"], line["provider_error_type"], tc.status, tc.wantType)
			}
			for _, secret := range []string{keyLike, "sk-leak", "free text", "probe-secret"} {
				if strings.Contains(out.raw, secret) || strings.Contains(p.logs.String(), secret) {
					t.Errorf("%q reached the answer or the log", secret)
				}
			}
		})
	}
}

// inTurn answers each request with the next answer.
func inTurn(answers ...func(http.ResponseWriter)) func(http.ResponseWriter) {
	next := 0
	return func(w http.ResponseWriter) {
		answers[next](w)
		next++
	}
}

func TestAccountPoolTestGivesTheTimeOfTheLastAccountTried(t *testing.T) {
	p := newPoolProbe(t, inTurn(
		providerError(http.StatusTooManyRequests, "rate_limit_error", ""),
		providerError(http.StatusTooManyRequests, "rate_limit_error", "10800"),
	))
	p.connect(t, "second")
	out := p.run(t, "claude-haiku-5-5")

	want := "The provider answered 429 (rate_limit_error) for the last of the 2 connected accounts tried. " +
		"This account can be tested again in 3 hours."
	if out.Error.Message != want || out.RetryAfterSeconds != 10800 {
		t.Fatalf("answer = %q, %d seconds, want %q, 10800 seconds", out.Error.Message, out.RetryAfterSeconds, want)
	}
}

func TestAccountPoolTestLogsNoFailureWhenAnotherAccountAnswers(t *testing.T) {
	p := newPoolProbe(t, inTurn(
		providerError(http.StatusTooManyRequests, "rate_limit_error", "40"),
		func(w http.ResponseWriter) {
			_, _ = w.Write([]byte(`{"id":"msg","type":"message","model":"claude-haiku-5-5","role":"assistant",` +
				`"content":[{"type":"text","text":"ok"}],"stop_reason":"end_turn","usage":{"input_tokens":1,"output_tokens":1}}`))
		},
	))
	p.connect(t, "second")
	if w := p.do("/v1/account-pools/test", `{"model":"claude-haiku-5-5","provider":"anthropic"}`); w.Code != http.StatusOK {
		t.Fatalf("test run = %d, want 200; body=%s", w.Code, w.Body.String())
	}

	line := p.logLine(t)
	if line["ok"] != true || line["attempts"] != float64(2) {
		t.Fatalf("log line = %v, want ok after 2 attempts", line)
	}
	for _, field := range []string{"upstream_status", "provider_error_type", "retry_after_seconds"} {
		if v, ok := line[field]; ok {
			t.Errorf("log line has %s = %v after a success", field, v)
		}
	}
}

func TestAccountPoolTestDoesNotCallAnUnreadableAnswerARefusal(t *testing.T) {
	p := newPoolProbe(t, func(w http.ResponseWriter) { _, _ = w.Write([]byte("not json")) })
	out := p.run(t, "claude-haiku-5-5")
	if want := "The gateway could not read the provider's answer."; out.Error.Message != want {
		t.Fatalf("message = %q, want %q", out.Error.Message, want)
	}
	if logged := p.logLine(t)["upstream_status"]; out.UpstreamStatus != http.StatusOK || logged != float64(http.StatusOK) {
		t.Fatalf("upstream_status = %d in the answer and %v in the log, want 200", out.UpstreamStatus, logged)
	}
}

// The rest is for the whole account: a long Retry-After that the provider
// gives for one model must not keep the account's other models waiting.
func TestAccountPoolTestDoesNotRestTheAccountForTheProvidersTime(t *testing.T) {
	p := newPoolProbe(t, providerError(http.StatusTooManyRequests, "rate_limit_error", "10800"))
	p.run(t, "claude-haiku-5-5")

	until := p.srv.accountPoolMgr.Quota().Snapshot(&accountpool.Account{ID: p.accountID}).CooldownUntil
	if until == nil || time.Until(*until) > 15*time.Second {
		t.Fatalf("account rests until %v, want at most 15 seconds", until)
	}
}

// The Codex and Copilot adapters give the provider's status and no type of
// the provider: the type in their errors is the gateway's.
func TestAccountPoolTestReadsAnErrorWithNoProviderType(t *testing.T) {
	got := readPoolTestFailure(&models.APIError{
		Status: http.StatusTooManyRequests, UpstreamStatus: http.StatusTooManyRequests,
		Type: models.ErrTypeRateLimit, Code: "codex_quota_exceeded",
	}, time.Now())
	if want := (poolTestFailure{status: http.StatusTooManyRequests}); got != want {
		t.Fatalf("read %+v, want %+v", got, want)
	}
}

// A test run sends every Claude model the same request, apart from its name.
func TestAccountPoolTestSendsEveryClaudeModelTheSameRequest(t *testing.T) {
	p := newPoolProbe(t, providerError(http.StatusBadRequest, "invalid_request_error", ""))
	sent := map[string]string{}
	for _, model := range []string{"claude-haiku-4-5", "claude-haiku-5-5", "claude-sonnet-5-5"} {
		p.run(t, model)
		if strings.Count(p.request, model) != 1 {
			t.Fatalf("request names %s %d times, want once: %s", model, strings.Count(p.request, model), p.request)
		}
		sent[strings.Replace(p.request, model, "MODEL!", 1)] = model
	}
	if len(sent) != 1 {
		t.Fatalf("the requests differ in more than the model name: %v", sent)
	}
}
