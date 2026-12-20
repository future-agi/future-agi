package routing

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A webhook that never answers cannot hold Close past its deadline, and Close
// ends Run.
func TestShadowFlusherClose_IsBoundedWhenTheWebhookHangs(t *testing.T) {
	released := make(chan struct{})
	webhook := httptest.NewServer(http.HandlerFunc(func(_ http.ResponseWriter, r *http.Request) {
		select {
		case <-r.Context().Done():
		case <-released:
		}
	}))
	defer webhook.Close()
	defer close(released) // before webhook.Close, which waits for the handler
	store := NewShadowStore(10)
	store.Add(ShadowResult{RequestID: "req-1"})
	f := NewShadowFlusher(store, webhook.URL, "secret", time.Hour)
	stopped := make(chan struct{})
	go func() {
		defer close(stopped)
		f.Run(context.Background())
	}()

	ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
	defer cancel()
	start := time.Now()
	f.Close(ctx)
	if elapsed := time.Since(start); elapsed > 2*time.Second {
		t.Errorf("Close took %s with a 200ms deadline", elapsed)
	}
	select {
	case <-stopped:
	case <-time.After(time.Second):
		t.Error("Run did not return after Close")
	}
}

func TestMirrorCaptureAndFlushIncludesProvenance(t *testing.T) {
	cases := []struct {
		name      string
		mirrorErr error
		wantErr   string
	}{
		{name: "success"},
		{name: "failure", mirrorErr: errors.New("upstream unavailable"), wantErr: "upstream unavailable"},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			received := make(chan shadowFlushPayload, 1)
			webhook := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				var payload shadowFlushPayload
				if err := json.NewDecoder(r.Body).Decode(&payload); err != nil {
					t.Errorf("decode webhook payload: %v", err)
					w.WriteHeader(http.StatusBadRequest)
					return
				}
				received <- payload
				w.WriteHeader(http.StatusOK)
			}))
			defer webhook.Close()

			target := &mockMirrorProvider{
				fn: func(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
					if tc.mirrorErr != nil {
						return nil, tc.mirrorErr
					}
					return &models.ChatCompletionResponse{
						Choices: []models.Choice{{Message: models.Message{Content: json.RawMessage(`"shadow-ok"`)}}},
						Usage:   &models.Usage{TotalTokens: 12},
					}, nil
				},
			}
			m := NewMirror(config.MirrorConfig{
				Enabled: true,
				Rules: []config.MirrorRule{{
					SourceModel:    "gpt-4o",
					TargetProvider: "target",
					TargetModel:    "target-model",
					SampleRate:     1.0,
					ExperimentID:   "exp-123",
				}},
			}, func(id string) (MirrorProvider, bool) { return target, id == "target" })
			m.Store = NewShadowStore(10)

			m.ExecuteAsync(
				&models.ChatCompletionRequest{Model: "gpt-4o"},
				"openai",
				"gpt-4o",
				&ProductionInfo{
					RequestID:  "req-prov-1",
					AuthKeyID:  "gw_rand_abc",
					OrgID:      "org-owner-1",
					KeyOrgID:   "org-owner-1",
					Model:      "gpt-4o",
					Response:   "prod-ok",
					LatencyMs:  50,
					Tokens:     20,
					StatusCode: 200,
				},
			)

			deadline := time.Now().Add(5 * time.Second)
			for m.Store.Len() == 0 {
				if time.Now().After(deadline) {
					t.Fatal("shadow result was never captured")
				}
				time.Sleep(10 * time.Millisecond)
			}

			flusher := NewShadowFlusher(m.Store, webhook.URL, "secret", time.Hour)
			ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
			defer cancel()
			flusher.Close(ctx)

			select {
			case payload := <-received:
				if len(payload.Results) != 1 {
					t.Fatalf("got %d results, want 1", len(payload.Results))
				}
				got := payload.Results[0]
				if got.ExperimentID != "exp-123" || got.RequestID != "req-prov-1" {
					t.Fatalf("unexpected ids: %+v", got)
				}
				if got.AuthKeyID != "gw_rand_abc" || got.OrgID != "org-owner-1" || got.KeyOrgID != "org-owner-1" {
					t.Fatalf("missing provenance in flushed result: auth_key_id=%q org_id=%q key_org_id=%q", got.AuthKeyID, got.OrgID, got.KeyOrgID)
				}
				if got.ShadowError != tc.wantErr {
					t.Fatalf("shadow_error=%q, want %q", got.ShadowError, tc.wantErr)
				}
			case <-time.After(2 * time.Second):
				t.Fatal("webhook never received flushed shadow results")
			}
		})
	}
}
