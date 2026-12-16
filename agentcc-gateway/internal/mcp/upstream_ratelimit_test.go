package mcp

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/mcp/telemetry"
	"github.com/futureagi/agentcc-gateway/internal/mcp/upstream/wire"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestUpstreamRateLimitTransports(t *testing.T) {
	for _, transport := range []string{"http", "http-stream", "http-listen", "sse-open", "sse-post"} {
		for _, tc := range []struct {
			name    string
			status  int
			retry   string
			want    int
			limited bool
		}{
			{"delta", 429, "17", 17, true}, {"date", 429, time.Now().Add(120 * time.Second).UTC().Format(http.TimeFormat), 120, true},
			{"absent", 429, "", 0, true}, {"unavailable-retry", 503, "23", 23, true}, {"unavailable", 503, "", 0, false},
			{"invalid", 429, "vendor-private-header", 0, true}, {"invalid-503", 503, "vendor-private-header", 0, true},
			{"zero", 429, "0", 1, true}, {"large", 429, "7200", 3600, true}, {"overflow", 429, strings.Repeat("9", 80), 3600, true},
			{"past", 429, "Mon, 02 Jan 2006 15:04:05 GMT", 1, true}, {"negative", 429, "-1", 0, true}, {"other", 500, "17", 0, false},
		} {
			t.Run(transport+"/"+tc.name, func(t *testing.T) {
				var calls atomic.Int32
				up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					if transport == "sse-post" && r.Method == http.MethodGet {
						w.Header().Set("Content-Type", "text/event-stream")
						fmt.Fprint(w, "event: endpoint\ndata: /messages\n\n")
						w.(http.Flusher).Flush()
						<-r.Context().Done()
						return
					}
					calls.Add(1)
					if tc.retry != "" {
						w.Header().Set("Retry-After", tc.retry)
					}
					w.Header().Set("X-Private", "vendor-private-header")
					w.WriteHeader(tc.status)
					fmt.Fprint(w, `{"jsonrpc":"2.0","id":1,"error":{"code":-32000,"message":"vendor-private-body"}}`)
				}))
				defer up.Close()
				ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
				defer cancel()
				var err error
				switch transport {
				case "http":
					tr := NewHTTPTransport(up.URL, AuthConfig{})
					defer tr.Close()
					_, err = tr.Send(ctx, &Message{JSONRPC: "2.0", ID: json.RawMessage(`1`), Method: MethodToolsCall, Params: json.RawMessage(`{}`)})
				case "http-stream", "http-listen":
					tr := NewHTTPTransport(up.URL, AuthConfig{})
					defer tr.Close()
					var listen *Message
					if transport == "http-listen" {
						listen = &Message{JSONRPC: "2.0", ID: json.RawMessage(`1`), Method: "subscriptions/listen", Params: json.RawMessage(`{}`)}
					}
					err = tr.stream(ctx, listen, http.Header{}, nil)
				case "sse-open":
					_, err = wire.OpenSession(ctx, wire.SessionOptions{Client: up.Client(), URL: up.URL, Header: http.Header{}})
				case "sse-post":
					var session *wire.Session
					session, err = wire.OpenSession(ctx, wire.SessionOptions{Client: up.Client(), URL: up.URL, Header: http.Header{}})
					if err != nil {
						t.Fatal(err)
					}
					defer session.Close()
					_, err = session.Send(ctx, json.RawMessage(`1`), []byte(`{}`), nil, false)
				}
				if err == nil {
					t.Fatal("expected upstream failure")
				}
				d := upstreamFailure(&CallContext{}, "tool call failed", err)
				if !tc.limited {
					if d.Code != "upstream_error" {
						t.Fatalf("other status changed: %+v", d)
					}
					return
				}
				if d.Code != "upstream_rate_limited" || d.Type != models.ErrTypeRateLimit {
					t.Fatalf("denial %+v", d)
				}
				if d.RetryAfterSec != tc.want && !(tc.name == "date" && d.RetryAfterSec >= tc.want-2 && d.RetryAfterSec <= tc.want) {
					t.Errorf("retry %d want %d", d.RetryAfterSec, tc.want)
				}
				raw, _ := json.Marshal(d.Object())
				if strings.Contains(string(raw), "vendor-private") || strings.Contains(err.Error(), "vendor-private") {
					t.Errorf("vendor data escaped: %s / %v", raw, err)
				}
				var obj struct {
					Metadata map[string]int `json:"metadata"`
				}
				_ = json.Unmarshal(raw, &obj)
				if obj.Metadata["retry_after_s"] != d.RetryAfterSec {
					t.Errorf("retry missing: %s", raw)
				}
				if tc.want == 0 && len(obj.Metadata) != 0 {
					t.Errorf("unexpected metadata: %s", raw)
				}
				result, e := inBandDenialResult(d, nil)
				if e != nil {
					t.Fatal(e)
				}
				if string(result.Meta[MetaKeyError]) != string(raw) {
					t.Errorf("tool result lost error: %+v", result)
				}
				cc := &CallContext{Decision: d, Method: MethodResourcesRead, msg: &Message{ID: json.RawMessage(`1`)}}
				recorder := httptest.NewRecorder()
				writeDenialRPC(recorder, cc)
				if !strings.Contains(recorder.Body.String(), `"code":"upstream_rate_limited"`) {
					t.Errorf("RPC lost error: %s", recorder.Body.String())
				}
				if d.RetryAfterSec > 0 && !strings.Contains(recorder.Body.String(), fmt.Sprintf(`"retry_after_s":%d`, d.RetryAfterSec)) {
					t.Errorf("RPC lost hint: %s", recorder.Body.String())
				}
				if calls.Load() != 1 {
					t.Errorf("%d calls, want one", calls.Load())
				}
			})
		}
	}
}

func TestUpstreamRateLimitMeterTraceAndResult(t *testing.T) {
	for _, inBand := range []bool{false, true} {
		t.Run(fmt.Sprintf("in-band-%v", inBand), func(t *testing.T) {
			h := newMeterHarness(t)
			h.onHook(attribute("full"))
			capture := &traceCapture{}
			deps := h.s.Deps()
			deps.Tracer = NewToolTracer(telemetry.Options{Export: capture.Export})
			h.s.SetDeps(*deps)
			normal := startMeterUpstream(t)
			var calls atomic.Int32
			up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				var msg Message
				_ = json.NewDecoder(r.Body).Decode(&msg)
				if msg.Method != MethodToolsCall {
					raw, _ := json.Marshal(msg)
					r2 := r.Clone(r.Context())
					r2.Body = io.NopCloser(strings.NewReader(string(raw)))
					normal.Config.Handler.ServeHTTP(w, r2)
					return
				}
				calls.Add(1)
				if inBand {
					w.Header().Set("Content-Type", "application/json")
					fmt.Fprintf(w, `{"jsonrpc":"2.0","id":%s,"result":{"isError":true,"content":[{"type":"text","text":"vendor-private-body"}],"_meta":{"io.futureagi/error":{"type":"rate_limit_error","code":"upstream_rate_limited","message":"vendor-private-body","metadata":{"retry_after_s":19,"private":"vendor-private-header"}}}}}`, msg.ID)
				} else {
					w.Header().Set("Retry-After", "19")
					w.WriteHeader(429)
					fmt.Fprint(w, "vendor-private-body")
				}
			}))
			defer up.Close()
			client := NewClient(ClientConfig{ServerID: "limited", URL: up.URL, TransportType: "http"})
			ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
			defer cancel()
			if err := client.Connect(ctx); err != nil {
				t.Fatal(err)
			}
			defer client.Close()
			h.s.RegisterClient(client)
			response := h.call(t, "limited_ok", nil)
			if response.Error != nil {
				t.Fatalf("expected tool result: %+v", response.Error)
			}
			if !strings.Contains(string(response.Result), `"upstream_rate_limited"`) || !strings.Contains(string(response.Result), `"retry_after_s":19`) || strings.Contains(string(response.Result), "vendor-private") {
				t.Errorf("client result: %s", response.Result)
			}
			rec := h.sink.only(t)
			if rec.ErrorCode != "upstream_rate_limited" || rec.ErrorClass != "rate_limited" || rec.ErrorOrigin != "upstream" {
				t.Errorf("record: %+v", rec)
			}
			if len(capture.spans) == 0 {
				t.Fatal("no spans")
			}
			for _, sp := range capture.spans {
				if sp.Attributes["mcp.error.code"] != "upstream_rate_limited" || sp.Attributes["mcp.retry_after_s"] != 19 {
					t.Errorf("span attributes: %+v", sp.Attributes)
				}
			}
			if calls.Load() != 1 {
				t.Errorf("calls %d want one", calls.Load())
			}
		})
	}
}
