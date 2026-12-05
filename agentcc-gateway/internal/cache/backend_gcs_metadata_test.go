package cache

import (
	"fmt"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

type gcsFixtureTransport func(*http.Request) (*http.Response, error)

func (send gcsFixtureTransport) RoundTrip(r *http.Request) (*http.Response, error) { return send(r) }

func TestGCSMetadataAuthorization(t *testing.T) {
	for _, available := range []bool{true, false} {
		t.Run(fmt.Sprintf("available=%t", available), func(t *testing.T) {
			t.Setenv("GOOGLE_APPLICATION_CREDENTIALS", "")
			var exchanges atomic.Int32
			meta := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				exchanges.Add(1)
				if r.Header.Get("Metadata-Flavor") != "Google" || r.URL.Query().Get("scopes") != "https://www.googleapis.com/auth/devstorage.read_write" {
					t.Error("unexpected metadata request")
				}
				if !available {
					w.WriteHeader(http.StatusServiceUnavailable)
					return
				}
				_, _ = fmt.Fprint(w, `{"access_token":"gcs-fixture","expires_in":3600}`)
			}))
			defer meta.Close()
			t.Setenv("GCE_METADATA_HOST", meta.Listener.Addr().String())
			backend, err := NewGCSBackend("demo", "", "", false, time.Second)
			if err != nil {
				t.Fatal(err)
			}
			sent := 0
			backend.client.Transport = gcsFixtureTransport(func(r *http.Request) (*http.Response, error) {
				sent++
				if r.Header.Get("Authorization") != "Bearer gcs-fixture" {
					t.Error("expected metadata authorization")
				}
				return &http.Response{StatusCode: http.StatusNotFound, Body: http.NoBody, Header: make(http.Header), Request: r}, nil
			})
			backend.Get("key")
			backend.Set("key", &models.ChatCompletionResponse{}, time.Minute)
			backend.Delete("key")
			want := 0
			if available {
				want = 3
			}
			if sent != want || exchanges.Load() != 1 {
				t.Errorf("storage requests=%d want %d; exchanges=%d want 1", sent, want, exchanges.Load())
			}
		})
	}
}
