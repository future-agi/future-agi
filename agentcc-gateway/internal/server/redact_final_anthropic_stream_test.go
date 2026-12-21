package server

// The native Anthropic passthrough stream (/v1/messages, stream=true) answers
// 200 and relays the upstream's body. An upstream (or a proxy in front of it)
// can put bytes in that body that are not server-sent events at all: a raw
// JSON error body with no data: prefix, or a line of plain text. A URL
// credential in those bytes must not reach the client; every other byte, the
// status, the content type and the events around them stay as the upstream
// and the gateway send them. Bytes without a credential are relayed exactly
// as before.

import (
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/streaming"
)

// rfasUpstream answers the native messages stream 200 with body, then closes.
func rfasUpstream(t *testing.T, body string) *httptest.Server {
	t.Helper()
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasSuffix(r.URL.Path, "/messages") {
			io.WriteString(w, `{"data":[]}`) // the startup connectivity check
			return
		}
		io.Copy(io.Discard, r.Body)
		w.Header().Set("Content-Type", "text/event-stream")
		w.WriteHeader(http.StatusOK)
		io.WriteString(w, body)
		w.(http.Flusher).Flush()
	}))
	t.Cleanup(ts.Close)
	return ts
}

type rfasRelayed struct {
	status      int
	contentType string
	body        string
}

// rfasRelay sends one native streaming request through the gateway's router
// to an upstream that answers with body.
func rfasRelay(t *testing.T, body string) rfasRelayed {
	t.Helper()
	upstream := rfasUpstream(t, body)
	gateway := b3AnthStreamingGateway(t, upstream.URL)
	resp, got := b3AnthPostStream(t, gateway, b3AnthNativeRoute, nil)
	return rfasRelayed{status: resp.StatusCode, contentType: resp.Header.Get("Content-Type"), body: got}
}

// rfasShape is one way an upstream puts non-SSE bytes in its 200 stream: the
// events before them (head) and the bytes themselves, built around message.
type rfasShape struct {
	name  string
	head  string
	bytes func(t *testing.T, message string) string
}

func rfasRawJSON(t *testing.T, message string) string {
	return "{\"type\":\"error\",\"error\":{\"type\":\"api_error\",\"message\":" + reFrameQuote(t, message) + "}}"
}

var rfasShapes = []rfasShape{
	{"raw JSON body after events", reAnthHead, func(t *testing.T, message string) string {
		return rfasRawJSON(t, message) + "\n"
	}},
	{"raw JSON body after events without a newline", reAnthHead, func(t *testing.T, message string) string {
		return rfasRawJSON(t, message)
	}},
	{"raw JSON body as the whole stream", "", func(t *testing.T, message string) string {
		return rfasRawJSON(t, message) + "\n"
	}},
	{"plain text after events", reAnthHead, func(t *testing.T, message string) string {
		return message + "\n"
	}},
	{"plain text lines inside an event", reAnthHead, func(t *testing.T, message string) string {
		return "event: content_block_delta\n" + message + "\nproxy notice\n" +
			"data: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\" there\"}}\n\n"
	}},
	{"plain text line inside message_stop", reAnthHead, func(t *testing.T, message string) string {
		return "event: message_stop\n" + message + "\ndata: {\"type\":\"message_stop\"}\n\n"
	}},
}

func TestRedactFinalAnthropicStreamNonSSEBytes(t *testing.T) {
	for _, shape := range rfasShapes {
		t.Run(shape.name, func(t *testing.T) {
			// The controls: no credential, so relayed exactly as before.
			controlBytes := shape.bytes(t, reFramePrefix+reFrameCleanURL+reFrameSuffix)
			control := rfasRelay(t, shape.head+controlBytes)
			if !strings.HasPrefix(control.body, shape.head+controlBytes) {
				t.Fatalf("control not relayed as sent:\n got %q\nwant prefix %q", control.body, shape.head+controlBytes)
			}
			// What the gateway itself adds after the upstream's bytes.
			trailer := control.body[len(shape.head+controlBytes):]

			t.Run("control without a URL relayed as sent", func(t *testing.T) {
				plain := shape.bytes(t, "upstream overloaded, retry later")
				got := rfasRelay(t, shape.head+plain)
				if want := shape.head + plain + trailer; got.body != want {
					t.Errorf("not relayed as sent:\n got %q\nwant %q", got.body, want)
				}
				if got.status != control.status || got.contentType != control.contentType {
					t.Errorf("status/content type = %d/%q, want %d/%q", got.status, got.contentType, control.status, control.contentType)
				}
			})
			t.Run("control with a clean URL relayed as sent", func(t *testing.T) {
				if control.status != http.StatusOK {
					t.Errorf("status %d, want 200", control.status)
				}
				if !strings.HasPrefix(control.contentType, "text/event-stream") {
					t.Errorf("content type %q, want text/event-stream", control.contentType)
				}
				if strings.Contains(trailer, "provider.invalid") {
					t.Errorf("the gateway's own end of stream echoes the upstream bytes: %q", trailer)
				}
			})

			for _, tc := range reAnthCredentialCases {
				t.Run(tc.name, func(t *testing.T) {
					upstreamBytes := shape.bytes(t, reFramePrefix+tc.url+reFrameSuffix)
					got := rfasRelay(t, shape.head+upstreamBytes)

					if strings.Contains(got.body, "SYNTH") {
						t.Errorf("the credential reached the client:\n%s", got.body)
					}
					// Exactly the upstream's bytes with only the credential
					// removed, then what the gateway adds as without one.
					redacted := string(streaming.RedactEvent(streaming.Event{Raw: []byte(upstreamBytes)}).Raw)
					if strings.Contains(redacted, "SYNTH") {
						t.Fatalf("the shared redactor left the credential in %q", redacted)
					}
					if want := shape.head + redacted + trailer; got.body != want {
						t.Errorf("relayed bytes differ:\n got %q\nwant %q", got.body, want)
					}
					if got.status != control.status || got.contentType != control.contentType {
						t.Errorf("status/content type = %d/%q, want %d/%q as without a credential",
							got.status, got.contentType, control.status, control.contentType)
					}
					reFrameKeepsDiagnosis(t, got.body)
				})
			}
		})
	}
}
