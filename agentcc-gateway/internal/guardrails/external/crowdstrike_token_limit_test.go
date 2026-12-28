package external

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/answer"
)

func TestCrowdstrikeGetTokenRejectsOversizedResponse(t *testing.T) {
	oversized := `{"access_token":"tok","expires_in":3600,"pad":"` + strings.Repeat("a", (1<<20)+1024) + `"}`
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(oversized))
	}))
	defer srv.Close()

	adapter := &crowdstrikeAdapter{
		clientID:     "cid",
		clientSecret: "csec",
		baseURL:      srv.URL,
		client:       srv.Client(),
	}
	_, err := adapter.getToken(context.Background())
	if err == nil {
		t.Fatal("expected error for oversized token response, got nil")
	}
	if !errors.Is(err, answer.ErrTooLarge) {
		t.Fatalf("err = %v, want errors.Is(err, answer.ErrTooLarge)", err)
	}
}
