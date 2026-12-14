package gemini

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"sync"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Route annotation can run independently of dispatch. Merely computing the
// notes must not emit a second mixed-tool warning containing a raw field name.
func TestComputingGeminiRouteDropsDoesNotLog(t *testing.T) {
	var buf bytes.Buffer
	previous := slog.Default()
	t.Cleanup(func() { slog.SetDefault(previous) })
	slog.SetDefault(slog.New(slog.NewJSONHandler(&buf, nil)))
	req := &models.ChatCompletionRequest{Tools: []models.Tool{
		{Type: "function", Function: models.ToolFunction{Name: "lookup"}, AllowedCallers: []string{"synthetic"}},
		{Raw: json.RawMessage(`{"private-field":"fixture","another-field":true}`)},
	}}
	route, drops := (&Provider{}).ChatRouteDrops(req)
	if route != models.RouteGemini || !reflect.DeepEqual(drops, []string{"allowed_callers"}) {
		t.Fatalf("route, drops = %q, %v", route, drops)
	}
	if buf.Len() != 0 {
		t.Errorf("computing notes wrote a log record: %s", &buf)
	}
}

func TestToolPolicyLogOnlyNamesAndSettingKeys(t *testing.T) {
	var buf bytes.Buffer
	previous := slog.Default()
	t.Cleanup(func() { slog.SetDefault(previous) })
	slog.SetDefault(slog.New(slog.NewJSONHandler(&buf, nil)))

	req := &models.ChatCompletionRequest{
		Model:      "private-model",
		ToolChoice: json.RawMessage(`{"type":"allowed_tools","allowed_tools":{"mode":"auto","tools":[{"type":"function","name":"lookup"}]}}`),
		Tools: []models.Tool{
			{Type: "function", Function: models.ToolFunction{
				Name: "lookup", Description: "private-description",
				Parameters: json.RawMessage(`{"type":"object","properties":{"private-key":{"enum":["private-value"]}}}`),
			}, AllowedCallers: []string{"private-caller"}},
			{Type: "function", Function: models.ToolFunction{Name: "unselected"}, AllowedCallers: []string{"private-caller"}},
		},
	}
	logToolPolicyDrops(req)

	var record map[string]any
	if err := json.Unmarshal(buf.Bytes(), &record); err != nil {
		t.Fatalf("expected one structured warning: %v", err)
	}
	delete(record, "time")
	want := map[string]any{
		"level": "WARN", "msg": "gemini drops unenforceable tool settings",
		"parameters": []any{"allowed_callers"}, "tool_names": []any{"lookup"},
	}
	if !reflect.DeepEqual(record, want) {
		t.Errorf("warning = %#v, want %#v", record, want)
	}
}

type toolPolicyLogBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (b *toolPolicyLogBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.Write(p)
}

func (b *toolPolicyLogBuffer) String() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.String()
}

// Sending a mixed tool list (one supported function and one unsupported entry)
// must reach upstream and emit the mixed-tool warning with exact kept/dropped
// counts and zero caller-supplied labels in the complete log record.
func TestGeminiMixedToolWarningReportsCountsWithoutCallerLabel(t *testing.T) {
	const label = "zq9-private-integration-7f3"
	var keyed models.Tool
	if err := json.Unmarshal([]byte(`{"`+label+`":{}}`), &keyed); err != nil {
		t.Fatal(err)
	}
	var typed models.Tool
	if err := json.Unmarshal([]byte(`{"type":"`+label+`"}`), &typed); err != nil {
		t.Fatal(err)
	}
	supported := models.Tool{
		Type: "function",
		Function: models.ToolFunction{
			Name:       "lookup_weather",
			Parameters: json.RawMessage(`{"type":"object"}`),
		},
	}

	cases := []struct {
		name        string
		unsupported models.Tool
	}{
		{"typed unsupported declaration", typed},
		{"keyed unsupported declaration", keyed},
	}

	for _, tc := range cases {
		for _, stream := range []bool{false, true} {
			mode := "chat"
			if stream {
				mode = "stream"
			}
			t.Run(tc.name+"/"+mode, func(t *testing.T) {
				var logBuf toolPolicyLogBuffer
				previous := slog.Default()
				t.Cleanup(func() { slog.SetDefault(previous) })
				slog.SetDefault(slog.New(slog.NewJSONHandler(&logBuf, nil)))

				var calls atomic.Int32
				server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					calls.Add(1)
					const result = `{"candidates":[{"content":{"parts":[{"text":"ok"}]},"finishReason":"STOP"}]}`
					if r.URL.Query().Get("alt") == "sse" {
						w.Header().Set("Content-Type", "text/event-stream")
						_, _ = fmt.Fprintf(w, "data: %s\n\n", result)
						return
					}
					w.Header().Set("Content-Type", "application/json")
					_, _ = io.WriteString(w, result)
				}))
				defer server.Close()

				p := newTestProvider(t, server.URL)
				req := basicRequest()
				req.Tools = []models.Tool{supported, tc.unsupported}
				req.Stream = stream

				if stream {
					chunks, errs := p.StreamChatCompletion(context.Background(), req)
					for range chunks {
					}
					for err := range errs {
						if err != nil {
							t.Fatalf("stream error: %v", err)
						}
					}
				} else {
					if _, err := p.ChatCompletion(context.Background(), req); err != nil {
						t.Fatalf("chat error: %v", err)
					}
				}

				if calls.Load() != 1 {
					t.Fatalf("upstream calls = %d, want 1", calls.Load())
				}

				const wantMsg = "gemini: tool entries this provider cannot serve were left out of the request"
				var matchedLine string
				var matchedRecord map[string]any
				matches := 0
				for _, line := range strings.Split(strings.TrimSpace(logBuf.String()), "\n") {
					if line == "" {
						continue
					}
					var rec map[string]any
					if err := json.Unmarshal([]byte(line), &rec); err != nil {
						t.Fatalf("invalid JSON log record %q: %v", line, err)
					}
					if rec["msg"] == wantMsg {
						matches++
						matchedLine = line
						matchedRecord = rec
					}
				}
				if matches != 1 {
					t.Fatalf("mixed-tool warnings = %d, want 1 (logs: %s)", matches, logBuf.String())
				}
				if strings.Contains(matchedLine, label) {
					t.Errorf("mixed-tool warning leaked caller label: %s", matchedLine)
				}
				delete(matchedRecord, "time")
				want := map[string]any{
					"level":   "WARN",
					"msg":     wantMsg,
					"dropped": float64(1),
					"kept":    float64(1),
				}
				if !reflect.DeepEqual(matchedRecord, want) {
					t.Errorf("warning = %#v, want %#v", matchedRecord, want)
				}
			})
		}
	}
}
