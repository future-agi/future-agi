package auth

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"errors"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/metadata"
	"google.golang.org/grpc/status"
)

// Synthetic credentials and project name: none of them may appear in a log.
const (
	refusalAPIKey    = "synthetic-api-key-0001"
	refusalSecretKey = "synthetic-secret-0001"
	refusalProject   = "synthetic-project-name"
	refusalUserAgent = "test-exporter/" + refusalAPIKey + "/" + refusalSecretKey + "/" + refusalProject
)

func newRefusalTestAuthenticator(keys *fakeKeyValidator, logs *bytes.Buffer) *Authenticator {
	return &Authenticator{
		cache: newCache(5*time.Minute, time.Hour),
		keys:  keys,
		log:   slog.New(slog.NewTextHandler(logs, nil)),
	}
}

func refusalRequest(apiKey, secretKey string) *http.Request {
	req := httptest.NewRequest(http.MethodPost, "/v1/traces", nil)
	if apiKey != "" {
		req.Header.Set("X-Api-Key", apiKey)
	}
	if secretKey != "" {
		req.Header.Set("X-Secret-Key", secretKey)
	}
	req.Header.Set(ProjectNameHeader, refusalProject)
	req.Header.Set("User-Agent", refusalUserAgent)
	return req
}

func serveRefusal(t *testing.T, a *Authenticator, req *http.Request) int {
	t.Helper()
	rec := httptest.NewRecorder()
	a.HTTPMiddleware(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {
		t.Fatal("handler must not run for a refused request")
	})).ServeHTTP(rec, req)
	return rec.Code
}

// assertNoSecrets fails when the log carries a credential or the project
// header value.
func assertNoSecrets(t *testing.T, logs string) {
	t.Helper()
	for field, marker := range map[string]string{
		"api_key": refusalAPIKey, "secret_key": refusalSecretKey, "project": refusalProject, "user_agent": "user_agent=",
	} {
		if strings.Contains(logs, marker) {
			t.Errorf("log exposes %s", field)
		}
	}
}

func assertLogHas(t *testing.T, logs string, want ...string) {
	t.Helper()
	for _, w := range want {
		if !strings.Contains(logs, w) {
			field, _, _ := strings.Cut(w, "=")
			t.Errorf("missing or incorrect log field %s", field)
		}
	}
}

func TestKeyFingerprintStableAndSecretIndependent(t *testing.T) {
	fp := KeyFingerprint(refusalAPIKey)
	if len(fp) != 12 {
		t.Fatalf("fingerprint length = %d, want 12", len(fp))
	}
	if _, err := hex.DecodeString(fp); err != nil {
		t.Fatal("fingerprint is not hex")
	}
	if again := KeyFingerprint(refusalAPIKey); again != fp {
		t.Fatal("fingerprint changed for the same key")
	}
	// It is the prefix of sha256(api_key) alone, as the documented lookup
	// computes it, so the secret sent with the key never changes it.
	sum := sha256.Sum256([]byte(refusalAPIKey))
	if want := hex.EncodeToString(sum[:])[:12]; fp != want {
		t.Fatal("fingerprint does not match the SHA-256 prefix")
	}
	if fp == KeyFingerprint("synthetic-api-key-0002") {
		t.Fatal("two keys share a fingerprint")
	}
	if strings.Contains(fp, refusalAPIKey) || strings.HasPrefix(CacheKey(refusalAPIKey, refusalSecretKey), fp) {
		t.Fatal("the fingerprint must not be the key or the cache key")
	}
	if got := KeyFingerprint(""); got != "" {
		t.Fatal("empty key has a fingerprint")
	}
}

func TestHTTPMiddlewareInvalidKeyLogsFingerprint(t *testing.T) {
	var logs bytes.Buffer
	a := newRefusalTestAuthenticator(&fakeKeyValidator{}, &logs)

	if code := serveRefusal(t, a, refusalRequest(refusalAPIKey, refusalSecretKey)); code != http.StatusUnauthorized {
		t.Fatalf("status = %d, want 401", code)
	}
	assertLogHas(t, logs.String(), `msg="http auth failed"`, "transport=http", "reason=invalid_key",
		"key_fp="+KeyFingerprint(refusalAPIKey), "has_project_header=true")
	assertNoSecrets(t, logs.String())
	if got := a.AuthSnapshot(); got.HTTP != (RefusalCounts{InvalidKey: 1}) || got.GRPC != (RefusalCounts{}) {
		t.Errorf("refusals = %+v, want 1 HTTP invalid key", got)
	}
}

func TestHTTPMiddlewareBasicAuthInvalidKeyLogsFingerprint(t *testing.T) {
	var logs bytes.Buffer
	a := newRefusalTestAuthenticator(&fakeKeyValidator{}, &logs)
	req := refusalRequest("", "")
	req.SetBasicAuth(refusalAPIKey, refusalSecretKey)
	req.Header.Del(ProjectNameHeader)

	if code := serveRefusal(t, a, req); code != http.StatusUnauthorized {
		t.Fatalf("status = %d, want 401", code)
	}
	assertLogHas(t, logs.String(), "key_fp="+KeyFingerprint(refusalAPIKey), "has_project_header=false")
	assertNoSecrets(t, logs.String())
}

func TestGRPCInterceptorInvalidKeyLogsFingerprint(t *testing.T) {
	var logs bytes.Buffer
	a := newRefusalTestAuthenticator(&fakeKeyValidator{}, &logs)
	// gRPC clients may name the project with the alias header.
	ctx := metadata.NewIncomingContext(context.Background(), metadata.New(map[string]string{
		"x-api-key":       refusalAPIKey,
		"x-secret-key":    refusalSecretKey,
		"fi-project-name": refusalProject,
		"user-agent":      refusalUserAgent,
	}))

	_, err := a.GRPCInterceptor()(ctx, nil, &grpc.UnaryServerInfo{}, func(context.Context, any) (any, error) {
		t.Fatal("handler must not run for a refused call")
		return nil, nil
	})
	if status.Code(err) != codes.Unauthenticated {
		t.Fatalf("err = %v, want UNAUTHENTICATED", err)
	}
	assertLogHas(t, logs.String(), `msg="grpc auth failed"`, "transport=grpc", "reason=invalid_key",
		"key_fp="+KeyFingerprint(refusalAPIKey), "has_project_header=true")
	assertNoSecrets(t, logs.String())
	if got := a.AuthSnapshot(); got.GRPC != (RefusalCounts{InvalidKey: 1}) || got.HTTP != (RefusalCounts{}) {
		t.Errorf("refusals = %+v, want 1 gRPC invalid key", got)
	}
}

// An expired key is counted as expired, not invalid, whether the lookup or the
// cache refused it.
func TestExpiredKeyRefusalsAreCounted(t *testing.T) {
	t.Run("lookup", func(t *testing.T) {
		var logs bytes.Buffer
		a := newRefusalTestAuthenticator(&fakeKeyValidator{err: ErrKeyExpired}, &logs)
		if code := serveRefusal(t, a, refusalRequest(refusalAPIKey, refusalSecretKey)); code != http.StatusUnauthorized {
			t.Fatalf("status = %d, want 401", code)
		}
		if got := a.AuthSnapshot().HTTP; got != (RefusalCounts{ExpiredKey: 1}) {
			t.Errorf("refusals = %+v, want 1 expired key", got)
		}
		assertLogHas(t, logs.String(), "reason=expired_key", "key_fp="+KeyFingerprint(refusalAPIKey))
		assertNoSecrets(t, logs.String())
	})
	t.Run("cached", func(t *testing.T) {
		var logs bytes.Buffer
		a := newExpiryTestAuthenticator(refusalAPIKey, refusalSecretKey, timePtr(time.Now().Add(-time.Minute)))
		a.log = slog.New(slog.NewTextHandler(&logs, nil))
		if code := serveRefusal(t, a, refusalRequest(refusalAPIKey, refusalSecretKey)); code != http.StatusUnauthorized {
			t.Fatalf("status = %d, want 401", code)
		}
		ctx := metadata.NewIncomingContext(context.Background(), metadata.New(map[string]string{
			"x-api-key": refusalAPIKey, "x-secret-key": refusalSecretKey,
		}))
		a.cache.putPositive(CacheKey(refusalAPIKey, refusalSecretKey), &ResolveResult{
			OrgID: "org-exp", WorkspaceID: "ws-exp", ExpiresAt: timePtr(time.Now().Add(-time.Minute)),
		})
		if _, err := a.AuthenticateGRPC(ctx); status.Code(err) != codes.Unauthenticated {
			t.Fatalf("err = %v, want UNAUTHENTICATED", err)
		}
		got := a.AuthSnapshot()
		if got.HTTP != (RefusalCounts{ExpiredKey: 1}) || got.GRPC != (RefusalCounts{ExpiredKey: 1}) {
			t.Errorf("refusals = %+v, want 1 expired key per transport", got)
		}
		assertNoSecrets(t, logs.String())
	})
}

// A request without credentials is counted every time but logged at most once
// a second, with the number of lines held back: the middleware wraps every
// path, so scanners would otherwise add a line per request.
func TestHTTPMiddlewareMissingCredentialsCountedAndSampled(t *testing.T) {
	var logs bytes.Buffer
	a := newRefusalTestAuthenticator(&fakeKeyValidator{}, &logs)
	now := time.Date(2026, 1, 2, 3, 4, 5, 0, time.UTC)
	a.clock = func() time.Time { return now }

	// The first request sends a key without its secret: its fingerprint is
	// logged.
	if code := serveRefusal(t, a, refusalRequest(refusalAPIKey, "")); code != http.StatusUnauthorized {
		t.Fatalf("status = %d, want 401", code)
	}
	for i := 0; i < 2; i++ {
		if code := serveRefusal(t, a, refusalRequest("", "")); code != http.StatusUnauthorized {
			t.Fatalf("status = %d, want 401", code)
		}
	}
	if n := strings.Count(logs.String(), "reason=missing_credentials"); n != 1 {
		t.Fatalf("logged %d lines for 3 refusals within a second, want 1", n)
	}
	assertLogHas(t, logs.String(), `msg="http auth failed"`, "transport=http",
		"key_fp="+KeyFingerprint(refusalAPIKey), "has_project_header=true", "suppressed=0")

	now = now.Add(2 * time.Second)
	if code := serveRefusal(t, a, refusalRequest("", "")); code != http.StatusUnauthorized {
		t.Fatalf("status = %d, want 401", code)
	}
	if n := strings.Count(logs.String(), "reason=missing_credentials"); n != 2 {
		t.Fatalf("logged %d lines, want 2 once a second passed", n)
	}
	assertLogHas(t, logs.String(), "suppressed=2")
	assertNoSecrets(t, logs.String())
	if got := a.AuthSnapshot().HTTP; got != (RefusalCounts{MissingCredentials: 4}) {
		t.Errorf("refusals = %+v, want 4 missing credentials", got)
	}
}

// Each refusal increments only its own counter, and a failure to check a key
// (503 / UNAVAILABLE) is not a refusal.
func TestAuthSnapshotCountsRefusals(t *testing.T) {
	var logs bytes.Buffer
	keys := &fakeKeyValidator{}
	a := newRefusalTestAuthenticator(keys, &logs)
	grpcCall := func(md map[string]string) codes.Code {
		_, err := a.AuthenticateGRPC(metadata.NewIncomingContext(context.Background(), metadata.New(md)))
		return status.Code(err)
	}
	full := map[string]string{"x-api-key": refusalAPIKey, "x-secret-key": refusalSecretKey}

	// An unknown key per transport, a missing secret per transport and a
	// gRPC call without metadata.
	serveRefusal(t, a, refusalRequest(refusalAPIKey, refusalSecretKey))
	serveRefusal(t, a, refusalRequest("", ""))
	grpcCall(full)
	grpcCall(map[string]string{"x-api-key": refusalAPIKey})
	if _, err := a.AuthenticateGRPC(context.Background()); status.Code(err) != codes.Unauthenticated {
		t.Fatalf("no metadata: %v, want UNAUTHENTICATED", err)
	}
	// An expired key per transport.
	keys.err = ErrKeyExpired
	serveRefusal(t, a, refusalRequest(refusalAPIKey, refusalSecretKey))
	grpcCall(full)
	// The key cannot be checked: not a refusal.
	keys.err = errors.New("database unavailable")
	if code := serveRefusal(t, a, refusalRequest(refusalAPIKey, refusalSecretKey)); code != http.StatusServiceUnavailable {
		t.Fatalf("infrastructure failure: status %d, want 503", code)
	}
	if code := grpcCall(full); code != codes.Unavailable {
		t.Fatalf("infrastructure failure: code %v, want UNAVAILABLE", code)
	}

	want := AuthSnapshot{Enabled: true,
		HTTP: RefusalCounts{InvalidKey: 1, ExpiredKey: 1, MissingCredentials: 1},
		GRPC: RefusalCounts{InvalidKey: 1, ExpiredKey: 1, MissingCredentials: 2}}
	if got := a.AuthSnapshot(); got != want {
		t.Errorf("refusals = %+v, want %+v", got, want)
	}
	assertNoSecrets(t, logs.String())
}

// With auth disabled (a nil Authenticator) the snapshot reports auth off and
// counting does nothing.
func TestAuthSnapshotNilAuthenticator(t *testing.T) {
	var a *Authenticator
	a.CountMissingGRPCCredentials()
	if got := a.AuthSnapshot(); got != (AuthSnapshot{}) {
		t.Fatalf("nil authenticator snapshot = %+v, want zero", got)
	}
	var zero Authenticator
	zero.CountMissingGRPCCredentials()
	if got := zero.AuthSnapshot(); !got.Enabled || got.GRPC.MissingCredentials != 1 {
		t.Fatalf("snapshot = %+v, want enabled with 1 gRPC missing credentials", got)
	}
}

func TestMissingGRPCCredentialsHintOmitsUserAgent(t *testing.T) {
	// Only the User-Agent contains the protected values.
	md := metadata.Pairs("user-agent", refusalUserAgent)
	var logs bytes.Buffer
	log := slog.New(slog.NewTextHandler(&logs, nil))
	log.Warn("refused", MissingGRPCCredentialsHint(md)...)
	assertLogHas(t, logs.String(), "has_project_header=false")
	assertNoSecrets(t, logs.String())
}

// One API key yields the same fingerprint regardless of header slot ordering
// (empty leading slots in X-Api-Key, Authorization, or gRPC metadata).
func TestKeyFingerprintConsistentAcrossHeaderSlots(t *testing.T) {
	wantFP := "key_fp=" + KeyFingerprint(refusalAPIKey)

	t.Run("http x-api-key after empty slot", func(t *testing.T) {
		var logs bytes.Buffer
		a := newRefusalTestAuthenticator(&fakeKeyValidator{}, &logs)
		req := httptest.NewRequest(http.MethodPost, "/v1/traces", nil)
		req.Header["X-Api-Key"] = []string{"", refusalAPIKey}
		req.Header["X-Secret-Key"] = []string{"", refusalSecretKey}
		if code := serveRefusal(t, a, req); code != http.StatusUnauthorized {
			t.Fatalf("status = %d, want 401", code)
		}
		assertLogHas(t, logs.String(), "reason=invalid_key", wantFP)
		assertNoSecrets(t, logs.String())
	})

	t.Run("http basic auth after empty authorization slot", func(t *testing.T) {
		var logs bytes.Buffer
		a := newRefusalTestAuthenticator(&fakeKeyValidator{}, &logs)
		req := httptest.NewRequest(http.MethodPost, "/v1/traces", nil)
		encoded := base64.StdEncoding.EncodeToString([]byte(refusalAPIKey + ":" + refusalSecretKey))
		req.Header["Authorization"] = []string{"", "Basic " + encoded}
		if code := serveRefusal(t, a, req); code != http.StatusUnauthorized {
			t.Fatalf("status = %d, want 401", code)
		}
		assertLogHas(t, logs.String(), "reason=invalid_key", wantFP)
		assertNoSecrets(t, logs.String())
	})

	t.Run("http missing secret with x-api-key after empty slot", func(t *testing.T) {
		var logs bytes.Buffer
		a := newRefusalTestAuthenticator(&fakeKeyValidator{}, &logs)
		req := httptest.NewRequest(http.MethodPost, "/v1/traces", nil)
		req.Header["X-Api-Key"] = []string{"", refusalAPIKey}
		if code := serveRefusal(t, a, req); code != http.StatusUnauthorized {
			t.Fatalf("status = %d, want 401", code)
		}
		assertLogHas(t, logs.String(), "reason=missing_credentials", wantFP)
		assertNoSecrets(t, logs.String())
	})

	t.Run("grpc metadata after empty slot", func(t *testing.T) {
		var logs bytes.Buffer
		a := newRefusalTestAuthenticator(&fakeKeyValidator{}, &logs)
		md := metadata.Pairs(
			"x-api-key", "",
			"x-api-key", refusalAPIKey,
			"x-secret-key", "",
			"x-secret-key", refusalSecretKey,
		)
		ctx := metadata.NewIncomingContext(context.Background(), md)
		if _, err := a.AuthenticateGRPC(ctx); status.Code(err) != codes.Unauthenticated {
			t.Fatalf("err = %v, want UNAUTHENTICATED", err)
		}
		assertLogHas(t, logs.String(), "reason=invalid_key", wantFP)
		assertNoSecrets(t, logs.String())

		var hintLogs bytes.Buffer
		slog.New(slog.NewTextHandler(&hintLogs, nil)).Warn("refused", MissingGRPCCredentialsHint(md)...)
		assertLogHas(t, hintLogs.String(), wantFP)
		assertNoSecrets(t, hintLogs.String())
	})
}

// Invalid-key and expired-key refusals are counted on every request but logged
// at most once per second per transport and reason, with the suppressed count.
func TestInvalidAndExpiredKeyRefusalsAreCountedAndSampled(t *testing.T) {
	cases := []struct {
		name      string
		err       error
		reasonStr string
		wantHTTP  RefusalCounts
		wantGRPC  RefusalCounts
	}{
		{
			name:      "invalid_key",
			err:       ErrUnauthenticated,
			reasonStr: "reason=invalid_key",
			wantHTTP:  RefusalCounts{InvalidKey: 4},
			wantGRPC:  RefusalCounts{InvalidKey: 4},
		},
		{
			name:      "expired_key",
			err:       ErrKeyExpired,
			reasonStr: "reason=expired_key",
			wantHTTP:  RefusalCounts{ExpiredKey: 4},
			wantGRPC:  RefusalCounts{ExpiredKey: 4},
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			var logs bytes.Buffer
			a := newRefusalTestAuthenticator(&fakeKeyValidator{err: tc.err}, &logs)
			now := time.Date(2026, 1, 2, 3, 4, 5, 0, time.UTC)
			a.clock = func() time.Time { return now }

			md := metadata.New(map[string]string{
				"x-api-key": refusalAPIKey, "x-secret-key": refusalSecretKey,
			})
			grpcCtx := metadata.NewIncomingContext(context.Background(), md)

			for i := 0; i < 3; i++ {
				if code := serveRefusal(t, a, refusalRequest(refusalAPIKey, refusalSecretKey)); code != http.StatusUnauthorized {
					t.Fatalf("http status = %d, want 401", code)
				}
				if _, err := a.AuthenticateGRPC(grpcCtx); status.Code(err) != codes.Unauthenticated {
					t.Fatalf("grpc err = %v, want UNAUTHENTICATED", err)
				}
			}
			if n := strings.Count(logs.String(), tc.reasonStr); n != 2 {
				t.Fatalf("logged %d lines for 6 refusals (3 http + 3 grpc) within a second, want 2", n)
			}
			assertLogHas(t, logs.String(), "suppressed=0")

			now = now.Add(2 * time.Second)
			if code := serveRefusal(t, a, refusalRequest(refusalAPIKey, refusalSecretKey)); code != http.StatusUnauthorized {
				t.Fatalf("http status = %d, want 401", code)
			}
			if _, err := a.AuthenticateGRPC(grpcCtx); status.Code(err) != codes.Unauthenticated {
				t.Fatalf("grpc err = %v, want UNAUTHENTICATED", err)
			}
			if n := strings.Count(logs.String(), tc.reasonStr); n != 4 {
				t.Fatalf("logged %d lines after advancing clock, want 4", n)
			}
			assertLogHas(t, logs.String(), "suppressed=2")
			assertNoSecrets(t, logs.String())

			snap := a.AuthSnapshot()
			if snap.HTTP != tc.wantHTTP || snap.GRPC != tc.wantGRPC {
				t.Errorf("snapshot = %+v, want HTTP=%+v GRPC=%+v", snap, tc.wantHTTP, tc.wantGRPC)
			}
		})
	}
}
