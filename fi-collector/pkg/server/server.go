// Package server hosts a minimal OTLP/gRPC receiver. Why minimal vs the
// full OTel collector framework:
//
//   - The collector framework brings ≈300 MB of transitive deps and a
//     plugin / factory wiring story that's overkill when we only need ONE
//     receiver, ONE processor pipeline and ONE exporter.
//   - The OTLP wire spec is small (~150 LOC to handle ExportTraceServiceRequest)
//     and stable; we get bit-for-bit OTLP compliance without the framework.
//   - Building light keeps cold-start under 100 ms — important for
//     local-dev `docker compose up` iteration.
//
// If we ever need multi-pipeline routing, sampling, or tail-based sampling,
// we should reach for the OTel collector framework at that point. For now,
// less is more.
package server

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"net"
	"net/http"
	"os"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	chexp "github.com/future-agi/future-agi/fi-collector/exporter/clickhouse25exporter"
	"github.com/future-agi/future-agi/fi-collector/pkg/auth"
	"github.com/future-agi/future-agi/fi-collector/pkg/chwriter"
	"github.com/future-agi/future-agi/fi-collector/pkg/curatedwriter"
	"github.com/future-agi/future-agi/fi-collector/pkg/observedcatalog"
	"github.com/future-agi/future-agi/fi-collector/pkg/traceavailable"
	"github.com/future-agi/future-agi/fi-collector/pkg/trajectory"
	"go.opentelemetry.io/collector/pdata/ptrace"
	"go.opentelemetry.io/collector/pdata/ptrace/ptraceotlp"
	"golang.org/x/sync/semaphore"
	"google.golang.org/genproto/googleapis/rpc/errdetails"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/metadata"
	"google.golang.org/grpc/stats"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/types/known/durationpb"
)

// Config is what main() passes us. Public fields = YAML wire format.
type Config struct {
	// ObsoleteMaxPendingRows is decoded only to reject stale YAML at startup.
	ObsoleteMaxPendingRows *int          `yaml:"max_pending_rows"`
	GRPCAddr               string        `yaml:"grpc_addr"`         // :4317 default
	HTTPAddr               string        `yaml:"http_addr"`         // :4318 default; empty disables
	BatchMaxRows           int           `yaml:"batch_max_rows"`    // flush after N rows
	BatchMaxAge            time.Duration `yaml:"batch_max_age"`     // flush after X time
	GRPCMaxRecvMiB         int           `yaml:"grpc_max_recv_mib"` // max gRPC message size in MiB; 0 = the body cap
	// IngestBudgetMiB bounds the heap all OTLP requests hold at once, from
	// their bodies to their rows' insert (see ingest_limits.go). 0 = derived
	// from the Go memory limit.
	IngestBudgetMiB int `yaml:"ingest_budget_mib"`
	// MaxBodyMiB caps an OTLP/HTTP body, as sent and decompressed. 0 = 16,
	// lowered when the budget cannot hold one.
	MaxBodyMiB int `yaml:"otlp_max_body_mib"`
	// MaxConnections caps the open connections of each listener; a
	// connection past it is closed at once. 0 = no limit.
	MaxConnections int `yaml:"otlp_max_connections"`
	// IngestMaxWait is the longest one request waits, wire and work pools
	// together, for its share of the ingest budget; then it is refused as
	// busy (503 + Retry-After: 1, UNAVAILABLE). 0 = 2s.
	IngestMaxWait time.Duration `yaml:"ingest_max_wait"`
	// InsertConcurrency is how many ClickHouse inserts of pending rows run at
	// once. 0 = 3 from a 512 MiB Go memory limit up (and with none), 2 from
	// 384 MiB, else 1.
	InsertConcurrency int `yaml:"insert_concurrency"`
	// UsageQueueDepth bounds the deduplicated-request usage jobs waiting for
	// a usage worker (0 = 4096). A drain whose job finds the queue full
	// emits it inline; jobs are never dropped.
	UsageQueueDepth int `yaml:"usage_queue_depth"`
	// UsageWorkers is how many goroutines emit usage jobs (0 = 2).
	UsageWorkers int `yaml:"usage_workers"`
	// ShutdownDrainTimeout bounds the listeners and drains at shutdown, from
	// its start: then they stop waiting on calls and ClickHouse, and the
	// writer dead-letters the rows not stored yet. 0 = 5s, which leaves 5s of
	// the 10s stop grace of Docker and supervisord for the shutdown tail. The
	// usage workers' stop (stopUsageWorkers) runs after it and is not bounded
	// by it: at worst usageShutdownWait + usageShutdownDrain +
	// usageShutdownJoin (16s), then the usage emitter's Close (about 6s).
	// With the trajectory store on, that fits neither a 10s stop nor the
	// Helm chart's defaults: the chart sets this to 20s, so the stop takes
	// about 42s against the 35s left of its 45s grace after the 10s preStop
	// sleep. Operators running the store must raise
	// fiCollector.terminationGracePeriodSeconds and set this through
	// fiCollector.extraEnv, since the chart derives it from the grace.
	ShutdownDrainTimeout time.Duration `yaml:"shutdown_drain_timeout"`
}

const (
	defaultUsageQueueDepth = 4096
	defaultUsageWorkers    = 2
)

// Server owns the gRPC + HTTP OTLP listeners and the batch flusher goroutines.
//
// gRPC and HTTP both decode an OTLP ExportTraceServiceRequest, run the same
// converter, and push rows onto the same `pending` buffer. The wire layer is
// the only difference: gRPC uses the generated stub; HTTP accepts
// `application/x-protobuf` and `application/json` per the OTLP/HTTP spec.
type Server struct {
	attachmentStager AttachmentBindingStager
	traceNotifier    TraceNotifier
	deletedTraces    DeletedTraceLookup
	cfg              Config
	writer           *chwriter.Writer
	curated          *curatedwriter.Writer // CH-derived dimensions dual-write (P3b step2 HALF 2)
	propertyCatalog  PropertyCatalogWriter // observed keys + values spool; default nil
	auth             *auth.Authenticator
	router           auth.SimulationRouter // nil: requests of sandbox keys are dropped
	refusalLog       auth.LogLimiter
	writeLog         auth.LogLimiter
	usage            UsageEmitter
	metering         Metering
	log              *slog.Logger
	pricer           chexp.Pricer
	trajCfg          trajectory.Config
	trajSeen         *trajectory.SeenStore
	trajGate         trajectory.WriteGate // nil: closed, no span is extracted
	grpc             *grpc.Server
	httpd            *http.Server
	pii              piiScrubber

	// The ingest budget (ingest_limits.go): its two pools, the live-heap
	// backstop, the gRPC in-flight limits, and what was refused.
	limits      ingestLimits
	wire, work  *memPool
	heap        *heapGuard
	grpcStreams *semaphore.Weighted // authenticated calls (grpcMaxStreams)
	grpcPending *semaphore.Weighted // calls being authenticated (grpcMaxUnverified)
	stats       ingestStats
	readTimeout time.Duration // for one body or gRPC message, from its wire lease
	// grpcAuth authenticates an Export call from its metadata, before its
	// message is read; grpcKnown reports, from the auth cache alone, whether
	// a call's key is known to be valid; requireCreds makes the tap handle
	// refuse calls with no credentials. All follow auth; tests replace them.
	grpcAuth     func(context.Context) (context.Context, error)
	grpcKnown    func(metadata.MD) bool
	requireCreds bool
	// recvWithRecvMsg makes Export read its message with RecvMsg, as when
	// grpc-go's transport stream does not offer transportMsgReader. Tests.
	recvWithRecvMsg bool
	// grpcIdle, grpcAge, grpcHandshake: keepalive.ServerParameters'
	// MaxConnectionIdle and MaxConnectionAge, and grpc.ConnectionTimeout
	// (grpcMaxConnIdle, grpcMaxConnAge, grpcConnTimeout); tests shorten them.
	grpcIdle, grpcAge, grpcHandshake time.Duration
	// Listener counters, for /healthz: connections closed past the cap, and
	// gRPC connections closed for small DATA frames (frameGuardConn).
	grpcConnsRefused, httpConnsRefused atomic.Int64
	smallFrameConns                    atomic.Int64
	tapRefusalConns                    atomic.Int64 // closed at grpcMaxTapRefusals
	draining                           atomic.Int32 // drains under way (the work pool's busy)
	// trajSentinelNameSpans counts dedup spans stored inline because a
	// producer attribute carries a trajectory sentinel's name.
	trajSentinelNameSpans atomic.Int64
	// trajStats counts what dedup did with the spans it extracted, for the
	// /healthz trajectory section (TrajectoryStats).
	trajStats trajectoryCounters
	// Usage dispatcher (usage_dispatch.go): drains hand deduplicated
	// requests' usage jobs to usage workers. usageRunning is set while the
	// workers run (Run); otherwise a drain emits its job inline.
	usageCh      chan usageJob
	usageStop    chan struct{}
	usageWG      sync.WaitGroup
	usageRunning atomic.Bool
	usageInline  atomic.Int64
	// usageFlight holds the jobs usage workers are writing (until their
	// events are written or failed); usageAbandoned is set once shutdown
	// stops starting jobs. Both under usageFlightMu.
	usageFlightMu  sync.Mutex
	usageFlight    map[*usageFlight]struct{}
	usageAbandoned bool
	usageCount     usageCounters
	// grpcConns holds the open OTLP/gRPC connections by remote address, for
	// grpcConnTracker.
	grpcConns sync.Map

	// Batching: the receiver handler pushes converted rows onto `pending` and
	// signals via `pendCh`. Flusher goroutines (limits.inserts of them) drain
	// it on either the row-count or age trigger: each wake-up goes to one idle
	// flusher, which swaps the pending batch out and inserts it, so up to
	// limits.inserts inserts run at once while new rows fill the next batch.
	//
	// `pendCurated` accumulates the CURATED dimension identities for ALL
	// payloads received since the last flush into ONE drain-scoped batch (it
	// dedups across merges). So each drain emits at most one end_users + one
	// trace_sessions best-effort insert — bounding the curated latency and
	// avoiding many tiny RMT parts. It rides the same lock + flush cycle as
	// `pend` so the curated dual-write flushes with the span batch.
	bufferedRows    int  // pending and in-flight rows, through all synchronous sidecars
	admissionClosed bool // guarded by pendMu
	refusals        Refusals
	pendMu          sync.Mutex
	pend            []map[string]any
	pendingSince    time.Time
	pendRowOrgs     []string
	pendCurated     *curatedwriter.Batch
	pendTraj        *trajectory.Batch
	pendUsage       []*pendingUsage
	pendProperty    []observedcatalog.ScopedSpan
	pendRoots       []traceavailable.Root
	// Input positions, not span IDs: duplicate IDs can have different chunk
	// outcomes. These indices are appended atomically with their canonical rows.
	pendRootRows, pendPropertyRows []int
	// pendLeases are the work-pool leases of the rows in the pending batch;
	// the drain that swaps them out releases them once it has ended.
	pendLeases []*lease
	pendLeased int64
	pendCh     chan struct{}
	// drainSeq numbers the drains in the order they swap the pending batch
	// out (under pendMu). A drain's leases are released only once every
	// earlier drain has ended too (releaseDrained): a request may park its
	// rows lease just after the swap that took its rows, so the lease rides
	// with the next drain, which may end first when inserts run at once.
	drainSeq     uint64
	curatedStamp time.Time // the last drain's curated version stamp (under pendMu)
	releaseMu    sync.Mutex
	releaseNext  uint64              // the oldest drain whose leases are not released yet
	drained      map[uint64][]*lease // leases of drains that ended out of order

	stopCh chan struct{}
	wg     sync.WaitGroup
	// drainCtx is every drain's context; endDrains ends it at the shutdown
	// deadline (Config.ShutdownDrainTimeout).
	drainCtx  context.Context
	endDrains context.CancelFunc
}

// Option configures optional Server dependencies.
type Option struct {
	traceNotifier   TraceNotifier
	deletedTraces   DeletedTraceLookup
	log             *slog.Logger
	pricer          chexp.Pricer
	propertyCatalog PropertyCatalogWriter
	router          auth.SimulationRouter
	trajCfg         *trajectory.Config
	trajSeen        *trajectory.SeenStore
	trajGate        trajectory.WriteGate
	piiScrub        *PIIScrubConfig
}

// TraceNotifier receives ended roots only after their canonical batch is stored.
type TraceNotifier interface {
	EnqueueRoots([]traceavailable.Root) error
}

func WithTraceNotifier(n TraceNotifier) Option { return Option{traceNotifier: n} }

// WithDeletedTraceLookup installs the lookup that drops late/replayed spans
// belonging to already-deleted traces before inserting into ClickHouse.
func WithDeletedTraceLookup(l DeletedTraceLookup) Option { return Option{deletedTraces: l} }

// WithLogger sets the server's logger.
func WithLogger(l *slog.Logger) Option { return Option{log: l} }

// WithPricer sets the server's token-cost pricer. Nil (the zero value)
// disables token-based cost (see chexp.Pricer).
func WithPricer(p chexp.Pricer) Option { return Option{pricer: p} }

// WithPropertyCatalogWriter installs the default-off observed catalog spool.
func WithPropertyCatalogWriter(w PropertyCatalogWriter) Option {
	return Option{propertyCatalog: w}
}

// WithSimulationRouter replaces the router of sandbox-key requests, which
// defaults to the authenticator. A nil router is ignored. A server that ends
// with no router at all (no authenticator and no option) drops the requests of
// sandbox keys, so they are never stored under the project name they carry.
func WithSimulationRouter(r auth.SimulationRouter) Option { return Option{router: r} }

// WithTrajectory configures content-addressed trajectory deduplication and
// dedup-aware storage billing. The config is normalized here, once, and then
// shared read-only by every request. Spans are extracted only while the gate
// given with WithTrajectoryGate is open.
func WithTrajectory(cfg trajectory.Config, seen *trajectory.SeenStore) Option {
	normalized := cfg.Normalize()
	return Option{trajCfg: &normalized, trajSeen: seen}
}

// WithTrajectoryGate installs the gate that must be open for dedup to write
// pointer rows (trajectory.Gate). Without one, dedup never runs.
func WithTrajectoryGate(g trajectory.WriteGate) Option { return Option{trajGate: g} }

// New wires up the server but does NOT start serving. Call Run().
//
// Defaults:
//   - GRPCAddr ":4317" (OTLP gRPC). Set to "" to disable.
//   - HTTPAddr ":4318" (OTLP/HTTP). Set to "" to disable.
//   - BatchMaxRows 5000, BatchMaxAge 5s.
//
// At least one of GRPCAddr / HTTPAddr must be non-empty or Run returns an
// error. We default both ON because every supported SDK picks one of them;
// disabling either is an opt-in deployment choice.
func New(cfg Config, writer *chwriter.Writer, authenticator *auth.Authenticator, usage UsageEmitter, metering Metering, opts ...Option) *Server {
	if cfg.GRPCAddr == "" {
		cfg.GRPCAddr = ":4317"
	}
	if cfg.HTTPAddr == "" {
		cfg.HTTPAddr = ":4318"
	}
	if cfg.BatchMaxRows <= 0 {
		cfg.BatchMaxRows = 5000
	}
	if cfg.BatchMaxAge <= 0 {
		cfg.BatchMaxAge = 5 * time.Second
	}
	if cfg.UsageQueueDepth <= 0 {
		cfg.UsageQueueDepth = defaultUsageQueueDepth
	}
	if cfg.UsageWorkers <= 0 {
		cfg.UsageWorkers = defaultUsageWorkers
	}
	if cfg.ShutdownDrainTimeout <= 0 {
		cfg.ShutdownDrainTimeout = 5 * time.Second
	}
	// The gRPC receive cap defaults to the OTLP/HTTP body cap, so both
	// transports accept the same spans (Go gRPC's own default of 4 MiB
	// refuses large single-span exports, e.g. an ended voice call with its
	// transcript).
	limits := resolveIngestLimits(cfg, goMemoryLimit())

	log := slog.Default()
	var pricer chexp.Pricer
	var propertyCatalogWriter PropertyCatalogWriter
	var traceNotifier TraceNotifier
	var deletedTraces DeletedTraceLookup
	var router auth.SimulationRouter
	var trajCfg trajectory.Config
	var trajSeen *trajectory.SeenStore
	var trajGate trajectory.WriteGate
	var piiCfg PIIScrubConfig
	if authenticator != nil {
		router = authenticator
	}
	for _, o := range opts {
		if o.router != nil {
			router = o.router
		}
		if o.traceNotifier != nil {
			traceNotifier = o.traceNotifier
		}
		if o.deletedTraces != nil {
			deletedTraces = o.deletedTraces
		}
		if o.log != nil {
			log = o.log
		}
		if o.pricer != nil {
			pricer = o.pricer
		}
		if o.propertyCatalog != nil {
			propertyCatalogWriter = o.propertyCatalog
		}
		if o.trajCfg != nil {
			trajCfg = *o.trajCfg
		}
		if o.trajSeen != nil {
			trajSeen = o.trajSeen
		}
		if o.trajGate != nil {
			trajGate = o.trajGate
		}
		if o.piiScrub != nil {
			piiCfg = *o.piiScrub
		}
	}

	if !trajCfg.Normalized() {
		// Without WithTrajectory: normalize the zero config once here, not
		// on every request.
		trajCfg = trajCfg.Normalize()
	}

	s := &Server{
		traceNotifier:   traceNotifier,
		deletedTraces:   deletedTraces,
		cfg:             cfg,
		writer:          writer,
		auth:            authenticator,
		router:          router,
		usage:           usage,
		metering:        metering,
		log:             log,
		pricer:          pricer,
		trajCfg:         trajCfg,
		trajSeen:        trajSeen,
		trajGate:        trajGate,
		propertyCatalog: propertyCatalogWriter,
		// Share the span writer's HTTP client (keep-alive) for the curated RMTs,
		// but the curated path (chwriter.InsertBestEffort) retries within one
		// request timeout and dead-letters to its own file, never the span one.
		// Targets end_users / trace_sessions / traces, never the span table.
		curated:       curatedwriter.New(writer),
		pendCh:        make(chan struct{}, 1),
		stopCh:        make(chan struct{}),
		usageCh:       make(chan usageJob, cfg.UsageQueueDepth),
		usageStop:     make(chan struct{}),
		limits:        limits,
		wire:          newMemPool("wire", limits.wire),
		work:          newMemPool("work", limits.work),
		heap:          newHeapGuard(limits.memLimit),
		grpcStreams:   semaphore.NewWeighted(grpcMaxStreams),
		grpcPending:   semaphore.NewWeighted(grpcMaxUnverified),
		readTimeout:   otlpReadTimeout,
		grpcIdle:      grpcMaxConnIdle,
		grpcAge:       grpcMaxConnAge,
		grpcHandshake: grpcConnTimeout,
	}
	s.pii.cfg = piiCfg
	s.drainCtx, s.endDrains = context.WithCancel(context.Background())
	s.grpcAuth, s.requireCreds = authenticator.AuthenticateGRPC, authenticator != nil
	s.grpcKnown = authenticator.KnownGRPCCredentials
	s.wire.setMaxWait(limits.maxWait)
	s.work.setMaxWait(limits.maxWait)
	s.work.onBlock = s.kickFlush
	s.work.busy = func() bool { return s.draining.Load() > 0 }
	if writer != nil {
		writer.SetMaxInsertBytes(int(limits.insertMax))
		// limits.inserts span inserts in flight in all, from every drain and
		// within one: a large batch's inserts run at once too.
		writer.SetMaxConcurrentInserts(limits.inserts)
	}
	return s
}

// Limits are the admission limits in force after defaults, reported by the
// admin endpoint so a benchmark can check the target's budget instead of assuming
// it.
type Limits struct {
	MaxPendingRows    int     `json:"max_pending_rows"`
	BatchMaxRows      int     `json:"batch_max_rows"`
	BatchMaxAgeMS     int64   `json:"batch_max_age_ms"`
	GRPCMaxRecvMiB    float64 `json:"grpc_max_recv_mib"`
	GRPCMaxRecvBytes  int64   `json:"grpc_max_recv_bytes"`
	AdmissionModel    string  `json:"admission_model"`
	IngestBudgetBytes int64   `json:"ingest_budget_bytes"`
	WirePoolBytes     int64   `json:"wire_pool_bytes"`
	WorkPoolBytes     int64   `json:"work_pool_bytes"`
	MaxWaitMS         int64   `json:"max_wait_ms"`
	InsertConcurrency int     `json:"insert_concurrency"`
	GRPCGzip          bool    `json:"grpc_gzip"`
	MaxHTTPBodyBytes  int     `json:"max_http_body_bytes"`
}

// Limits returns the effective limits of this server.
func (s *Server) Limits() Limits {
	return Limits{
		AdmissionModel: "byte-leases-v1", IngestBudgetBytes: s.limits.budget, WirePoolBytes: s.limits.wire, WorkPoolBytes: s.limits.work, MaxWaitMS: s.limits.maxWait.Milliseconds(), InsertConcurrency: s.limits.inserts, GRPCMaxRecvBytes: s.limits.maxRecv,
		MaxPendingRows:   0, // legacy field; byte leases govern admission
		BatchMaxRows:     s.cfg.BatchMaxRows,
		BatchMaxAgeMS:    s.cfg.BatchMaxAge.Milliseconds(),
		GRPCMaxRecvMiB:   float64(s.limits.maxRecv) / (1 << 20),
		MaxHTTPBodyBytes: int(s.limits.maxBody),
	}
}

// Admission is an observational row backlog, not the byte admission budget.
// BufferedRows includes pending and in-flight rows until synchronous sidecars end;
// some rows may already be visible in ClickHouse. It is not a loss detector.
type Admission struct {
	BufferedRows   int      `json:"buffered_rows"`
	PendingRows    int      `json:"pending_rows"`
	MaxPendingRows int      `json:"max_pending_rows"` // legacy receipt field; always zero, no row cap
	Refusals       Refusals `json:"refusals"`
}
type Refusals struct {
	ShuttingDownRequests int64 `json:"shutting_down_requests"`
}

func (s *Server) Admission() Admission {
	s.pendMu.Lock()
	defer s.pendMu.Unlock()
	return Admission{BufferedRows: s.bufferedRows, PendingRows: len(s.pend), Refusals: s.refusals}
}

// Run blocks until ctx is cancelled or a serve error occurs. On shutdown
// we attempt a final drain. A hard crash can lose acknowledged in-memory rows;
// no time or loss bound is guaranteed by the flush-age trigger.
func (s *Server) Run(ctx context.Context) error {
	return s.RunWithReady(ctx, nil)
}

// RunWithReady is like Run, but calls ready after the configured listeners
// have bound and the server has launched its serving loops. The addresses are
// the actual bound endpoints (also when configured with port zero); a disabled
// endpoint has an empty address. The callback must return promptly.
func (s *Server) RunWithReady(ctx context.Context, ready func(httpAddr, grpcAddr string)) error {
	var httpAddr, grpcAddr string
	if s.cfg.GRPCAddr == "" && s.cfg.HTTPAddr == "" {
		return fmt.Errorf("at least one of GRPCAddr / HTTPAddr must be set")
	}
	s.logLimits()
	if s.trajSeen != nil {
		// Startup Redis check and the traj:contract:v2 keeper. trajSeen is
		// set only while the trajectory store is active (cmd/fi-collector).
		go s.trajSeen.Run(ctx)
	}

	// One error channel sized for both listeners — first error wins, the
	// other listener is shut down by the select-case below.
	serveErr := make(chan error, 2)

	if s.cfg.GRPCAddr != "" {
		lis, err := net.Listen("tcp", s.cfg.GRPCAddr)
		if err != nil {
			return fmt.Errorf("listen grpc %s: %w", s.cfg.GRPCAddr, err)
		}
		// Past FI_OTLP_MAX_CONNECTIONS open connections (when set), new ones
		// are closed at once. Every connection's frames are watched for
		// small DATA frames (frameGuardConn).
		lis = frameGuardListener{Listener: newConnLimitListener(lis, s.limits.maxConns, &s.grpcConnsRefused), closed: &s.smallFrameConns, conns: &s.grpcConns}
		grpcAddr = lis.Addr().String()
		s.log.Info("grpc listener", "addr", grpcAddr, "max_recv_mib", float64(s.limits.maxRecv)/(1<<20))
		// No gzip decompressor is registered, on purpose: gRPC stays
		// uncompressed-only. A grpc-go decompressor is handed only the
		// compressed bytes, not the call, so it cannot wait on the call for a
		// share of the wire pool or hold that share until the handler
		// returns, as OTLP/HTTP gzip requests do. A gzip call gets
		// UNIMPLEMENTED before its message is read; grpcEncodingRefusals
		// counts and logs it.
		// TestGRPCGzipDecompressorIsNotRegistered (cmd/fi-collector) fails if
		// any import registers one.
		// Export authenticates in its handler, before its message is read
		// (grpc_export.go), not in a unary interceptor, which would run only
		// after grpc-go had read and decoded the message.
		s.grpc = grpc.NewServer(s.grpcServerOptions()...)
		s.grpc.RegisterService(&traceServiceDesc, &otlpHandler{s: s})
		go func() { serveErr <- s.grpc.Serve(lis) }()
	}

	if s.cfg.HTTPAddr != "" {
		mux := http.NewServeMux()
		// OTLP/HTTP wire spec: a single endpoint per signal. `/v1/traces` is
		// the trace signal — POST only, body is a serialised
		// ExportTraceServiceRequest in one of two media types:
		//   application/x-protobuf  (preferred — every server-side SDK)
		//   application/json        (browser SDKs, lightweight clients)
		// Any other method or content-type is rejected with 415 / 405 per
		// the spec.
		mux.HandleFunc("/v1/traces", s.handleHTTPTraces)
		mux.HandleFunc("/tracer/v1/traces", s.handleHTTPTraces)
		var handler http.Handler = mux
		if s.auth != nil {
			handler = s.countAuthRefusals(s.auth.HTTPMiddleware(mux))
		}
		// Each body also has otlpReadTimeout to arrive once its wire lease
		// is granted (readOTLPHTTPBody).
		s.httpd = &http.Server{
			Addr:              s.cfg.HTTPAddr,
			Handler:           handler,
			ReadHeaderTimeout: 10 * time.Second,
			IdleTimeout:       httpIdleTimeout,
			MaxHeaderBytes:    maxHeaderBytes,
		}
		lis, err := net.Listen("tcp", s.cfg.HTTPAddr)
		if err != nil {
			if s.grpc != nil {
				s.grpc.GracefulStop()
			}
			return fmt.Errorf("listen http %s: %w", s.cfg.HTTPAddr, err)
		}
		httpAddr = lis.Addr().String()
		s.log.Info("http listener", "addr", httpAddr, "max_body_mib", float64(s.limits.maxBody)/(1<<20))
		lis = newConnLimitListener(lis, s.limits.maxConns, &s.httpConnsRefused)
		go func() { serveErr <- s.httpd.Serve(lis) }()
	}

	s.startUsageWorkers()
	s.wg.Add(1)
	go s.flushLoop()
	if ready != nil {
		ready(httpAddr, grpcAddr)
	}

	select {
	case <-ctx.Done():
		s.shutdown()
		return ctx.Err()
	case err := <-serveErr:
		s.shutdown()
		// http.ErrServerClosed is the expected return when we call Shutdown,
		// not a real failure — but here we got the error BEFORE shutdown so
		// it's a genuine listener crash.
		return err
	}
}

// shutdown stops both listeners, waits for the flusher to exit, drains the
// in-flight batch. Called once from Run on either ctx cancel or a serve
// error. Safe to call when one of grpc/httpd is nil.
//
// The listeners wait at most half of Config.ShutdownDrainTimeout: gRPC calls
// not answered by then are cut (clients retry; rows they had enqueued may come
// twice), and the HTTP listener stops waiting on open requests. The drains
// wait until the full ShutdownDrainTimeout, so the final drain always has at
// least the second half to insert the rows the listeners left. Then the
// writer dead-letters the rows not stored (span and curated, each to its own
// file), and one WARN gives the counts.
func (s *Server) shutdown() {
	before := s.writerStats()
	listenersEnd := time.Now().Add(s.cfg.ShutdownDrainTimeout / 2)
	var callsCut atomic.Bool
	cutCalls := time.AfterFunc(time.Until(listenersEnd), func() {
		if s.grpc != nil {
			callsCut.Store(true)
			s.grpc.Stop() // ends a GracefulStop still waiting on calls
		}
	})
	deadline := time.AfterFunc(s.cfg.ShutdownDrainTimeout, s.endDrains)
	defer s.endDrains()
	if s.grpc != nil {
		s.grpc.GracefulStop()
	}
	cutCalls.Stop()
	httpCut := false
	if s.httpd != nil {
		shCtx, cancel := context.WithDeadline(context.Background(), listenersEnd)
		httpCut = s.httpd.Shutdown(shCtx) != nil
		cancel()
	}
	if callsCut.Load() || httpCut {
		s.log.Warn("shutdown listener deadline reached; requests still open were cut",
			"event", "shutdown_listener_deadline", "timeout", (s.cfg.ShutdownDrainTimeout / 2).String(),
			"grpc_cut", callsCut.Load(), "http_cut", httpCut)
	}
	s.closeAdmission()
	close(s.stopCh)
	s.wg.Wait()
	s.drainNow(s.drainCtx)
	if !deadline.Stop() {
		s.logShutdownDeadline(before)
	}
	// After the final drain no job can be sent any more. The usage jobs keep
	// their own budgets (usageJobBudget, usageCommitBudget), not the drain
	// deadline: their rows are stored or dead-lettered by now, and their
	// usage is still owed.
	s.stopUsageWorkers(usageShutdownWait, usageShutdownDrain, usageShutdownJoin)
}

// writerStats is the span writer's counters, zero without a writer.
func (s *Server) writerStats() chwriter.Stats {
	if s.writer == nil {
		return chwriter.Stats{}
	}
	return s.writer.Snapshot()
}

func (s *Server) writerClock() time.Time {
	if s.writer != nil {
		return s.writer.Clock()
	}
	return time.Now()
}

// logShutdownDeadline logs the deadline WARN, its row counts since shutdown began.
func (s *Server) logShutdownDeadline(before chwriter.Stats) {
	after := s.writerStats()
	s.log.Warn("shutdown drain deadline reached; counts are rows dead-lettered or lost since shutdown began",
		"event", "shutdown_drain_deadline", "timeout", s.cfg.ShutdownDrainTimeout.String(),
		"rows_dead_lettered", after.RowsDeadLettered-before.RowsDeadLettered,
		"rows_lost", after.RowsLost-before.RowsLost,
		"curated_rows_dead_lettered", after.CuratedRowsDeadLettered-before.CuratedRowsDeadLettered,
		"curated_rows_lost", after.CuratedRowsLost-before.CuratedRowsLost)
}

func (s *Server) closeAdmission() {
	s.pendMu.Lock()
	s.admissionClosed = true
	s.pendMu.Unlock()
}

// grpcErrLogger logs fallback transport-level receive-cap failures. The
// Export handler normally translates these to INVALID_ARGUMENT and counts
// them itself; this narrow hook covers other transport rejection paths.
type grpcErrLogger struct {
	log *slog.Logger
}

type grpcMethodKey struct{}

// grpc-go's MaxRecvMsgSize rejection message. Both recv variants
// ("received message larger than max" and the gzip "received message after
// decompression larger than max") share these two substrings; matching both
// excludes the send-side "trying to send message larger than max", which
// carries the same ResourceExhausted code but is the wrong story for a
// "request rejected" log.
const (
	grpcMsgRecv     = "received message"
	grpcMsgTooLarge = "larger than max"
)

func (h *grpcErrLogger) TagRPC(ctx context.Context, info *stats.RPCTagInfo) context.Context {
	return context.WithValue(ctx, grpcMethodKey{}, info.FullMethodName)
}

func (h *grpcErrLogger) HandleRPC(ctx context.Context, s stats.RPCStats) {
	end, ok := s.(*stats.End)
	if !ok || end.Error == nil {
		return
	}
	st, _ := status.FromError(end.Error)
	if st.Code() != codes.ResourceExhausted ||
		!strings.Contains(st.Message(), grpcMsgRecv) ||
		!strings.Contains(st.Message(), grpcMsgTooLarge) {
		return
	}
	method, _ := ctx.Value(grpcMethodKey{}).(string)
	h.log.Error("grpc message over size cap, request rejected",
		"method", method,
		"code", st.Code().String(),
		"err", st.Message(),
	)
}

func (h *grpcErrLogger) TagConn(ctx context.Context, _ *stats.ConnTagInfo) context.Context {
	return ctx
}

func (h *grpcErrLogger) HandleConn(context.Context, stats.ConnStats) {}

// otlpHandler implements ptraceotlp.GRPCServer. Stateless per call.
type otlpHandler struct {
	ptraceotlp.UnimplementedGRPCServer
	s *Server
}

func (h *otlpHandler) Export(ctx context.Context, req ptraceotlp.ExportRequest) (ptraceotlp.ExportResponse, error) {
	resp, _, err := h.export(ctx, req)
	return resp, err
}

// export serves a decoded Export request; enqueued reports whether any of its
// rows went to the pending batch.
func (h *otlpHandler) export(ctx context.Context, req ptraceotlp.ExportRequest) (resp ptraceotlp.ExportResponse, enqueued bool, err error) {
	// The in-process API has no wire body. Preserve the caller's input; the
	// production stream uses exportDecoded and decodes its leased bytes instead.
	return h.exportDecoded(ctx, func() (ptraceotlp.ExportRequest, error) {
		copy := ptraceotlp.NewExportRequest()
		req.Traces().CopyTo(copy.Traces())
		return copy, nil
	}, nil)
}

func (h *otlpHandler) exportDecoded(ctx context.Context, decode exportDecoder, held *exportWork) (ptraceotlp.ExportResponse, bool, error) {
	ctx, cancel := ingestContext(ctx)
	defer cancel()
	md, _ := metadata.FromIncomingContext(ctx)
	prepared, rej := h.s.prepareExport(ctx, decode, auth.ProjectNameMetadataValues(md), held)
	if rej != nil {
		err := h.s.rejectGRPC(rej)
		if rej == rejectPIIUnresolved || rej == rejectPIIScrub {
			// RetryInfo is the OTLP/gRPC counterpart to HTTP's Retry-After.
			hint := &errdetails.RetryInfo{RetryDelay: durationpb.New(piiSettingsRetrySeconds * time.Second)}
			if st, detailErr := status.Convert(err).WithDetails(hint); detailErr == nil {
				err = st.Err()
			}
		}
		return ptraceotlp.NewExportResponse(), false, err
	}
	ctx, req := prepared.ctx, prepared.req
	if prepared.ingestionHold != "" {
		return ingestionHoldResponse(prepared.originalSpans, prepared.ingestionHold), false, nil
	}
	if prepared.routed.DroppedSpans() > 0 && req.Traces().ResourceSpans().Len() == 0 {
		return h.s.acceptedExportResponse(&prepared), false, nil
	}
	if check, ok := h.s.checkIngestBytes(ctx, req.Traces()); !ok {
		return ptraceotlp.NewExportResponse(), false, h.s.rejectGRPC(usageRejection(check))
	}
	billingKey := h.s.billingKey(ctx, req.Traces())
	res, err := chexp.ConvertWithOptions(ctx, req.Traces(), h.s.pricer, h.s.convertOptions(billingKey))
	if err != nil {
		return ptraceotlp.NewExportResponse(), false, status.Error(status.Code(err), "could not convert OTLP request")
	}
	h.s.noteSentinelNameSpans(res.SentinelNameSpans)
	if ctx.Err() != nil {
		return ptraceotlp.NewExportResponse(), false, h.s.rejectGRPC(rejectProjectUnavailable)
	}
	reqUsage := h.s.prepareUsage(ctx, req.Traces(), trajectoryResult{usage: res.Usage, batch: res.Trajectory}, billingKey)
	if h.s.enqueueRoutedWithTrajectory(res.Rows, res.Identities, res.Trajectory, reqUsage, prepared.routed, prepared.organization, prepared.workspace, prepared.projects, prepared.hidden) != enqueueAccepted {
		return ptraceotlp.NewExportResponse(), false, h.s.rejectGRPC(rejectShutdown)
	}
	h.s.emitRequestUsage(ctx, req.Traces(), res.Usage, reqUsage)

	resp := h.s.acceptedExportResponse(&prepared)
	return resp, len(res.Rows) > 0, nil
}

// handleHTTPTraces implements POST /v1/traces per the OTLP/HTTP wire spec
// (https://opentelemetry.io/docs/specs/otlp/#otlphttp). Accepts both
// `application/x-protobuf` and `application/json`, either uncompressed or
// with `Content-Encoding: gzip` (the spec requires servers to support gzip).
// Any other method, content type or content coding is rejected with the
// canonical status code.
//
// The project may also come from the X-Project-Name header (alias
// FI-Project-Name), for exporters that can set headers but not resource
// attributes; a resource attribute `project_name` still wins (see
// auth.ProjectNameHeader).
//
// Success is HTTP 200 with an ExportTraceServiceResponse in the request's
// media type. Partial success counts permanent drops even when no rows remain,
// and reports redaction work-limit masks without rejecting the affected spans.
func (s *Server) handleHTTPTraces(w http.ResponseWriter, r *http.Request) {
	ctx, cancel := ingestContext(r.Context())
	defer cancel()
	r = r.WithContext(ctx)
	if r.Method != http.MethodPost {
		w.Header().Set("Allow", http.MethodPost)
		s.rejectHTTP(w, "", &rejection{reason: "method", status: http.StatusMethodNotAllowed, msg: "method not allowed"})
		return
	}

	ct := r.Header.Get("Content-Type")
	// Strip any `;charset=...` suffix. The spec only mentions the two base
	// types but charset is allowed and common (esp. from JSON clients).
	if i := indexByte(ct, ';'); i >= 0 {
		ct = ct[:i]
	}
	ct = trimSpace(ct)
	if ct != "application/x-protobuf" && ct != "application/json" {
		// The spec is explicit: unsupported media types return 415.
		w.Header().Set("Accept", "application/x-protobuf, application/json")
		s.rejectHTTP(w, "", &rejection{reason: "content_type", status: http.StatusUnsupportedMediaType, msg: "unsupported content type: " + ct})
		return
	}

	gzipped, ok := otlpContentCoding(r.Header)
	if !ok {
		// RFC 7694: a 415 caused by the content coding lists the codings
		// the server does accept.
		w.Header().Set("Accept-Encoding", "gzip, identity")
		s.rejectHTTP(w, ct, &rejection{reason: "content_encoding", status: http.StatusUnsupportedMediaType,
			msg: "unsupported content encoding: " + strings.Join(r.Header.Values("Content-Encoding"), ", ")})
		return
	}

	// Refusals that need none of the body come before any of it is read.
	if check, ok := s.checkUsage(r.Context()); !ok {
		s.rejectHTTP(w, ct, usageRejection(check))
		return
	}
	if s.heap.overLimit(time.Now()) {
		s.rejectHTTP(w, ct, rejectHeap)
		return
	}
	// One wait budget for both leases (withLeaseBudget).
	r = r.WithContext(withLeaseBudget(r.Context(), s.limits.maxWait))

	// The body is read under a wire lease and capped (the cap applies to
	// the body as sent and, for gzip, again after decompression). It is then
	// scanned, and its price leased from the work pool, before it is
	// decoded. The rows' share of that lease goes to the pending batch with
	// the rows, if the request gets as far as enqueueing them.
	body, wire, err := s.readOTLPHTTPBody(w, r, gzipped)
	defer wire.release()
	if err != nil {
		s.rejectHTTP(w, ct, s.bodyRejection(err, gzipped))
		return
	}
	held, rej := s.leaseWork(r.Context(), body, ct == "application/json", auth.ProjectNameHTTPValues(r.Header))
	if rej != nil {
		s.rejectHTTP(w, ct, rej)
		return
	}
	defer held.work.release()
	enqueued := false
	defer func() { s.settleRows(held.rows, enqueued) }()

	// The decoder can quote the input. Only its failure class and position
	// leave this callback; preparation sees a constant error across retries.
	var decodeFailure *rejection
	prepared, rej := s.prepareExport(r.Context(), func() (ptraceotlp.ExportRequest, error) {
		req := ptraceotlp.NewExportRequest()
		if ct == "application/json" {
			if err := req.UnmarshalJSON(body); err != nil {
				decodeFailure = &rejection{reason: "malformed", decodeClass: "json_decode", byteOffset: jsoniterByteOffset(err)}
				return req, errOTLPDecode
			}
		} else if err := req.UnmarshalProto(body); err != nil {
			decodeFailure = &rejection{reason: "malformed", decodeClass: "protobuf_decode", byteOffset: -1}
			return req, errOTLPDecode
		}
		return req, nil
	}, auth.ProjectNameHTTPValues(r.Header), held)
	if rej != nil {
		if decodeFailure != nil {
			rej = decodeFailure
		}
		s.rejectHTTP(w, ct, rej)
		return
	}
	ctx, req := prepared.ctx, prepared.req
	if prepared.ingestionHold != "" {
		writeExportResponse(w, ct, ingestionHoldResponse(prepared.originalSpans, prepared.ingestionHold))
		return
	}
	if prepared.routed.DroppedSpans() > 0 && req.Traces().ResourceSpans().Len() == 0 {
		writeExportResponse(w, ct, s.acceptedExportResponse(&prepared))
		return
	}
	if check, ok := s.checkIngestBytes(ctx, req.Traces()); !ok {
		s.rejectHTTP(w, ct, usageRejection(check))
		return
	}
	billingKey := s.billingKey(ctx, req.Traces())
	res, err := chexp.ConvertWithOptions(ctx, req.Traces(), s.pricer, s.convertOptions(billingKey))
	if err != nil {
		// 4xx — the SDK shouldn't retry a malformed conversion.
		s.rejectHTTP(w, ct, &rejection{reason: "convert", msg: "could not convert OTLP request"})
		return
	}
	s.noteSentinelNameSpans(res.SentinelNameSpans)
	if ctx.Err() != nil {
		s.rejectHTTP(w, ct, rejectProjectUnavailable)
		return
	}
	reqUsage := s.prepareUsage(ctx, req.Traces(), trajectoryResult{usage: res.Usage, batch: res.Trajectory}, billingKey)
	if s.enqueueRoutedWithTrajectory(res.Rows, res.Identities, res.Trajectory, reqUsage, prepared.routed, prepared.organization, prepared.workspace, prepared.projects, prepared.hidden) != enqueueAccepted {
		s.rejectHTTP(w, ct, rejectShutdown)
		return
	}
	resp := s.acceptedExportResponse(&prepared)
	enqueued = len(res.Rows) > 0

	s.emitRequestUsage(ctx, req.Traces(), res.Usage, reqUsage)

	// ExportTraceServiceResponse — same wire shape, encoded to match the
	// request's content-type. The spec requires the response media type to
	// match the request.
	writeExportResponse(w, ct, resp)
}

// writeExportResponse answers 200 with resp in the request's media type.
func writeExportResponse(w http.ResponseWriter, ct string, resp ptraceotlp.ExportResponse) {
	var out []byte
	var err error
	switch ct {
	case "application/json":
		out, err = resp.MarshalJSON()
	default:
		out, err = resp.MarshalProto()
	}
	if err != nil {
		http.Error(w, "encode response: "+err.Error(), http.StatusInternalServerError)
		return
	}
	w.Header().Set("Content-Type", ct)
	w.WriteHeader(http.StatusOK)
	_, _ = w.Write(out)
}

// acceptedExportResponse commits the final attempt's PII counts and reports
// all permanent drops and work-limit masks. A masked value is not a rejected span.
func (s *Server) acceptedExportResponse(p *preparedExport) ptraceotlp.ExportResponse {
	resp := ptraceotlp.NewExportResponse()
	if n := p.routed.DroppedSpans(); n > 0 {
		addPartialSuccess(resp, int64(n), "simulation routing dropped "+strconv.Itoa(n)+" spans: "+p.routed.Summary())
	}
	if p.rejectedSpans > 0 {
		addPartialSuccess(resp, p.rejectedSpans, "spans rejected: project could not be resolved after a permanent value constraint failure")
	}
	if p.pii.rejectedSpans > 0 {
		addPartialSuccess(resp, p.pii.rejectedSpans, piiPartialMessage)
	}
	if s.recordPIIOutcome(p.pii) {
		addPartialSuccess(resp, 0, piiWorkLimitNotice)
	}
	return resp
}

func addPartialSuccess(resp ptraceotlp.ExportResponse, rejected int64, message string) {
	partial := resp.PartialSuccess()
	partial.SetRejectedSpans(partial.RejectedSpans() + rejected)
	if prev := partial.ErrorMessage(); prev != "" {
		message = prev + "; " + message
	}
	partial.SetErrorMessage(message)
}

// bodyRejection maps an error from reading an OTLP/HTTP body.
func (s *Server) bodyRejection(err error, gzipped bool) *rejection {
	var tooLarge *http.MaxBytesError
	switch {
	case errors.As(err, &tooLarge) || errors.Is(err, errInflatedBodyTooLarge) || errors.Is(err, errLeaseTooLarge):
		return s.rejectBodyTooLarge()
	case errors.Is(err, errPoolBusy):
		return rejectWireBusy
	case errors.Is(err, os.ErrDeadlineExceeded):
		return rejectReadTimeout
	}
	if gzipped {
		return &rejection{reason: "bad_body", msg: "could not read gzip request body", decodeClass: "gzip_body", byteOffset: -1}
	}
	return &rejection{reason: "bad_body", msg: "could not read request body", decodeClass: "request_body", byteOffset: -1}
}

// dropNoRouter is the reason given for a sandbox-key request that arrives
// where nothing can route it.
const dropNoRouter = "no_router"

// routeSimulation sends the spans of a sandbox key to the hidden project of
// its agent. An error means the request must be refused as retryable; nothing
// of it has been stored or changed.
func (s *Server) routeSimulation(ctx context.Context, result *auth.ResolveResult, traces ptrace.Traces) (auth.RouteOutcome, error) {
	if s.router == nil {
		if result.KeyType != auth.KeyTypeIngest {
			return auth.RouteOutcome{}, nil
		}
		// Storing the spans under their own project name would put a
		// sandbox run in a production project.
		spans := traces.SpanCount()
		traces.ResourceSpans().RemoveIf(func(ptrace.ResourceSpans) bool { return true })
		var out auth.RouteOutcome
		if spans > 0 {
			out.Dropped = map[string]int{dropNoRouter: spans}
			if s.refusalLog.Allow(dropNoRouter, time.Now()) {
				s.log.Error("simulation span dropped: the server has no router for sandbox keys",
					"reason", dropNoRouter, "spans", spans)
			}
		}
		return out, nil
	}
	outcome, err := s.router.RouteSimulation(ctx, auth.CacheKeyFromContext(ctx), traces, result)
	switch {
	case err == nil:
	case errors.Is(err, auth.ErrRoutingNotReady):
		// Expected until the first column check, or for the first request
		// after a cached key is read again.
		s.log.Debug("simulation routing is not ready; request refused", "err", err)
	case s.refusalLog.Allow("refused", time.Now()):
		s.log.Warn("simulation routing refused a request as retryable", "err", err)
	}
	return outcome, err
}

// enqueueRouted parks the rows of a request. Rows of a hidden project, whether
// routing put the whole request there or another key's request names one,
// neither the observed catalog nor the stored-root notifier may see, so they
// are parked without a tenant scope: both then skip them, and the catalog does
// not record a scope failure for every drain that carries them.
//
// The request is admitted or refused as ONE unit, even when its rows are
// parked in two parcels: a client that is told to retry a refused request
// would otherwise store the parcel that fitted a second time.
func (s *Server) enqueueRouted(
	rows []map[string]any,
	ids *curatedwriter.Batch,
	routed auth.RouteOutcome,
	organizationID string,
	workspaceID string,
	workspaceProjectIDs map[string]struct{},
	hiddenProjectIDs map[string]struct{},
) enqueueOutcome {
	return s.enqueueRoutedWithTrajectory(rows, ids, nil, nil, routed, organizationID, workspaceID, workspaceProjectIDs, hiddenProjectIDs)
}

func (s *Server) enqueueRoutedWithTrajectory(
	rows []map[string]any,
	ids *curatedwriter.Batch,
	traj *trajectory.Batch,
	usage *pendingUsage,
	routed auth.RouteOutcome,
	organizationID string,
	workspaceID string,
	workspaceProjectIDs map[string]struct{},
	hiddenProjectIDs map[string]struct{},
) enqueueOutcome {
	if routed.Hidden != "" {
		return s.enqueueParcels(parcel{rows: rows, ids: ids, traj: traj, usage: usage})
	}
	if len(hiddenProjectIDs) > 0 {
		var visible, hidden []map[string]any
		for _, row := range rows {
			if projectID, _ := row["project_id"].(string); projectID != "" {
				if _, isHidden := hiddenProjectIDs[projectID]; isHidden {
					hidden = append(hidden, row)
					continue
				}
			}
			visible = append(visible, row)
		}
		if len(hidden) > 0 {
			// The payload's identities and trajectory batch go with the visible
			// rows, or with the hidden ones when nothing else is left.
			if len(visible) == 0 {
				return s.enqueueParcels(parcel{rows: hidden, ids: ids, traj: traj, usage: usage})
			}
			return s.enqueueParcels(
				parcel{rows: hidden},
				parcel{rows: visible, ids: ids, traj: traj, usage: usage, organizationID: organizationID, workspaceID: workspaceID, projectIDs: workspaceProjectIDs},
			)
		}
	}
	return s.enqueueParcels(parcel{
		rows:           rows,
		ids:            ids,
		traj:           traj,
		usage:          usage,
		organizationID: organizationID,
		workspaceID:    workspaceID,
		projectIDs:     workspaceProjectIDs,
	})
}

// indexByte and trimSpace are lifted here so the file doesn't grow a
// strings import just for content-type parsing. Inline 5-line helpers are
// cheaper than a stdlib pull when we already share package boundaries.
func indexByte(s string, c byte) int {
	for i := 0; i < len(s); i++ {
		if s[i] == c {
			return i
		}
	}
	return -1
}

func trimSpace(s string) string {
	for len(s) > 0 && (s[0] == ' ' || s[0] == '\t') {
		s = s[1:]
	}
	for len(s) > 0 && (s[len(s)-1] == ' ' || s[len(s)-1] == '\t') {
		s = s[:len(s)-1]
	}
	return s
}

// enqueueOutcome is the admission decision for one request.
type enqueueOutcome int

const (
	// enqueueAccepted: every row of the request is parked.
	enqueueAccepted enqueueOutcome = iota
	// enqueueClosed: the server is shutting down and has closed admission for
	// its final drain. Nothing is parked; a client should retry (elsewhere or
	// after the restart).
	enqueueClosed
)

// parcel is a group of rows parked together under one tenant scope.
type parcel struct {
	rows           []map[string]any
	ids            *curatedwriter.Batch
	traj           *trajectory.Batch
	usage          *pendingUsage
	organizationID string
	workspaceID    string
	projectIDs     map[string]struct{}
}

// enqueue parks rows on the pending buffer and signals the flusher.
// We choose non-blocking signalling: if the channel already holds a tick
// the flusher will already wake up and see this batch.
//
// `ids` are the CURATED dimension identities collected for this same payload;
// they ride alongside `rows` so the curated dual-write flushes with the span
// batch. A nil / empty Batch is skipped (the common no-user/no-session case).
func (s *Server) enqueue(rows []map[string]any, ids *curatedwriter.Batch) enqueueOutcome {
	return s.enqueueScoped(rows, ids, "", "", nil)
}

// enqueueScoped keeps the authenticated workspace in a drain-local sidecar.
// The sidecar is only allocated when the default-off observed writer is
// installed, and no field is added to the canonical span row.
func (s *Server) enqueueScoped(
	rows []map[string]any,
	ids *curatedwriter.Batch,
	organizationID string,
	workspaceID string,
	workspaceProjectIDs map[string]struct{},
) enqueueOutcome {
	return s.enqueueParcels(parcel{
		rows:           rows,
		ids:            ids,
		organizationID: organizationID,
		workspaceID:    workspaceID,
		projectIDs:     workspaceProjectIDs,
	})
}

// enqueueParcels parks one already byte-admitted request atomically, or refuses
// all of it after shutdown. It does not introduce a second row-count budget.
func (s *Server) enqueueParcels(parcels ...parcel) enqueueOutcome {
	total := 0
	for _, p := range parcels {
		total += len(p.rows)
	}
	if total == 0 {
		return enqueueAccepted
	}
	s.pendMu.Lock()
	if s.admissionClosed {
		s.refusals.ShuttingDownRequests++
		s.pendMu.Unlock()
		return enqueueClosed
	}
	s.bufferedRows += total
	if s.writer != nil {
		// Under pendMu: counted before a drain can take, and count, the rows.
		s.writer.CountAccepted(total)
	}
	for _, p := range parcels {
		s.appendLocked(p)
	}
	if s.writer != nil {
		s.writer.SetQueueMetrics(uint64(len(s.pend)), s.pendingSince, 0)
	}
	shouldKick := len(s.pend) >= s.cfg.BatchMaxRows
	s.pendMu.Unlock()
	if shouldKick {
		select {
		case s.pendCh <- struct{}{}:
		default:
		}
	}
	return enqueueAccepted
}

// appendLocked parks a parcel whose rows are already reserved. s.pendMu must
// be held.
func (s *Server) appendLocked(p parcel) {
	rows := p.rows
	if len(rows) == 0 {
		return
	}
	base := len(s.pend)
	s.pend = append(s.pend, rows...)
	if s.pendingSince.IsZero() {
		s.pendingSince = s.writerClock()
	}
	rowOrg := p.organizationID
	if rowOrg == "" && p.usage != nil {
		rowOrg = p.usage.orgID
	}
	for range rows {
		s.pendRowOrgs = append(s.pendRowOrgs, rowOrg)
	}
	if s.traceNotifier != nil {
		simTraces := traceavailable.SimulatedTraceIDs(rows)
		skippedSimulated := 0
		for i := range rows {
			_, simTrace := simTraces[traceavailable.RowTraceKey(rows[i])]
			if simTrace || traceavailable.IsSimulatedRow(rows[i]) {
				if parent, ok := rows[i]["parent_span_id"].(string); ok && parent == "" {
					skippedSimulated++
				}
				continue
			}
			for _, root := range traceavailable.ExtractRoots(rows[i:i+1], p.organizationID, p.workspaceID, p.projectIDs) {
				s.pendRoots = append(s.pendRoots, root)
				s.pendRootRows = append(s.pendRootRows, base+i)
			}
		}
		if skippedSimulated > 0 && s.log != nil {
			s.log.Debug("error feed skipped simulated roots", "organization_id", p.organizationID, "count", skippedSimulated)
		}
	}
	if s.propertyCatalog != nil && p.organizationID != "" && p.workspaceID != "" {
		for i, row := range rows {
			s.pendPropertyRows = append(s.pendPropertyRows, base+i)
			projectID, _ := row["project_id"].(string)
			scopeError := ""
			if p.projectIDs == nil {
				scopeError = "missing_project_workspace_proof"
			} else if _, allowed := p.projectIDs[projectID]; !allowed {
				scopeError = "project_workspace_mismatch"
			}
			// A compacted row is catalogued through its dedup-off
			// attributes view, so the catalog is the same with dedup on
			// or off (no sentinel key, the promoted key present).
			catalogRow := row
			if p.traj != nil {
				catalogRow = p.traj.CatalogRow(row)
			}
			s.pendProperty = append(s.pendProperty, observedcatalog.ScopedSpan{
				OrganizationID: p.organizationID,
				WorkspaceID:    p.workspaceID,
				ScopeError:     scopeError,
				Row:            catalogRow,
			})
		}
	}
	if p.ids != nil && !p.ids.Empty() {
		if s.pendCurated == nil {
			s.pendCurated = curatedwriter.NewBatch()
		}
		s.pendCurated.Merge(p.ids)
	}
	if p.traj != nil && !p.traj.Empty() {
		if s.pendTraj == nil {
			s.pendTraj = trajectory.NewBatch()
		}
		s.pendTraj.Merge(p.traj)
	}
	if p.usage != nil {
		s.pendUsage = append(s.pendUsage, p.usage)
	}
}

// flushLoop runs limits.inserts flushers until stopCh closes, and returns
// when every one of them has finished the drain it was running. Each wakes
// on either an explicit kick (row-count threshold, budget pressure) or the
// shared age ticker; one wake-up wakes one idle flusher.
func (s *Server) flushLoop() {
	defer s.wg.Done()
	t := time.NewTicker(s.cfg.BatchMaxAge)
	defer t.Stop()
	var flushers sync.WaitGroup
	for range max(s.limits.inserts, 1) {
		flushers.Add(1)
		go func() {
			defer flushers.Done()
			s.flusher(t.C)
		}()
	}
	flushers.Wait()
}

func (s *Server) flusher(tick <-chan time.Time) {
	for {
		select {
		case <-s.stopCh:
			return
		case <-tick:
			s.drainNow(s.drainCtx)
		case <-s.pendCh:
			s.drainNow(s.drainCtx)
		}
	}
}

// drainNow swaps the pending buffer and flushes it. Uses a fresh slice so
// the next request can immediately start filling without contending. When it
// returns, the rows it took are no longer held, and their work-pool leases
// are released, or will be as soon as every earlier drain has ended
// (releaseDrained). Drains may run at once (flushLoop).
func (s *Server) drainNow(ctx context.Context) {
	s.pendMu.Lock()
	batch := s.pend
	batchSince := s.pendingSince
	rowOrgs := s.pendRowOrgs
	curated := s.pendCurated
	traj := s.pendTraj
	usages := s.pendUsage
	property := s.pendProperty
	roots := s.pendRoots
	rootRows, propertyRows := s.pendRootRows, s.pendPropertyRows
	leases := s.pendLeases
	s.pend = nil
	s.pendingSince = time.Time{}
	s.pendRowOrgs = nil
	s.pendCurated = nil
	s.pendTraj = nil
	s.pendUsage = nil
	s.pendProperty = nil
	s.pendRoots = nil
	s.pendRootRows, s.pendPropertyRows = nil, nil
	s.pendLeases, s.pendLeased = nil, 0
	seq := s.drainSeq
	s.drainSeq++
	drainStarted := s.writerClock()
	var ingestLag time.Duration
	if !batchSince.IsZero() {
		ingestLag = drainStarted.Sub(batchSince)
		if ingestLag < 0 {
			ingestLag = 0
		}
	}
	if s.writer != nil {
		s.writer.SetQueueMetricsAt(seq, uint64(len(s.pend)), s.pendingSince, ingestLag)
	}
	// The curated rows' RMT version (latest wins) is stamped at the swap, in
	// swap order, not when the write happens: drains that run at once may
	// write in any order, and an earlier batch must not out-version a later
	// one.
	stamp := s.writerClock().UTC()
	if !stamp.After(s.curatedStamp) {
		stamp = s.curatedStamp.Add(time.Microsecond) // DateTime64(6)
	}
	s.curatedStamp = stamp
	s.draining.Add(1) // under pendMu: busy before the swapped rows' leases can be missed
	s.pendMu.Unlock()
	defer s.draining.Add(-1)
	// The rows' leases cover everything below: the span insert, the
	// stored-root notice, the catalog handoff and the curated write.
	defer func() {
		s.releaseDrained(seq, leases)
		// While a request waits for the work pool, drain again at once if
		// rows (and their leases) arrived during this drain: they would
		// otherwise wait for the next tick.
		if s.work.waiting.Load() > 0 {
			s.pendMu.Lock()
			more := len(s.pendLeases) > 0
			s.pendMu.Unlock()
			if more {
				s.kickFlush()
			}
		}
	}()
	if len(batch) == 0 {
		return
	}
	// Observation only: retain the count through canonical and sidecar ownership.
	origBatchLen := len(batch)
	defer func() { s.pendMu.Lock(); s.bufferedRows -= origBatchLen; s.pendMu.Unlock() }()

	if s.deletedTraces != nil {
		batch, rowOrgs, roots, rootRows, property, propertyRows = s.filterDeletedTraces(
			ctx, batch, rowOrgs, roots, rootRows, property, propertyRows, curated,
		)
		if len(batch) == 0 {
			if s.writer != nil {
				s.pendMu.Lock()
				s.writer.SetQueueMetricsAt(seq, uint64(len(s.pend)), s.pendingSince, 0)
				s.pendMu.Unlock()
			}
			s.settleUsage(ctx, usages, false, nil, false, stamp)
			return
		}
	}

	// Trajectory Store invariant: durably commit unique trajectory_items
	// BEFORE inserting spans that point to them. Items are recorded in the
	// SeenStore only after that insert committed, and a storage-billed
	// request's items only after its usage event was written (settleUsage).
	// If the gate closed since conversion, or trajectory_items fails, restore
	// every extracted span in this drain to inline encoding and bill raw
	// bytes, so neither dangling pointers nor billing under-counts can occur.
	trajFallback, pointerRows, itemsStored := s.commitTrajectory(ctx, traj, stamp)

	insertOpts := chwriter.InsertOptions{StrictColumns: pointerRows, HoldSchemaRefusals: pointerRows}
	var deadLetteredPointerRows atomic.Int64
	if pointerRows {
		// A pointer row that cannot be stored goes to the dead-letter file
		// as its self-contained inline copy, so replaying the file never
		// needs trajectory_items. Those spans end up stored inline, so the
		// drain bills raw.
		insertOpts.DeadLetterRow = func(row map[string]any) map[string]any {
			inline, ok := traj.InlineCopy(row)
			if ok {
				deadLetteredPointerRows.Add(1)
			}
			return inline
		}
	}
	confirmed, held, err := s.writer.InsertConfirmedWith(ctx, batch, insertOpts)
	if n := deadLetteredPointerRows.Load(); n > 0 {
		s.trajStats.inlineDeadLettered.Add(n)
	}
	if pointerRows && (anyHeld(held) || chwriter.IsSchemaMismatch(err)) {
		s.trajStats.spansSchemaRefusals.Add(1)
		s.trajStats.inlineSchemaRefused.Add(int64(countHeld(held)))
		// ClickHouse refused a pointer column (strict columns), so nothing
		// was stored as a preview. Close the gate so later requests are
		// written inline, bill these requests raw, and send the refused rows
		// once more inline on dev's URL instead of dead-lettering them.
		s.trajGate.ReportSpansSchemaError(gateWriteError(err))
		trajFallback = true
		// The resend's error is joined first: it is why the held rows it did
		// not store were dead-lettered or lost, so its ClickHouse status, if
		// any, is the one logged below.
		err = errors.Join(s.resendHeldInline(ctx, traj, batch, confirmed, held), err)
	}
	// The writer dead-letters what it does not store, unless the dead-letter
	// write fails too (rows lost); either way the rows were acknowledged, so
	// the error is logged. Rows a held resend stored are not counted again.
	if n := unconfirmedRows(confirmed); err != nil && n > 0 {
		s.logWriteError(s.writer.Policy().Table, n, err)
	}
	// A span row the writer did not confirm was dead-lettered (a pointer row
	// as its inline copy), or lost when the dead-letter write failed too; a
	// dead-letter file that cannot be opened is never handed the rows, so
	// DeadLetterRow above does not count them. Either way the row is not
	// stored as a deduplicated pointer row, so its organisation bills raw
	// (raw_fallback) without changing another organisation's billing in the
	// same drain. If an unconfirmed row has no organisation id, or a pointer
	// row was dead-lettered without an unconfirmed org attribution, fall back
	// across the drain to stay fail-safe.
	unconfirmedOrgs, unattributedUnconfirmed := unconfirmedRowOrgs(rowOrgs, confirmed)
	if unattributedUnconfirmed || (deadLetteredPointerRows.Load() > 0 && len(unconfirmedOrgs) == 0) {
		trajFallback = true
	}
	// Billing knows the final storage outcome here: after the items insert,
	// the spans insert, any inline resend and any dead-lettering.
	s.settleUsage(ctx, usages, trajFallback, unconfirmedOrgs, itemsStored, stamp)
	roots = confirmedSidecars(roots, rootRows, confirmed)
	property = confirmedSidecars(property, propertyRows, confirmed)
	if s.traceNotifier != nil && len(roots) > 0 {
		if err := s.traceNotifier.EnqueueRoots(roots); err != nil {
			s.log.Warn("error feed stored-root notification gap", "error", err)
		}
	}
	// Transfer observation ownership to the fsync-backed catalog spool only
	// after confirmed canonical success. Backfill repairs the preceding crash
	// gap. Catalog errors never change canonical writer health or dead-letter.
	if s.propertyCatalog != nil && len(property) > 0 {
		if err := s.propertyCatalog.EnqueueCanonicalSpans(property); err != nil {
			observedcatalog.LogHandoffGap(s.log, property, err)
		}
	}

	// CH-derived dimensions (P3b step2 HALF 2): BEST-EFFORT mirror the
	// drain-scoped curated end_users / trace_sessions identities AFTER the span
	// insert. curated.Write uses chwriter.InsertBestEffort (retries within one
	// request timeout per table, then the curated dead-letter file — see its
	// doc), so a CH outage adds a bounded delay. An error is logged
	// (rate-limited) and does not touch the span batch — the span insert above
	// already completed. One `stamp` (taken at the swap, above) stamps
	// version/first_seen for every curated row in this drain.
	if curated != nil && !curated.Empty() {
		if err := s.curated.Write(ctx, curated, stamp); err != nil {
			s.logWriteError("curated", len(curated.EndUsers())+len(curated.Sessions())+len(curated.Traces()), err)
		}
	}
}

// filterDeletedTraces drops spans (and matching curated trace rows / sidecars)
// whose (project_id, trace_id) already has a tombstoned span in ClickHouse so
// OTLP retries or replays cannot resurrect a deleted trace. Lookup errors fail
// open so a transient read outage never drops live traffic.
func (s *Server) filterDeletedTraces(
	ctx context.Context,
	batch []map[string]any,
	rowOrgs []string,
	roots []traceavailable.Root,
	rootRows []int,
	property []observedcatalog.ScopedSpan,
	propertyRows []int,
	curated *curatedwriter.Batch,
) (
	[]map[string]any,
	[]string,
	[]traceavailable.Root,
	[]int,
	[]observedcatalog.ScopedSpan,
	[]int,
) {
	byProject := make(map[string][]string)
	seen := make(map[string]map[string]struct{})
	for _, row := range batch {
		pid, _ := row["project_id"].(string)
		tid, _ := row["trace_id"].(string)
		if pid == "" || tid == "" {
			continue
		}
		if seen[pid] == nil {
			seen[pid] = make(map[string]struct{})
		}
		if _, ok := seen[pid][tid]; ok {
			continue
		}
		seen[pid][tid] = struct{}{}
		byProject[pid] = append(byProject[pid], tid)
	}
	if len(byProject) == 0 {
		return batch, rowOrgs, roots, rootRows, property, propertyRows
	}

	deleted := make(map[string]map[string]bool)
	lookupCtx, cancel := context.WithTimeout(ctx, 2*time.Second)
	defer cancel()
	for pid, tids := range byProject {
		hit, err := s.deletedTraces.DeletedTraces(lookupCtx, pid, tids)
		if err != nil {
			s.log.Warn("deleted-trace lookup failed; keeping batch", "project_id", pid, "error", err)
			continue
		}
		if len(hit) > 0 {
			deleted[pid] = hit
		}
	}
	if len(deleted) == 0 {
		return batch, rowOrgs, roots, rootRows, property, propertyRows
	}

	if curated != nil {
		curated.DropTraces(deleted)
	}

	remap := make([]int, len(batch))
	keptBatch := make([]map[string]any, 0, len(batch))
	var keptOrgs []string
	if len(rowOrgs) == len(batch) {
		keptOrgs = make([]string, 0, len(rowOrgs))
	}
	for i, row := range batch {
		pid, _ := row["project_id"].(string)
		tid, _ := row["trace_id"].(string)
		if deleted[pid][tid] {
			remap[i] = -1
			continue
		}
		remap[i] = len(keptBatch)
		keptBatch = append(keptBatch, row)
		if keptOrgs != nil {
			keptOrgs = append(keptOrgs, rowOrgs[i])
		}
	}

	var keptRoots []traceavailable.Root
	var keptRootRows []int
	for i, r := range roots {
		if i < len(rootRows) && rootRows[i] >= 0 && rootRows[i] < len(remap) {
			if next := remap[rootRows[i]]; next >= 0 {
				keptRoots = append(keptRoots, r)
				keptRootRows = append(keptRootRows, next)
			}
		}
	}

	var keptProperty []observedcatalog.ScopedSpan
	var keptPropertyRows []int
	for i, p := range property {
		if i < len(propertyRows) && propertyRows[i] >= 0 && propertyRows[i] < len(remap) {
			if next := remap[propertyRows[i]]; next >= 0 {
				keptProperty = append(keptProperty, p)
				keptPropertyRows = append(keptPropertyRows, next)
			}
		}
	}

	return keptBatch, keptOrgs, keptRoots, keptRootRows, keptProperty, keptPropertyRows
}

// logWriteError logs, at WARN, a writer error of a drain: the table, how
// many of its rows were not confirmed stored, and why. At most one line a
// minute per table and reason (writeLog). The error's text is not logged: a
// ClickHouse message can quote the rows it refused.
func (s *Server) logWriteError(table string, rows int, err error) {
	reason, args := writeErrorReason(err)
	if !s.writeLog.Allow(table+"/"+reason, time.Now()) {
		return
	}
	args = append([]any{"event", "drain_write_error", "table", table, "rows", rows, "reason", reason}, args...)
	s.log.Warn("drain write failed; rows not confirmed stored", args...)
}

// writeErrorReason classifies a writer error into a bounded reason, with the
// ClickHouse status and exception code when it carries them.
func writeErrorReason(err error) (string, []any) {
	var se *chwriter.StatusError
	switch {
	case errors.Is(err, chwriter.ErrDeadLetterWrite):
		return "dead_letter_write_failed", nil
	case errors.As(err, &se):
		return "clickhouse_error", []any{"status", se.Status, "code", se.Code}
	case errors.Is(err, context.Canceled), errors.Is(err, context.DeadlineExceeded):
		return "context_ended", nil
	}
	return "not_inserted", nil
}

// The gate logs the error it receives. Give it only the same fixed reason
// and numeric diagnostics as the drain, not a wrapper around the insert error.
func gateWriteError(err error) error {
	reason, fields := writeErrorReason(err)
	if len(fields) == 0 {
		return errors.New(reason)
	}
	return fmt.Errorf("%s %v", reason, fields)
}

// unconfirmedRows counts the positions of a drain not confirmed stored.
func unconfirmedRows(confirmed []bool) int {
	n := 0
	for _, ok := range confirmed {
		if !ok {
			n++
		}
	}
	return n
}

// unconfirmedRowOrgs returns the set of organisation ids that had at least one
// unconfirmed row in the drain, and reports whether any unconfirmed row lacked
// an organisation id (which triggers drain-wide fallback).
func unconfirmedRowOrgs(rowOrgs []string, confirmed []bool) (map[string]struct{}, bool) {
	var orgs map[string]struct{}
	unattributed := false
	for i, ok := range confirmed {
		if ok {
			continue
		}
		if i >= len(rowOrgs) || rowOrgs[i] == "" {
			unattributed = true
			continue
		}
		if orgs == nil {
			orgs = make(map[string]struct{})
		}
		orgs[rowOrgs[i]] = struct{}{}
	}
	return orgs, unattributed
}

// convertOptions is the converter's view of the trajectory configuration.
// The gate is passed only when one is installed, so a nil gate stays a nil
// interface (closed).
func (s *Server) convertOptions(billingKey string) chexp.ConvertOptions {
	opts := chexp.ConvertOptions{Trajectory: s.trajCfg, Seen: s.trajSeen, BillingKey: billingKey}
	if s.trajGate != nil {
		opts.Gate = s.trajGate
	}
	return opts
}

// billingKey is the org-scoped single-trace billing key while the trajectory
// store is active, else "" (the dormant path computes nothing extra).
func (s *Server) billingKey(ctx context.Context, traces ptrace.Traces) string {
	if !s.trajCfg.Active() {
		return ""
	}
	return billingKeyFor(ctx, traces, distinctTraceIDs(traces))
}

// commitTrajectory writes the drain's new trajectory_items before the spans
// that point at them. It reports fallback when the drain's extracted spans
// were restored inline (gate closed since conversion, or the items insert
// failed), pointerRows when the span batch still carries pointer rows, and
// itemsStored when the drain's items are durably in trajectory_items (stamped
// persisted_at = stamp). It records nothing in the seen store: settleUsage
// does, once each request is settled.
func (s *Server) commitTrajectory(ctx context.Context, traj *trajectory.Batch, stamp time.Time) (fallback, pointerRows, itemsStored bool) {
	if traj == nil || len(traj.Fallbacks()) == 0 {
		return false, false, false
	}
	extracted := int64(len(traj.Fallbacks()))
	s.trajStats.extractedSpans.Add(extracted)
	if s.trajGate == nil || !s.trajGate.Open() {
		s.trajStats.inlineGateClosed.Add(extracted)
		s.log.Warn("trajectory dedup gate closed since conversion; writing this drain's spans inline",
			"event", "trajectory_dedup_inline_due_to_gate", "spans", len(traj.Fallbacks()), "items", len(traj.Items()))
		traj.RestoreInline()
		return true, false, false
	}
	if len(traj.Items()) == 0 {
		return false, true, false
	}
	opts := chwriter.TableInsertOptions{
		Settings:       s.trajGate.ItemsInsertSettings(),
		MaxAttempts:    s.trajCfg.ItemsMaxRetries + 1,
		AttemptTimeout: s.trajCfg.ItemsInsertTimeout,
	}
	if err := s.writer.InsertTableWith(ctx, trajectory.ItemsTable, traj.ToRows(stamp), opts); err != nil {
		diagnostic := gateWriteError(err)
		s.log.Warn("trajectory_items insert failed; falling back to inline spans",
			"event", "trajectory_items_fallback_inline", "items", len(traj.Items()), "spans", len(traj.Fallbacks()), "err", diagnostic)
		s.trajGate.ReportItemsFailure(diagnostic)
		s.trajStats.itemsInsertFailures.Add(1)
		s.trajStats.inlineItemsFailed.Add(extracted)
		traj.RestoreInline()
		return true, false, false
	}
	return false, true, true
}

// resendHeldInline restores the held rows of a refused pointer batch to
// inline and inserts them once on dev's URL; rows from projects without
// dedup are sent as they are. The writer dead-letters what this insert does
// not store, now as inline rows. confirmed is updated in place. It returns
// the resend's error.
//
// A held row may still have been stored by an attempt whose answer was lost
// before the schema refusal, so each restored pointer row is resent with
// _version one higher (as InlineCopy does for the dead-letter file): the
// inline copy then always supersedes that pointer twin instead of tying
// with it.
func (s *Server) resendHeldInline(ctx context.Context, traj *trajectory.Batch, batch []map[string]any, confirmed, held []bool) error {
	var rows []map[string]any
	var at []int
	for i, h := range held {
		if h && i < len(batch) {
			rows = append(rows, batch[i])
			at = append(at, i)
		}
	}
	if len(rows) == 0 {
		return nil
	}
	if traj != nil {
		pointer := make([]bool, len(rows))
		for j, r := range rows {
			pointer[j] = r["payload_encoding"] == trajectory.EncodingItemsV1
		}
		traj.RestoreInlineRows(rows)
		for j, r := range rows {
			if !pointer[j] || r["payload_encoding"] == trajectory.EncodingItemsV1 {
				// Not a pointer row, or one the batch could not restore.
				continue
			}
			if v, ok := r["_version"].(uint64); ok && v < ^uint64(0) {
				r["_version"] = v + 1
			}
		}
	}
	again, err := s.writer.InsertConfirmed(ctx, rows)
	for j, ok := range again {
		if ok && j < len(at) {
			confirmed[at[j]] = true
		}
	}
	if err != nil {
		// The reason, not the error's text: a ClickHouse message can quote
		// the rows it refused.
		msg := "trajectory pointer batch refused; inline resend failed and was dead-lettered"
		if errors.Is(err, chwriter.ErrDeadLetterWrite) {
			msg = "trajectory pointer batch refused; inline resend failed and its dead-letter write failed; rows lost"
		}
		reason, args := writeErrorReason(err)
		s.log.Warn(msg, append([]any{"event", "trajectory_spans_inline_resend_failed", "rows", len(rows), "reason", reason}, args...)...)
		return err
	}
	s.log.Warn("trajectory pointer batch refused by the spans columns; resent inline",
		"event", "trajectory_spans_inline_resend", "rows", len(rows))
	return nil
}

func countHeld(held []bool) int {
	n := 0
	for _, h := range held {
		if h {
			n++
		}
	}
	return n
}

func anyHeld(held []bool) bool {
	for _, h := range held {
		if h {
			return true
		}
	}
	return false
}

// confirmedSidecars filters in place, preserving enqueue order and exact row
// association even for repeated span IDs or interleaved hidden/visible routes.
// The drain keeps all its leases until these handoffs and curated writes end.
func confirmedSidecars[T any](sidecars []T, indices []int, confirmed []bool) []T {
	out := sidecars[:0]
	for i, sidecar := range sidecars {
		if i < len(indices) && indices[i] >= 0 && indices[i] < len(confirmed) && confirmed[indices[i]] {
			out = append(out, sidecar)
		}
	}
	clear(sidecars[len(out):])
	return out
}

// releaseDrained releases the leases of drain seq once it and every earlier
// drain have ended, in drain order, without waiting: the drain that ends
// last releases what the others left. So a lease is never released before
// the drain holding its rows has ended, even when the lease was parked one
// swap late (adoptRows) and its own drain ends first.
func (s *Server) releaseDrained(seq uint64, leases []*lease) {
	s.releaseMu.Lock()
	defer s.releaseMu.Unlock()
	if seq != s.releaseNext {
		if s.drained == nil {
			s.drained = map[uint64][]*lease{}
		}
		s.drained[seq] = leases
		return
	}
	for {
		for _, l := range leases {
			l.release()
		}
		s.releaseNext++
		next, ok := s.drained[s.releaseNext]
		if !ok {
			return
		}
		delete(s.drained, s.releaseNext)
		leases = next
	}
}

// Fail closed for the entire original batch, without storing unsupported
// immutable work or representing unknown detailed costs as numeric zero.
func ingestionHoldResponse(count int64, reason string) ptraceotlp.ExportResponse {
	resp := ptraceotlp.NewExportResponse()
	resp.PartialSuccess().SetRejectedSpans(count)
	resp.PartialSuccess().SetErrorMessage(reason)
	return resp
}

// noteSentinelNameSpans counts and logs dedup spans that were stored inline
// because a producer attribute carries a trajectory sentinel's name. Only a
// dedup project can produce one, so dev's behaviour is unchanged.
func (s *Server) noteSentinelNameSpans(n int) {
	if n <= 0 {
		return
	}
	total := s.trajSentinelNameSpans.Add(int64(n))
	s.log.Warn("trajectory dedup skipped spans whose attributes carry a sentinel name; stored inline",
		"spans", n, "total", total)
}
