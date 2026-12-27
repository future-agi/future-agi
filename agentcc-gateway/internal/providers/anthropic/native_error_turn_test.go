package anthropic

import (
	"context"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/config"
)

// A large error of the native routes takes a turn to be counted, and one to be cleaned. A
// small one takes none. When the call has ended, a large one is left out and takes no more
// turns.
func TestNativeErrorIsCleanedInItsTurn(t *testing.T) {
	key := "sk-" + strings.Repeat("abc", 10)
	for _, tc := range []struct {
		name   string
		filler int
		ends   bool // the call ends while its error is counted
		turns  int
	}{{"small", 0, false, 0}, {"large", answer.SmallText, false, 2}, {"large, call ended", answer.SmallText, true, 1}} {
		up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			w.WriteHeader(http.StatusBadRequest)
			_, _ = w.Write([]byte(`{"error":{"message":"` + strings.Repeat("x ", tc.filler/2) + key + `"}}`))
		}))
		defer up.Close()
		p, err := New("anthropic", config.ProviderConfig{BaseURL: up.URL, APIKey: "k", APIFormat: "anthropic"})
		if err != nil {
			t.Fatal(err)
		}
		for route, call := range map[string]func(context.Context, []byte, map[string]string) ([]byte, int, http.Header, error){
			"messages": p.CreateAnthropicMessage, "count_tokens": p.CountAnthropicTokens,
		} {
			t.Run(tc.name+" "+route, func(t *testing.T) {
				turns := 0
				ctx, end := context.WithCancel(t.Context())
				defer end()
				ctx = answer.WithTurns(ctx, func(int) func() {
					turns++
					if tc.ends {
						end()
					}
					return func() {}
				})
				body, status, _, err := call(ctx, []byte(`{}`), nil)
				if err != nil || status != http.StatusBadRequest {
					t.Fatalf("status %d, error %v", status, err)
				}
				if turns != tc.turns {
					t.Errorf("%d turns, want %d", turns, tc.turns)
				}
				if (len(body) <= tc.filler) != tc.ends || strings.Contains(string(body), key) {
					t.Errorf("%d bytes, with the key: %v", len(body), strings.Contains(string(body), key))
				}
			})
		}
	}
}
