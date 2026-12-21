package redisstate

import (
	"bufio"
	"bytes"
	"context"
	"fmt"
	"log/slog"
	"net"
	"os"
	"strconv"
	"strings"
	"testing"
	"time"
)

// fakeRedisServer speaks enough RESP2 (PING, HELLO, CLIENT, INFO, CONFIG GET)
// to exercise ProbeDurability deterministically in unit tests without Docker.
type fakeRedisServer struct {
	ln           net.Listener
	infoMemory   string
	infoPersist  string
	configValues map[string]string
	denyConfig   bool
}

func startFakeRedis(t *testing.T, infoMemory, infoPersist string, configValues map[string]string, denyConfig bool) string {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("listen: %v", err)
	}
	s := &fakeRedisServer{
		ln:           ln,
		infoMemory:   infoMemory,
		infoPersist:  infoPersist,
		configValues: configValues,
		denyConfig:   denyConfig,
	}
	go s.serve()
	t.Cleanup(func() { _ = ln.Close() })
	return ln.Addr().String()
}

func (s *fakeRedisServer) serve() {
	for {
		conn, err := s.ln.Accept()
		if err != nil {
			return
		}
		go s.handle(conn)
	}
}

func (s *fakeRedisServer) handle(conn net.Conn) {
	defer conn.Close()
	r := bufio.NewReader(conn)
	for {
		args, err := readRESPArray(r)
		if err != nil {
			return
		}
		if len(args) == 0 {
			continue
		}
		cmd := strings.ToUpper(args[0])
		switch cmd {
		case "HELLO":
			// Force RESP2 fallback cleanly.
			_, _ = conn.Write([]byte("-ERR unknown command 'HELLO'\r\n"))
		case "CLIENT":
			_, _ = conn.Write([]byte("+OK\r\n"))
		case "PING":
			_, _ = conn.Write([]byte("+PONG\r\n"))
		case "INFO":
			section := ""
			if len(args) > 1 {
				section = strings.ToLower(args[1])
			}
			body := s.infoMemory + "\r\n" + s.infoPersist
			switch section {
			case "memory":
				body = s.infoMemory
			case "persistence":
				body = s.infoPersist
			}
			writeBulk(conn, body)
		case "CONFIG":
			if s.denyConfig {
				_, _ = conn.Write([]byte("-ERR unknown command 'CONFIG'\r\n"))
				continue
			}
			if len(args) >= 3 && strings.EqualFold(args[1], "GET") {
				key := args[2]
				if val, ok := s.configValues[key]; ok {
					_, _ = fmt.Fprintf(conn, "*2\r\n$%d\r\n%s\r\n$%d\r\n%s\r\n", len(key), key, len(val), val)
				} else {
					_, _ = conn.Write([]byte("*0\r\n"))
				}
				continue
			}
			_, _ = conn.Write([]byte("-ERR unsupported CONFIG\r\n"))
		default:
			_, _ = conn.Write([]byte("+OK\r\n"))
		}
	}
}

func writeBulk(conn net.Conn, s string) {
	_, _ = fmt.Fprintf(conn, "$%d\r\n%s\r\n", len(s), s)
}

func readRESPArray(r *bufio.Reader) ([]string, error) {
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
		lenLine, err := r.ReadString('\n')
		if err != nil {
			return nil, err
		}
		lenLine = strings.TrimRight(lenLine, "\r\n")
		blen, err := strconv.Atoi(strings.TrimPrefix(lenLine, "$"))
		if err != nil {
			return nil, err
		}
		buf := make([]byte, blen+2)
		if _, err := r.Read(buf); err != nil {
			return nil, err
		}
		args = append(args, string(buf[:blen]))
	}
	return args, nil
}

func TestProbeDurability_ClassificationsAndFallbacks(t *testing.T) {
	tests := []struct {
		name           string
		infoMem        string
		infoPersist    string
		cfg            map[string]string
		denyConfig     bool
		wantStatus     DurabilityStatus
		wantDurable    bool
		wantConfigDeny bool
	}{
		{
			name:        "allkeys-lru gives unsafe_eviction",
			infoMem:     "# Memory\r\nmaxmemory:536870912\r\nmaxmemory_policy:allkeys-lru\r\n",
			infoPersist: "# Persistence\r\naof_enabled:1\r\nrdb_last_bgsave_status:ok\r\nrdb_changes_since_last_save:0\r\nrdb_last_save_time:1700000000\r\n",
			cfg:         map[string]string{"maxmemory-policy": "allkeys-lru", "maxmemory": "536870912", "appendonly": "yes", "save": "3600 1"},
			wantStatus:  DurabilityUnsafeEviction,
			wantDurable: false,
		},
		{
			name:        "noeviction with appendonly yes gives durable",
			infoMem:     "# Memory\r\nmaxmemory:536870912\r\nmaxmemory_policy:noeviction\r\n",
			infoPersist: "# Persistence\r\naof_enabled:1\r\nrdb_last_bgsave_status:ok\r\nrdb_changes_since_last_save:0\r\nrdb_last_save_time:1700000000\r\n",
			cfg:         map[string]string{"maxmemory-policy": "noeviction", "maxmemory": "536870912", "appendonly": "yes", "save": "3600 1"},
			wantStatus:  DurabilityDurable,
			wantDurable: true,
		},
		{
			name:        "noeviction with RDB only gives snapshot_only and is not durable",
			infoMem:     "# Memory\r\nmaxmemory:0\r\nmaxmemory_policy:noeviction\r\n",
			infoPersist: "# Persistence\r\naof_enabled:0\r\nrdb_last_bgsave_status:ok\r\nrdb_changes_since_last_save:12\r\nrdb_last_save_time:1700000000\r\n",
			cfg:         map[string]string{"maxmemory-policy": "noeviction", "maxmemory": "0", "appendonly": "no", "save": "3600 1 300 100"},
			wantStatus:  DurabilitySnapshotOnly,
			wantDurable: false,
		},
		{
			name:           "CONFIG disabled still classifies durable via INFO",
			infoMem:        "# Memory\r\nmaxmemory:536870912\r\nmaxmemory_policy:noeviction\r\n",
			infoPersist:    "# Persistence\r\naof_enabled:1\r\nrdb_last_bgsave_status:ok\r\nrdb_changes_since_last_save:0\r\nrdb_last_save_time:1700000000\r\n",
			denyConfig:     true,
			wantStatus:     DurabilityDurable,
			wantDurable:    true,
			wantConfigDeny: true,
		},
		{
			name:           "CONFIG disabled still classifies unsafe_eviction via INFO",
			infoMem:        "# Memory\r\nmaxmemory:0\r\nmaxmemory_policy:allkeys-lru\r\n",
			infoPersist:    "# Persistence\r\naof_enabled:0\r\nrdb_last_bgsave_status:ok\r\nrdb_changes_since_last_save:0\r\nrdb_last_save_time:1700000000\r\n",
			denyConfig:     true,
			wantStatus:     DurabilityUnsafeEviction,
			wantDurable:    false,
			wantConfigDeny: true,
		},
		{
			name:        "no persistence gives no_persistence",
			infoMem:     "# Memory\r\nmaxmemory:0\r\nmaxmemory_policy:noeviction\r\n",
			infoPersist: "# Persistence\r\naof_enabled:0\r\nrdb_last_bgsave_status:ok\r\nrdb_changes_since_last_save:0\r\nrdb_last_save_time:1700000000\r\n",
			cfg:         map[string]string{"maxmemory-policy": "noeviction", "maxmemory": "0", "appendonly": "no", "save": ""},
			wantStatus:  DurabilityNoPersistence,
			wantDurable: false,
		},
		{
			name:           "missing memory info gives unknown",
			infoMem:        "# Memory\r\n",
			infoPersist:    "# Persistence\r\n",
			denyConfig:     true,
			wantStatus:     DurabilityUnknown,
			wantDurable:    false,
			wantConfigDeny: true,
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			addr := startFakeRedis(t, tt.infoMem, tt.infoPersist, tt.cfg, tt.denyConfig)
			client, err := NewClient(Config{Address: addr, Timeout: 2 * time.Second})
			if err != nil {
				t.Fatalf("NewClient: %v", err)
			}
			defer client.Close()

			report := ProbeDurability(context.Background(), client, DependentStores(false))
			if report.Status != tt.wantStatus {
				t.Fatalf("status = %q, want %q (report=%+v)", report.Status, tt.wantStatus, report)
			}
			if report.IsDurable() != tt.wantDurable || report.Durable != tt.wantDurable {
				t.Fatalf("durable = %t/%t, want %t", report.Durable, report.IsDurable(), tt.wantDurable)
			}
			if report.ConfigDenied != tt.wantConfigDeny {
				t.Fatalf("config_denied = %t, want %t", report.ConfigDenied, tt.wantConfigDeny)
			}
			if !client.Available() {
				t.Fatalf("probe must not trip the circuit breaker")
			}

			// Flag off only warns (never fails).
			if err := EnforceDurability(report, false); err != nil {
				t.Fatalf("EnforceDurability(false) unexpected error: %v", err)
			}
			// Flag on fails closed unless durable.
			err = EnforceDurability(report, true)
			if tt.wantDurable && err != nil {
				t.Fatalf("EnforceDurability(true) unexpected error for durable: %v", err)
			}
			if !tt.wantDurable && err == nil {
				t.Fatalf("EnforceDurability(true) expected error for status=%s", report.Status)
			}
		})
	}
}

func TestLogDurability_NamesAllDependentStoresOnce(t *testing.T) {
	var buf bytes.Buffer
	old := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&buf, &slog.HandlerOptions{Level: slog.LevelInfo})))
	t.Cleanup(func() { slog.SetDefault(old) })

	report := DurabilityReport{
		Status:                  DurabilitySnapshotOnly,
		Reason:                  "rdb_only_without_aof",
		Stores:                  DependentStores(false),
		MaxMemoryPolicy:         "noeviction",
		AOFEnabled:              false,
		RDBLastBGSaveStatus:     "ok",
		RDBChangesSinceLastSave: 5,
		RDBLastSaveTime:         1700000000,
		ProbeSource:             "info+config",
	}
	LogDurability(report)
	logged := buf.String()
	if lines := strings.Count(strings.TrimSpace(logged), "\n") + 1; lines != 1 {
		t.Fatalf("expected 1 log line, got %d: %s", lines, logged)
	}
	if !strings.Contains(logged, "level=WARN") {
		t.Fatalf("snapshot_only must log WARN, got: %s", logged)
	}
	for _, store := range []string{"budget", "credit", "rate_limit", "run_charge", "batch"} {
		if !strings.Contains(logged, store) {
			t.Fatalf("log missing dependent store %q: %s", store, logged)
		}
	}
}

// TestProbeDurability_RealRedisContainers runs against live Redis containers
// supplied via environment variables.
func TestProbeDurability_RealRedisContainers(t *testing.T) {
	cases := []struct {
		envVar         string
		wantStatus     DurabilityStatus
		wantDurable    bool
		wantConfigDeny bool
	}{
		{"TEST_REDIS_LRU_ADDR", DurabilityUnsafeEviction, false, false},
		{"TEST_REDIS_DURABLE_ADDR", DurabilityDurable, true, false},
		{"TEST_REDIS_RDB_ONLY_ADDR", DurabilitySnapshotOnly, false, false},
		{"TEST_REDIS_NO_PERSIST_ADDR", DurabilityNoPersistence, false, false},
		{"TEST_REDIS_NO_CONFIG_DURABLE_ADDR", DurabilityDurable, true, true},
		{"TEST_REDIS_NO_CONFIG_LRU_ADDR", DurabilityUnsafeEviction, false, true},
		{"TEST_REDIS_NO_CONFIG_RDB_ADDR", DurabilitySnapshotOnly, false, true},
	}

	ranAny := false
	for _, tc := range cases {
		addr := os.Getenv(tc.envVar)
		if addr == "" {
			continue
		}
		ranAny = true
		t.Run(tc.envVar, func(t *testing.T) {
			client, err := NewClient(Config{Address: addr, Timeout: 3 * time.Second})
			if err != nil {
				t.Fatalf("NewClient(%s): %v", addr, err)
			}
			defer client.Close()

			report := ProbeDurability(context.Background(), client, DependentStores(false))
			if report.Status != tc.wantStatus {
				t.Fatalf("%s: status=%q want %q (report=%+v)", tc.envVar, report.Status, tc.wantStatus, report)
			}
			if report.IsDurable() != tc.wantDurable {
				t.Fatalf("%s: durable=%t want %t", tc.envVar, report.IsDurable(), tc.wantDurable)
			}
			if report.ConfigDenied != tc.wantConfigDeny {
				t.Fatalf("%s: config_denied=%t want %t (report=%+v)", tc.envVar, report.ConfigDenied, tc.wantConfigDeny, report)
			}
			if !client.Available() {
				t.Fatalf("%s: probe tripped circuit breaker", tc.envVar)
			}
		})
	}

	if addr := os.Getenv("TEST_REDIS_ADDR"); addr != "" {
		ranAny = true
		t.Run("TEST_REDIS_ADDR", func(t *testing.T) {
			client, err := NewClient(Config{Address: addr, Timeout: 3 * time.Second})
			if err != nil {
				t.Fatalf("NewClient(%s): %v", addr, err)
			}
			defer client.Close()
			report := ProbeDurability(context.Background(), client, DependentStores(false))
			if report.Status == DurabilityUnknown {
				t.Fatalf("unexpected unknown status against live Redis %s: %+v", addr, report)
			}
			if report.MaxMemoryPolicy == "" {
				t.Fatalf("expected non-empty maxmemory_policy from live Redis: %+v", report)
			}
		})
	}

	if !ranAny {
		t.Skip("no TEST_REDIS_*_ADDR environment variables set")
	}
}
