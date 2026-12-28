package server

import (
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
)

// A body that stops arriving is refused without the gateway's socket
// addresses, on every kind of route that reads one.
func TestStalledRequestBodyAnswerHasNoNetworkAddress(t *testing.T) {
	cfg := config.DefaultConfig()
	cfg.Routing.Scheduled.Enabled = true
	cfg.Auth.Enabled = true
	const adminToken = "synthetic-admin-body-token-0123456789"
	cfg.Admin.Token = adminToken
	cfg.Admin.ListenAddr = "127.0.0.1:0"
	cfg.Auth.Keys = []config.AuthKeyConfig{{Name: "test", Key: routeTestKey}}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	srv := New(cfg, "", registry, pipeline.NewEngine(), auth.NewKeyStore(cfg.Auth), nil, nil, nil, testModelDBPtr(), nil, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)
	listen := func(h http.Handler) string {
		ts := httptest.NewUnstartedServer(h)
		ts.Config.ReadTimeout = 500 * time.Millisecond
		ts.Start()
		t.Cleanup(ts.Close)
		return ts.Listener.Addr().String()
	}
	public, admin := listen(srv.httpServer.Handler), listen(srv.AdminHandler())

	const form = "multipart/form-data; boundary=b"
	const formBody = "--b\r\nContent-Disposition: form-data; name=\"file\"; filename=\"a.txt\"\r\n\r\nhalf"
	for _, tc := range []struct{ addr, token, path, contentType, half, want string }{
		{public, routeTestKey, "/v1/batches", "text/plain", `{"requests":[`, "408"},
		{public, routeTestKey, "/v1/scheduled", "text/plain", `{"request":{`, "408"},
		{public, routeTestKey, "/v1/files", form, formBody, "408"},
		{public, routeTestKey, "/v1/audio/transcriptions", form, formBody, "408"},
		{public, routeTestKey, "/v1/audio/translations", form, formBody, "408"},
		{public, routeTestKey, "/v1/chat/completions", "application/json", `{"model":`, "408"},
		{public, routeTestKey, "/v1/messages", "application/json", `{"model":`, "408"},
		{admin, adminToken, "/-/keys/sync", "application/json", `{"keys":[`, "400"},
	} {
		t.Run(tc.path, func(t *testing.T) {
			t.Parallel()
			conn, err := net.Dial("tcp", tc.addr)
			if err != nil {
				t.Fatal(err)
			}
			defer conn.Close()
			_ = conn.SetDeadline(time.Now().Add(10 * time.Second))
			fmt.Fprintf(conn, "POST %s HTTP/1.1\r\nHost: gateway\r\nAuthorization: Bearer %s\r\nContent-Type: %s\r\nContent-Length: 4096\r\n\r\n%s", tc.path, tc.token, tc.contentType, tc.half)
			answer, _ := io.ReadAll(conn)
			status, body, _ := strings.Cut(string(answer), "\r\n")
			if !strings.HasPrefix(status, "HTTP/1.1 "+tc.want+" ") {
				t.Fatalf("want a %s answer, got %q", tc.want, answer)
			}
			for _, leak := range []string{"read tcp", tc.addr, conn.LocalAddr().String()} {
				if strings.Contains(body, leak) {
					t.Errorf("answer contains %q: %s", leak, body)
				}
			}
		})
	}
}

// Only the text of a network read error changes: what handlers look for in a
// body error, a timeout, a size limit or a cut-short body, is still there.
func TestBodyReadErrorKeepsWhatHandlersCheck(t *testing.T) {
	netErr := func(cause error) error {
		return &net.OpError{Op: "read", Net: "tcp", Source: &net.TCPAddr{IP: net.IPv4(10, 0, 0, 1), Port: 1}, Err: cause}
	}
	for _, tc := range []struct {
		name    string
		err     error
		timeout bool
		text    string
	}{
		{"timeout", netErr(os.ErrDeadlineExceeded), true, "did not arrive in time"},
		{"reset", netErr(errors.New("connection reset by peer")), false, "connection failed"},
		{"cut short", io.ErrUnexpectedEOF, false, io.ErrUnexpectedEOF.Error()},
	} {
		t.Run(tc.name, func(t *testing.T) {
			req := httptest.NewRequest(http.MethodPost, "/", io.MultiReader(strings.NewReader("half"), errReader{tc.err}))
			hideBodyReadAddresses(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				read, err := io.ReadAll(r.Body)
				if string(read) != "half" || !errors.Is(err, tc.err) || common.ReadTimedOut(err) != tc.timeout {
					t.Fatalf("read %q, err %v, timed out %v", read, err, common.ReadTimedOut(err))
				}
				if !strings.Contains(err.Error(), tc.text) || strings.Contains(err.Error(), "10.0.0.1") {
					t.Fatalf("error text = %q", err)
				}
			})).ServeHTTP(httptest.NewRecorder(), req)
		})
	}
	t.Run("size limit", func(t *testing.T) {
		req := httptest.NewRequest(http.MethodPost, "/", strings.NewReader("too long"))
		hideBodyReadAddresses(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			_, err := io.ReadAll(http.MaxBytesReader(w, r.Body, 3))
			var tooLarge *http.MaxBytesError
			if !errors.As(err, &tooLarge) {
				t.Fatalf("err = %v, want a MaxBytesError", err)
			}
		})).ServeHTTP(httptest.NewRecorder(), req)
	})
}

type errReader struct{ err error }

func (r errReader) Read([]byte) (int, error) { return 0, r.err }
