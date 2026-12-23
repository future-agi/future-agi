package server

import (
	"bufio"
	"context"
	"encoding/json"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	capbudget "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const capLedgerAdminToken = "synthetic-cap-ledger-admin-token"

type capReadinessRESPServer struct {
	ln      net.Listener
	pingErr atomic.Bool
	mu      sync.Mutex
	closed  bool
	conns   map[net.Conn]struct{}
	wg      sync.WaitGroup
}

func newCapReadinessRESPServer(t *testing.T) *capReadinessRESPServer {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("listen: %v", err)
	}
	s := &capReadinessRESPServer{
		ln:    ln,
		conns: make(map[net.Conn]struct{}),
	}
	s.wg.Add(1)
	go func() {
		defer s.wg.Done()
		for {
			conn, err := ln.Accept()
			if err != nil {
				return
			}
			s.mu.Lock()
			if s.closed {
				s.mu.Unlock()
				_ = conn.Close()
				continue
			}
			s.conns[conn] = struct{}{}
			s.mu.Unlock()
			s.wg.Add(1)
			go func() {
				defer s.wg.Done()
				s.serve(conn)
			}()
		}
	}()
	t.Cleanup(func() {
		s.mu.Lock()
		s.closed = true
		for conn := range s.conns {
			_ = conn.Close()
		}
		s.mu.Unlock()
		_ = ln.Close()
		s.wg.Wait()
	})
	return s
}

func (s *capReadinessRESPServer) addr() string { return s.ln.Addr().String() }

func (s *capReadinessRESPServer) serve(conn net.Conn) {
	defer func() {
		s.mu.Lock()
		delete(s.conns, conn)
		s.mu.Unlock()
		_ = conn.Close()
	}()
	r := bufio.NewReader(conn)
	for {
		args, err := readCapReadinessRESP(r)
		if err != nil {
			return
		}
		if len(args) == 0 {
			continue
		}
		var reply string
		switch strings.ToUpper(args[0]) {
		case "PING":
			if s.pingErr.Load() {
				reply = "-LOADING Redis is loading the dataset in memory\r\n"
			} else {
				reply = "+PONG\r\n"
			}
		default:
			reply = "-ERR unknown command '" + args[0] + "'\r\n"
		}
		if _, err := io.WriteString(conn, reply); err != nil {
			return
		}
	}
}

func readCapReadinessRESP(r *bufio.Reader) ([]string, error) {
	line, err := r.ReadString('\n')
	if err != nil {
		return nil, err
	}
	line = strings.TrimRight(line, "\r\n")
	if !strings.HasPrefix(line, "*") {
		return strings.Fields(line), nil
	}
	n, err := strconv.Atoi(line[1:])
	if err != nil {
		return nil, err
	}
	args := make([]string, 0, n)
	for i := 0; i < n; i++ {
		hdr, err := r.ReadString('\n')
		if err != nil {
			return nil, err
		}
		size, err := strconv.Atoi(strings.TrimRight(hdr, "\r\n")[1:])
		if err != nil {
			return nil, err
		}
		buf := make([]byte, size+2)
		if _, err := io.ReadFull(r, buf); err != nil {
			return nil, err
		}
		args = append(args, string(buf[:size]))
	}
	return args, nil
}

func newCapLedgerTestServer(t *testing.T, redisEnabled bool, bp *capbudget.Plugin, client *redisstate.Client) *Server {
	t.Helper()
	cfg := config.DefaultConfig()
	cfg.Admin.Token = capLedgerAdminToken
	cfg.Redis.Enabled = redisEnabled
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("NewRegistry: %v", err)
	}
	var plugins []pipeline.Plugin
	if bp != nil {
		plugins = append(plugins, bp)
	}
	tenants := tenant.NewStore()
	var srv *Server
	if client != nil {
		srv = New(cfg, "", registry, pipeline.NewEngine(plugins...), auth.NewKeyStore(cfg.Auth), nil, nil, nil, testModelDBPtr(), tenants, nil, client)
	} else {
		srv = New(cfg, "", registry, pipeline.NewEngine(plugins...), auth.NewKeyStore(cfg.Auth), nil, nil, nil, testModelDBPtr(), tenants, nil)
	}
	readyEpoch733(srv)
	srv.ready.Store(true)
	releaseTestServer(t, srv)
	return srv
}

func decodeReadyzBody(t *testing.T, srv *Server) (int, map[string]any) {
	t.Helper()
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, httptest.NewRequest(http.MethodGet, "/readyz", nil))
	var body map[string]any
	if err := json.Unmarshal(w.Body.Bytes(), &body); err != nil {
		t.Fatalf("/readyz body %q: %v", w.Body.String(), err)
	}
	return w.Code, body
}

func putOrgCapConfig(t *testing.T, srv *Server, orgID string) (int, map[string]any) {
	t.Helper()
	payload := `{"budgets":{"enabled":true,"admission_caps_enabled":true,"fail_mode":"closed","no_max_tokens":"clamp","policy_revision":1,"key_ids":{"key-1":{"limit":0.05,"period":"daily","activated_at":"2025-01-01T00:00:00Z"}}}}`
	req := httptest.NewRequest(http.MethodPut, "/-/orgs/"+orgID+"/config", strings.NewReader(payload))
	req.Header.Set("Authorization", "Bearer "+capLedgerAdminToken)
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)
	var body map[string]any
	if err := json.Unmarshal(w.Body.Bytes(), &body); err != nil {
		t.Fatalf("PUT org config body %q: %v", w.Body.String(), err)
	}
	return w.Code, body
}

func TestReadyzAndOrgConfigPushReportReadySpendLedger(t *testing.T) {
	respSrv := newCapReadinessRESPServer(t)
	client, err := redisstate.NewClient(redisstate.Config{Address: respSrv.addr(), Timeout: time.Second})
	if err != nil {
		t.Fatalf("NewClient: %v", err)
	}
	t.Cleanup(func() { _ = client.Close() })

	bp := capbudget.New(nil, nil, false, nil)
	bp.SetRedisBudget(redisstate.NewBudgetStore(client, "test:readyz:budget:"))
	srv := newCapLedgerTestServer(t, true, bp, client)

	code, ready := decodeReadyzBody(t, srv)
	if code != http.StatusOK || ready["status"] != "ready" || ready["admission_cap_ledger"] != "ready" {
		t.Fatalf("/readyz = %d %v, want 200 status=ready admission_cap_ledger=ready", code, ready)
	}
	code, pushed := putOrgCapConfig(t, srv, "org-cap")
	if code != http.StatusOK || pushed["status"] != "ok" || pushed["admission_cap_ledger"] != "ready" {
		t.Fatalf("PUT org config = %d %v, want 200 status=ok admission_cap_ledger=ready", code, pushed)
	}

	respSrv.pingErr.Store(true)
	code, ready = decodeReadyzBody(t, srv)
	if code != http.StatusOK || ready["status"] != "ready" || ready["admission_cap_ledger"] != "unavailable" {
		t.Fatalf("/readyz while Redis down = %d %v, want 200 status=ready admission_cap_ledger=unavailable", code, ready)
	}
	code, pushed = putOrgCapConfig(t, srv, "org-cap")
	if code != http.StatusOK || pushed["status"] != "ok" || pushed["admission_cap_ledger"] != "unavailable" {
		t.Fatalf("PUT org config while Redis down = %d %v, want 200 status=ok admission_cap_ledger=unavailable", code, pushed)
	}

	respSrv.pingErr.Store(false)
	code, ready = decodeReadyzBody(t, srv)
	if code != http.StatusOK || ready["admission_cap_ledger"] != "ready" {
		t.Fatalf("/readyz after Redis recovery = %d %v, want 200 admission_cap_ledger=ready", code, ready)
	}
}

func TestReadyzReportsAbsentOrUnavailableWithoutLiveLedger(t *testing.T) {
	t.Run("no redis configured", func(t *testing.T) {
		bp := capbudget.New(nil, nil, false, nil)
		srv := newCapLedgerTestServer(t, false, bp, nil)
		code, ready := decodeReadyzBody(t, srv)
		if code != http.StatusOK || ready["admission_cap_ledger"] != "absent" {
			t.Fatalf("/readyz = %d %v, want 200 admission_cap_ledger=absent", code, ready)
		}
		code, pushed := putOrgCapConfig(t, srv, "org-absent")
		if code != http.StatusOK || pushed["admission_cap_ledger"] != "absent" {
			t.Fatalf("PUT org config = %d %v, want 200 admission_cap_ledger=absent", code, pushed)
		}
	})

	t.Run("redis configured but startup unavailable", func(t *testing.T) {
		bp := capbudget.New(nil, nil, false, nil)
		srv := newCapLedgerTestServer(t, true, bp, nil)
		code, ready := decodeReadyzBody(t, srv)
		if code != http.StatusOK || ready["admission_cap_ledger"] != "unavailable" {
			t.Fatalf("/readyz = %d %v, want 200 admission_cap_ledger=unavailable", code, ready)
		}
	})

	t.Run("no budget plugin", func(t *testing.T) {
		srv := newCapLedgerTestServer(t, true, nil, nil)
		code, ready := decodeReadyzBody(t, srv)
		if code != http.StatusOK || ready["admission_cap_ledger"] != "absent" {
			t.Fatalf("/readyz = %d %v, want 200 admission_cap_ledger=absent", code, ready)
		}
	})
}

func TestReadyzNotReadyDoesNotClaimLedgerReady(t *testing.T) {
	respSrv := newCapReadinessRESPServer(t)
	client, err := redisstate.NewClient(redisstate.Config{Address: respSrv.addr(), Timeout: time.Second})
	if err != nil {
		t.Fatalf("NewClient: %v", err)
	}
	t.Cleanup(func() { _ = client.Close() })

	bp := capbudget.New(nil, nil, false, nil)
	bp.SetRedisBudget(redisstate.NewBudgetStore(client, "test:readyz:notready:"))
	srv := newCapLedgerTestServer(t, true, bp, client)
	srv.ready.Store(false)

	code, body := decodeReadyzBody(t, srv)
	if code != http.StatusServiceUnavailable {
		t.Fatalf("/readyz while not ready = %d %v, want 503", code, body)
	}
	if body["admission_cap_ledger"] == "ready" {
		t.Fatalf("/readyz while not ready claimed admission_cap_ledger=ready: %v", body)
	}
}

func TestReadyzPre733StillReportsLedgerStatus(t *testing.T) {
	respSrv := newCapReadinessRESPServer(t)
	client, err := redisstate.NewClient(redisstate.Config{Address: respSrv.addr(), Timeout: time.Second})
	if err != nil {
		t.Fatalf("NewClient: %v", err)
	}
	t.Cleanup(func() { _ = client.Close() })

	app := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		json.NewEncoder(w).Encode(pre733ReadyzAnswers()["pre733"])
	}))
	t.Cleanup(app.Close)

	cfg := config.DefaultConfig()
	cfg.Redis.Enabled = true
	cfg.ControlPlane = config.ControlPlaneConfig{URL: app.URL, SyncOnStartup: true}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("NewRegistry: %v", err)
	}
	ks := auth.NewKeyStore(cfg.Auth, cfg.ControlPlane.SyncsKeys())
	bp := capbudget.New(nil, nil, false, nil)
	bp.SetRedisBudget(redisstate.NewBudgetStore(client, "test:readyz:pre733:"))
	orgs := tenant.NewStore()
	if err := loadOrgConfigs(t, orgs, noOrgConfigs); err != nil {
		t.Fatal(err)
	}
	srv := New(cfg, "", registry, pipeline.NewEngine(bp), ks, nil, nil, nil, testModelDBPtr(), orgs, nil, client)
	readyEpoch733(srv)
	srv.ready.Store(true)
	releaseTestServer(t, srv)

	if err := auth.SyncKeysFromControlPlane(context.Background(), app.URL, "", ks); err != nil {
		t.Fatalf("SyncKeysFromControlPlane: %v", err)
	}
	code, body := decodeReadyzBody(t, srv)
	if code != http.StatusOK || body["status"] != "ready" || body["control_plane"] != "pre-733" || body["admission_cap_ledger"] != "ready" {
		t.Fatalf("/readyz pre-733 = %d %v, want 200 status=ready control_plane=pre-733 admission_cap_ledger=ready", code, body)
	}
}
