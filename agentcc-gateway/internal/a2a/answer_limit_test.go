package a2a

import (
	"context"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/models"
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

func TestLargeAgentAnswerDecodesInTurn(t *testing.T) {
	payload := `{"jsonrpc":"2.0","id":1,"result":{"id":"t","status":{"state":"completed"},"artifacts":[{"parts":[{"type":"text","text":"` + strings.Repeat("a", 128<<10) + `"}]}]}}`
	smallPayload := `{"jsonrpc":"2.0","id":1,"result":{"id":"t","status":{"state":"completed"},"artifacts":[{"parts":[{"type":"text","text":"hi"}]}]}}`

	agent := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.WriteString(w, payload)
	}))
	defer agent.Close()

	client := NewClient(&Agent{Name: "a", URL: agent.URL})

	var turnsTaken int
	ctx := answer.WithTurns(context.Background(), func(size int) func() {
		turnsTaken++
		return func() {}
	})
	task, err := client.SendMessage(ctx, &Message{Role: "user"})
	if err != nil {
		t.Fatalf("SendMessage: %v", err)
	}
	if task.ID != "t" {
		t.Fatalf("task.ID = %q, want t", task.ID)
	}
	if turnsTaken < 2 {
		t.Fatalf("expected both outer envelope and task decode to take turns, got %d", turnsTaken)
	}

	turnsTaken = 0
	ctxGet := answer.WithTurns(context.Background(), func(size int) func() {
		turnsTaken++
		return func() {}
	})
	if _, err := client.GetTask(ctxGet, "t"); err != nil {
		t.Fatalf("GetTask: %v", err)
	}
	if turnsTaken < 2 {
		t.Fatalf("GetTask: expected both outer envelope and task decode to take turns, got %d", turnsTaken)
	}

	// Small answers do not wait for a turn.
	smallAgent := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.WriteString(w, smallPayload)
	}))
	defer smallAgent.Close()
	smallClient := NewClient(&Agent{Name: "s", URL: smallAgent.URL})
	turnsTaken = 0
	ctxSmall := answer.WithTurns(context.Background(), func(size int) func() {
		turnsTaken++
		return func() {}
	})
	if _, err := smallClient.SendMessage(ctxSmall, &Message{Role: "user"}); err != nil {
		t.Fatalf("small SendMessage: %v", err)
	}
	if turnsTaken != 0 {
		t.Fatalf("small answer took %d turns, want 0", turnsTaken)
	}
}

// A call that ends because the gateway let the agent's answer wait for memory says nothing
// about the agent.
func TestAWaitForMemoryIsNoFailureOfAnAgent(t *testing.T) {
	agent := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.WriteString(w, strings.Repeat(" ", 1<<20)+`{"result":{"id":"t","status":{"state":"completed"}}}`)
	}))
	defer agent.Close()
	provider := NewProvider(NewRegistry(map[string]AgentConfig{"up": {URL: agent.URL}}))
	chat := func(memory *answer.Memory) error {
		ctx, cancel := context.WithTimeout(context.Background(), 300*time.Millisecond)
		defer cancel()
		ctx, done := answer.WithMemory(ctx, memory, "a", answer.Weight{Work: 5, Sent: 2})
		defer done()
		_, err := provider.ChatCompletion(ctx, &models.ChatCompletionRequest{Model: "a2a/up",
			Messages: []models.Message{{Role: "user", Content: []byte(`"hi"`)}}})
		return err
	}

	memory := answer.NewMemory(1)
	others, done := answer.WithMemory(context.Background(), memory, "others", answer.Weight{Work: 5, Sent: 2})
	defer done()
	body, end := io.Pipe()
	begun, ended := make(chan struct{}), make(chan struct{})
	go func() {
		defer close(ended)
		_, _ = answer.Read(others, &http.Response{Body: body, ContentLength: 41 << 20}, 41<<20)
	}()
	go func() { _, _ = end.Write([]byte("x")); close(begun) }()
	<-begun // it holds all the memory for texts now

	err := chat(memory)
	var apiErr *models.APIError
	if !errors.As(err, &apiErr) || apiErr.Status != http.StatusGatewayTimeout || !models.NotTheProviders(err) {
		t.Errorf("the agent is blamed: %v", err)
	}
	_ = end.Close()
	<-ended
	if err := chat(memory); err != nil {
		t.Errorf("with memory: %v", err)
	}
}
