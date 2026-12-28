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
// small one takes none. When the caller has left, a large one is left out and takes no more
// turns. When only the time of the call has ended, the caller still gets it.
func TestNativeErrorIsCleanedInItsTurn(t *testing.T) {
	key := "sk-" + strings.Repeat("abc", 10)
	for _, tc := range []struct {
		name   string
		filler int
		ends   error // how the call ends while its error is counted
		turns  int
	}{
		{"small", 0, nil, 0},
		{"large", answer.SmallText, nil, 2},
		{"large, caller left", answer.SmallText, context.Canceled, 1},
		{"large, time ended", answer.SmallText, context.DeadlineExceeded, 2},
	} {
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
				ending := &endingContext{Context: t.Context()}
				ctx := answer.WithTurns(ending, func(int) func() {
					turns++
					ending.err = tc.ends
					return func() {}
				})
				body, status, _, err := call(ctx, []byte(`{}`), nil)
				if err != nil || status != http.StatusBadRequest {
					t.Fatalf("status %d, error %v", status, err)
				}
				if turns != tc.turns {
					t.Errorf("%d turns, want %d", turns, tc.turns)
				}
				if (len(body) <= tc.filler) != (tc.ends == context.Canceled) || strings.Contains(string(body), key) {
					t.Errorf("%d bytes, with the key: %v", len(body), strings.Contains(string(body), key))
				}
			})
		}
	}
}

// endingContext is a context that has ended with err once that is set.
type endingContext struct {
	context.Context
	err error
}

func (c *endingContext) Err() error { return c.err }
