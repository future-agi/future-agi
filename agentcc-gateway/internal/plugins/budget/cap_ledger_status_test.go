package budget

import (
	"bufio"
	"context"
	"io"
	"net"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

type capStatusRESPServer struct {
	ln      net.Listener
	pingErr atomic.Bool
	mu      sync.Mutex
	closed  bool
	conns   map[net.Conn]struct{}
	wg      sync.WaitGroup
}

func newCapStatusRESPServer(t *testing.T) *capStatusRESPServer {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("listen: %v", err)
	}
	s := &capStatusRESPServer{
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

func (s *capStatusRESPServer) addr() string { return s.ln.Addr().String() }

func (s *capStatusRESPServer) serve(conn net.Conn) {
	defer func() {
		s.mu.Lock()
		delete(s.conns, conn)
		s.mu.Unlock()
		_ = conn.Close()
	}()
	r := bufio.NewReader(conn)
	for {
		args, err := readCapStatusRESP(r)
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

func readCapStatusRESP(r *bufio.Reader) ([]string, error) {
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

func TestPluginCapLedgerStatusAbsentWithoutStore(t *testing.T) {
	var nilPlugin *Plugin
	if got := nilPlugin.CapLedgerStatus(context.Background()); got != CapLedgerAbsent {
		t.Fatalf("nil plugin CapLedgerStatus() = %q, want %q", got, CapLedgerAbsent)
	}

	p := New(nil, nil, false, nil)
	if got := p.CapLedgerStatus(context.Background()); got != CapLedgerAbsent {
		t.Fatalf("plugin without store CapLedgerStatus() = %q, want %q", got, CapLedgerAbsent)
	}

	// A RedisBudgetBackend that does not supply a CapHoldStore leaves capStore nil.
	p.SetRedisBudget(&outageLedger{available: true, readOK: true})
	if got := p.CapLedgerStatus(context.Background()); got != CapLedgerAbsent {
		t.Fatalf("plugin without CapHoldStore CapLedgerStatus() = %q, want %q", got, CapLedgerAbsent)
	}
}

func TestPluginCapLedgerStatusReadyAndUnavailableWithRedisBudget(t *testing.T) {
	srv := newCapStatusRESPServer(t)
	client, err := redisstate.NewClient(redisstate.Config{Address: srv.addr(), Timeout: time.Second})
	if err != nil {
		t.Fatalf("NewClient: %v", err)
	}
	t.Cleanup(func() { _ = client.Close() })

	p := New(nil, nil, false, nil)
	p.SetRedisBudget(redisstate.NewBudgetStore(client, "test:plugin:ledger:"))

	if got := p.CapLedgerStatus(context.Background()); got != CapLedgerReady {
		t.Fatalf("live ledger CapLedgerStatus() = %q, want %q", got, CapLedgerReady)
	}

	srv.pingErr.Store(true)
	if got := p.CapLedgerStatus(context.Background()); got != CapLedgerUnavailable {
		t.Fatalf("failing ledger CapLedgerStatus() = %q, want %q", got, CapLedgerUnavailable)
	}

	srv.pingErr.Store(false)
	if got := p.CapLedgerStatus(context.Background()); got != CapLedgerReady {
		t.Fatalf("recovered ledger CapLedgerStatus() = %q, want %q", got, CapLedgerReady)
	}

	_ = client.Close()
	if got := p.CapLedgerStatus(context.Background()); got != CapLedgerUnavailable {
		t.Fatalf("closed ledger CapLedgerStatus() = %q, want %q", got, CapLedgerUnavailable)
	}
}

func TestPluginCapLedgerStatusUnavailableWithNilClientStore(t *testing.T) {
	p := New(nil, nil, false, nil)
	p.SetCapStore(redisstate.NewCapHoldStore(nil, "test:plugin:nil:"))
	if got := p.CapLedgerStatus(context.Background()); got != CapLedgerUnavailable {
		t.Fatalf("nil-client store CapLedgerStatus() = %q, want %q", got, CapLedgerUnavailable)
	}
}
