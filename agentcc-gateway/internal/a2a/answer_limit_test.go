package a2a

import (
	"context"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/answer"
)

func TestAnAgentsAnswerHasALimit(t *testing.T) {
	task := func(text string) string {
		return `{"jsonrpc":"2.0","id":1,"result":{"id":"t","status":{"state":"completed"},"artifacts":[{"parts":[{"type":"text","text":"` + text + `"}]}]}}`
	}
	fits := maxAnswerBytes - len(task(""))
	for _, tt := range []struct {
		name, answer string
		want         error
	}{
		{"exactly the limit", task(strings.Repeat("x", fits)), nil},
		{"one byte more", task(strings.Repeat("x", fits+1)), answer.ErrTooLarge},
		{"too many entries", `{"result":{"unknown":[` + strings.Repeat("1,", 5_000_000) + `1]}}`, answer.ErrTooManyEntries},
	} {
		t.Run(tt.name, func(t *testing.T) {
			agent := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { _, _ = io.WriteString(w, tt.answer) }))
			defer agent.Close()
			client := NewClient(&Agent{Name: "a", URL: agent.URL})
			if _, err := client.SendMessage(context.Background(), &Message{Role: "user"}); !errors.Is(err, tt.want) {
				t.Errorf("SendMessage: %v, want %v", err, tt.want)
			}
			if _, err := client.GetTask(context.Background(), "t"); !errors.Is(err, tt.want) {
				t.Errorf("GetTask: %v, want %v", err, tt.want)
			}
		})
	}
}
