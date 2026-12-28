package chwriter

import (
	"bytes"
	"context"
	"encoding/pem"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func TestNewTransportURLValidation(t *testing.T) {
	dl := filepath.Join(t.TempDir(), "dl.jsonl")

	for _, tc := range []struct {
		name              string
		url               string
		allowInsecureHTTP bool
		wantWarn          bool
		wantErr           bool
	}{
		{name: "loopback ipv4 http", url: "http://127.0.0.1:8123", wantErr: false},
		{name: "loopback ipv6 http", url: "http://[::1]:8123", wantErr: false},
		{name: "localhost http", url: "http://localhost:8123", wantErr: false},
		{name: "compose single-label service http", url: "http://clickhouse:8123", wantErr: false},
		{name: "k8s cluster-local service http", url: "http://clickhouse.obs.svc.cluster.local:8123", wantErr: false},
		{name: "private rfc1918 ip http", url: "http://10.0.0.5:8123", wantErr: false},
		{name: "external https", url: "https://ch.example.com:8443", wantErr: false},
		// An update must not keep a collector from starting that worked before.
		{name: "external http starts with a warning", url: "http://user:s3cr3t@ch.example.com:8123", wantWarn: true},
		{name: "k8s service and namespace http starts with a warning", url: "http://clickhouse.obs:8123", wantWarn: true},
		{name: "external http allowed with opt-in", url: "http://ch.example.com:8123", allowInsecureHTTP: true, wantErr: false},
		{name: "unsupported scheme refused", url: "ftp://user:s3cr3t@clickhouse:8123", wantErr: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var log bytes.Buffer
			w, err := New(Config{
				URL:               tc.url,
				AllowInsecureHTTP: tc.allowInsecureHTTP,
				DeadLetterFile:    dl,
				Logger:            slog.New(slog.NewTextHandler(&log, nil)),
			})
			if tc.wantErr {
				if err == nil {
					w.Close()
					t.Fatalf("New(%q) succeeded, want error", tc.url)
				}
				if strings.Contains(err.Error(), "s3cr3t") {
					t.Fatalf("error echoed embedded password: %v", err)
				}
				return
			}
			if err != nil {
				t.Fatalf("New(%q) failed: %v", tc.url, err)
			}
			w.Close()
			if got := strings.Contains(log.String(), "plain http"); got != tc.wantWarn {
				t.Fatalf("warned = %v, want %v; log: %s", got, tc.wantWarn, log.String())
			}
			if strings.Contains(log.String(), "s3cr3t") {
				t.Fatalf("log echoed embedded password: %s", log.String())
			}
		})
	}
}

func TestNewHTTPSWithPrivateCAEndToEnd(t *testing.T) {
	var hits atomic.Int32
	srv := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits.Add(1)
		w.WriteHeader(http.StatusOK)
	}))
	defer srv.Close()

	dir := t.TempDir()
	caPath := filepath.Join(dir, "ca.pem")
	certPEM := pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: srv.Certificate().Raw})
	if err := os.WriteFile(caPath, certPEM, 0o600); err != nil {
		t.Fatal(err)
	}

	// Without CACertFile, certificate verification rejects the private CA.
	untrusted, err := New(Config{
		URL:            srv.URL,
		MaxRetries:     1,
		InitialBackoff: time.Millisecond,
		RequestTimeout: 5 * time.Second,
		DeadLetterFile: filepath.Join(dir, "untrusted-dl.jsonl"),
	})
	if err != nil {
		t.Fatalf("New without CA failed: %v", err)
	}
	defer untrusted.Close()
	if err := untrusted.Insert(context.Background(), []map[string]any{{"span_id": "1"}}); err == nil {
		t.Fatal("Insert to private-CA HTTPS server without CACertFile unexpectedly succeeded")
	}
	if hits.Load() != 0 {
		t.Fatalf("untrusted HTTPS insert reached server (%d hits)", hits.Load())
	}

	// With CACertFile, verified HTTPS insert succeeds end-to-end.
	trusted, err := New(Config{
		URL:            srv.URL,
		CACertFile:     caPath,
		MaxRetries:     1,
		InitialBackoff: time.Millisecond,
		RequestTimeout: 5 * time.Second,
		DeadLetterFile: filepath.Join(dir, "trusted-dl.jsonl"),
	})
	if err != nil {
		t.Fatalf("New with private CA failed: %v", err)
	}
	defer trusted.Close()
	if err := trusted.Insert(context.Background(), []map[string]any{{"span_id": "2"}}); err != nil {
		t.Fatalf("Insert with private CA failed: %v", err)
	}
	if hits.Load() != 1 || trusted.Snapshot().RowsInserted != 1 {
		t.Fatalf("hits=%d rows=%d, want 1/1", hits.Load(), trusted.Snapshot().RowsInserted)
	}

	// Invalid PEM file is rejected at startup.
	badCA := filepath.Join(dir, "bad.pem")
	if err := os.WriteFile(badCA, []byte("not a pem certificate"), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := New(Config{
		URL:            srv.URL,
		CACertFile:     badCA,
		DeadLetterFile: filepath.Join(dir, "bad-dl.jsonl"),
	}); err == nil {
		t.Fatal("New with invalid PEM CA unexpectedly succeeded")
	}
}
