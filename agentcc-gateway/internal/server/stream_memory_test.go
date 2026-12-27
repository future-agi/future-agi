package server

import (
	"context"
	"fmt"
	"go/ast"
	"go/parser"
	"go/token"
	"io"
	"io/fs"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/routing"
)

// A large event waits for memory, longer than a provider may be silent, and then its stream
// goes on. That says nothing about the provider. A provider that is silent opens its circuit.
func TestAStreamThatWaitsForMemoryIsNoFailureOfTheProvider(t *testing.T) {
	const timeLimit = 300 * time.Millisecond
	var hangs atomic.Bool
	chunk := func(text string) string {
		return fmt.Sprintf(`data: {"id":"c","object":"chat.completion.chunk","model":"primary","choices":[{"index":0,"delta":{"content":%q}}]}`+"\n\n", text)
	}
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = io.WriteString(w, chunk("first"))
		w.(http.Flusher).Flush()
		if hangs.Load() {
			<-r.Context().Done()
			return
		}
		_, _ = io.WriteString(w, chunk(largeAnswer)+chunk("last")+`data: {"id":"c","object":"chat.completion.chunk","model":"primary","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}`+"\n\ndata: [DONE]\n\n")
	}))
	t.Cleanup(upstream.Close)
	cfg := probeConfig(upstream.URL)
	cfg.Routing.CircuitBreaker.FailureThreshold = 2
	cfg.Server.DefaultRequestTimeout = timeLimit
	srv, _ := newProbeServer(t, cfg, nil)
	memory := answer.NewMemory(1)
	gateway := httptest.NewServer(answersTakeMemory(memory)(srv.httpServer.Handler))
	t.Cleanup(gateway.Close)
	circuit := srv.handlers.healthMonitor.CircuitBreakerRegistry().Get("probe")
	stream := func(whole bool) {
		t.Helper()
		status, body := probeRequest(t, gateway, "primary", "", true)
		if status != http.StatusOK || !strings.Contains(body, "first") || strings.Contains(body, "last") != whole || strings.Contains(body, "gateway_timeout") == whole {
			t.Fatalf("whole %t: status %d and %.200s … %s", whole, status, body, body[max(len(body)-200, 0):])
		}
	}
	for range 2 {
		free, start := fillTexts(t, memory), time.Now()
		time.AfterFunc(3*timeLimit, free)
		if stream(true); time.Since(start) < 3*timeLimit {
			t.Fatal("the stream did not wait")
		}
	}
	if got := srv.handlers.healthMonitor.GetHealth("probe"); circuit.State() != routing.StateClosed || got.ErrorCount != 0 {
		t.Errorf("the circuit is %v after %d errors of the provider", circuit.State(), got.ErrorCount)
	} else if got.LatencyEWMAMs >= timeLimit.Milliseconds() {
		t.Errorf("the wait counts as time of the provider: %d ms", got.LatencyEWMAMs)
	}
	fillTexts(t, memory)() // nothing is held
	fillWork(t, memory)()
	hangs.Store(true)
	for range 2 {
		stream(false)
	}
	waitProbeState(t, circuit, routing.StateOpen)
}

// A caller that leaves while its stream waits for memory pays what it pays when the
// provider sends nothing at that point, and the stream ends then.
func TestAStreamThatWaitsForMemoryEndsWithItsCaller(t *testing.T) {
	for _, route := range []streamRoute{chatRoute, translatedRoute, nativeRoute, responsesRoute, claudeChatRoute, geminiChatRoute, geminiMessagesRoute, completionsRoute} {
		t.Run(route.name, func(t *testing.T) {
			charge := func(end upstreamEnd) *models.Usage {
				memory := answer.NewMemory(1)
				free := fillTexts(t, memory)
				capture := &capturePlugin{}
				upstream, _ := streamingUpstream(t, end)
				srv := streamingServer(t, upstream.URL, capture)
				gateway := httptest.NewServer(answersTakeMemory(memory)(srv.httpServer.Handler))
				defer gateway.Close()
				ctx, leave := context.WithCancel(t.Context())
				defer leave()
				resp, err := http.DefaultClient.Do(streamRequest(t, gateway.URL, route, nil).WithContext(ctx))
				if err != nil {
					t.Fatal(err)
				}
				defer resp.Body.Close()
				var got strings.Builder
				for buf := make([]byte, 4096); !strings.Contains(got.String(), "hi") && !strings.Contains(got.String(), "hello there"); {
					n, err := resp.Body.Read(buf)
					got.Write(buf[:n])
					if err != nil {
						t.Fatalf("the stream ended before its first words: %v\n%s", err, got.String())
					}
				}
				time.Sleep(50 * time.Millisecond) // the large event begins to wait
				leave()
				for end := time.Now().Add(5 * time.Second); capture.runs.Load() == 0; time.Sleep(5 * time.Millisecond) {
					if time.Now().After(end) {
						t.Fatal("the request did not end after its caller had left")
					}
				}
				free()
				fillTexts(t, memory)()
				fillWork(t, memory)()
				return capture.usage.Load()
			}
			silent, waits := charge(upstreamStalls), charge(upstreamSendsALargeEvent)
			if silent == nil || waits == nil || silent.PromptTokens != waits.PromptTokens || silent.CompletionTokens != waits.CompletionTokens {
				t.Errorf("a stream that waits is charged %+v, one that is silent %+v", waits, silent)
			}
		})
	}
}

// What the last event of a stream holds is free again when the request has ended.
func TestAStreamGivesBackItsLastEvent(t *testing.T) {
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = io.WriteString(w, `data: {"id":"c","object":"chat.completion.chunk","model":"primary","choices":[{"index":0,"delta":{"content":"`+largeAnswer+`"},"finish_reason":"stop"}]}`+"\n\n")
	}))
	t.Cleanup(upstream.Close)
	srv, _ := newProbeServer(t, probeConfig(upstream.URL), nil)
	memory := answer.NewMemory(1)
	gateway := httptest.NewServer(answersTakeMemory(memory)(srv.httpServer.Handler))
	t.Cleanup(gateway.Close)
	for range 200 { // more than there is room for at once
		if status, body := probeRequest(t, gateway, "primary", "", true); status != http.StatusOK || len(body) < len(largeAnswer) {
			t.Fatalf("status %d, %d bytes", status, len(body))
		}
	}
	fillTexts(t, memory)()
	fillWork(t, memory)()
}

// A channel of a stream that holds more than two events needs answer.Taken, or a slow
// client keeps that many large ones in the memory.
func TestEveryChannelOfAStreamHoldsOneLargeEvent(t *testing.T) {
	seen := 0
	for _, dir := range []string{"a2a", "accountpool", "providers", "server", "translation"} {
		err := filepath.WalkDir(filepath.Join("..", dir), func(path string, d fs.DirEntry, err error) error {
			if err != nil || d.IsDir() || !strings.HasSuffix(path, ".go") || strings.HasSuffix(path, "_test.go") {
				return err
			}
			file, err := parser.ParseFile(token.NewFileSet(), path, nil, 0)
			if err != nil {
				return err
			}
			buffered, taken := false, false
			ast.Inspect(file, func(n ast.Node) bool {
				call, ok := n.(*ast.CallExpr)
				if !ok {
					return true
				}
				if fn, ok := call.Fun.(*ast.SelectorExpr); ok && fn.Sel.Name == "Taken" {
					taken = true
				}
				if fn, ok := call.Fun.(*ast.Ident); !ok || fn.Name != "make" || len(call.Args) != 2 {
					return true
				}
				of, ok := call.Args[0].(*ast.ChanType)
				if !ok {
					return true
				}
				bytes, isBytes := of.Value.(*ast.ArrayType)
				chunk, isChunk := of.Value.(*ast.SelectorExpr)
				if isBytes && fmt.Sprint(bytes.Elt) == "byte" || isChunk && chunk.Sel.Name == "StreamChunk" {
					if size, ok := call.Args[1].(*ast.BasicLit); !ok || len(size.Value) > 1 || size.Value > "2" {
						buffered = true
					}
				}
				return true
			})
			if buffered {
				seen++
				if !taken && !strings.HasSuffix(path, "azure/over_responses.go") { // OverResponses.Stream does it
					t.Errorf("%s has a channel for many events of a stream without answer.Taken", path)
				}
			}
			return nil
		})
		if err != nil {
			t.Fatal(err)
		}
	}
	if seen < 12 {
		t.Errorf("only %d files have such a channel", seen)
	}
}
