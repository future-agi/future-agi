package server

import (
	"context"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"runtime/debug"
	"strconv"
	"strings"
	"syscall"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

// aheadOfPeer is TCP_NOTSENT_LOWAT of the socket of this process whose other end is client.
func aheadOfPeer(t *testing.T, client net.Addr) int {
	t.Helper()
	fds, err := os.ReadDir("/proc/self/fd")
	if err != nil {
		t.Fatal(err)
	}
	for _, f := range fds {
		fd, _ := strconv.Atoi(f.Name())
		peer, err := syscall.Getpeername(fd)
		if err != nil {
			continue
		}
		var addr string
		switch p := peer.(type) {
		case *syscall.SockaddrInet4:
			addr = (&net.TCPAddr{IP: p.Addr[:], Port: p.Port}).String()
		case *syscall.SockaddrInet6:
			addr = (&net.TCPAddr{IP: p.Addr[:], Port: p.Port}).String()
		}
		if addr != client.String() {
			continue
		}
		size, err := syscall.GetsockoptInt(fd, syscall.IPPROTO_TCP, 25)
		if err != nil {
			t.Fatal(err)
		}
		return size
	}
	t.Fatalf("no socket of the gateway for %s", client)
	return 0
}

// Each listener that serves the routes for models bounds what a connection takes ahead of a
// client for a stream with large events, but not for HTTP/2.
func TestEachListenerBoundsWhatASlowClientLeaves(t *testing.T) {
	seen := make(chan struct{})
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = io.WriteString(w, "data: {\"id\":\"c1\",\"object\":\"chat.completion.chunk\",\"model\":\"gpt-4o\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\""+strings.Repeat("a", 300_000)+"\"}}]}\n\n")
		_ = http.NewResponseController(w).Flush()
		select { // the stream goes on until the connection was looked at
		case <-seen:
		case <-r.Context().Done():
		}
		_, _ = io.WriteString(w, "data: {\"id\":\"c1\",\"object\":\"chat.completion.chunk\",\"model\":\"gpt-4o\",\"choices\":[{\"index\":0,\"delta\":{},\"finish_reason\":\"stop\"}]}\n\ndata: [DONE]\n\n")
	}))
	t.Cleanup(upstream.Close)
	defer debug.SetMemoryLimit(debug.SetMemoryLimit(819 << 20)) // without one, a gateway bounds no answers
	g := startTLSGateway(t, upstream.URL, nil)

	cfg := config.DefaultConfig()
	cfg.Server.Host, cfg.Server.Port = "127.0.0.1", 0
	early, err := StartEarlyHTTPListener(cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = early.Close() })
	early.Attach(g.srv.httpServer.Handler)

	internal := &Server{cfg: config.DefaultConfig()}
	internal.cfg.Security.InternalListenAddr = "127.0.0.1:0"
	internal.configureInternalListener(g.srv.httpServer.Handler)
	l, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	go func() { _ = internal.internalServer.Serve(l) }()
	t.Cleanup(func() { _ = internal.internalServer.Close() })

	for _, test := range []struct {
		name, url string
		h2        bool
	}{
		{"plain", "http://" + g.httpAddr, false},
		{"HTTPS", g.httpsURL, false},
		{"HTTPS with HTTP/2", g.httpsURL, true},
		{"before the start has ended", "http://" + early.Addr(), false},
		{"internal", "http://" + l.Addr().String(), false},
	} {
		t.Run(test.name, func(t *testing.T) {
			c := g.client(test.h2)
			var client net.Addr
			c.Transport.(*http.Transport).DialContext = func(ctx context.Context, network, addr string) (net.Conn, error) {
				conn, err := new(net.Dialer).DialContext(ctx, network, addr)
				if err == nil {
					client = conn.LocalAddr()
				}
				return conn, err
			}
			defer c.CloseIdleConnections()
			resp, err := c.Post(test.url+"/v1/chat/completions", "application/json",
				strings.NewReader(`{"model":"gpt-4o","stream":true,"messages":[{"role":"user","content":"hi"}]}`))
			if err != nil {
				t.Fatal(err)
			}
			defer resp.Body.Close()
			if resp.StatusCode != http.StatusOK || (resp.ProtoMajor == 2) != test.h2 {
				body, _ := io.ReadAll(resp.Body)
				t.Fatalf("%s %s: %s", resp.Proto, resp.Status, body)
			}
			if _, err := io.CopyN(io.Discard, resp.Body, 300_000); err != nil {
				t.Fatal(err)
			}
			if size := aheadOfPeer(t, client); (size == 128<<10) == test.h2 {
				t.Errorf("the connection takes %d ahead", size)
			}
			select {
			case seen <- struct{}{}:
			case <-time.After(10 * time.Second):
				t.Fatal("the provider does not wait")
			}
			if _, err := io.Copy(io.Discard, resp.Body); err != nil {
				t.Fatal(err)
			}
			if size := aheadOfPeer(t, client); size == 128<<10 {
				t.Error("the connection keeps its bound after the request")
			}
		})
	}
}
