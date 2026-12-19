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
	"sync"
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

func TestPollerSkipsUnboundMailboxWithoutTokenOrGmailReads(t *testing.T) {
	const (
		channelSecret = "synthetic-unbound-channel-secret"
		gmailToken    = "synthetic-unbound-gmail-token"
	)

	ep := Endpoint{
		Org:         "org-unbound",
		Account:     "acct-unbound-1",
		ConnectorID: "gmail",
		ProviderID:  "gmail",
		ID:          "poll-gmail-unbound-1",
		KeyEpoch:    "v1",
		Event:       "new_email",
	}

	var tokenFetches atomic.Int32
	var gmailReads atomic.Int32

	django := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get(InternalSecretHeader) != channelSecret {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case PollTargetsPath:
			_ = json.NewEncoder(w).Encode(map[string]any{
				"targets": []map[string]any{{
					"org_id":                ep.Org,
					"account":               ep.Account,
					"connector_id":          ep.ConnectorID,
					"provider_id":           ep.ProviderID,
					"endpoint_id":           ep.ID,
					"key_epoch":             ep.KeyEpoch,
					"event":                 ep.Event,
					"delivery":              "poll",
					"cursor_key":            ep.ID,
					"poll_interval_seconds": 30,
					"metadata":              map[string]string{"server_id": "gmail", "scope": "shared"},
				}},
			})
		case UpstreamTokenPath:
			tokenFetches.Add(1)
			_ = json.NewEncoder(w).Encode(map[string]any{
				"access_token": gmailToken,
				"token_type":   "Bearer",
			})
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer django.Close()

	gmail := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gmailReads.Add(1)
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{"emailAddress": "user@example.com", "historyId": "100"})
	}))
	defer gmail.Close()

	cp, err := NewHTTPPollControlPlane(HTTPPollControlPlaneOptions{BaseURL: django.URL, Secret: channelSecret})
	if err != nil {
		t.Fatal(err)
	}

	now := time.Date(2026, 12, 19, 10, 0, 0, 0, time.UTC)
	// No Resolver and no subscription bound in Service (unbound mailbox).
	svc := &Service{
		Store: &subscriptionMemory{rows: map[string][]byte{}},
		Codec: &subscriptionCodec{},
		Now:   func() time.Time { return now },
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

	for i := 0; i < 5; i++ {
		res, err := poller.PollOnce(context.Background(), targets[0])
		if err != nil {
			t.Fatalf("tick %d: unexpected err=%v", i, err)
		}
		if !res.SkippedUnbound {
			t.Fatalf("tick %d: expected SkippedUnbound=true, got %+v", i, res)
		}
		now = now.Add(time.Second)
	}

	if got := tokenFetches.Load(); got != 0 {
		t.Fatalf("expected 0 token fetches for unbound mailbox, got %d", got)
	}
	if got := gmailReads.Load(); got != 0 {
		t.Fatalf("expected 0 Gmail reads for unbound mailbox, got %d", got)
	}
}

func TestPollerAcceptTriggerNotFoundSetsBackoffAndPreventsHotLoop(t *testing.T) {
	const (
		channelSecret = "synthetic-backoff-channel-secret"
		gmailToken    = "synthetic-backoff-gmail-token"
	)

	ep := Endpoint{
		Org:         "org-backoff",
		Account:     "acct-backoff-1",
		ConnectorID: "gmail",
		ProviderID:  "gmail",
		ID:          "poll-gmail-backoff-1",
		KeyEpoch:    "v1",
		Event:       "new_email",
	}

	var tokenFetches atomic.Int32
	var historyReads atomic.Int32
	var messageReads atomic.Int32

	now := time.Date(2026, 12, 19, 10, 0, 0, 0, time.UTC)
	store := &subscriptionMemory{rows: map[string][]byte{}}
	svc := &Service{
		Store:    store,
		Resolver: &gmailPollResolver{endpoint: ep},
		Codec:    &subscriptionCodec{},
		Now:      func() time.Time { return now },
	}
	scope := Scope{Org: ep.Org, Agent: "agent-gmail", Actor: "actor-1"}
	sub, err := svc.Create(context.Background(), scope, []byte(`{"connectorId":"gmail","event":"new_email"}`))
	if err != nil {
		t.Fatalf("Create subscription: %v", err)
	}

	var deleteSubOnHistory atomic.Bool
	var subIDMu sync.Mutex
	currentSubID := sub.ID

	django := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get(InternalSecretHeader) != channelSecret {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case PollTargetsPath:
			_ = json.NewEncoder(w).Encode(map[string]any{
				"targets": []map[string]any{{
					"org_id":                ep.Org,
					"account":               ep.Account,
					"connector_id":          ep.ConnectorID,
					"provider_id":           ep.ProviderID,
					"endpoint_id":           ep.ID,
					"key_epoch":             ep.KeyEpoch,
					"event":                 ep.Event,
					"delivery":              "poll",
					"cursor_key":            ep.ID,
					"poll_interval_seconds": 30,
					"metadata":              map[string]string{"server_id": "gmail", "scope": "shared"},
				}},
			})
		case UpstreamTokenPath:
			tokenFetches.Add(1)
			_ = json.NewEncoder(w).Encode(map[string]any{
				"access_token": gmailToken,
				"token_type":   "Bearer",
			})
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer django.Close()

	gmail := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/gmail/v1/users/me/profile":
			_ = json.NewEncoder(w).Encode(map[string]any{"emailAddress": "bot@example.com", "historyId": "100"})
		case "/gmail/v1/users/me/history":
			historyReads.Add(1)
			if deleteSubOnHistory.Swap(false) {
				// Simulate endpoint unbound right before Service.Accept runs.
				subIDMu.Lock()
				id := currentSubID
				subIDMu.Unlock()
				_ = svc.Delete(context.Background(), scope, id)
			}
			_ = json.NewEncoder(w).Encode(map[string]any{
				"historyId": "101",
				"history": []map[string]any{
					{"id": "101", "messagesAdded": []map[string]any{{"message": map[string]any{"id": "msg-1", "threadId": "thr-1"}}}},
				},
			})
		case "/gmail/v1/users/me/messages/msg-1":
			messageReads.Add(1)
			_ = json.NewEncoder(w).Encode(map[string]any{
				"id":        "msg-1",
				"threadId":  "thr-1",
				"historyId": "101",
				"snippet":   "New mail",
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
		Interval:   30 * time.Second,
		MaxBackoff: 10 * time.Minute,
		Now:        func() time.Time { return now },
	}

	targets, err := cp.PollTargets(context.Background())
	if err != nil || len(targets) != 1 {
		t.Fatalf("PollTargets: targets=%+v err=%v", targets, err)
	}
	target := targets[0]

	// Seed cursor to 100.
	seedRes, err := poller.PollOnce(context.Background(), target)
	if err != nil || !seedRes.Seeded || seedRes.NextCursor != "100" {
		t.Fatalf("seed failed: res=%+v err=%v", seedRes, err)
	}

	// Advance past PollInterval and trigger trigger_not_found from Service.Accept.
	now = now.Add(31 * time.Second)
	deleteSubOnHistory.Store(true)
	_, err = poller.PollOnce(context.Background(), target)
	var te *Error
	if !errors.As(err, &te) || te.Code != "trigger_not_found" {
		t.Fatalf("expected trigger_not_found from Accept, got %v", err)
	}

	cur, ok, err := svc.GetPollCursor(context.Background(), ep.Org, target.cursorKey())
	if err != nil || !ok {
		t.Fatalf("GetPollCursor: ok=%v err=%v", ok, err)
	}
	if cur.Cursor != "100" || cur.ConsecutiveFailures != 1 || cur.LastError != "trigger_not_found" {
		t.Fatalf("unexpected cursor after trigger_not_found: %+v", cur)
	}
	if gotWait := cur.NextPollAt.Sub(now); gotWait != 30*time.Second {
		t.Fatalf("expected 30s backoff in NextPollAt, got %v", gotWait)
	}

	// Even if a subscription is re-bound immediately, 5 subsequent 1s ticks must
	// honor NextPollAt and trigger ZERO extra token fetches or Gmail reads.
	rebound, err := svc.Create(context.Background(), scope, []byte(`{"connectorId":"gmail","event":"new_email"}`))
	if err != nil {
		t.Fatalf("re-create subscription: %v", err)
	}
	subIDMu.Lock()
	currentSubID = rebound.ID
	subIDMu.Unlock()

	tokensAfterFail := tokenFetches.Load()
	historyAfterFail := historyReads.Load()
	messagesAfterFail := messageReads.Load()

	for i := 0; i < 5; i++ {
		now = now.Add(time.Second)
		res, err := poller.PollOnce(context.Background(), target)
		if err != nil || !res.SkippedNotDue {
			t.Fatalf("tick %d during backoff: expected SkippedNotDue=true err=nil, got %+v err=%v", i, res, err)
		}
	}
	if tokenFetches.Load() != tokensAfterFail || historyReads.Load() != historyAfterFail || messageReads.Load() != messagesAfterFail {
		t.Fatalf("hot-loop detected during backoff: tokens %d->%d history %d->%d messages %d->%d",
			tokensAfterFail, tokenFetches.Load(),
			historyAfterFail, historyReads.Load(),
			messagesAfterFail, messageReads.Load(),
		)
	}

	// After first backoff expires, a second Accept trigger_not_found escalates to 60s exponential backoff.
	now = cur.NextPollAt.Add(time.Second)
	deleteSubOnHistory.Store(true)
	_, err = poller.PollOnce(context.Background(), target)
	if !errors.As(err, &te) || te.Code != "trigger_not_found" {
		t.Fatalf("expected second trigger_not_found, got %v", err)
	}
	cur2, ok, err := svc.GetPollCursor(context.Background(), ep.Org, target.cursorKey())
	if err != nil || !ok || cur2.ConsecutiveFailures != 2 || cur2.NextPollAt.Sub(now) != 60*time.Second {
		t.Fatalf("expected 60s exponential backoff on 2nd failure, got %+v err=%v", cur2, err)
	}
}

func TestPollerRunCachesPollTargetsAndBacksOffOnErrors(t *testing.T) {
	const channelSecret = "synthetic-refresh-channel-secret"

	waitForCalls := func(t *testing.T, counter *atomic.Int32, want int32) {
		t.Helper()
		deadline := time.Now().Add(2 * time.Second)
		for time.Now().Before(deadline) {
			if counter.Load() >= want {
				return
			}
			time.Sleep(5 * time.Millisecond)
		}
		t.Fatalf("timed out waiting for PollTargets calls >= %d, got %d", want, counter.Load())
	}

	t.Run("caches targets on slower cadence instead of every 1s tick", func(t *testing.T) {
		var calls atomic.Int32
		django := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.URL.Path != PollTargetsPath || r.Header.Get(InternalSecretHeader) != channelSecret {
				w.WriteHeader(http.StatusUnauthorized)
				return
			}
			calls.Add(1)
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(map[string]any{"targets": []any{}})
		}))
		defer django.Close()

		var clockMu sync.Mutex
		curTime := time.Date(2026, 12, 19, 10, 0, 0, 0, time.UTC)
		nowFn := func() time.Time {
			clockMu.Lock()
			defer clockMu.Unlock()
			return curTime
		}
		advance := func(d time.Duration) {
			clockMu.Lock()
			curTime = curTime.Add(d)
			clockMu.Unlock()
		}

		cp, err := NewHTTPPollControlPlane(HTTPPollControlPlaneOptions{BaseURL: django.URL, Secret: channelSecret, Now: nowFn})
		if err != nil {
			t.Fatal(err)
		}
		svc := &Service{Store: &subscriptionMemory{rows: map[string][]byte{}}, Codec: &subscriptionCodec{}, Now: nowFn}
		poller := &Poller{
			Service:               svc,
			Targets:               cp,
			TickInterval:          5 * time.Millisecond,
			TargetRefreshInterval: 60 * time.Second,
			Now:                   nowFn,
		}

		ctx, cancel := context.WithCancel(context.Background())
		done := make(chan struct{})
		go func() {
			poller.Run(ctx)
			close(done)
		}()

		waitForCalls(t, &calls, 1)
		// Advance fake clock 1s at a time across 5 ticks (5s total < 60s refresh cadence).
		for i := 0; i < 5; i++ {
			advance(time.Second)
			time.Sleep(15 * time.Millisecond)
		}
		if got := calls.Load(); got != 1 {
			cancel()
			<-done
			t.Fatalf("expected PollTargets cached during 60s refresh window, got %d calls", got)
		}

		// Crossing 60s triggers the next refresh.
		advance(56 * time.Second)
		waitForCalls(t, &calls, 2)
		cancel()
		<-done
	})

	t.Run("exponential backoff on 500 and 401 PollTargets errors", func(t *testing.T) {
		for _, statusCode := range []int{http.StatusInternalServerError, http.StatusUnauthorized} {
			statusCode := statusCode
			t.Run(http.StatusText(statusCode), func(t *testing.T) {
				var calls atomic.Int32
				var mode atomic.Int32
				mode.Store(int32(statusCode))

				django := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					calls.Add(1)
					m := int(mode.Load())
					if m != http.StatusOK {
						w.WriteHeader(m)
						return
					}
					w.Header().Set("Content-Type", "application/json")
					_ = json.NewEncoder(w).Encode(map[string]any{"targets": []any{}})
				}))
				defer django.Close()

				var clockMu sync.Mutex
				curTime := time.Date(2026, 12, 19, 10, 0, 0, 0, time.UTC)
				nowFn := func() time.Time {
					clockMu.Lock()
					defer clockMu.Unlock()
					return curTime
				}
				setTime := func(ts time.Time) {
					clockMu.Lock()
					curTime = ts
					clockMu.Unlock()
				}

				t0 := curTime
				cp, err := NewHTTPPollControlPlane(HTTPPollControlPlaneOptions{BaseURL: django.URL, Secret: channelSecret, Now: nowFn})
				if err != nil {
					t.Fatal(err)
				}
				svc := &Service{Store: &subscriptionMemory{rows: map[string][]byte{}}, Codec: &subscriptionCodec{}, Now: nowFn}
				poller := &Poller{
					Service:               svc,
					Targets:               cp,
					TickInterval:          5 * time.Millisecond,
					TargetRefreshInterval: 30 * time.Second,
					MaxBackoff:            5 * time.Minute,
					Now:                   nowFn,
				}

				ctx, cancel := context.WithCancel(context.Background())
				done := make(chan struct{})
				go func() {
					poller.Run(ctx)
					close(done)
				}()

				// Failure 1 at t0 -> backs off 30s (next retry at t0 + 30s).
				waitForCalls(t, &calls, 1)
				setTime(t0.Add(29 * time.Second))
				time.Sleep(30 * time.Millisecond)
				if got := calls.Load(); got != 1 {
					cancel()
					<-done
					t.Fatalf("expected backoff before +30s on HTTP %d, got %d calls", statusCode, got)
				}

				// Failure 2 at t0 + 30s -> doubles backoff to 60s (next retry at t0 + 90s).
				setTime(t0.Add(30 * time.Second))
				waitForCalls(t, &calls, 2)
				setTime(t0.Add(89 * time.Second))
				time.Sleep(30 * time.Millisecond)
				if got := calls.Load(); got != 2 {
					cancel()
					<-done
					t.Fatalf("expected 60s exponential backoff before +90s on HTTP %d, got %d calls", statusCode, got)
				}

				// Recovery at t0 + 90s resets cadence to 30s.
				mode.Store(http.StatusOK)
				setTime(t0.Add(90 * time.Second))
				waitForCalls(t, &calls, 3)

				setTime(t0.Add(119 * time.Second))
				time.Sleep(30 * time.Millisecond)
				if got := calls.Load(); got != 3 {
					cancel()
					<-done
					t.Fatalf("expected normal 30s cadence after recovery, got %d calls", got)
				}
				setTime(t0.Add(120 * time.Second))
				waitForCalls(t, &calls, 4)

				cancel()
				<-done
			})
		}
	})
}

func TestHTTPPollControlPlaneEndToEndSurvivesOAuthTokenRefresh(t *testing.T) {
	const (
		channelSecret = "synthetic-refresh-e2e-channel-secret"
		tokenV1       = "synthetic-gmail-token-before-refresh"
		tokenV2       = "synthetic-gmail-token-after-refresh"
	)

	ep := Endpoint{
		Org:         "org-gmail-refresh-e2e",
		Account:     "cred-row-uuid-1",
		ConnectorID: "gmail",
		ProviderID:  "gmail",
		ID:          "poll-gmail-cred-row-uuid-1",
		KeyEpoch:    "cred-cred-row-uuid-1",
		Event:       "new_email",
	}

	var mu sync.Mutex
	credVersion := 1
	currentToken := tokenV1
	currentKeyEpoch := ep.KeyEpoch
	var seenTokens []string

	django := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get(InternalSecretHeader) != channelSecret {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		mu.Lock()
		ver := credVersion
		tok := currentToken
		ke := currentKeyEpoch
		mu.Unlock()

		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case PollTargetsPath:
			// KeyEpoch stays tied to credential row identity across OAuth token refreshes,
			// even while credential_version increments on every hourly refresh.
			_ = json.NewEncoder(w).Encode(map[string]any{
				"targets": []map[string]any{
					{
						"org_id":                ep.Org,
						"account":               ep.Account,
						"connector_id":          ep.ConnectorID,
						"provider_id":           ep.ProviderID,
						"endpoint_id":           ep.ID,
						"key_epoch":             ke,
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
				"access_token":       tok,
				"token_type":         "Bearer",
				"expires_at":         "2026-12-19T12:00:00Z",
				"credential_version": ver,
			})
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer django.Close()

	var gmailReads atomic.Int32
	gmail := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gmailReads.Add(1)
		mu.Lock()
		wantAuth := "Bearer " + currentToken
		seenTokens = append(seenTokens, r.Header.Get("Authorization"))
		mu.Unlock()
		if r.Header.Get("Authorization") != wantAuth {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/gmail/v1/users/me/profile":
			_ = json.NewEncoder(w).Encode(map[string]any{"emailAddress": "bot@example.com", "historyId": "100"})
		case "/gmail/v1/users/me/history":
			switch r.URL.Query().Get("startHistoryId") {
			case "100":
				_ = json.NewEncoder(w).Encode(map[string]any{
					"historyId": "101",
					"history": []map[string]any{
						{"id": "101", "messagesAdded": []map[string]any{{"message": map[string]any{"id": "msg-1", "threadId": "thr-1"}}}},
					},
				})
			case "101":
				_ = json.NewEncoder(w).Encode(map[string]any{
					"historyId": "102",
					"history": []map[string]any{
						{"id": "102", "messagesAdded": []map[string]any{{"message": map[string]any{"id": "msg-2", "threadId": "thr-2"}}}},
					},
				})
			default:
				_ = json.NewEncoder(w).Encode(map[string]any{"historyId": r.URL.Query().Get("startHistoryId")})
			}
		case "/gmail/v1/users/me/messages/msg-1":
			_ = json.NewEncoder(w).Encode(map[string]any{"id": "msg-1", "threadId": "thr-1", "historyId": "101", "snippet": "First"})
		case "/gmail/v1/users/me/messages/msg-2":
			_ = json.NewEncoder(w).Encode(map[string]any{"id": "msg-2", "threadId": "thr-2", "historyId": "102", "snippet": "Second"})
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

	// Seed cursor.
	targets0, err := cp.PollTargets(context.Background())
	if err != nil || len(targets0) != 1 {
		t.Fatalf("seed PollTargets = %+v, err=%v", targets0, err)
	}
	resSeed, err := poller.PollOnce(context.Background(), targets0[0])
	if err != nil || !resSeed.Seeded || resSeed.NextCursor != "100" {
		t.Fatalf("seed PollOnce = %+v, err=%v", resSeed, err)
	}

	// Poll 1 before OAuth token refresh: Accepted == 1.
	now = now.Add(2 * time.Second)
	targets1, err := cp.PollTargets(context.Background())
	if err != nil || len(targets1) != 1 {
		t.Fatalf("poll 1 PollTargets = %+v, err=%v", targets1, err)
	}
	res1, err := poller.PollOnce(context.Background(), targets1[0])
	if err != nil || res1.Accepted != 1 || res1.SkippedUnbound || res1.NextCursor != "101" {
		t.Fatalf("poll 1 before refresh = %+v, err=%v", res1, err)
	}

	// Simulate hourly OAuth access-token refresh: credential.version increments
	// (1 -> 2) and bearer token rotates, while key_epoch stays stable.
	mu.Lock()
	credVersion++
	currentToken = tokenV2
	mu.Unlock()

	// Poll 2 after token refresh: re-fetches PollTargets from control plane and
	// MUST still deliver (Accepted == 1, SkippedUnbound == false).
	now = now.Add(2 * time.Second)
	targets2, err := cp.PollTargets(context.Background())
	if err != nil || len(targets2) != 1 {
		t.Fatalf("poll 2 PollTargets = %+v, err=%v", targets2, err)
	}
	if targets2[0].Endpoint.KeyEpoch != ep.KeyEpoch {
		t.Fatalf("key_epoch drifted across token refresh: got %q want %q", targets2[0].Endpoint.KeyEpoch, ep.KeyEpoch)
	}
	res2, err := poller.PollOnce(context.Background(), targets2[0])
	if err != nil || res2.Accepted != 1 || res2.SkippedUnbound || res2.NextCursor != "102" {
		t.Fatalf("poll 2 after token refresh = %+v, err=%v", res2, err)
	}

	mu.Lock()
	gotRefreshToken := false
	for _, tok := range seenTokens {
		if tok == "Bearer "+tokenV2 {
			gotRefreshToken = true
			break
		}
	}
	mu.Unlock()
	if !gotRefreshToken {
		t.Fatalf("expected Gmail to receive refreshed token after version bump")
	}

	// Simulate credential replacement/reconnect (new key_epoch): old bound endpoint
	// is no longer matched and skips cleanly without extra Gmail reads.
	readsBeforeReconnect := gmailReads.Load()
	mu.Lock()
	currentKeyEpoch = "cred-cred-row-uuid-2"
	mu.Unlock()
	now = now.Add(2 * time.Second)
	targets3, err := cp.PollTargets(context.Background())
	if err != nil || len(targets3) != 1 {
		t.Fatalf("post-reconnect PollTargets = %+v, err=%v", targets3, err)
	}
	res3, err := poller.PollOnce(context.Background(), targets3[0])
	if err != nil || !res3.SkippedUnbound || res3.Accepted != 0 {
		t.Fatalf("post-reconnect PollOnce = %+v, err=%v", res3, err)
	}
	if gmailReads.Load() != readsBeforeReconnect {
		t.Fatalf("expected 0 extra Gmail reads for replaced key_epoch, got %d", gmailReads.Load()-readsBeforeReconnect)
	}
}
