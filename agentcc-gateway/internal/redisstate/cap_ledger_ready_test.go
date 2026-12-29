package redisstate

import (
	"bufio"
	"context"
	"errors"
	"io"
	"net"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

type capLedgerProbeServer struct {
	ln      net.Listener
	pingErr atomic.Bool
	mu      sync.Mutex
	closed  bool
	conns   map[net.Conn]struct{}
	wg      sync.WaitGroup
}

func newCapLedgerProbeServer(t *testing.T) *capLedgerProbeServer {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("listen: %v", err)
	}
	s := &capLedgerProbeServer{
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

func (s *capLedgerProbeServer) addr() string { return s.ln.Addr().String() }

func (s *capLedgerProbeServer) serve(conn net.Conn) {
	defer func() {
		s.mu.Lock()
		delete(s.conns, conn)
		s.mu.Unlock()
		_ = conn.Close()
	}()
	r := bufio.NewReader(conn)
	for {
		args, err := readCapProbeRESP(r)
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

func readCapProbeRESP(r *bufio.Reader) ([]string, error) {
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

func TestCapHoldStoreReadyReportsLiveAndUnavailableStates(t *testing.T) {
	var nilStore *CapHoldStore
	if err := nilStore.Ready(context.Background()); !errors.Is(err, ErrAgentBudgetUnavailable) {
		t.Fatalf("nil store Ready() = %v, want %v", err, ErrAgentBudgetUnavailable)
	}
	if err := NewCapHoldStore(nil, "test:cap:").Ready(context.Background()); !errors.Is(err, ErrAgentBudgetUnavailable) {
		t.Fatalf("nil client Ready() = %v, want %v", err, ErrAgentBudgetUnavailable)
	}

	srv := newCapLedgerProbeServer(t)
	client, err := NewClient(Config{Address: srv.addr(), Timeout: time.Second})
	if err != nil {
		t.Fatalf("NewClient: %v", err)
	}
	t.Cleanup(func() { _ = client.Close() })
	store := NewBudgetStore(client, "test:cap:").CapHolds()

	if err := store.Ready(context.Background()); err != nil {
		t.Fatalf("live store Ready() = %v, want nil", err)
	}

	srv.pingErr.Store(true)
	if err := store.Ready(context.Background()); err == nil {
		t.Fatal("unreachable store Ready() = nil, want error")
	}

	srv.pingErr.Store(false)
	if err := store.Ready(context.Background()); err != nil {
		t.Fatalf("recovered store Ready() = %v, want nil", err)
	}

	_ = client.Close()
	if err := store.Ready(context.Background()); !errors.Is(err, ErrAgentBudgetUnavailable) {
		t.Fatalf("closed client Ready() = %v, want %v", err, ErrAgentBudgetUnavailable)
	}
}

func TestCapHoldStoreReadyRespectsCircuitBreakerWithoutConsumingHalfOpenProbe(t *testing.T) {
	srv := newCapLedgerProbeServer(t)
	client, err := NewClient(Config{Address: srv.addr(), Timeout: time.Second})
	if err != nil {
		t.Fatalf("NewClient: %v", err)
	}
	t.Cleanup(func() { _ = client.Close() })
	store := NewBudgetStore(client, "test:cap:breaker:").CapHolds()

	client.breaker = newCircuitBreaker(3, time.Hour)
	for i := 0; i < 3; i++ {
		client.breaker.recordFailure()
	}
	openedBefore := client.breaker.openedAt.Load()
	if err := store.Ready(context.Background()); !errors.Is(err, ErrCircuitOpen) {
		t.Fatalf("open breaker Ready() = %v, want %v", err, ErrCircuitOpen)
	}
	if got := client.breaker.openedAt.Load(); got != openedBefore {
		t.Fatalf("Ready() mutated breaker openedAt from %d to %d", openedBefore, got)
	}

	client.breaker = newCircuitBreaker(3, 5*time.Millisecond)
	for i := 0; i < 3; i++ {
		client.breaker.recordFailure()
	}
	time.Sleep(15 * time.Millisecond)
	openedBefore = client.breaker.openedAt.Load()
	if err := store.Ready(context.Background()); err != nil {
		t.Fatalf("half-open live store Ready() = %v, want nil", err)
	}
	if got := client.breaker.openedAt.Load(); got != openedBefore {
		t.Fatalf("Ready() consumed half-open probe slot: openedAt %d -> %d", openedBefore, got)
	}
	if !client.Available() {
		t.Fatal("half-open probe slot was no longer available for the next operation")
	}
}

func TestCapHoldStoreReadyHonorsCancelledContext(t *testing.T) {
	srv := newCapLedgerProbeServer(t)
	client, err := NewClient(Config{Address: srv.addr(), Timeout: time.Second})
	if err != nil {
		t.Fatalf("NewClient: %v", err)
	}
	t.Cleanup(func() { _ = client.Close() })
	store := NewBudgetStore(client, "test:cap:ctx:").CapHolds()

	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if err := store.Ready(ctx); err == nil {
		t.Fatal("cancelled context Ready() = nil, want error")
	}
}
