package futureagi

import (
	"context"
	"fmt"
	"net/http"
	"net/http/httptest"
	"regexp"
	"sync"
	"testing"
)

func TestProtectCheckIDPersistsAcrossAttemptsOnly(t *testing.T) {
	var mu sync.Mutex
	var checkIDs []string
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		defer mu.Unlock()
		checkIDs = append(checkIDs, r.Header.Get("X-Guardrail-Check-Id"))
		if len(checkIDs)%2 == 1 {
			w.WriteHeader(http.StatusServiceUnavailable)
			return
		}
		fmt.Fprint(w, `{"result":[]}`)
	}))
	defer server.Close()

	g := NewConfigFileRule("protect", map[string]interface{}{
		"eval_id": "101", "retry": 1, "base_url": server.URL,
		"api_key": "synthetic", "secret_key": "synthetic",
	})
	for i := 0; i < 2; i++ {
		if _, err := g.callAPI(context.Background(), "Hello there.", evalPrincipal{}); err != nil {
			t.Fatalf("check %d did not succeed after retry: %v", i+1, err)
		}
	}

	mu.Lock()
	defer mu.Unlock()
	if len(checkIDs) != 4 {
		t.Fatalf("expected two attempts per check, got %d total attempts", len(checkIDs))
	}
	uuid := regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$`)
	for i := 0; i < len(checkIDs); i += 2 {
		if !uuid.MatchString(checkIDs[i]) || checkIDs[i+1] != checkIDs[i] {
			t.Errorf("check %d did not send the same UUID on both attempts: %q", i/2+1, checkIDs[i:i+2])
		}
	}
	if checkIDs[0] == checkIDs[2] {
		t.Errorf("separate checks shared check ID %q", checkIDs[0])
	}
}
