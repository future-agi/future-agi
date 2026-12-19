package connectortriggers

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func TestHTTPPollControlPlaneSatisfiesInterface(t *testing.T) {
	var _ PollControlPlane = (*HTTPPollControlPlane)(nil)
	var _ PollTargetSource = (*HTTPPollControlPlane)(nil)
	var _ GmailTokenSource = (*HTTPPollControlPlane)(nil)
}

func TestNewHTTPPollControlPlaneValidation(t *testing.T) {
	const (
		secret = "synthetic-internal-channel-secret-for-test-only"
		admin  = "synthetic-admin-token-for-test-only"
	)
	cases := []struct {
		name string
		opts HTTPPollControlPlaneOptions
	}{
		{name: "empty url", opts: HTTPPollControlPlaneOptions{BaseURL: "", Secret: secret}},
		{name: "relative url", opts: HTTPPollControlPlaneOptions{BaseURL: "/django", Secret: secret}},
		{name: "ftp scheme", opts: HTTPPollControlPlaneOptions{BaseURL: "ftp://django.internal", Secret: secret}},
		{name: "url with credentials", opts: HTTPPollControlPlaneOptions{BaseURL: "https://user:pass@django.internal", Secret: secret}},
		{name: "url with query", opts: HTTPPollControlPlaneOptions{BaseURL: "https://django.internal?x=1", Secret: secret}},
		{name: "url with fragment", opts: HTTPPollControlPlaneOptions{BaseURL: "https://django.internal#frag", Secret: secret}},
		{name: "empty secret", opts: HTTPPollControlPlaneOptions{BaseURL: "https://django.internal", Secret: "   "}},
		{name: "secret matches gateway admin token", opts: HTTPPollControlPlaneOptions{BaseURL: "https://django.internal", Secret: admin, AdminTokens: []string{admin}}},
		{name: "secret matches control plane admin token", opts: HTTPPollControlPlaneOptions{BaseURL: "https://django.internal", Secret: admin, AdminTokens: []string{"other", admin}}},
		{name: "invalid targets path", opts: HTTPPollControlPlaneOptions{BaseURL: "https://django.internal", Secret: secret, PollTargetsPath: "no-leading-slash"}},
		{name: "invalid token path", opts: HTTPPollControlPlaneOptions{BaseURL: "https://django.internal", Secret: secret, TokenPath: "/bad\npath"}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			cp, err := NewHTTPPollControlPlane(tc.opts)
			if err == nil || cp != nil {
				t.Fatalf("expected error for %s, got cp=%v err=%v", tc.name, cp, err)
			}
			if strings.Contains(err.Error(), secret) || strings.Contains(err.Error(), admin) {
				t.Fatalf("error echoed secret material: %v", err)
			}
		})
	}

	cp, err := NewHTTPPollControlPlane(HTTPPollControlPlaneOptions{
		BaseURL:     "https://django.internal/",
		Secret:      secret,
		AdminTokens: []string{admin},
		Timeout:     60 * time.Second,
	})
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if cp.http.Timeout != maxPollControlPlaneTimeout {
		t.Fatalf("timeout = %v, want %v", cp.http.Timeout, maxPollControlPlaneTimeout)
	}
	if cp.pollTargetsURL != "https://django.internal"+PollTargetsPath {
		t.Fatalf("pollTargetsURL = %q", cp.pollTargetsURL)
	}
	if cp.tokenURL != "https://django.internal"+UpstreamTokenPath {
		t.Fatalf("tokenURL = %q", cp.tokenURL)
	}
}

func TestHTTPPollControlPlanePollTargetsHappyPathAndFiltering(t *testing.T) {
	const secret = "synthetic-poll-targets-secret-abc123"

	var logBuf bytes.Buffer
	origLogger := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&logBuf, &slog.HandlerOptions{Level: slog.LevelDebug})))
	defer slog.SetDefault(origLogger)

	var gotSecret, gotAuth, gotPath, gotMethod string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotSecret = r.Header.Get(InternalSecretHeader)
		gotAuth = r.Header.Get("Authorization")
		gotPath = r.URL.Path
		gotMethod = r.Method
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{
			"targets": []map[string]any{
				{
					"org_id":                "org-1",
					"account":               "acct-shared",
					"connector_id":          "gmail",
					"provider_id":           "gmail",
					"endpoint_id":           "poll-gmail-1",
					"key_epoch":             "v2",
					"event":                 "new_email",
					"delivery":              "poll",
					"cursor_key":            "poll-gmail-1",
					"poll_interval_seconds": 45,
					"metadata": map[string]string{
						"server_id": "gmail",
						"scope":     "shared",
						"labelId":   "INBOX",
					},
				},
				{
					"org_id":                "org-2",
					"account":               "acct-user",
					"connector_id":          "gmail-work",
					"provider_id":           "gmail",
					"endpoint_id":           "poll-gmail-2",
					"key_epoch":             "v1",
					"event":                 "new_email",
					"delivery":              "poll",
					"poll_interval_seconds": 999999, // clamped to 24h
					"metadata": map[string]string{
						"server_id": "gmail-work",
						"scope":     "user",
						"user_id":   "user-42",
					},
				},
				// Invalid entries that must be skipped without aborting valid targets:
				{
					"org_id":       "org-bad-delivery",
					"account":      "a",
					"connector_id": "gmail",
					"provider_id":  "gmail",
					"endpoint_id":  "ep-bad-1",
					"key_epoch":    "v1",
					"event":        "new_email",
					"delivery":     "webhook",
				},
				{
					"org_id":       "org-spoof",
					"account":      "a",
					"connector_id": "gmail",
					"provider_id":  "gmail",
					"endpoint_id":  "ep-bad-2",
					"key_epoch":    "v1",
					"event":        "new_email",
					"delivery":     "poll",
					"metadata": map[string]string{
						"org_id": "org-other-tenant",
					},
				},
				{
					"org_id":       "",
					"account":      "a",
					"connector_id": "gmail",
					"provider_id":  "gmail",
					"endpoint_id":  "ep-bad-3",
					"key_epoch":    "v1",
					"event":        "new_email",
					"delivery":     "poll",
				},
			},
		})
	}))
	defer srv.Close()

	cp, err := NewHTTPPollControlPlane(HTTPPollControlPlaneOptions{
		BaseURL: srv.URL,
		Secret:  secret,
	})
	if err != nil {
		t.Fatal(err)
	}

	targets, err := cp.PollTargets(context.Background())
	if err != nil {
		t.Fatalf("PollTargets failed: %v", err)
	}
	if gotMethod != http.MethodGet || gotPath != PollTargetsPath {
		t.Fatalf("request = %s %s", gotMethod, gotPath)
	}
	if gotSecret != secret || gotAuth != "" {
		t.Fatalf("headers: secret match=%v, Authorization=%q", gotSecret == secret, gotAuth)
	}
	if len(targets) != 2 {
		t.Fatalf("got %d targets, want 2: %+v", len(targets), targets)
	}
	if targets[0].Endpoint.Org != "org-1" || targets[0].Endpoint.ID != "poll-gmail-1" || targets[0].PollInterval != 45*time.Second || targets[0].Metadata["labelId"] != "INBOX" {
		t.Fatalf("target[0] mismatch: %+v", targets[0])
	}
	if targets[1].Endpoint.Org != "org-2" || targets[1].PollInterval != maxPollIntervalSeconds*time.Second || targets[1].Metadata["user_id"] != "user-42" {
		t.Fatalf("target[1] mismatch: %+v", targets[1])
	}
	if strings.Contains(logBuf.String(), secret) {
		t.Fatalf("logs leaked internal secret")
	}
}

func TestHTTPPollControlPlanePollTargetsErrorsAndNoLeak(t *testing.T) {
	const secret = "synthetic-poll-targets-error-secret-xyz987"
	var redirectHits atomic.Int32
	redirectDest := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		redirectHits.Add(1)
		w.WriteHeader(http.StatusOK)
	}))
	defer redirectDest.Close()

	cases := []struct {
		name          string
		handler       http.HandlerFunc
		wantCode      string
		wantRetryable bool
		wantRetryMin  time.Duration
	}{
		{
			name:          "401 unauthorized",
			handler:       func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusUnauthorized) },
			wantCode:      "poll_targets_unauthorized",
			wantRetryable: false,
		},
		{
			name:          "403 forbidden",
			handler:       func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusForbidden) },
			wantCode:      "poll_targets_unauthorized",
			wantRetryable: false,
		},
		{
			name:          "404 not found",
			handler:       func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusNotFound) },
			wantCode:      "poll_targets_not_found",
			wantRetryable: false,
		},
		{
			name: "429 rate limited with Retry-After",
			handler: func(w http.ResponseWriter, _ *http.Request) {
				w.Header().Set("Retry-After", "42")
				w.WriteHeader(http.StatusTooManyRequests)
			},
			wantCode:      "poll_targets_rate_limited",
			wantRetryable: true,
			wantRetryMin:  42 * time.Second,
		},
		{
			name:          "503 server error",
			handler:       func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusServiceUnavailable) },
			wantCode:      "poll_targets_unavailable",
			wantRetryable: true,
		},
		{
			name: "302 redirect refused without following",
			handler: func(w http.ResponseWriter, r *http.Request) {
				http.Redirect(w, r, redirectDest.URL, http.StatusFound)
			},
			wantCode:      "poll_targets_upstream_error",
			wantRetryable: false,
		},
		{
			name: "malformed json",
			handler: func(w http.ResponseWriter, _ *http.Request) {
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte("{not-json"))
			},
			wantCode:      "poll_targets_invalid_json",
			wantRetryable: false,
		},
		{
			name: "missing targets field",
			handler: func(w http.ResponseWriter, _ *http.Request) {
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte(`{"other":[]}`))
			},
			wantCode:      "poll_targets_invalid_json",
			wantRetryable: false,
		},
		{
			name: "trailing json garbage",
			handler: func(w http.ResponseWriter, _ *http.Request) {
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte(`{"targets":[]} {"extra":true}`))
			},
			wantCode:      "poll_targets_invalid_json",
			wantRetryable: false,
		},
		{
			name: "oversized response",
			handler: func(w http.ResponseWriter, _ *http.Request) {
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write(bytes.Repeat([]byte("a"), maxPollTargetsResponseBytes+64))
			},
			wantCode:      "poll_targets_response_too_large",
			wantRetryable: false,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			srv := httptest.NewServer(tc.handler)
			defer srv.Close()
			cp, err := NewHTTPPollControlPlane(HTTPPollControlPlaneOptions{
				BaseURL: srv.URL,
				Secret:  secret,
			})
			if err != nil {
				t.Fatal(err)
			}
			_, err = cp.PollTargets(context.Background())
			if err == nil {
				t.Fatalf("expected error, got nil")
			}
			var pe *PollError
			if !errors.As(err, &pe) {
				t.Fatalf("expected *PollError, got %T: %v", err, err)
			}
			if pe.Code != tc.wantCode || pe.Retryable != tc.wantRetryable {
				t.Fatalf("got (%s, retryable=%v), want (%s, retryable=%v)", pe.Code, pe.Retryable, tc.wantCode, tc.wantRetryable)
			}
			if tc.wantRetryMin > 0 && pe.RetryAfter < tc.wantRetryMin {
				t.Fatalf("RetryAfter = %v, want >= %v", pe.RetryAfter, tc.wantRetryMin)
			}
			if strings.Contains(err.Error(), secret) {
				t.Fatalf("error leaked secret: %v", err)
			}
		})
	}
	if redirectHits.Load() != 0 {
		t.Fatalf("redirect target was contacted %d times; secret must never follow redirects", redirectHits.Load())
	}
}

func TestHTTPPollControlPlaneGmailAccessTokenHappyPaths(t *testing.T) {
	const (
		secret     = "synthetic-gmail-channel-secret-111"
		oauthToken = "synthetic-oauth2-access-token-DO-NOT-LOG"
	)

	var logBuf bytes.Buffer
	origLogger := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&logBuf, &slog.HandlerOptions{Level: slog.LevelDebug})))
	defer slog.SetDefault(origLogger)

	cases := []struct {
		name     string
		target   PollTarget
		wantBody map[string]string
	}{
		{
			name: "shared scope explicit",
			target: PollTarget{
				Endpoint: Endpoint{Org: "org-shared", ConnectorID: "gmail"},
				Metadata: map[string]string{"server_id": "gmail-srv", "scope": "shared"},
			},
			wantBody: map[string]string{"org_id": "org-shared", "server_id": "gmail-srv", "scope": "shared"},
		},
		{
			name: "default shared scope falling back to connector_id",
			target: PollTarget{
				Endpoint: Endpoint{Org: "org-default", ConnectorID: "gmail"},
			},
			wantBody: map[string]string{"org_id": "org-default", "server_id": "gmail", "scope": "shared"},
		},
		{
			name: "per-user scope",
			target: PollTarget{
				Endpoint: Endpoint{Org: "org-user", ConnectorID: "gmail"},
				Metadata: map[string]string{"server_id": "gmail", "scope": "user", "user_id": "user-99"},
			},
			wantBody: map[string]string{"org_id": "org-user", "server_id": "gmail", "user_id": "user-99"},
		},
		{
			name: "end-user scope",
			target: PollTarget{
				Endpoint: Endpoint{Org: "org-enduser", ConnectorID: "gmail"},
				Metadata: map[string]string{"server_id": "gmail", "scope": "end_user", "end_user": "cust-77"},
			},
			wantBody: map[string]string{"org_id": "org-enduser", "server_id": "gmail", "end_user": "cust-77"},
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			var gotBody map[string]string
			var gotSecret, gotAuth, gotPath string
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				gotSecret = r.Header.Get(InternalSecretHeader)
				gotAuth = r.Header.Get("Authorization")
				gotPath = r.URL.Path
				if err := json.NewDecoder(r.Body).Decode(&gotBody); err != nil {
					t.Errorf("decode body: %v", err)
				}
				w.Header().Set("Content-Type", "application/json")
				_ = json.NewEncoder(w).Encode(map[string]any{
					"access_token":       oauthToken,
					"token_type":         "Bearer",
					"expires_at":         "2026-12-19T12:00:00Z",
					"credential_version": 3,
				})
			}))
			defer srv.Close()

			cp, err := NewHTTPPollControlPlane(HTTPPollControlPlaneOptions{BaseURL: srv.URL, Secret: secret})
			if err != nil {
				t.Fatal(err)
			}
			tok, err := cp.GmailAccessToken(context.Background(), tc.target)
			if err != nil {
				t.Fatalf("GmailAccessToken failed: %v", err)
			}
			if tok != oauthToken {
				t.Fatalf("unexpected token returned")
			}
			if gotPath != UpstreamTokenPath || gotSecret != secret || gotAuth != "" {
				t.Fatalf("unexpected request: path=%q secret_ok=%v auth=%q", gotPath, gotSecret == secret, gotAuth)
			}
			if len(gotBody) != len(tc.wantBody) {
				t.Fatalf("body = %+v, want %+v", gotBody, tc.wantBody)
			}
			for k, want := range tc.wantBody {
				if gotBody[k] != want {
					t.Fatalf("body[%q] = %q, want %q", k, gotBody[k], want)
				}
			}
		})
	}

	if strings.Contains(logBuf.String(), oauthToken) || strings.Contains(logBuf.String(), secret) {
		t.Fatalf("logs leaked token or secret")
	}
}

func TestHTTPPollControlPlaneGmailAccessTokenTenancyAndErrorsAndNoLeak(t *testing.T) {
	const (
		secret     = "synthetic-gmail-err-secret-999"
		leakedText = "synthetic-raw-token-value-must-never-appear"
	)

	var hits atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits.Add(1)
		w.WriteHeader(http.StatusInternalServerError)
	}))
	defer srv.Close()

	cp, err := NewHTTPPollControlPlane(HTTPPollControlPlaneOptions{BaseURL: srv.URL, Secret: secret})
	if err != nil {
		t.Fatal(err)
	}

	// Tenancy / validation errors must fail closed BEFORE any HTTP call.
	invalidTargets := []struct {
		name     string
		target   PollTarget
		wantCode string
	}{
		{
			name:     "missing org",
			target:   PollTarget{Endpoint: Endpoint{ConnectorID: "gmail"}},
			wantCode: "gmail_token_target_invalid",
		},
		{
			name:     "missing connector and server_id",
			target:   PollTarget{Endpoint: Endpoint{Org: "org-1"}},
			wantCode: "gmail_token_target_invalid",
		},
		{
			name: "cross-tenant org mismatch in metadata",
			target: PollTarget{
				Endpoint: Endpoint{Org: "org-1", ConnectorID: "gmail"},
				Metadata: map[string]string{"org_id": "org-2"},
			},
			wantCode: "gmail_token_tenant_mismatch",
		},
		{
			name: "mutually exclusive user_id and end_user",
			target: PollTarget{
				Endpoint: Endpoint{Org: "org-1", ConnectorID: "gmail"},
				Metadata: map[string]string{"user_id": "u1", "end_user": "e1"},
			},
			wantCode: "gmail_token_target_invalid",
		},
		{
			name: "shared scope with user_id",
			target: PollTarget{
				Endpoint: Endpoint{Org: "org-1", ConnectorID: "gmail"},
				Metadata: map[string]string{"scope": "shared", "user_id": "u1"},
			},
			wantCode: "gmail_token_target_invalid",
		},
		{
			name: "user scope missing user_id",
			target: PollTarget{
				Endpoint: Endpoint{Org: "org-1", ConnectorID: "gmail"},
				Metadata: map[string]string{"scope": "user"},
			},
			wantCode: "gmail_token_target_invalid",
		},
		{
			name: "end_user scope missing end_user",
			target: PollTarget{
				Endpoint: Endpoint{Org: "org-1", ConnectorID: "gmail"},
				Metadata: map[string]string{"scope": "end_user"},
			},
			wantCode: "gmail_token_target_invalid",
		},
		{
			name: "unknown scope",
			target: PollTarget{
				Endpoint: Endpoint{Org: "org-1", ConnectorID: "gmail"},
				Metadata: map[string]string{"scope": "admin"},
			},
			wantCode: "gmail_token_target_invalid",
		},
	}

	for _, tc := range invalidTargets {
		t.Run("tenancy/"+tc.name, func(t *testing.T) {
			tok, err := cp.GmailAccessToken(context.Background(), tc.target)
			if tok != "" || err == nil {
				t.Fatalf("expected error, got tok=%q err=%v", tok, err)
			}
			var pe *PollError
			if !errors.As(err, &pe) || pe.Code != tc.wantCode {
				t.Fatalf("got %v, want code %s", err, tc.wantCode)
			}
		})
	}
	if hits.Load() != 0 {
		t.Fatalf("invalid tenancy targets caused %d HTTP requests", hits.Load())
	}

	// Upstream HTTP / payload error handling + zero secret/token leakage.
	validTarget := PollTarget{
		Endpoint: Endpoint{Org: "org-1", ConnectorID: "gmail"},
		Metadata: map[string]string{"server_id": "gmail", "scope": "shared"},
	}

	var logBuf bytes.Buffer
	origLogger := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&logBuf, &slog.HandlerOptions{Level: slog.LevelDebug})))
	defer slog.SetDefault(origLogger)

	errorCases := []struct {
		name          string
		handler       http.HandlerFunc
		wantCode      string
		wantRetryable bool
	}{
		{
			name: "401 unauthorized",
			handler: func(w http.ResponseWriter, _ *http.Request) {
				w.WriteHeader(http.StatusUnauthorized)
				_, _ = w.Write([]byte(leakedText))
			},
			wantCode:      "gmail_token_unauthorized",
			wantRetryable: false,
		},
		{
			name: "403 forbidden",
			handler: func(w http.ResponseWriter, _ *http.Request) {
				w.WriteHeader(http.StatusForbidden)
				_, _ = w.Write([]byte(leakedText))
			},
			wantCode:      "gmail_token_unauthorized",
			wantRetryable: false,
		},
		{
			name:          "404 not found",
			handler:       func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusNotFound) },
			wantCode:      "gmail_token_not_found",
			wantRetryable: false,
		},
		{
			name:          "409 conflict held",
			handler:       func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusConflict) },
			wantCode:      "gmail_token_held",
			wantRetryable: false,
		},
		{
			name: "429 rate limited",
			handler: func(w http.ResponseWriter, _ *http.Request) {
				w.Header().Set("Retry-After", "15")
				w.WriteHeader(http.StatusTooManyRequests)
			},
			wantCode:      "gmail_token_rate_limited",
			wantRetryable: true,
		},
		{
			name: "500 server error",
			handler: func(w http.ResponseWriter, _ *http.Request) {
				w.WriteHeader(http.StatusInternalServerError)
				_, _ = w.Write([]byte(leakedText))
			},
			wantCode:      "gmail_token_unavailable",
			wantRetryable: true,
		},
		{
			name: "malformed json",
			handler: func(w http.ResponseWriter, _ *http.Request) {
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte("{broken-" + leakedText))
			},
			wantCode:      "gmail_token_invalid_json",
			wantRetryable: false,
		},
		{
			name: "refusal needs_reauth",
			handler: func(w http.ResponseWriter, _ *http.Request) {
				_ = json.NewEncoder(w).Encode(map[string]any{"error": "needs_reauth", "connect_hint": "/start"})
			},
			wantCode:      "gmail_token_refused_needs_reauth",
			wantRetryable: false,
		},
		{
			name: "refusal unavailable is retryable",
			handler: func(w http.ResponseWriter, _ *http.Request) {
				_ = json.NewEncoder(w).Encode(map[string]any{"error": "unavailable"})
			},
			wantCode:      "gmail_token_refused_unavailable",
			wantRetryable: true,
		},
		{
			name: "unknown refusal sanitized without echoing text",
			handler: func(w http.ResponseWriter, _ *http.Request) {
				_ = json.NewEncoder(w).Encode(map[string]any{"error": leakedText})
			},
			wantCode:      "gmail_token_refused_unknown",
			wantRetryable: false,
		},
		{
			name: "empty access token",
			handler: func(w http.ResponseWriter, _ *http.Request) {
				_ = json.NewEncoder(w).Encode(map[string]any{"access_token": "", "token_type": "Bearer", "expires_at": "2026-12-19T12:00:00Z"})
			},
			wantCode:      "gmail_token_invalid_response",
			wantRetryable: false,
		},
		{
			name: "non-bearer token type",
			handler: func(w http.ResponseWriter, _ *http.Request) {
				_ = json.NewEncoder(w).Encode(map[string]any{"access_token": leakedText, "token_type": "Basic", "expires_at": "2026-12-19T12:00:00Z"})
			},
			wantCode:      "gmail_token_invalid_response",
			wantRetryable: false,
		},
		{
			name: "token with newline",
			handler: func(w http.ResponseWriter, _ *http.Request) {
				_ = json.NewEncoder(w).Encode(map[string]any{"access_token": leakedText + "\r\nX-Injected: 1", "token_type": "Bearer", "expires_at": "2026-12-19T12:00:00Z"})
			},
			wantCode:      "gmail_token_invalid_response",
			wantRetryable: false,
		},
		{
			name: "invalid expires_at",
			handler: func(w http.ResponseWriter, _ *http.Request) {
				_ = json.NewEncoder(w).Encode(map[string]any{"access_token": leakedText, "token_type": "Bearer", "expires_at": "not-a-timestamp"})
			},
			wantCode:      "gmail_token_invalid_response",
			wantRetryable: false,
		},
		{
			name: "oversized response",
			handler: func(w http.ResponseWriter, _ *http.Request) {
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write(bytes.Repeat([]byte("x"), maxTokenResponseBytes+64))
			},
			wantCode:      "gmail_token_response_too_large",
			wantRetryable: false,
		},
	}

	for _, tc := range errorCases {
		t.Run("http/"+tc.name, func(t *testing.T) {
			errSrv := httptest.NewServer(tc.handler)
			defer errSrv.Close()
			c, err := NewHTTPPollControlPlane(HTTPPollControlPlaneOptions{BaseURL: errSrv.URL, Secret: secret})
			if err != nil {
				t.Fatal(err)
			}
			tok, err := c.GmailAccessToken(context.Background(), validTarget)
			if tok != "" || err == nil {
				t.Fatalf("expected error, got tok=%q err=%v", tok, err)
			}
			var pe *PollError
			if !errors.As(err, &pe) {
				t.Fatalf("expected *PollError, got %T: %v", err, err)
			}
			if pe.Code != tc.wantCode || pe.Retryable != tc.wantRetryable {
				t.Fatalf("got (%s, retryable=%v), want (%s, retryable=%v)", pe.Code, pe.Retryable, tc.wantCode, tc.wantRetryable)
			}
			if strings.Contains(err.Error(), secret) || strings.Contains(err.Error(), leakedText) {
				t.Fatalf("error leaked secret/token material: %v", err)
			}
		})
	}
	if strings.Contains(logBuf.String(), secret) || strings.Contains(logBuf.String(), leakedText) {
		t.Fatalf("logs leaked secret/token material")
	}
}

func TestHTTPPollControlPlaneEndToEndWithGmailPoller(t *testing.T) {
	const (
		channelSecret = "synthetic-e2e-channel-secret"
		gmailToken    = "synthetic-gmail-bearer-token-e2e"
	)

	ep := Endpoint{
		Org:         "org-gmail-e2e",
		Account:     "acct-1",
		ConnectorID: "gmail",
		ProviderID:  "gmail",
		ID:          "poll-gmail-e2e-1",
		KeyEpoch:    "v1",
		Event:       "new_email",
	}

	django := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get(InternalSecretHeader) != channelSecret {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case PollTargetsPath:
			_ = json.NewEncoder(w).Encode(map[string]any{
				"targets": []map[string]any{
					{
						"org_id":                ep.Org,
						"account":               ep.Account,
						"connector_id":          ep.ConnectorID,
						"provider_id":           ep.ProviderID,
						"endpoint_id":           ep.ID,
						"key_epoch":             ep.KeyEpoch,
						"event":                 ep.Event,
						"delivery":              "poll",
						"cursor_key":            ep.ID,
						"poll_interval_seconds": 1,
						"metadata": map[string]string{
							"server_id": "gmail",
							"scope":     "shared",
						},
					},
				},
			})
		case UpstreamTokenPath:
			_ = json.NewEncoder(w).Encode(map[string]any{
				"access_token":       gmailToken,
				"token_type":         "Bearer",
				"expires_at":         "2026-12-19T12:00:00Z",
				"credential_version": 1,
			})
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer django.Close()

	gmail := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer "+gmailToken {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/gmail/v1/users/me/profile":
			_ = json.NewEncoder(w).Encode(map[string]any{"emailAddress": "bot@example.com", "historyId": "100"})
		case "/gmail/v1/users/me/history":
			_ = json.NewEncoder(w).Encode(map[string]any{
				"historyId": "101",
				"history": []map[string]any{
					{"id": "101", "messagesAdded": []map[string]any{{"message": map[string]any{"id": "msg-1", "threadId": "thr-1"}}}},
				},
			})
		case "/gmail/v1/users/me/messages/msg-1":
			_ = json.NewEncoder(w).Encode(map[string]any{
				"id":        "msg-1",
				"threadId":  "thr-1",
				"historyId": "101",
				"snippet":   "Hello world",
			})
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer gmail.Close()

	cp, err := NewHTTPPollControlPlane(HTTPPollControlPlaneOptions{BaseURL: django.URL, Secret: channelSecret})
	if err != nil {
		t.Fatal(err)
	}

	now := time.Date(2026, 12, 19, 10, 0, 0, 0, time.UTC)
	store := &subscriptionMemory{rows: map[string][]byte{}}
	svc := &Service{
		Store:    store,
		Resolver: &gmailPollResolver{endpoint: ep},
		Codec:    &subscriptionCodec{},
		Now:      func() time.Time { return now },
	}
	scope := Scope{Org: ep.Org, Agent: "agent-gmail", Actor: "actor-1"}
	if _, err := svc.Create(context.Background(), scope, []byte(`{"connectorId":"gmail","event":"new_email"}`)); err != nil {
		t.Fatalf("Create subscription: %v", err)
	}

	adapter := &GmailPollAdapter{
		Tokens:        cp,
		Client:        gmail.Client(),
		BaseURL:       gmail.URL,
		FetchMetadata: true,
		Now:           func() time.Time { return now },
	}
	poller := &Poller{
		Service: svc,
		Targets: cp,
		Adapters: map[string]PollAdapter{
			"gmail/new_email": adapter,
			"gmail":           adapter,
		},
		Now: func() time.Time { return now },
	}

	targets, err := cp.PollTargets(context.Background())
	if err != nil || len(targets) != 1 {
		t.Fatalf("PollTargets: targets=%+v err=%v", targets, err)
	}
	// First cycle seeds cursor without flooding old mail.
	res1, err := poller.PollOnce(context.Background(), targets[0])
	if err != nil || !res1.Seeded || res1.NextCursor != "100" || res1.Accepted != 0 {
		t.Fatalf("seed poll = %+v, err=%v", res1, err)
	}
	// Advance time past poll interval and run second cycle.
	now = now.Add(2 * time.Second)
	res2, err := poller.PollOnce(context.Background(), targets[0])
	if err != nil || res2.Accepted != 1 || res2.NextCursor != "101" {
		t.Fatalf("delta poll = %+v, err=%v", res2, err)
	}
}
