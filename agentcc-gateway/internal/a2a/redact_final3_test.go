package a2a

import (
	"context"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

// An external agent's error body is read up to a limit; a URL that runs past
// the limit must not leave the front of its credential in the error text.
func TestRedactFinal3AgentErrorBodyCutInsideACredential(t *testing.T) {
	for _, pad := range []int{4060, 4075, 4090} {
		body := strings.Repeat("p", pad) + " https://svc:SYNTHPWcut3101abcdefghijklmnop@provider.invalid/v1?key=SYNTHKEYcut3101 refused"
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.WriteHeader(http.StatusBadGateway)
			_, _ = w.Write([]byte(body))
		}))
		c := NewClient(&Agent{Name: "rf3", URL: srv.URL})
		_, sendErr := c.SendMessage(context.Background(), &Message{Role: "user", Parts: []MessagePart{{Type: "text", Text: "hi"}}})
		_, getErr := c.GetTask(context.Background(), "task-rf3")
		srv.Close()
		for name, err := range map[string]error{"send": sendErr, "get_task": getErr} {
			if err == nil {
				t.Fatalf("pad %d %s: no error for a 502", pad, name)
			}
			if strings.Contains(err.Error(), "SYNTH") {
				t.Errorf("pad %d %s: the front of a credential survived the cut: ...%s", pad, name, err.Error()[len(err.Error())-80:])
			}
		}
	}
}
