package server

import (
	"fmt"
	"io"
	"net"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

// A body that does not arrive within the read limit is a 408 that says so, on
// every kind of route that reads one. A body that is cut short is still a 400.
func TestSlowRequestBodyIsARequestTimeout(t *testing.T) {
	cfg := config.DefaultConfig()
	cfg.Routing.Scheduled.Enabled = true
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{Name: "test", Key: routeTestKey}}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)
	ts := httptest.NewUnstartedServer(srv.httpServer.Handler)
	ts.Config.ReadTimeout = 500 * time.Millisecond
	ts.Start()
	t.Cleanup(ts.Close)

	const jsonType, form = "application/json", "multipart/form-data; boundary=b"
	const formBody = "--b\r\nContent-Disposition: form-data; name=\"file\"; filename=\"a.txt\"\r\n\r\nhalf"
	for _, tc := range []struct{ path, contentType, half string }{
		{"/v1/chat/completions", jsonType, `{"model":`},
		{"/v1/messages", jsonType, `{"model":`},
		{"/v1/embeddings", jsonType, `{"model":`},
		// These reach the handler's own read: the guard in front reads JSON only.
		{"/v1/chat/completions", "text/plain", `{"model":`},
		{"/v1/completions", "text/plain", `{"model":`},
		{"/v1/responses", "text/plain", `{"model":`},
		{"/v1/messages", "text/plain", `{"model":`},
		{"/v1/embeddings", "text/plain", `{"model":`},
		{"/v1/messages/count_tokens", "text/plain", `{"model":`},
		{"/v1beta/models/m:generateContent", "text/plain", `{"contents":`},
		{"/v1/images/generations", "text/plain", `{"model":`},
		{"/v1/audio/speech", "text/plain", `{"model":`},
		{"/v1/rerank", "text/plain", `{"model":`},
		{"/v1/search", "text/plain", `{"query":`},
		{"/v1/ocr", "text/plain", `{"model":`},
		{"/v1/batches", "text/plain", `{"requests":[`},
		{"/v1/scheduled", "text/plain", `{"request":{`},
		{"/v1/files", form, formBody},
		{"/v1/audio/transcriptions", form, formBody},
		{"/v1/audio/translations", form, formBody},
	} {
		send := func(t *testing.T, cutShort bool) (status, body string) {
			conn, err := net.Dial("tcp", ts.Listener.Addr().String())
			if err != nil {
				t.Fatal(err)
			}
			defer conn.Close()
			_ = conn.SetDeadline(time.Now().Add(10 * time.Second))
			fmt.Fprintf(conn, "POST %s HTTP/1.1\r\nHost: gateway\r\nAuthorization: Bearer %s\r\nContent-Type: %s\r\nContent-Length: 4096\r\n\r\n%s", tc.path, routeTestKey, tc.contentType, tc.half)
			if cutShort {
				_ = conn.(*net.TCPConn).CloseWrite()
			}
			answer, _ := io.ReadAll(conn)
			status, rest, _ := strings.Cut(string(answer), "\r\n")
			_, body, _ = strings.Cut(rest, "\r\n\r\n")
			return status, body
		}
		t.Run(tc.path+" "+tc.contentType, func(t *testing.T) {
			t.Parallel()
			status, body := send(t, false)
			if !strings.HasPrefix(status, "HTTP/1.1 408 ") || !strings.Contains(body, "The request body did not arrive in time.") {
				t.Errorf("slow body: %s %s; want a 408 that says why", status, body)
			}
			if strings.Contains(body, "127.0.0.1") || strings.Contains(body, "read tcp") {
				t.Errorf("answer shows a network address: %s", body)
			}
			if status, body := send(t, true); !strings.HasPrefix(status, "HTTP/1.1 400 ") {
				t.Errorf("cut-short body: %s %s; want 400", status, body)
			}
		})
	}
}
