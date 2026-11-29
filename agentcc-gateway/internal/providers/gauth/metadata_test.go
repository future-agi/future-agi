package gauth

import (
	"bytes"
	"fmt"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func TestMetadataTokenRefresh(t *testing.T) {
	t.Setenv("GOOGLE_APPLICATION_CREDENTIALS", "")
	var hits atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet || r.URL.Path != "/computeMetadata/v1/instance/service-accounts/default/token" || r.Header.Get("Metadata-Flavor") != "Google" || r.URL.Query().Get("scopes") != ScopeCloudPlatform {
			t.Error("unexpected metadata request")
		}
		_, _ = fmt.Fprintf(w, `{"access_token":"fixture-%d","expires_in":3600}`, hits.Add(1))
	}))
	defer server.Close()
	t.Setenv("GCE_METADATA_HOST", server.Listener.Addr().String())
	tp, err := NewTokenProvider("", ScopeCloudPlatform)
	if err != nil {
		t.Fatal(err)
	}
	before := time.Now()
	first, cached := tp.Token(), tp.Token()
	if first != "fixture-1" || cached != first || hits.Load() != 1 {
		t.Fatal("expected one exchange and a cache hit")
	}
	if tp.tokenExpiry.Before(before.Add(3540*time.Second)) || tp.tokenExpiry.After(time.Now().Add(3540*time.Second)) {
		t.Error("expected the existing 60 second refresh margin")
	}
	tp.tokenExpiry = time.Now().Add(-time.Second)
	if tp.Token() != "fixture-2" || hits.Load() != 2 {
		t.Error("expected refresh after expiry")
	}
}

func TestMetadataFailureBackoff(t *testing.T) {
	t.Setenv("GOOGLE_APPLICATION_CREDENTIALS", "")
	var hits atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.RawQuery != "" {
			t.Error("scope should be omitted")
		}
		if hits.Add(1) == 1 {
			http.Error(w, "fixture-sensitive-body", http.StatusForbidden)
			return
		}
		_, _ = fmt.Fprint(w, `{"access_token":"recovered","expires_in":120}`)
	}))
	defer server.Close()
	t.Setenv("GCE_METADATA_HOST", server.Listener.Addr().String())
	var logs bytes.Buffer
	original := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&logs, nil)))
	t.Cleanup(func() { slog.SetDefault(original) })
	tp, err := NewTokenProvider("", "")
	if err != nil {
		t.Fatal(err)
	}
	first, backedOff := tp.Token(), tp.Token()
	if first != "" || backedOff != "" || hits.Load() != 1 {
		t.Fatal("failed exchange was not cached")
	}
	if !strings.Contains(logs.String(), "metadata") || strings.Contains(logs.String(), "fixture-sensitive-body") {
		t.Fatal("expected a metadata diagnostic without the response body")
	}
	tp.failedAt = time.Now().Add(-failedExchangeBackoff)
	if tp.Token() != "recovered" || hits.Load() != 2 {
		t.Error("no recovery after backoff")
	}
}

func TestMetadataUnavailable(t *testing.T) {
	t.Setenv("GOOGLE_APPLICATION_CREDENTIALS", "")
	server := httptest.NewServer(nil)
	t.Setenv("GCE_METADATA_HOST", server.Listener.Addr().String())
	server.Close()
	var logs bytes.Buffer
	original := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&logs, nil)))
	t.Cleanup(func() { slog.SetDefault(original) })
	tp, err := NewTokenProvider("", "")
	if err != nil {
		t.Fatal(err)
	}
	if tp.Token() != "" || !strings.Contains(logs.String(), "metadata server unavailable") {
		t.Error("expected failure identifying the unavailable metadata server")
	}
}
