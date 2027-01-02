package main

import (
	"bytes"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/future-agi/future-agi/fi-collector/pkg/chwriter"
	"github.com/future-agi/future-agi/fi-collector/pkg/ingestbench"
	"github.com/future-agi/future-agi/fi-collector/pkg/server"
)

// adminHandler serves unauthenticated full /healthz and /metrics for handler
// unit tests; production uses newAdminMux.
func adminHandler(w *chwriter.Writer, router routingReporter, admission admissionReporter, usage usageReporter) http.Handler {
	authStats, _ := router.(authReporter)
	mux := http.NewServeMux()
	mux.HandleFunc("/healthz", func(rw http.ResponseWriter, r *http.Request) {
		writeFullHealthz(rw, w, router, admission, usage)
	})
	mux.HandleFunc("/metrics", metricsHandler(w, authStats, usage, admission))
	return mux
}

func TestWithAdminAuthFailsClosedWhenUnset(t *testing.T) {
	for _, token := range []string{"", "   "} {
		called := false
		inner := http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
			called = true
			rw.WriteHeader(http.StatusOK)
		})
		h := withAdminAuth(inner, token)
		req := httptest.NewRequest(http.MethodGet, "/metrics", nil)
		req.Header.Set("Authorization", "Bearer anything")
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, req)
		if called || rec.Code != http.StatusUnauthorized {
			t.Fatalf("token=%q: expected fail-closed 401 without calling handler, got called=%v code=%d", token, called, rec.Code)
		}
		if rec.Header().Get("WWW-Authenticate") != "Bearer" {
			t.Fatalf("token=%q: expected WWW-Authenticate: Bearer, got %q", token, rec.Header().Get("WWW-Authenticate"))
		}
	}
}

func TestWithAdminAuthEnforcesBearerToken(t *testing.T) {
	const token = "collector-admin-secret-token"
	inner := http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
		rw.WriteHeader(http.StatusOK)
		_, _ = rw.Write([]byte("ok"))
	})
	h := withAdminAuth(inner, token)

	for _, tc := range []struct {
		name   string
		path   string
		header string
		want   int
	}{
		{"missing_healthz", "/healthz", "", http.StatusUnauthorized},
		{"missing_metrics", "/metrics", "", http.StatusUnauthorized},
		{"wrong_scheme", "/metrics", "Basic " + token, http.StatusUnauthorized},
		{"wrong_token", "/metrics", "Bearer wrong-token", http.StatusUnauthorized},
		{"valid_healthz", "/healthz", "Bearer " + token, http.StatusOK},
		{"valid_metrics", "/metrics", "bearer " + token, http.StatusOK},
	} {
		t.Run(tc.name, func(t *testing.T) {
			req := httptest.NewRequest(http.MethodGet, tc.path, nil)
			if tc.header != "" {
				req.Header.Set("Authorization", tc.header)
			}
			rec := httptest.NewRecorder()
			h.ServeHTTP(rec, req)
			if rec.Code != tc.want {
				t.Fatalf("got status %d, want %d", rec.Code, tc.want)
			}
			if tc.want == http.StatusUnauthorized && rec.Header().Get("WWW-Authenticate") != "Bearer" {
				t.Fatalf("expected WWW-Authenticate: Bearer, got %q", rec.Header().Get("WWW-Authenticate"))
			}
		})
	}
}

func TestNewAdminMuxAuthPolicy(t *testing.T) {
	const token = "collector-admin-secret-token"
	writer, err := chwriter.New(chwriter.Config{URL: "http://127.0.0.1:1", DeadLetterFile: t.TempDir() + "/dl.jsonl"})
	if err != nil {
		t.Fatal(err)
	}
	defer writer.Close()

	for _, tc := range []struct {
		name           string
		configuredTok  string
		path           string
		authHeader     string
		wantCode       int
		wantFullHealth bool
	}{
		{"unset_token_healthz_minimal", "", "/healthz", "", http.StatusOK, false},
		{"unset_token_healthz_with_bearer_still_minimal", "", "/healthz", "Bearer ", http.StatusOK, false},
		{"unset_token_metrics_401", "", "/metrics", "Bearer anything", http.StatusUnauthorized, false},
		{"unauth_healthz_minimal", token, "/healthz", "", http.StatusOK, false},
		{"wrong_token_healthz_minimal", token, "/healthz", "Bearer wrong-token", http.StatusOK, false},
		{"auth_healthz_full", token, "/healthz", "Bearer " + token, http.StatusOK, true},
		{"unauth_metrics_401", token, "/metrics", "", http.StatusUnauthorized, false},
		{"wrong_token_metrics_401", token, "/metrics", "Bearer wrong-token", http.StatusUnauthorized, false},
		{"auth_metrics_200", token, "/metrics", "Bearer " + token, http.StatusOK, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			mux := newAdminMux(writer, nil, nil, nil, tc.configuredTok)
			req := httptest.NewRequest(http.MethodGet, tc.path, nil)
			if tc.authHeader != "" {
				req.Header.Set("Authorization", tc.authHeader)
			}
			rec := httptest.NewRecorder()
			mux.ServeHTTP(rec, req)
			if rec.Code != tc.wantCode {
				t.Fatalf("got status %d, want %d; body=%s", rec.Code, tc.wantCode, rec.Body.String())
			}
			if tc.path == "/healthz" {
				var body map[string]any
				if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil {
					t.Fatalf("unmarshal /healthz body: %v (%s)", err, rec.Body.String())
				}
				if body["status"] != "ok" {
					t.Fatalf("status=%v, want ok", body["status"])
				}
				if tc.wantFullHealth {
					for _, k := range []string{"build", "runtime", "writer"} {
						if _, ok := body[k]; !ok {
							t.Fatalf("authenticated /healthz missing %q: %s", k, rec.Body.String())
						}
					}
				} else if len(body) != 1 {
					t.Fatalf("unauthenticated /healthz leaked extra fields: %s", rec.Body.String())
				}
			}
			if tc.path == "/metrics" && tc.wantCode == http.StatusOK {
				if !strings.Contains(rec.Body.String(), "fi_collector_") {
					t.Fatalf("expected prometheus metrics body, got: %s", rec.Body.String())
				}
			}
		})
	}
}

func TestNewAdminMuxFeedsBenchmarkWithAdminToken(t *testing.T) {
	const token = "collector-admin-secret-token"
	writer, err := chwriter.New(chwriter.Config{URL: "http://127.0.0.1:1", AsyncInsert: true, DeadLetterFile: t.TempDir() + "/dl.jsonl"})
	if err != nil {
		t.Fatal(err)
	}
	defer writer.Close()

	srv := server.New(server.Config{IngestBudgetMiB: 77}, writer, nil, nil, nil)
	admin := httptest.NewServer(newAdminMux(writer, nil, srv, nil, token))
	defer admin.Close()

	t.Setenv(adminTokenEnv, token)
	info := ingestbench.FetchCollectorHealth(t.Context(), admin.Client(), admin.URL+"/healthz")
	if info.Error != "" || info.Limits == nil || info.Limits.AdmissionModel != "byte-leases-v1" || info.Limits.IngestBudgetBytes != 77<<20 || len(info.Ingest) == 0 || info.Writer == nil {
		t.Fatalf("benchmark could not read authenticated /healthz limits/writer: %+v %+v", info, info.Writer)
	}

	req, err := http.NewRequestWithContext(t.Context(), http.MethodGet, admin.URL+"/healthz", nil)
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Authorization", "Bearer "+token)
	resp, err := admin.Client().Do(req)
	if err != nil {
		t.Fatal(err)
	}
	var buf bytes.Buffer
	_, _ = buf.ReadFrom(resp.Body)
	resp.Body.Close()

	sample := ingestbench.ParseCollectorHealth(resp.StatusCode, buf.Bytes())
	if !sample.OK || sample.Error != "" || sample.BufferedRows != 0 || sample.MaxPendingRows != 0 {
		t.Fatalf("benchmark could not parse authenticated /healthz sample: %+v\n%s", sample, buf.String())
	}
}
