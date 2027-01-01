package server

import (
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

// newPictureUpstream answers each request with a response that has a picture of
// size characters, as a stream when the request asks for one.
func newPictureUpstream(t *testing.T, size int) (upstream *httptest.Server, answer string) {
	t.Helper()
	answer = `{"id":"resp_picture","object":"response","status":"completed","model":"gpt-4o","output":[{"type":"image_generation_call","id":"ig_1","status":"completed","result":"` +
		strings.Repeat("A", size) + `"}]}`
	upstream = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodGet {
			_, _ = io.WriteString(w, `{"data":[]}`) // a model list
			return
		}
		if body, _ := io.ReadAll(r.Body); strings.Contains(string(body), `"stream":true`) {
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = io.WriteString(w, "event: response.completed\ndata: {\"type\":\"response.completed\",\"response\":"+answer+"}\n\n")
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, answer)
	}))
	t.Cleanup(upstream.Close)
	return upstream, answer
}

const (
	pictureRequest = `{"model":"gpt-4o","input":"draw","tools":[{"type":"image_generation"}]}`
	pictureStream  = `{"model":"gpt-4o","input":"draw","tools":[{"type":"image_generation"}],"stream":true}`
	pictureNext    = `{"model":"gpt-4o","input":"now in blue","previous_response_id":"resp_picture"}`
)

func TestLargeResponse_IsReadAndContinuedOnAnyReplica(t *testing.T) {
	for name, request := range map[string]string{"whole": pictureRequest, "streamed": pictureStream} {
		t.Run(name, func(t *testing.T) {
			upstream, answer := newPictureUpstream(t, 10<<20-4096)
			g := newBackgroundReplicas(t)
			a, b := g.replica(upstream.URL), g.replica(upstream.URL)
			w := doReplicaHTTP(a, "POST", "/v1/responses", g.keys[a], strings.NewReader(request), map[string]string{"Content-Type": "application/json"})
			if w.Code != http.StatusOK || w.Header().Get("X-AgentCC-Response-Stored") != "" {
				t.Fatalf("create: %d, stored header %q", w.Code, w.Header().Get("X-AgentCC-Response-Stored"))
			}
			if w = doReplicaHTTP(b, "GET", "/v1/responses/resp_picture", g.keys[b], nil, nil); w.Code != http.StatusOK || w.Body.String() != answer {
				t.Errorf("GET: %d with %d bytes, want the whole answer of %d", w.Code, w.Body.Len(), len(answer))
			}
			g.want("continue", b, "POST", "/v1/responses", pictureNext, 200, "", "completed")
		})
	}
}

// A response over the size limit of Redis is not stored for a GET, and its
// header says so. It can be continued.
func TestLargeResponse_OverTheLimitIsStillContinued(t *testing.T) {
	upstream, _ := newPictureUpstream(t, 4096)
	g := newBackgroundReplicas(t)
	a, b := g.replica(upstream.URL), g.replica(upstream.URL)
	a.handlers.responsesStore.SetMaxPayloadBytes(4096)
	w := doReplicaHTTP(a, "POST", "/v1/responses", g.keys[a], strings.NewReader(pictureRequest), map[string]string{"Content-Type": "application/json"})
	if w.Code != http.StatusOK || w.Header().Get("X-AgentCC-Response-Stored") != "false" {
		t.Fatalf("create: %d, stored header %q, want 200 and false", w.Code, w.Header().Get("X-AgentCC-Response-Stored"))
	}
	g.want("GET", b, "GET", "/v1/responses/resp_picture", "", 404, "response_not_found", "")
	g.want("continue", b, "POST", "/v1/responses", pictureNext, 200, "", "completed")

	if w = doReplicaHTTP(b, "DELETE", "/v1/responses/resp_picture", g.keys[b], nil, nil); w.Code != http.StatusOK {
		t.Fatalf("DELETE: %d %s", w.Code, w.Body)
	}
	g.want("continue after the delete", a, "POST", "/v1/responses", pictureNext, 404, "response_not_found", "")
}
