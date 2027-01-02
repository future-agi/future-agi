package logging

import (
	"bytes"
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"maps"
	"net"
	"net/http"
	"reflect"
	"slices"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/logspool"
	"github.com/futureagi/agentcc-gateway/internal/metrics"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

const (
	maxFlushRetries = 3 // drop records after this many consecutive failures

	// defaultMaxWebhookBatch caps each webhook HTTP POST by record count, and
	// defaultMaxWebhookBatchBytes caps each POST by estimated payload bytes so
	// Django ingestion never rejects oversized payloads or times out under load.
	defaultMaxWebhookBatch      = 1000
	defaultMaxWebhookBatchBytes = 4 * 1024 * 1024 // 4 MiB (below Django's 10 MiB DATA_UPLOAD_MAX_MEMORY_SIZE)
	defaultMaxConcurrentPosts   = 4
	minBatchTimeout             = 15 * time.Second
	maxBatchTimeout             = 60 * time.Second
	timeoutPerRecord            = 15 * time.Millisecond
	// maxFlushBatchBytes caps each webhook POST's estimated size as well, so
	// a batch of records carrying large bodies is split below the count cap.
	maxFlushBatchBytes = 4 << 20
)

// Enqueue refuses records while the buffer holds twice maxBuffer, and warns
// about it at most this often.
const overflowWarnInterval = 10 * time.Second

// On shutdown, Close tries each batch up to finalFlushAttempts times, this far
// apart, before its deadline: a backend that is restarting may be back.
var (
	finalFlushAttempts  = 3
	finalFlushRetryWait = time.Second
)

type LogFlusher struct {
	buffer []TraceRecord
	// later is set while records are held (HoldNew), and watch while the spend of
	// new records is watched (Watch). Both under mu.
	later *laterRecords
	watch SpendWatcher
	// states holds, by stateKey, the v2 state captured with each buffered
	// or in-flight record that EnqueueRequest took, until the record is sent
	// or dropped for good. Under mu.
	states map[string]*requestState
	// events are the records EnqueueEvent took, sent with the next batch.
	// Under mu.
	events           []json.RawMessage
	mu               sync.Mutex
	overflow         int       // under mu: records Enqueue refused because the buffer was full
	overflowWarned   time.Time // under mu: when that was last logged
	closed           bool      // under mu: Close has begun, so Enqueue refuses records
	lost             int       // under mu: records refused or dropped since then; Close reports them
	lostEvents       int       // under mu: events refused or dropped since Close began; Close reports them
	webhookURL       string
	webhookSecret    string
	interval         time.Duration
	maxBuffer        int
	maxBatchSize     int
	maxBatchBytes    int
	maxConcurrent    int
	client           *http.Client
	consecutiveFails int
	droppedRecords   atomic.Int64
	// lost has the same records by organization (Lost). Under lostMu.
	lostMu sync.Mutex
	lostBy Lost

	// kick asks Run for a flush once the buffer reaches maxBuffer. It holds
	// one request, so the records that arrive during a slow send wait for
	// the next flush instead of each starting one.
	kick chan struct{}

	// sendMu lets one send run at a time, so Close never sends a batch that a
	// flush is still sending. A flush sends with sendCtx, which Close cancels
	// once its deadline passes. Close closes stop to end Run.
	sendMu      sync.Mutex
	sendCtx     context.Context
	cancelSends context.CancelFunc
	stop        chan struct{}

	// spool keeps the batches the webhook could not take (SetSpool), so they
	// are delivered later instead of dropped; nil keeps the records' old fate.
	// spill holds, under mu, records refused or left over while the spool is
	// set (the buffer was full, a re-enqueue overflowed, Close had begun),
	// spooled at the next flush or by Close.
	spool     logspool.Spool
	spoolKey  []byte
	spill     []TraceRecord
	journal   *logspool.Journal // SetJournal; nil keeps no copy
	drainKick chan struct{}
	// accepted is when the webhook last took log records, in unix ns.
	accepted atomic.Int64
	// unanswered has, under mu, the request ids of the records here of which a
	// send got no answer, until they leave (forget): the webhook may have them.
	unanswered map[string]struct{}
	// delivering is held by the one that delivers spooled batches, and with it
	// refusals: those the webhook refused, by id.
	delivering chan struct{}
	refusals   map[string]refusal
	spoolMu    sync.Mutex
	spooled    int64            // under spoolMu: batches written to the spool
	dropped    map[string]int64 // under spoolMu: spool batches dropped, by reason
	spoolSeen  logspool.Stats   // under spoolMu: the spool's size at its last read
	oldWarned  time.Time        // under spoolMu: when the oldest batch's age was last logged
}

// spoolDrainInterval is how often a gateway with spooled batches tries to
// deliver them while it runs, besides after each delivered flush.
var spoolDrainInterval = 30 * time.Second

// spoolOldestWarn is the age past which the oldest spooled batch is logged
// as a warning, and how often.
const spoolOldestWarn = time.Hour

// spoolWriteTimeout is the most that one write to the spool may take.
const spoolWriteTimeout = 2 * time.Second

// Spool drop reason for entries that carry no request id.
const reasonNoRequestID = "no_request_id"

// logFlushPayload is one webhook batch. Logs holds log entries and, next to
// them, events (records with a kind); encodeLogs writes it.
type logFlushPayload struct {
	Logs []logEntry `json:"logs"`
}

// The webhook batch as sent, written around its log entries, then events.
const (
	logBatchOpen  = `{"logs":[`
	logBatchClose = `]}`
)

// logEntry is one request's entry in the webhook batch (log-entry-v2, plan
// section 6.3): the v1 fields, then the v2 fields, every one of which is
// omitted when empty. The four cost amounts are pointers so a priced zero is
// sent as 0: they are set, 0 included, on every entry whose cost_source names
// a price, and left out when cost_source is unpriced or empty (setCosts).
type logEntry struct {
	RequestID          string            `json:"request_id"`
	Timestamp          time.Time         `json:"timestamp"`
	Model              string            `json:"model"`
	ResolvedModel      string            `json:"resolved_model,omitempty"`
	Provider           string            `json:"provider"`
	PromptTokens       int               `json:"prompt_tokens"`
	CachedPromptTokens int               `json:"cached_prompt_tokens,omitempty"`
	CompletionTokens   int               `json:"completion_tokens"`
	TotalTokens        int               `json:"total_tokens"`
	StatusCode         int               `json:"status_code"`
	LatencyMs          int64             `json:"latency_ms"`
	IsStream           bool              `json:"is_stream"`
	IsError            bool              `json:"is_error"`
	ErrorMessage       string            `json:"error_message,omitempty"`
	ErrorCode          string            `json:"error_code,omitempty"`
	ErrorCategory      string            `json:"error_category,omitempty"`
	ErrorSource        string            `json:"error_source,omitempty"`
	CacheHit           bool              `json:"cache_hit"`
	FallbackUsed       bool              `json:"fallback_used"`
	GuardrailTriggered bool              `json:"guardrail_triggered"`
	GuardrailResults   json.RawMessage   `json:"guardrail_results,omitempty"`
	Cost               float64           `json:"cost"`
	AuthKeyID          string            `json:"auth_key_id,omitempty"`
	RequestOrigin      string            `json:"request_origin,omitempty"`
	UserID             string            `json:"user_id,omitempty"`
	SessionID          string            `json:"session_id,omitempty"`
	RoutingStrategy    string            `json:"routing_strategy,omitempty"`
	Metadata           map[string]string `json:"metadata,omitempty"`
	RequestBody        json.RawMessage   `json:"request_body,omitempty"`
	ResponseBody       json.RawMessage   `json:"response_body,omitempty"`
	RequestHeaders     json.RawMessage   `json:"request_headers,omitempty"`
	// SettlesRequest marks the late usage and cost of the request logged under
	// RequestID, not one more request. It is not in Metadata, where a caller
	// could set it.
	SettlesRequest bool `json:"settles_request,omitempty"`
	// CostPending says that the cost of this request is not known yet and comes in
	// an entry with SettlesRequest and SettlesPending. This one has no tokens and no
	// cost.
	CostPending    bool `json:"cost_pending,omitempty"`
	SettlesPending bool `json:"settles_pending,omitempty"`

	Attempts               []models.Attempt `json:"attempts,omitempty"`
	AttemptCount           int              `json:"attempt_count,omitempty"`
	CachedTokens           int              `json:"cached_tokens,omitempty"`
	CacheWriteTokens       int              `json:"cache_write_tokens,omitempty"`
	ReasoningTokens        int              `json:"reasoning_tokens,omitempty"`
	BillingMode            string           `json:"billing_mode,omitempty"`
	CredentialType         string           `json:"credential_type,omitempty"`
	CostUpstream           *float64         `json:"cost_upstream,omitempty"`
	CostMarkup             *float64         `json:"cost_markup,omitempty"`
	CostMarkupBps          *int             `json:"cost_markup_bps,omitempty"`
	CostSource             string           `json:"cost_source,omitempty"`
	UsageEstimated         bool             `json:"usage_estimated,omitempty"`
	CostLanded             *float64         `json:"cost_landed,omitempty"` // staff only
	ServedUpstreamProvider string           `json:"served_upstream_provider,omitempty"`
	UpstreamKeyID          string           `json:"upstream_key_id,omitempty"`
	ContentMode            string           `json:"content_mode,omitempty"`
	GenerationID           string           `json:"generation_id,omitempty"`
	Agent                  *logAgent        `json:"agent,omitempty"`
	Routing                *logRouting      `json:"routing,omitempty"`
	App                    *logApp          `json:"app,omitempty"`
	Tags                   []string         `json:"tags,omitempty"`
	EndUser                string           `json:"end_user,omitempty"`
	Guardrail              *logGuardrail    `json:"guardrail,omitempty"`
	// Evidence, agent.identity and EvalExport come from the request's log
	// evidence (rc.SetLogEvidence).
	Evidence   map[string]json.RawMessage `json:"evidence,omitempty"`
	EvalExport string                     `json:"eval_export,omitempty"`
}

// logAgent is a log entry's agent{}. The session is top-level session_id.
type logAgent struct {
	Framework       string   `json:"framework,omitempty"`
	AgentID         string   `json:"agent_id,omitempty"`
	AgentVersion    string   `json:"agent_version,omitempty"`
	RunID           string   `json:"run_id,omitempty"`
	ParentRunID     string   `json:"parent_run_id,omitempty"`
	RootRunID       string   `json:"root_run_id,omitempty"`
	TaskID          string   `json:"task_id,omitempty"`
	TraceID         string   `json:"trace_id,omitempty"`
	Workflow        string   `json:"workflow,omitempty"`
	Step            string   `json:"step,omitempty"`
	StepSource      string   `json:"step_source,omitempty"`
	Turn            *int     `json:"turn,omitempty"`
	Env             string   `json:"env,omitempty"`
	BudgetScope     string   `json:"budget_scope,omitempty"`
	AttemptID       string   `json:"attempt_id,omitempty"`
	IdentitySource  string   `json:"identity_source,omitempty"`
	AliasOverridden []string `json:"alias_overridden,omitempty"`
	// Identity is the identity chain, from log evidence "identity".
	Identity json.RawMessage `json:"identity,omitempty"`
}

// logRouting is a log entry's routing{}.
type logRouting struct {
	PolicyVersion     string `json:"policy_version,omitempty"`
	PolicyVariant     string `json:"policy_variant,omitempty"`
	CatalogSnapshotID string `json:"catalog_snapshot_id,omitempty"`
	Auto              bool   `json:"auto,omitempty"`
	AutoStep          string `json:"auto_step,omitempty"`
	Affinity          string `json:"affinity,omitempty"`
	Preset            string `json:"preset,omitempty"`
	PresetSource      string `json:"preset_source,omitempty"`
}

type logApp struct {
	Title   string `json:"title,omitempty"`
	Referer string `json:"referer,omitempty"`
}

type logGuardrail struct {
	ToolCalls *logToolCalls `json:"tool_calls,omitempty"`
}

type logToolCalls struct {
	Checked  int      `json:"checked"`
	Blocked  []string `json:"blocked"`
	Stripped []string `json:"stripped"`
}

// LogEntryOptions say what a request's log entry may carry.
type LogEntryOptions struct {
	// IncludeBodies keeps the request and response bodies and the request
	// headers the record holds. A content mode of metadata or none drops
	// them whatever this says.
	IncludeBodies bool
	// ContentMode is the request's content mode. Empty
	// takes the one the request resolved (rc.Privacy), and none of them
	// means full. The entry records it as content_mode.
	ContentMode models.ContentMode
}

// DefaultLogEntryOptions keep everything the record holds.
func DefaultLogEntryOptions() LogEntryOptions {
	return LogEntryOptions{IncludeBodies: true}
}

// requestState is what EnqueueRequest captured from the request with its
// record: the v2 state, the response's usage and the entry options.
type requestState struct {
	v2    models.RequestV2
	usage *models.Usage
	opts  LogEntryOptions
}

func NewLogFlusher(webhookURL, webhookSecret string, interval time.Duration, maxBuffer int) *LogFlusher {
	if interval <= 0 {
		interval = 30 * time.Second
	}
	if maxBuffer <= 0 {
		maxBuffer = 5000
	}
	sendCtx, cancelSends := context.WithCancel(context.Background())
	return &LogFlusher{
		kick:          make(chan struct{}, 1),
		drainKick:     make(chan struct{}, 1),
		delivering:    make(chan struct{}, 1),
		sendCtx:       sendCtx,
		cancelSends:   cancelSends,
		stop:          make(chan struct{}),
		webhookURL:    webhookURL,
		webhookSecret: webhookSecret,
		interval:      interval,
		maxBuffer:     maxBuffer,
		maxBatchSize:  defaultMaxWebhookBatch,
		maxBatchBytes: defaultMaxWebhookBatchBytes,
		maxConcurrent: defaultMaxConcurrentPosts,
		// The client's timeout is only a ceiling: each send gets its own
		// deadline from batchContext, scaled by the batch's size. A ceiling
		// below that deadline would cut every batch off at the ceiling.
		client: &http.Client{Timeout: maxBatchTimeout},
	}
}

// SetSpool makes the flusher keep, in store, the batches the webhook could not
// take, sealed with key, and deliver them later. Call before Run. A nil store
// or an empty key leaves the spool off.
func (f *LogFlusher) SetSpool(store logspool.Spool, key []byte) {
	if store == nil || len(key) == 0 {
		return
	}
	f.spool, f.spoolKey = store, key
}

// Spool is the flusher's spool, nil when off.
func (f *LogFlusher) Spool() logspool.Spool { return f.spool }

// SetJournal makes the flusher keep a copy on disk of the records that wait
// in memory, so that a killed gateway does not lose them. Call before Run.
func (f *LogFlusher) SetJournal(j *logspool.Journal) { f.journal = j }

// CountRecovered counts the batches that the spool dropped for the logs of a
// killed gateway. That was before any budget was seeded, so Lost leaves them out.
func (f *LogFlusher) CountRecovered(r logspool.Recovered) {
	if r.DroppedBatches > 0 {
		f.countDropped(logspool.ReasonSize, int64(r.DroppedBatches))
		f.droppedRecords.Add(int64(r.DroppedLogs))
	}
}

// Dropped returns the total number of log records dropped over the flusher's
// lifetime due to buffer overflow, marshaling failures, 4xx errors, or
// exhausting retries.
func (f *LogFlusher) Dropped() int64 {
	return f.droppedRecords.Load()
}

// Lost are the request logs that are gone for good, by organization.
type Lost struct {
	orgs map[string]int64
	// unknown are those that do not say whose they are.
	unknown int64
}

// Of is how many can be the organization's.
func (l Lost) Of(org string) int64 { return l.orgs[org] + l.unknown }

// Lost returns those until now.
func (f *LogFlusher) Lost() Lost {
	f.lostMu.Lock()
	defer f.lostMu.Unlock()
	return Lost{orgs: maps.Clone(f.lostBy.orgs), unknown: f.lostBy.unknown}
}

func (f *LogFlusher) addLost(orgs []string, unknown int) {
	f.lostMu.Lock()
	defer f.lostMu.Unlock()
	if f.lostBy.orgs == nil {
		f.lostBy.orgs = map[string]int64{}
	}
	for _, org := range orgs {
		f.lostBy.orgs[org]++
	}
	f.lostBy.unknown += int64(unknown)
}

// lose counts records that are gone for good.
func (f *LogFlusher) lose(records ...TraceRecord) {
	f.droppedRecords.Add(int64(len(records)))
	orgs := make([]string, len(records))
	for i, rec := range records {
		orgs[i] = logspool.OrgOf(rec.Metadata)
	}
	f.addLost(orgs, 0)
}

// loseEntries counts log entries that are gone for good.
func (f *LogFlusher) loseEntries(entries []json.RawMessage) {
	f.droppedRecords.Add(int64(len(entries)))
	var orgs []string
	unknown := 0
	for _, entry := range entries {
		if line, err := logspool.SpendOf(entry); err != nil {
			unknown++
		} else {
			orgs = append(orgs, line.Org)
		}
	}
	f.addLost(orgs, unknown)
}

func (f *LogFlusher) Run(ctx context.Context) {
	ticker := time.NewTicker(f.interval)
	defer ticker.Stop()
	drainTicker := time.NewTicker(spoolDrainInterval)
	defer drainTicker.Stop()
	// Batches a previous run left are delivered first.
	f.requestDrain()

	slog.Info("log flusher started",
		"interval", f.interval.String(),
		"webhook_url", f.webhookURL,
		"max_buffer", f.maxBuffer,
	)

	for {
		select {
		case <-ctx.Done():
			f.flushPaced(nil) // the last flush does not wait
			slog.Info("log flusher stopped")
			return
		case <-f.stop:
			return // Close makes the last flush
		case <-ticker.C:
			f.flush()
		case <-f.kick:
			f.flush()
		case <-drainTicker.C:
			f.drain(ctx)
		case <-f.drainKick:
			f.drain(ctx)
		}
	}
}

// Enqueue buffers a record for the webhook. Its entry carries the v1 fields
// only; EnqueueRequest adds the request's v2 state.
func (f *LogFlusher) Enqueue(rec TraceRecord) {
	f.enqueue(rec, nil)
}

// LogStorageDisabled reports whether the record or request context opted into
// Gateway Log Storage OFF (ZDR passthrough) or is a ZDR bundle request.
func LogStorageDisabled(rec TraceRecord, rc *models.RequestContext) bool {
	if rc != nil && (rc.Privacy.LogStorageDisabled() || models.BundleZDR(rc)) {
		return true
	}
	if rec.Metadata != nil {
		if strings.EqualFold(strings.TrimSpace(rec.Metadata["gateway_log_storage_mode"]), models.LogStorageModeOff) {
			return true
		}
		if rec.Metadata[models.MetadataKeyBundleZDR] == "true" || rec.Metadata[models.MetadataKeyBundleFundingSource] != "" {
			return true
		}
	}
	return false
}

// EnqueueRequest buffers the record of the request rc, with rc's v2 state
// (attempts, agent, billing, routing evidence, content mode, usage details),
// so its entry is a full log-entry-v2. It copies what it
// needs from rc before it returns, reading only, so a post-plugin may call it
// in the parallel window.
func (f *LogFlusher) EnqueueRequest(rec TraceRecord, rc *models.RequestContext, opts LogEntryOptions) {
	f.requestRow(rec, rc, opts).Send()
}

// requestRow is a row that EnqueueRequest would buffer (models.LogRow).
type requestRow struct {
	f   *LogFlusher
	rec TraceRecord
	st  *requestState
}

func (r *requestRow) Send() { r.f.enqueue(r.rec, r.st) }

func (r *requestRow) DropBodies() {
	r.rec.RequestBody, r.rec.ResponseBody = nil, nil
	r.rec.RequestBodyJSON, r.rec.ResponseBodyJSON = nil, nil
}

func (f *LogFlusher) requestRow(rec TraceRecord, rc *models.RequestContext, opts LogEntryOptions) *requestRow {
	if LogStorageDisabled(rec, rc) {
		// Defense-in-depth inside the flusher: strip bodies, headers, error text,
		// and guardrail quotes before buffering, while preserving minimal body-free
		// accounting metadata with gateway_log_storage_mode=off.
		opts.IncludeBodies = false
		opts.ContentMode = models.ContentModeNone
		rec.RequestBody, rec.ResponseBody = nil, nil
		rec.RequestBodyJSON, rec.ResponseBodyJSON = nil, nil
		rec.RequestHeaders = nil
		rec.ErrorMessage = ""
		if len(rec.GuardrailResults) > 0 {
			gr := make([]models.GuardrailResult, len(rec.GuardrailResults))
			copy(gr, rec.GuardrailResults)
			for i := range gr {
				gr[i].Message = ""
			}
			rec.GuardrailResults = gr
		}
		meta := make(map[string]string, len(rec.Metadata)+1)
		for k, v := range rec.Metadata {
			if k == guardrailWarningsMetadata {
				continue
			}
			meta[k] = v
		}
		meta["gateway_log_storage_mode"] = models.LogStorageModeOff
		rec.Metadata = meta
	}
	st := &requestState{v2: rc.SnapshotV2(), opts: opts}
	if usage := answerUsage(rc); usage != nil {
		u := *usage
		st.usage = &u
	}
	return &requestRow{f: f, rec: rec, st: st}
}

// EnqueueEvent adds an event, {"kind": kind, ...payload}, to the next webhook
// batch, next to the log entries (models.EventSink). payload must marshal to
// a JSON object; its own kind key, if any, is replaced. An event is dropped
// once the flusher is closing, when maxBuffer events are already waiting, or
// when its batch is dropped: money never depends on this path.
func (f *LogFlusher) EnqueueEvent(kind string, payload any) {
	raw, err := json.Marshal(payload)
	var fields map[string]json.RawMessage
	if err == nil {
		err = json.Unmarshal(raw, &fields)
	}
	if err != nil || fields == nil {
		slog.Warn("log flusher: event payload is not a JSON object, dropping it", "kind", kind, "error", err)
		return
	}
	fields["kind"], _ = json.Marshal(kind)
	event, err := json.Marshal(fields)
	if err != nil {
		return
	}
	f.mu.Lock()
	if f.closed || len(f.events) >= f.maxBuffer {
		if f.closed {
			f.lostEvents++
		}
		f.mu.Unlock()
		slog.Warn("log flusher: dropping event", "kind", kind)
		return
	}
	f.events = append(f.events, event)
	shouldFlush := len(f.events) >= f.maxBuffer
	f.mu.Unlock()
	if shouldFlush {
		f.requestFlush()
	}
}

func (f *LogFlusher) enqueue(rec TraceRecord, st *requestState) {
	limitBodies(&rec)
	var entry json.RawMessage
	if f.journal != nil && rec.RequestID != "" {
		// Before a flush can take the record: it drops the copy.
		var err error
		if entry, err = spoolEntry(rec, st); err == nil {
			f.journal.Add(rec.stateKey(), entry)
		}
	}
	f.mu.Lock()
	if f.spool != nil && (f.closed || len(f.buffer) >= 2*f.maxBuffer) && len(f.spill) < 2*f.maxBuffer {
		// The buffer cannot take it (full, or Close has begun): spooled
		// instead, at the next flush or by Close.
		f.spill = append(f.spill, rec)
		f.keepStateLocked(rec, st)
		f.cameInLocked(rec, st, entry, false)
		f.mu.Unlock()
		f.requestFlush()
		return
	}
	if f.closed {
		f.lost++
		f.lose(rec)
		f.forgetLocked([]TraceRecord{rec})
		f.mu.Unlock()
		return
	}
	if len(f.buffer) >= 2*f.maxBuffer {
		// The webhook is not keeping up: refuse the record rather than let
		// the buffer grow without bound.
		f.overflow++
		f.lose(rec)
		overflow := f.overflow
		warn := time.Since(f.overflowWarned) >= overflowWarnInterval
		if warn {
			f.overflowWarned = time.Now()
		}
		f.forgetLocked([]TraceRecord{rec})
		f.mu.Unlock()
		if warn {
			slog.Warn("log flusher: buffer full, dropping new records",
				"dropped_total", overflow,
				"buffered", 2*f.maxBuffer,
			)
		}
		return
	}
	f.buffer = append(f.buffer, rec)
	f.keepStateLocked(rec, st)
	f.cameInLocked(rec, st, entry, true)
	shouldFlush := len(f.buffer) >= f.maxBuffer
	f.mu.Unlock()

	if shouldFlush {
		f.requestFlush()
	}
}

// cameInLocked tells of a new record that is in the buffer now, or is to be
// spooled. entry is its log entry, nil when nothing needed one yet. Under mu.
func (f *LogFlusher) cameInLocked(rec TraceRecord, st *requestState, entry json.RawMessage, buffered bool) {
	if f.later != nil {
		f.later.ids[rec.stateKey()] = struct{}{}
		f.later.left = f.later.left || !buffered
		f.later.bare = f.later.bare || f.journal == nil || entry == nil || rec.RequestID == ""
	}
	if f.watch == nil || !f.watch.Watching() {
		return
	}
	if entry == nil {
		entry, _ = spoolEntry(rec, st)
	}
	if line, ok := logspool.CountedSpend(entry); ok {
		f.watch.Logged(line)
	}
}

// SpendWatcher is told the spend of each record that comes in while it is watching.
// It must not call the flusher.
type SpendWatcher interface {
	Watching() bool
	Logged(logspool.SpendLine)
}

// Watch sets the watcher.
func (f *LogFlusher) Watch(watch SpendWatcher) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.watch = watch
}

// laterRecords are the records that came in since HoldNew, by stateKey.
type laterRecords struct {
	ids  map[string]struct{}
	from time.Time
	// left says that one of them does not wait in the buffer: it had no room, or
	// they were held for too long.
	left bool
	// bare says that one has no copy on the disk, and missed is what
	// Journal.Missed was before the first of them.
	bare   bool
	missed int64
}

// HoldNew keeps the records that come in from now on in the buffer, until release
// is called or the flusher closes. A full buffer still gives them to the spool. A
// record without a copy on the disk is lost when the gateway is killed, so with one
// they are held for a flush interval at most, as long as any record waits for its
// send. release reports whether all were held. now is called at the moment that is
// between the records before and those after.
func (f *LogFlusher) HoldNew(now func()) (release func() (heldAll bool)) {
	f.mu.Lock()
	defer f.mu.Unlock()
	later := &laterRecords{ids: map[string]struct{}{}, from: time.Now(), missed: f.journal.Missed()}
	f.later = later
	now()
	look := time.AfterFunc(f.interval, f.requestFlush)
	return func() bool {
		look.Stop()
		f.mu.Lock()
		defer f.mu.Unlock()
		if f.later == later {
			f.later = nil
			if len(later.ids) > 0 {
				f.requestFlush() // they have waited
			}
		}
		return !later.left && !f.closed
	}
}

// heldTooLong reports whether the records are not to be held any longer (HoldNew).
func (f *LogFlusher) heldTooLong(later *laterRecords) bool {
	return time.Since(later.from) >= f.interval && (later.bare || f.journal.Missed() != later.missed)
}

// keepStateLocked keeps st as rec's captured v2 state. Under mu.
func (f *LogFlusher) keepStateLocked(rec TraceRecord, st *requestState) {
	if st != nil && rec.RequestID != "" {
		if f.states == nil {
			f.states = make(map[string]*requestState)
		}
		f.states[rec.stateKey()] = st
	}
}

// requestFlush asks Run for a flush.
func (f *LogFlusher) requestFlush() {
	select {
	case f.kick <- struct{}{}:
	default: // a flush is already pending
	}
}

// encodeLogs builds the webhook payload for records, with their captured v2
// state, followed by events.
// encodeLogs is a package-level helper for encoding v1 TraceRecords without events.
func encodeLogs(records []TraceRecord) ([]byte, error) {
	return (&LogFlusher{}).encodeLogs(records, nil)
}

func (f *LogFlusher) encodeLogs(records []TraceRecord, events []json.RawMessage) ([]byte, error) {
	return f.encodeLogsPaced(records, events, nil)
}

// encodeLogsPaced is encodeLogs with a rest between records when pace says so.
// It writes the bytes json.Marshal would for the whole batch, and like that
// call it fails as a whole when one record or event cannot be encoded.
func (f *LogFlusher) encodeLogsPaced(records []TraceRecord, events []json.RawMessage, pace *encodePacer) ([]byte, error) {
	turn := pace.begin()
	defer turn.end()
	f.mu.Lock()
	states := make([]*requestState, len(records))
	for i, rec := range records {
		states[i] = f.states[rec.stateKey()]
	}
	f.mu.Unlock()

	var buf bytes.Buffer
	enc := json.NewEncoder(&buf)
	add := func(item any) error {
		if buf.Len() > len(logBatchOpen) {
			buf.WriteByte(',')
		}
		if err := enc.Encode(item); err != nil {
			return err
		}
		buf.Truncate(buf.Len() - 1) // the newline Encode adds
		return nil
	}
	buf.WriteString(logBatchOpen)
	for i, rec := range records {
		var entry logEntry
		if st := states[i]; st != nil {
			entry = buildLogEntry(rec, &st.v2, st.usage, st.opts)
		} else {
			entry = buildLogEntryV1(rec)
		}
		if err := add(entry); err != nil {
			return nil, err
		}
		turn.step()
	}
	for _, e := range events {
		if err := add(e); err != nil {
			return nil, err
		}
		turn.step()
	}
	buf.WriteString(logBatchClose)
	return buf.Bytes(), nil
}

// buildLogEntry is a request's log-entry-v2: the v1 fields from rec, and the
// v2 fields from the request's v2 state and the usage of
// its response. Empty values are omitted (a priced entry's cost amounts are
// kept even at 0, see setCosts), and rec's metadata keys are kept.
// The content mode (opts, else v2.Privacy) decides what content stays: metadata and none drop the bodies and request headers; none
// also drops error text and the caller's own metadata keys, keeping the
// gateway's, and attempts keep their error class and status only.
func buildLogEntry(rec TraceRecord, v2 *models.RequestV2, usage *models.Usage, opts LogEntryOptions) logEntry {
	mode := opts.ContentMode
	if mode == "" {
		mode = v2.Privacy.ContentMode
	}
	if !opts.IncludeBodies || mode == models.ContentModeMetadata || mode == models.ContentModeNone {
		rec.RequestBody, rec.ResponseBody = nil, nil
		rec.RequestBodyJSON, rec.ResponseBodyJSON = nil, nil
		rec.RequestHeaders = nil
	}
	if mode == models.ContentModeNone {
		rec.ErrorMessage = ""
		rec.Metadata = withoutKeys(rec.Metadata, v2.CustomMetadataKeys)
	}

	e := buildLogEntryV1(rec)
	e.GenerationID = rec.RequestID
	e.ContentMode = string(mode)
	if e.SessionID == "" {
		e.SessionID = v2.Agent.SessionID
	}

	if len(v2.Attempts) > 0 {
		e.Attempts = append([]models.Attempt(nil), v2.Attempts...)
		if mode == models.ContentModeNone {
			for i := range e.Attempts {
				e.Attempts[i].ErrorMessage = ""
			}
		}
		if rec.CostPending {
			for i := range e.Attempts {
				a := &e.Attempts[i]
				a.UpstreamCostMicros, a.BilledCostMicros, a.LandedCostMicros, a.CostSource = 0, 0, 0, ""
			}
		}
		e.AttemptCount = len(e.Attempts)
	}
	if usage != nil && !rec.CostPending {
		u := *usage
		u.ParseDetails()
		e.CachedTokens = u.PromptDetails.CachedTokens
		e.CacheWriteTokens = u.PromptDetails.CacheWriteTokens
		e.ReasoningTokens = u.CompletionDetails.ReasoningTokens
	}

	b := v2.Billing
	e.BillingMode = b.Mode
	e.CredentialType = string(b.CredentialType)
	setCosts(&e, &b)
	// The request log, its API and its export show the public name
	// (catalogue for modeldb); attempts[] keeps the precise source.
	e.CostSource = string(models.PublicCostSource(b.CostSource))
	e.UsageEstimated = b.UsageEstimated && !rec.CostPending
	e.ServedUpstreamProvider = b.ServedUpstreamProvider
	e.UpstreamKeyID = b.UpstreamKeyID

	e.Agent = logAgentOf(&v2.Agent)
	e.Routing = logRoutingOf(&v2.Evidence, rec.Metadata["auto_requested"] != "")
	if a := v2.Agent; a.AppTitle != "" || a.AppReferer != "" {
		e.App = &logApp{Title: a.AppTitle, Referer: a.AppReferer}
	}
	if len(v2.Agent.Tags) > 0 {
		e.Tags = append([]string(nil), v2.Agent.Tags...)
	}
	e.EndUser = v2.Agent.EndUser
	if tc := v2.ToolCalls; v2.ToolCallGuard || tc.Checked > 0 || len(tc.Blocked) > 0 || len(tc.Stripped) > 0 {
		e.Guardrail = &logGuardrail{ToolCalls: &logToolCalls{
			Checked:  tc.Checked,
			Blocked:  append([]string{}, tc.Blocked...),
			Stripped: append([]string{}, tc.Stripped...),
		}}
	}
	applyLogEvidence(&e, v2.LogEvidence)
	return e
}

// Log evidence names written outside the evidence object.
const (
	logEvidenceIdentity   = "identity"
	logEvidenceEvalExport = "eval_export"
)

// applyLogEvidence writes the request's log evidence into e: each
// entry as evidence.<name>, except identity (agent.identity) and eval_export
// (the top-level eval_export, a string). Every content mode keeps it.
func applyLogEvidence(e *logEntry, ev map[string]json.RawMessage) {
	for name, raw := range ev {
		switch name {
		case logEvidenceIdentity:
			if e.Agent == nil {
				e.Agent = &logAgent{}
			}
			e.Agent.Identity = raw
		case logEvidenceEvalExport:
			var v string
			if json.Unmarshal(raw, &v) == nil {
				e.EvalExport = v
			}
		default:
			if e.Evidence == nil {
				e.Evidence = make(map[string]json.RawMessage, len(ev))
			}
			e.Evidence[name] = raw
		}
	}
}

func logAgentOf(a *models.AgentContext) *logAgent {
	la := logAgent{
		Framework:       a.Framework,
		AgentID:         a.AgentID,
		AgentVersion:    a.AgentVersion,
		RunID:           a.RunID,
		ParentRunID:     a.ParentRunID,
		RootRunID:       a.RootRunID,
		TaskID:          a.TaskID,
		TraceID:         a.TraceID,
		Workflow:        a.Workflow,
		Step:            string(a.Step),
		StepSource:      a.StepSource,
		Turn:            a.Turn,
		Env:             a.Env,
		BudgetScope:     a.BudgetScope,
		AttemptID:       a.AttemptID,
		IdentitySource:  a.IdentitySource,
		AliasOverridden: a.AliasOverridden,
	}
	if la.Turn == nil && len(la.AliasOverridden) == 0 {
		empty := la
		empty.AliasOverridden = nil
		if reflect.DeepEqual(empty, logAgent{}) {
			return nil
		}
	}
	return &la
}

func logRoutingOf(ev *models.RoutingEvidence, auto bool) *logRouting {
	lr := logRouting{
		PolicyVersion:     ev.PolicyVersion,
		PolicyVariant:     ev.PolicyVariant,
		CatalogSnapshotID: ev.CatalogSnapshotID,
		Auto:              auto,
		AutoStep:          string(ev.AutoStep),
		Affinity:          ev.Affinity,
		Preset:            ev.Preset,
		PresetSource:      ev.PresetSource,
	}
	if lr == (logRouting{}) {
		return nil
	}
	return &lr
}

// setCosts writes b's cost amounts into e when b names the price they came
// from: cost_upstream, cost_markup, cost_markup_bps and cost_landed are then
// all present, 0 included (a managed call at no markup, a BYOK call at zero),
// so Django never reads a priced 0 as missing. An unpriced request
// (cost_source unpriced) has no amounts to report, and one with no cost
// source (refused before dispatch, a cache hit, nothing billable) priced
// nothing: both leave the four out, and Django stores the unpriced one's as
// NULL and the other's as 0.
func setCosts(e *logEntry, b *models.BillingState) {
	if b.CostSource == "" || b.CostSource == models.CostSourceUnpriced {
		return
	}
	upstream := microsToUSD(b.UpstreamMicros)
	markup := microsToUSD(b.MarkupMicros)
	bps := b.MarkupBps
	landed := microsToUSD(b.LandedMicros)
	e.CostUpstream, e.CostMarkup, e.CostMarkupBps, e.CostLanded = &upstream, &markup, &bps, &landed
}

// microsToUSD converts integer micros to USD.
func microsToUSD(micros int64) float64 {
	return float64(micros) / 1e6
}

// withoutKeys returns m without keys, copying it only when it has one of them.
func withoutKeys(m map[string]string, keys []string) map[string]string {
	if len(m) == 0 || len(keys) == 0 {
		return m
	}
	out := make(map[string]string, len(m))
	for k, v := range m {
		out[k] = v
	}
	for _, k := range keys {
		delete(out, k)
	}
	if len(out) == 0 {
		return nil
	}
	return out
}

// buildLogEntryV1 is the v1 part of a log entry, from rec alone.
func buildLogEntryV1(rec TraceRecord) logEntry {
	var grJSON json.RawMessage
	if len(rec.GuardrailResults) > 0 {
		grJSON, _ = json.Marshal(rec.GuardrailResults)
	}
	var reqBody, respBody json.RawMessage
	if len(rec.RequestBodyJSON) > 0 {
		reqBody = rec.RequestBodyJSON
	} else if rec.RequestBody != nil {
		reqBody, _ = json.Marshal(rec.RequestBody)
	}
	if len(rec.ResponseBodyJSON) > 0 {
		respBody = rec.ResponseBodyJSON
	} else if rec.ResponseBody != nil {
		respBody, _ = json.Marshal(rec.ResponseBody)
	}
	var reqHeaders json.RawMessage
	if len(rec.RequestHeaders) > 0 {
		reqHeaders, _ = json.Marshal(rec.RequestHeaders)
	}
	// error_code never carries a provider's own code as it is: Django reads a
	// budget code there as the gateway's refusal (log_ingestion.py
	// _budget_error_code), and the openai and azure adapters pass a
	// provider's error.code through unchanged (parseProviderError), so a
	// provider answering budget_exceeded must not raise budget.exceeded.
	// Those errors set UpstreamStatus, as does every error
	// models.ErrUpstreamProvider makes with a nonzero status, and their code
	// is left out. error_code is not only the gateway's own codes, though: on
	// this release the anthropic, gemini, bedrock and cohere adapters' parsed
	// errors, the speech relay's refusals and a provider that never answered
	// (provider_0) leave UpstreamStatus at 0, so their provider_ codes reach
	// error_code. None of them can equal a budget code.
	errorCode := rec.ErrorCode
	if rec.ErrorFromUpstream {
		errorCode = ""
	}
	// Extract cost from metadata to promote as top-level field.
	// Gateway cache hits incur zero upstream cost and record cost_source="cache_hit".
	var cost float64
	meta := rec.Metadata
	if rec.CacheHit {
		cost = 0
		if meta == nil || meta["cost_source"] == "" {
			copied := make(map[string]string, len(meta)+1)
			for k, v := range meta {
				copied[k] = v
			}
			copied["cost_source"] = "cache_hit"
			meta = copied
		}
	} else if costStr, ok := rec.Metadata["cost"]; ok {
		cost, _ = strconv.ParseFloat(costStr, 64)
	}
	return logEntry{
		RequestID:          rec.RequestID,
		Timestamp:          rec.Timestamp,
		Model:              rec.Model,
		ResolvedModel:      rec.ResolvedModel,
		Provider:           rec.Provider,
		PromptTokens:       rec.PromptTokens,
		CachedPromptTokens: rec.CachedPromptTokens,
		CompletionTokens:   rec.CompletionTokens,
		TotalTokens:        rec.TotalTokens,
		StatusCode:         rec.StatusCode,
		LatencyMs:          rec.LatencyMs,
		IsStream:           rec.IsStream,
		IsError:            rec.StatusCode >= 400 && rec.StatusCode != 499,
		ErrorMessage:       rec.ErrorMessage,
		ErrorCode:          errorCode,
		ErrorCategory:      rec.ErrorCategory,
		ErrorSource:        rec.ErrorSource,
		CacheHit:           rec.CacheHit,
		FallbackUsed:       rec.FallbackUsed,
		GuardrailTriggered: rec.GuardrailTriggered,
		GuardrailResults:   grJSON,
		Cost:               cost,
		AuthKeyID:          rec.AuthKeyID,
		RequestOrigin:      rec.RequestOrigin,
		UserID:             rec.UserID,
		SessionID:          rec.SessionID,
		RoutingStrategy:    rec.Metadata["routing_strategy"],
		Metadata:           meta,
		RequestBody:        reqBody,
		ResponseBody:       respBody,
		RequestHeaders:     reqHeaders,
		SettlesRequest:     rec.SettlesRequest,
		SettlesPending:     rec.SettlesPending,
		CostPending:        rec.CostPending,
	}
}

func splitRecordChunks(records []TraceRecord, maxChunk int) [][]TraceRecord {
	return splitRecordChunksBySize(records, maxChunk, 0)
}

func splitRecordChunksBySize(records []TraceRecord, maxChunk, maxBytes int) [][]TraceRecord {
	if len(records) == 0 {
		return nil
	}
	if maxChunk <= 0 && maxBytes <= 0 {
		return [][]TraceRecord{records}
	}
	var chunks [][]TraceRecord
	start := 0
	chunkBytes := 0
	for i := range records {
		recBytes := 0
		if maxBytes > 0 {
			recBytes = estimateRecordBytes(records[i])
		}
		countExceeded := maxChunk > 0 && (i-start) >= maxChunk
		bytesExceeded := maxBytes > 0 && i > start && (chunkBytes+recBytes) > maxBytes
		if countExceeded || bytesExceeded {
			chunks = append(chunks, records[start:i])
			start = i
			chunkBytes = 0
		}
		chunkBytes += recBytes
	}
	if start < len(records) {
		chunks = append(chunks, records[start:])
	}
	return chunks
}

func splitChunksByBytes(chunks [][]TraceRecord, maxBytes int) [][]TraceRecord {
	if maxBytes <= 0 || len(chunks) == 0 {
		return chunks
	}
	var bounded [][]TraceRecord
	for _, chunk := range chunks {
		totalBytes := 0
		exceeds := false
		for _, rec := range chunk {
			totalBytes += estimateRecordBytes(rec)
			if totalBytes > maxBytes {
				exceeds = true
				break
			}
		}
		if !exceeds {
			bounded = append(bounded, chunk)
			continue
		}
		start, chunkBytes := 0, 0
		for i, rec := range chunk {
			recBytes := estimateRecordBytes(rec)
			if i > start && chunkBytes+recBytes > maxBytes {
				bounded = append(bounded, chunk[start:i])
				start, chunkBytes = i, 0
			}
			chunkBytes += recBytes
		}
		bounded = append(bounded, chunk[start:])
	}
	return bounded
}

// serializeBodies encodes the bodies that records still hold as structs, in
// place, so that estimateRecordBytes sees their real size. The payload reuses
// the bytes. A body the log entry will leave out stays as it is. It stops when
// ctx ends: nothing is sent after that.
func (f *LogFlusher) serializeBodies(ctx context.Context, records []TraceRecord, pace *encodePacer) {
	turn := pace.begin()
	defer turn.end()
	f.mu.Lock()
	skip := make([]bool, len(records))
	for i, rec := range records {
		st := f.states[rec.stateKey()]
		skip[i] = st != nil && !st.opts.IncludeBodies
	}
	f.mu.Unlock()
	for i := range records {
		if ctx.Err() != nil {
			return
		}
		rec := &records[i]
		if skip[i] {
			continue
		}
		if rec.RequestBody != nil && len(rec.RequestBodyJSON) == 0 {
			if raw, err := json.Marshal(rec.RequestBody); err == nil {
				rec.RequestBodyJSON, rec.RequestBody = raw, nil
			}
		}
		if rec.ResponseBody != nil && len(rec.ResponseBodyJSON) == 0 {
			if raw, err := json.Marshal(rec.ResponseBody); err == nil {
				rec.ResponseBodyJSON, rec.ResponseBody = raw, nil
			}
		}
		turn.step()
	}
}

// estimateRecordBytes is a cheap upper-bound guess of a record's encoded
// size, used to keep each webhook POST under the batch byte caps.
func estimateRecordBytes(rec TraceRecord) int {
	size := 512 + len(rec.RequestID) + len(rec.Model) + len(rec.ResolvedModel) +
		len(rec.Provider) + len(rec.ErrorMessage) + len(rec.RequestBodyJSON) +
		len(rec.ResponseBodyJSON)
	for k, vs := range rec.RequestHeaders {
		size += len(k) + 8
		for _, v := range vs {
			size += len(v) + 4
		}
	}
	for k, v := range rec.Metadata {
		size += len(k) + len(v) + 8
	}
	return size
}

// flush sends what is buffered, spreading the encoding over time unless the
// flush before it failed.
func (f *LogFlusher) flush() {
	f.flushPaced(f.newEncodePacer())
}

// Flush sends what is buffered now and not held, and reports whether the webhook
// or the spool has all of that.
func (f *LogFlusher) Flush() bool {
	f.flushPaced(nil)
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.consecutiveFails == 0 && len(f.spill) == 0
}

func (f *LogFlusher) flushPaced(pace *encodePacer) {
	f.sendMu.Lock()
	defer f.sendMu.Unlock()

	// What the spool cannot take now is sent with the others.
	f.spoolSpill()
	records := append(f.takeSpill(), f.take()...)
	events := f.takeEvents()
	if len(records) == 0 && len(events) == 0 {
		return
	}

	// A flush counts as one failure however many of its batches fail, so a
	// short outage does not use up the retries of a flush split into many.
	f.mu.Lock()
	attempt := f.consecutiveFails + 1
	f.mu.Unlock()
	if attempt > 1 {
		// The last flush failed. If this one fails too, its records go back
		// into the buffer: the longer it takes, the less room they find.
		pace = nil
	}
	var failed atomic.Bool
	defer func() {
		f.mu.Lock()
		defer f.mu.Unlock()
		f.consecutiveFails = 0
		if failed.Load() && attempt <= maxFlushRetries {
			f.consecutiveFails = attempt
		}
	}()
	send := func(records []TraceRecord, events []json.RawMessage) {
		if !f.flushBatch(records, events, attempt, pace) {
			failed.Store(true)
		}
	}

	batchSize := f.maxBatchSize
	if batchSize <= 0 {
		batchSize = defaultMaxWebhookBatch
	}
	batchBytes := f.maxBatchBytes
	if batchBytes <= 0 {
		batchBytes = defaultMaxWebhookBatchBytes
	}
	f.serializeBodies(f.sendCtx, records, pace)
	chunks := splitRecordChunksBySize(records, batchSize, batchBytes)
	chunks = splitChunksByBytes(chunks, maxFlushBatchBytes)
	if len(chunks) == 0 {
		// Events only.
		send(nil, events)
		return
	}
	concurrency := f.maxConcurrent
	if concurrency <= 1 || len(chunks) == 1 {
		for i, chunk := range chunks {
			var chunkEvents []json.RawMessage
			if i == 0 {
				chunkEvents = events
			}
			send(chunk, chunkEvents)
		}
		return
	}
	if concurrency > len(chunks) {
		concurrency = len(chunks)
	}
	sem := make(chan struct{}, concurrency)
	var wg sync.WaitGroup
	for i, chunk := range chunks {
		var chunkEvents []json.RawMessage
		if i == 0 {
			chunkEvents = events
		}
		wg.Add(1)
		sem <- struct{}{}
		go func(c []TraceRecord, ev []json.RawMessage) {
			defer wg.Done()
			defer func() { <-sem }()
			send(c, ev)
		}(chunk, chunkEvents)
	}
	wg.Wait()
}

// flushBatch sends one batch of a flush that is the attempt-th in a row to
// fail if it fails, and reports false when the send failed and may be retried.
func (f *LogFlusher) flushBatch(records []TraceRecord, events []json.RawMessage, attempt int, pace *encodePacer) bool {
	body, err := f.encodeLogsPaced(records, events, pace)
	if err != nil {
		slog.Error("log flusher: marshal failed", "error", err, "count", len(records), "events", len(events))
		f.lose(records...)
		f.drop(records)
		f.countLostEvents(len(events))
		return true
	}

	postCtx, cancel := f.batchContext(f.sendCtx, len(records)+len(events))
	defer cancel()
	status, code, err := f.post(postCtx, body)
	if err != nil && f.sendCtx.Err() != nil {
		// Close's deadline passed during the send; Close counts these.
		f.noteSend(records, status, err)
		f.reEnqueue(records)
		f.requeueEvents(events)
		return true
	}
	if retryable(status, err) {
		f.noteSend(records, status, err)
		cause := slog.Any("error", err)
		if err == nil {
			cause = slog.Int("status", status)
		}
		if attempt > maxFlushRetries && !f.closing() {
			if f.spool != nil {
				f.keepForLater(records, events, "webhook unavailable", cause, "consecutive_failures", attempt)
				return false
			}
			slog.Error("log flusher: max retries exceeded, dropping records",
				cause,
				"count", len(records),
				"consecutive_failures", attempt,
			)
			f.lose(records...)
			f.drop(records)
			f.countLostEvents(len(events))
			return false
		}
		slog.Error("log flusher: send failed, re-enqueuing records",
			cause,
			"count", len(records),
			"retry", attempt,
		)
		f.reEnqueue(records)
		f.requeueEvents(events)
		return false
	}
	if status >= 400 {
		// Any refusal but that of one malformed record may pass later (a secret
		// being rotated, say): with the spool on the batch is kept. The drain
		// finds the record that a batch is refused for.
		if f.spool != nil && !f.refusedForGood(status, code, len(records)) {
			f.keepForLater(records, events, "webhook refused the batch", "status", status)
			return true
		}
		if entries, err := f.spoolEntries(records); err == nil && f.spool != nil && len(entries) > 0 {
			f.setAside(f.sendCtx, status, entries)
			f.drop(records)
			f.countLostEvents(len(events))
			return true
		}
		// Client error — retrying won't help, drop immediately.
		slog.Error("log flusher: webhook returned client error, dropping records",
			"status", status,
			"count", len(records),
		)
		f.lose(records...)
		f.drop(records)
		f.countLostEvents(len(events))
		return true
	}

	f.noteAccepted(len(records))
	f.forget(records)
	// The webhook takes batches again: deliver any the spool holds.
	f.requestDrain()
	return true
}

// batchContext derives a timeout proportional to batch size while respecting
// any stricter deadline on parent or custom test HTTP clients.
func (f *LogFlusher) batchContext(parent context.Context, count int) (context.Context, context.CancelFunc) {
	d := minBatchTimeout + time.Duration(count)*timeoutPerRecord
	if d > maxBatchTimeout {
		d = maxBatchTimeout
	}
	if f.client != nil && f.client.Timeout > 0 && f.client.Timeout < d {
		// Preserve custom short client timeouts (e.g. unit tests).
		return parent, func() {}
	}
	return context.WithTimeout(parent, d)
}

// Close stops accepting records and makes a last attempt to deliver the
// buffered ones, trying each batch up to finalFlushAttempts times until ctx
// ends. A flush already sending finishes first (or is cut off when ctx ends),
// so no batch is sent twice. It logs how many records were not delivered, and
// how many it did deliver.
func (f *LogFlusher) Close(ctx context.Context) {
	f.mu.Lock()
	if f.closed {
		f.mu.Unlock()
		return
	}
	f.closed = true
	f.mu.Unlock()
	close(f.stop)
	defer f.cancelSends()
	defer context.AfterFunc(ctx, f.cancelSends)()

	f.sendMu.Lock()
	defer f.sendMu.Unlock()

	f.spoolSpill()
	records := append(f.takeSpill(), f.take()...)
	var undelivered int
	var err error
	if len(records) > 0 {
		var left []TraceRecord
		left, err = f.deliverLeft(ctx, records)
		if f.spool != nil && len(left) > 0 {
			before := len(left)
			left, _ = f.spoolRecords(left, nil)
			slog.Info("log flusher: spooled undelivered request logs at shutdown", "count", before-len(left))
		}
		undelivered = len(left)
		f.lose(left...)
	}
	f.spoolSpill()
	if f.hasEvents() {
		// Events with no records left to ride with go on their own.
		if evErr := f.deliverBatch(ctx, nil); err == nil {
			err = evErr
		}
	}
	delivered := len(records) - undelivered

	f.mu.Lock()
	f.lose(f.spill...)
	undelivered += f.lost + len(f.spill) // spilled after the last spool write
	f.spill = nil
	lostEvents := f.lostEvents + len(f.events)
	f.events, f.states = nil, nil
	f.mu.Unlock()
	if lostEvents > 0 {
		slog.Warn("log flusher: events not delivered before shutdown", "events", lostEvents)
	}
	switch {
	case undelivered > 0:
		attrs := []any{"undelivered", undelivered}
		if delivered > 0 {
			attrs = append(attrs, "delivered", delivered)
		}
		level := slog.LevelError
		if err != nil {
			attrs = append(attrs, "error", err)
			if backendGone(err) {
				// Stop order often stops the backend first (compose does).
				level = slog.LevelWarn
			}
		}
		slog.Log(context.Background(), level, "log flusher: request logs not delivered before shutdown", attrs...)
	case len(records) > 0:
		slog.Info("log flusher: delivered buffered request logs before shutdown", "count", len(records))
	}
	// Which copies are done must be on the disk before the process ends.
	flushCtx, cancel := context.WithTimeout(context.Background(), spoolWriteTimeout)
	defer cancel()
	f.journal.Flush(flushCtx)
	slog.Info("log flusher stopped")
}

// deliver sends records in batches of at most maxBuffer, so one failed send
// does not lose the whole backlog: up to twice maxBuffer buffered records, plus
// as many from a flush that gave its batch back. A batch the webhook refuses
// with a client error is not delivered, but the batches after it are still
// sent, as a flush would. Any other failure stops it: the batches after would
// meet it too. It returns how many records it did not deliver, and why.
func (f *LogFlusher) deliver(ctx context.Context, records []TraceRecord) (int, error) {
	left, err := f.deliverLeft(ctx, records)
	return len(left), err
}

// deliverLeft is deliver, returning the records it did not deliver (none
// that the webhook refused for good).
func (f *LogFlusher) deliverLeft(ctx context.Context, records []TraceRecord) ([]TraceRecord, error) {
	var undelivered []TraceRecord
	var lastErr error
	batchSize := f.maxBatchSize
	if batchSize <= 0 || (f.maxBuffer > 0 && f.maxBuffer < batchSize) {
		batchSize = f.maxBuffer
	}
	start := 0
	f.serializeBodies(ctx, records, nil)
	for _, batch := range splitChunksByBytes(splitRecordChunks(records, batchSize), maxFlushBatchBytes) {
		err := f.deliverBatch(ctx, batch)
		if err == nil {
			start += len(batch)
			continue
		}
		var status statusError
		if !errors.As(err, &status) || retryable(status.status, nil) {
			return append(undelivered, records[start:]...), err
		}
		if !f.refusedForGood(status.status, status.code, len(batch)) {
			undelivered = append(undelivered, batch...)
		} else {
			if entries, err := f.spoolEntries(batch); f.spool != nil && err == nil {
				f.setAside(ctx, status.status, entries)
			} else {
				f.lose(batch...)
			}
			f.forget(batch)
		}
		start += len(batch)
		lastErr = err
	}
	return undelivered, lastErr
}

// deliverBatch sends one batch, trying again after a failed send or a server
// error, up to finalFlushAttempts sends in all while ctx lasts.
func (f *LogFlusher) deliverBatch(ctx context.Context, records []TraceRecord) (err error) {
	if err := ctx.Err(); err != nil {
		return err // a send cut off at the deadline left these: don't encode them
	}
	// Waiting events ride with the batch; a batch that is not delivered
	// loses them.
	events := f.takeEvents()
	body, err := f.encodeLogs(records, events)
	if err != nil {
		f.requeueEvents(events) // never sent: the next batch may carry them
		return err
	}
	defer func() {
		if err != nil {
			// Count once after all attempts, not on encode failure: those
			// events were requeued and may still be delivered by Close.
			f.mu.Lock()
			f.lostEvents += len(events)
			f.mu.Unlock()
		}
	}()
	for attempt := 1; ; attempt++ {
		if ctxErr := ctx.Err(); ctxErr != nil {
			if err == nil {
				err = ctxErr
			}
			return err
		}
		postCtx, cancel := f.batchContext(ctx, len(records)+len(events))
		status, code, postErr := f.post(postCtx, body)
		cancel()
		if postErr == nil && status < 400 {
			f.forget(records)
			return nil
		}
		f.noteSend(records, status, postErr)
		err = postErr
		if err == nil {
			err = statusError{status: status, code: code}
		}
		if !retryable(status, postErr) || attempt >= finalFlushAttempts {
			return err
		}
		select {
		case <-time.After(finalFlushRetryWait):
		case <-ctx.Done():
			return err
		}
	}
}

// statusError is the error for a send the webhook answered with this status
// (and, for a 400, its error code).
type statusError struct {
	status int
	code   string
}

func (e statusError) Error() string {
	return fmt.Sprintf("webhook returned status %d", e.status)
}

// invalidLogBatch is the webhook's code for a malformed batch: the one
// refusal a redelivery would meet again, so the only one never spooled.
const invalidLogBatch = "invalid_log_batch"

// permanentRefusal reports whether the webhook refused a batch for good.
func permanentRefusal(status int, code string) bool {
	return status == http.StatusBadRequest && code == invalidLogBatch
}

// refusedForGood reports whether a batch of so many records is not worth
// keeping. A spooled batch with more than one is: the drain sends its parts.
func (f *LogFlusher) refusedForGood(status int, code string, records int) bool {
	return permanentRefusal(status, code) && (f.spool == nil || records <= 1)
}

// noteAccepted notes that the webhook took log records just now.
func (f *LogFlusher) noteAccepted(records int) {
	if records > 0 {
		f.accepted.Store(time.Now().UnixNano())
	}
}

// mayHave reports whether the webhook may have the batch of a send that returned
// status and err: it was there, and did not answer, or failed while it took it.
// A 502 is that too: a proxy gives it when the webhook goes away in the middle.
func mayHave(status int, err error) bool {
	if err != nil {
		return !backendGone(err)
	}
	return status >= 500 && status != http.StatusServiceUnavailable
}

// noteSend notes how a send of records failed.
func (f *LogFlusher) noteSend(records []TraceRecord, status int, err error) {
	if !mayHave(status, err) {
		return
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.unanswered == nil {
		f.unanswered = make(map[string]struct{}, len(records))
	}
	for _, rec := range records {
		f.unanswered[rec.stateKey()] = struct{}{}
	}
}

// mayHaveAny reports whether the webhook may have some of records.
func (f *LogFlusher) mayHaveAny(records []TraceRecord) bool {
	f.mu.Lock()
	defer f.mu.Unlock()
	return slices.ContainsFunc(records, func(rec TraceRecord) bool {
		_, may := f.unanswered[rec.stateKey()]
		return may
	})
}

// retryable reports whether a send that returned status and err may succeed
// if tried again: it failed before the webhook answered, or the webhook had a
// server error. A client error will not change on a retry.
func retryable(status int, err error) bool {
	return err != nil || status >= 500
}

// backendGone reports whether err says there is no backend to send to: it
// refused the connection, or its name no longer resolves, as a stopped compose
// service's does.
func backendGone(err error) bool {
	var dnsErr *net.DNSError
	return refusedConnection(err) || (errors.As(err, &dnsErr) && dnsErr.IsNotFound)
}

// closing reports whether Close has begun. A flush then re-enqueues the
// records it would drop after maxFlushRetries, for Close's last attempt.
func (f *LogFlusher) closing() bool {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.closed
}

// countLost notes that a flush dropped n records for good. Once Close has
// begun, Close reports them as undelivered.
func (f *LogFlusher) countLost(n int) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.closed {
		f.lost += n
	}
}

// countLostEvents notes events dropped for good after Close began, just as
// countLost does for records.
func (f *LogFlusher) countLostEvents(n int) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.closed {
		f.lostEvents += n
	}
}

// take empties the buffer, but for the records that are held, and returns what
// was in it.
func (f *LogFlusher) take() []TraceRecord {
	f.mu.Lock()
	defer f.mu.Unlock()
	records := f.buffer
	f.buffer = nil
	if f.later != nil && f.heldTooLong(f.later) {
		f.later.left = true
		f.later = nil
	}
	if f.later == nil || f.closed {
		return records
	}
	var taken []TraceRecord
	for _, rec := range records {
		if _, held := f.later.ids[rec.stateKey()]; held {
			f.buffer = append(f.buffer, rec)
		} else {
			taken = append(taken, rec)
		}
	}
	return taken
}

// takeEvents empties the event queue and returns what was in it.
func (f *LogFlusher) takeEvents() []json.RawMessage {
	f.mu.Lock()
	defer f.mu.Unlock()
	events := f.events
	f.events = nil
	return events
}

// hasEvents reports whether events are waiting.
func (f *LogFlusher) hasEvents() bool {
	f.mu.Lock()
	defer f.mu.Unlock()
	return len(f.events) > 0
}

// requeueEvents puts events that were not sent back in front of the queue,
// keeping at most maxBuffer.
func (f *LogFlusher) requeueEvents(events []json.RawMessage) {
	if len(events) == 0 {
		return
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	f.events = append(events, f.events...)
	if len(f.events) > f.maxBuffer {
		slog.Warn("log flusher: event queue full, dropping events", "dropped", len(f.events)-f.maxBuffer)
		if f.closed {
			f.lostEvents += len(f.events) - f.maxBuffer
		}
		f.events = f.events[:f.maxBuffer]
	}
}

// forget drops the captured state and the journal's copy of records that left
// the flusher for good.
func (f *LogFlusher) forget(records []TraceRecord) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.forgetLocked(records)
}

func (f *LogFlusher) forgetLocked(records []TraceRecord) {
	ids := make([]string, len(records))
	for i, rec := range records {
		key := rec.stateKey()
		delete(f.states, key)
		delete(f.unanswered, key)
		ids[i] = key
	}
	f.journal.Done(ids)
}

// drop counts records as lost for good and forgets their state.
func (f *LogFlusher) drop(records []TraceRecord) {
	f.countLost(len(records))
	f.forget(records)
}

// Webhook signing headers: the unix time of the send and the hex
// HMAC-SHA256 of "<timestamp>.<body>" under the webhook secret. The control
// plane accepts a signed send only inside a short window; every send,
// a spooled batch's replay included, is signed when it is made.
const (
	webhookTimestampHeader = "X-Webhook-Timestamp"
	webhookSignatureHeader = "X-Webhook-Signature"
)

// webhookSignature signs one send of body at ts.
func webhookSignature(secret, ts string, body []byte) string {
	m := hmac.New(sha256.New, []byte(secret))
	m.Write([]byte(ts))
	m.Write([]byte("."))
	m.Write(body)
	return hex.EncodeToString(m.Sum(nil))
}

// post sends one batch to the webhook and returns the response status and,
// for a 400, the refusal's error code.
func (f *LogFlusher) post(ctx context.Context, body []byte) (int, string, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, f.webhookURL, bytes.NewReader(body))
	if err != nil {
		return 0, "", fmt.Errorf("create request: %w", err)
	}
	req.Header.Set("Content-Type", "application/json")
	if f.webhookSecret != "" {
		// The static header stays for a control plane older than the
		// signature; a newer one judges the signature alone.
		req.Header.Set("X-Webhook-Secret", f.webhookSecret)
		ts := strconv.FormatInt(time.Now().Unix(), 10)
		req.Header.Set(webhookTimestampHeader, ts)
		req.Header.Set(webhookSignatureHeader, webhookSignature(f.webhookSecret, ts, body))
	}

	resp, err := f.client.Do(req)
	if err != nil {
		return 0, "", err
	}
	defer resp.Body.Close()
	var code string
	if resp.StatusCode == http.StatusBadRequest {
		var refusal struct {
			Code string `json:"code"`
		}
		if json.NewDecoder(io.LimitReader(resp.Body, 4096)).Decode(&refusal) == nil {
			code = refusal.Code
		}
	}
	return resp.StatusCode, code, nil
}

// reEnqueue puts failed records back into the buffer (up to maxBuffer).
// This prevents data loss when the webhook endpoint is temporarily unavailable.
// Once Close has begun it keeps them all for Close's last attempt: Enqueue
// refuses records by then, so the buffer cannot grow further.
func (f *LogFlusher) reEnqueue(records []TraceRecord) {
	f.mu.Lock()
	defer f.mu.Unlock()

	capacity := f.maxBuffer - len(f.buffer)
	if f.closed {
		capacity = len(records)
	}
	if capacity <= 0 {
		if f.spool != nil {
			f.spill = append(f.spill, records...) // spooled at the next flush
			return
		}
		f.lose(records...)
		slog.Warn("log flusher: buffer full, dropping records",
			"dropped", len(records),
		)
		f.forgetLocked(records)
		return
	}
	if len(records) > capacity {
		if f.spool != nil {
			f.spill = append(f.spill, records[capacity:]...)
		} else {
			f.lose(records[capacity:]...)
			slog.Warn("log flusher: partial re-enqueue, dropping excess",
				"re_enqueued", capacity,
				"dropped", len(records)-capacity,
			)
			f.forgetLocked(records[capacity:])
		}
		records = records[:capacity]
	}
	f.buffer = append(f.buffer, records...)
}

// spoolEntries are records' log entries as the spool keeps them: never the
// request or response bodies or the request headers. The error is that of a
// record that cannot be encoded; its entry is nil.
func (f *LogFlusher) spoolEntries(records []TraceRecord) ([]json.RawMessage, error) {
	f.mu.Lock()
	states := make([]*requestState, len(records))
	for i, rec := range records {
		states[i] = f.states[rec.stateKey()]
	}
	f.mu.Unlock()
	out := make([]json.RawMessage, len(records))
	var failed error
	for i, rec := range records {
		raw, err := spoolEntry(rec, states[i])
		if err != nil {
			failed = err
			continue
		}
		out[i] = raw
	}
	return out, failed
}

func spoolEntry(rec TraceRecord, st *requestState) (json.RawMessage, error) {
	rec.RequestBody, rec.ResponseBody = nil, nil
	rec.RequestBodyJSON, rec.ResponseBodyJSON = nil, nil
	rec.RequestHeaders = nil
	if st != nil {
		return json.Marshal(buildLogEntry(rec, &st.v2, st.usage, st.opts))
	}
	return json.Marshal(buildLogEntryV1(rec))
}

// spoolRecords writes records (and events) to the spool, in as many sealed
// batches as they need. It stops at the first one the spool does not take, and
// returns the records from there on with the reason. The events go with the
// first batch.
func (f *LogFlusher) spoolRecords(records []TraceRecord, events []json.RawMessage) ([]TraceRecord, error) {
	entries, err := f.spoolEntries(records)
	if err != nil {
		// They never can be. The others must not stay behind for them.
		var bad, good []TraceRecord
		for i, rec := range records {
			if entries[i] == nil {
				bad = append(bad, rec)
			} else {
				good = append(good, rec)
			}
		}
		slog.Error("log flusher: request logs that cannot be encoded are dropped", "count", len(bad), "error", err)
		f.lose(bad...)
		f.drop(bad)
		records, entries = good, slices.DeleteFunc(entries, func(e json.RawMessage) bool { return e == nil })
	}
	parts := logspool.Split(entries)
	if len(parts) == 0 && len(events) > 0 {
		parts = [][]json.RawMessage{nil}
	}
	for _, part := range parts {
		if err := f.spoolBatch(part, events, f.mayHaveAny(records[:len(part)])); err != nil {
			f.countLostEvents(len(events))
			return records, err
		}
		events = nil
		f.forget(records[:len(part)])
		records = records[len(part):]
	}
	return nil, nil
}

// keepForLater spools records and events that the webhook did not take now.
func (f *LogFlusher) keepForLater(records []TraceRecord, events []json.RawMessage, why string, attrs ...any) {
	left, err := f.spoolRecords(records, events)
	if err == nil || len(left) < len(records) {
		slog.Warn("log flusher: "+why+", spooled records for later delivery", append(attrs, "count", len(records)-len(left))...)
	}
	f.spillAgain(left, err)
}

// spoolBatch writes one batch; unsure says that the webhook may have some of it.
func (f *LogFlusher) spoolBatch(entries, events []json.RawMessage, unsure bool) error {
	batch, skipped, err := logspool.NewBatch(f.spoolKey, time.Now(), entries, events)
	if err != nil {
		return err
	}
	batch.Unsure = unsure
	ctx, cancel := context.WithTimeout(context.Background(), spoolWriteTimeout)
	defer cancel()
	evicted, err := f.spool.Put(ctx, batch)
	if evicted.Batches > 0 {
		slog.Warn("log flusher: spool full, oldest batches dropped (their spend is kept for the budget seed)",
			"dropped_batches", evicted.Batches, "dropped_records", evicted.Records)
		f.countDropped(logspool.ReasonSize, int64(evicted.Batches))
		f.droppedRecords.Add(int64(evicted.Records))
		f.addLost(evicted.Orgs, evicted.Unread)
	}
	if err != nil {
		slog.Error("log flusher: spool write failed", "error", err, "count", len(entries))
		return err
	}
	if skipped > 0 {
		slog.Warn("log flusher: entries without a request id are not spooled", "count", skipped)
		f.countLost(skipped)
		f.countDropped(reasonNoRequestID, int64(skipped))
		f.droppedRecords.Add(int64(skipped)) // and no budget's: none counts a log without an id
	}
	f.spoolMu.Lock()
	f.spooled++
	f.spoolMu.Unlock()
	return nil
}

// spoolSpill spools the records the buffer could not take.
func (f *LogFlusher) spoolSpill() {
	f.mu.Lock()
	spill := f.spill
	f.spill = nil
	f.mu.Unlock()
	if len(spill) > 0 {
		left, err := f.spoolRecords(spill, nil)
		f.spillAgain(left, err)
	}
}

// takeSpill empties the spill. Between two flushes it has only records that the
// spool did not take: the webhook may.
func (f *LogFlusher) takeSpill() []TraceRecord {
	f.mu.Lock()
	defer f.mu.Unlock()
	spill := f.spill
	f.spill = nil
	return spill
}

// spillAgain keeps records that the spool did not take for the next flush, as
// many as there is room for. Those it can never take are dropped.
func (f *LogFlusher) spillAgain(records []TraceRecord, err error) {
	if len(records) == 0 {
		return
	}
	f.mu.Lock()
	kept := 0
	if !errors.Is(err, logspool.ErrTooLarge) {
		kept = max(0, min(len(records), 2*f.maxBuffer-len(f.spill)))
		f.spill = append(f.spill, records[:kept]...)
	}
	f.mu.Unlock()
	if lost := records[kept:]; len(lost) > 0 {
		slog.Error("log flusher: could not spool records, dropping them", "count", len(lost), "error", err)
		f.lose(lost...)
		f.drop(lost)
	}
}

func (f *LogFlusher) countDropped(reason string, n int64) {
	f.spoolMu.Lock()
	defer f.spoolMu.Unlock()
	if f.dropped == nil {
		f.dropped = map[string]int64{}
	}
	f.dropped[reason] += n
}

func (f *LogFlusher) countSpooledDrop(reason string, b *logspool.Batch) {
	f.countDropped(reason, 1)
	if b != nil && b.Verify(f.spoolKey) {
		f.loseEntries(b.Entries)
		return
	}
	// A damaged batch can say anything.
	f.addLost(nil, 1)
	if b != nil {
		f.droppedRecords.Add(int64(len(b.Entries)))
	}
}

// requestDrain asks Run to deliver the spooled batches.
func (f *LogFlusher) requestDrain() {
	if f.spool == nil {
		return
	}
	select {
	case f.drainKick <- struct{}{}:
	default:
	}
}

const (
	// drainBatches is how many spooled batches one drain reads at a time after
	// its first, and drainRounds how often it reads before it yields to the
	// flushes.
	drainBatches = 20
	drainRounds  = 10
	// After drainTurn a drain gives the lease up for drainPause, for a gateway
	// that starts and has to read the recorded spend while nothing is delivered.
	// When it does not get the lease it asks again after drainRetry.
	drainTurn  = 2 * time.Second
	drainPause = 250 * time.Millisecond
	drainRetry = time.Second
	// drainSkips is how many batches, refused in all their parts, one drain
	// passes over before it leaves the webhook alone.
	drainSkips = 3
	// refusalsInARow is how many log entries of a batch the webhook refuses,
	// each on its own and none accepted, until the fault is taken to be the
	// webhook's, a wrong secret for one, and not that of the entries.
	refusalsInARow = 3
	// A batch that the webhook refuses while it takes other logs waits this
	// long for its next send, and twice as long after each further one.
	refusedWait    = 30 * time.Second
	refusedMaxWait = 30 * time.Minute
	// unsureBatches is how many batches SendUnsure reads at a time, and
	// unsureTimeout its limit: calls can be held meanwhile.
	unsureBatches = 4
	unsureTimeout = 10 * time.Second
)

// refusal is a spooled batch that the webhook refused in all its parts that
// are left. Its answer does not say whose fault that is: the control plane gives
// the same one for a wrong secret, which one of its replicas can have and
// another not, as for a log that it cannot store.
type refusal struct {
	at   time.Time // the last one
	wait time.Duration
}

func (r refusal) waits() bool { return time.Since(r.at) < r.wait }

// drain delivers spooled batches, oldest first, under the spool's lease, so
// replicas never deliver the same batch at once. A delivered batch is marked
// and removed by id in one script; a batch whose MAC fails is dropped unsent
// and uncounted; one past its age is dropped and its spend kept. A batch that
// the webhook refuses is sent in parts (sendItems), so that one log entry
// does not hold the others up. A failed send stops the drain until the next
// one.
func (f *LogFlusher) drain(ctx context.Context) {
	if f.spool == nil {
		return
	}
	select {
	case f.delivering <- struct{}{}:
		defer func() { <-f.delivering }()
	default:
		time.AfterFunc(drainRetry, f.requestDrain) // SendUnsure delivers
		return
	}
	dctx, cancel := context.WithTimeout(ctx, 2*time.Minute)
	defer cancel()
	statsCtx, cancelStats := context.WithTimeout(ctx, spoolWriteTimeout)
	stats, err := f.spool.Stats(statsCtx)
	cancelStats()
	if err != nil {
		return // the flushes go on, also when the disk hangs
	}
	f.noteStats(stats)
	if stats.Pending == 0 {
		return
	}
	lease, err := f.spool.Acquire(dctx)
	if err != nil {
		return
	}
	if lease == nil {
		time.AfterFunc(drainRetry, f.requestDrain)
		return
	}
	defer lease.Release(context.Background())
	defer f.refreshStats(dctx)
	started, skipped := time.Now(), map[string]bool{}
	for round := 0; round < drainRounds; round++ {
		n := 1 // while the webhook is away there is no use in reading more
		if round > 0 {
			n = drainBatches + len(skipped)
		}
		for _, r := range f.refusals {
			if r.waits() {
				n++
			}
		}
		batches, err := f.spool.Oldest(dctx, n)
		if err != nil {
			slog.Warn("log flusher: the spool cannot be read", "error", err)
			return
		}
		batches = slices.DeleteFunc(batches, func(st logspool.Stored) bool { return skipped[st.ID] || f.refusals[st.ID].waits() })
		if len(batches) == 0 {
			return
		}
		for _, st := range batches {
			if !lease.Renew(dctx) {
				return
			}
			switch f.drainOne(dctx, lease, st) {
			case drainStop:
				return
			case drainSkip:
				if skipped[st.ID] = true; len(skipped) == drainSkips {
					return
				}
			}
			if time.Since(started) > drainTurn {
				time.AfterFunc(drainPause, f.requestDrain)
				return
			}
		}
	}
}

// SendUnsure delivers, under the caller's lease, the spooled batches that the
// webhook may have although they wait (logspool.Batch.Unsure): the recorded spend
// can have them already, so nobody may add the spend of the waiting logs to it
// before. The control plane keeps one log for each request, so a second send does
// no harm. It reports whether none of them is left. One that the webhook refuses is
// left, unless it takes other logs (drainOne): with a wrong secret, for one, it
// refuses them all and does not say which it has.
func (f *LogFlusher) SendUnsure(ctx context.Context, lease logspool.Lease) bool {
	ctx, cancel := context.WithTimeout(ctx, unsureTimeout)
	defer cancel()
	select {
	case f.delivering <- struct{}{}:
		defer func() { <-f.delivering }()
	case <-ctx.Done():
		return false
	}
	for refused := 0; ; {
		ids, err := f.spool.Unsure(ctx)
		if err != nil {
			return false
		}
		if len(ids) == 0 {
			return true
		}
		for some := range slices.Chunk(ids, unsureBatches) {
			batches, err := f.spool.Read(ctx, some)
			if err != nil || len(batches) == 0 {
				return false
			}
			for _, st := range batches {
				if !lease.Renew(ctx) {
					return false
				}
				switch f.drainOne(ctx, lease, st) {
				case drainStop:
					return false
				case drainSkip:
					if refused++; refused == drainSkips {
						return false
					}
				}
			}
		}
	}
}

// What drain does after a batch.
type drainNext int

const (
	drainOn   drainNext = iota
	drainSkip           // the batch stays; try the others
	drainStop           // no batch would get through now
)

// drainOne handles one spooled batch.
func (f *LogFlusher) drainOne(ctx context.Context, lease logspool.Lease, st logspool.Stored) drainNext {
	onUnless := func(err error) drainNext {
		if err != nil {
			return drainStop
		}
		return drainOn
	}
	switch {
	case st.Corrupt || st.Batch == nil || !st.Batch.Verify(f.spoolKey):
		err := lease.Drop(ctx, st.ID)
		if err == nil {
			f.countSpooledDrop(logspool.ReasonMAC, st.Batch)
			logs := 0
			if st.Batch != nil {
				logs = len(st.Batch.Entries)
			}
			slog.Error("log flusher: a spooled batch failed its integrity check and was dropped; it is damaged, or the key of the spool is another one than before", "logs", logs)
		}
		return onUnless(err)
	case st.Delivered:
		return onUnless(lease.Remove(ctx, st.ID))
	case !st.ExpireAt.IsZero() && time.Now().After(st.ExpireAt):
		err := lease.Evict(ctx, st.ID)
		if err == nil {
			delete(f.refusals, st.ID)
			f.countSpooledDrop(logspool.ReasonAge, st.Batch)
			slog.Warn("log flusher: a spooled batch passed its age bound and was dropped (its spend is kept for the budget seed)")
		}
		return onUnless(err)
	}
	items := make([]spooledItem, 0, len(st.Batch.Entries)+len(st.Batch.Events))
	for _, raw := range st.Batch.Entries {
		items = append(items, spooledItem{raw: raw})
	}
	for _, raw := range st.Batch.Events {
		items = append(items, spooledItem{raw: raw, event: true})
	}
	if err := lease.Sending(ctx, st.ID); err != nil {
		return drainStop
	}
	refused, again := f.refusals[st.ID]
	sent := sentItems{takesOthers: again && f.accepted.Load() > refused.at.UnixNano()}
	f.sendItems(ctx, items, &sent)
	if len(sent.malformed) > 0 {
		entries, events := entriesAndEvents(sent.malformed)
		f.setAside(ctx, sent.status, entries)
		if len(events) > 0 {
			slog.Warn("log flusher: the webhook calls spooled events malformed; they are dropped", "status", sent.status, "events", len(events))
		}
	}
	// What the sends came to is kept, also when they took all the time.
	ctx, cancel := context.WithTimeout(context.WithoutCancel(ctx), spoolWriteTimeout)
	defer cancel()
	// Those that were not sent go first the next time.
	left := append(sent.left, sent.refused...)
	if len(left) == 0 {
		delete(f.refusals, st.ID)
		return onUnless(lease.Delivered(ctx, st.ID))
	}
	entries, events := entriesAndEvents(left)
	st.Batch.Attempts++
	// The webhook does not have what it refuses while it takes others.
	st.Batch.Unsure = sent.unsure || st.Batch.Unsure && (sent.failed || !sent.takesOthers)
	st.Batch.Fill(f.spoolKey, entries, events)
	if err := lease.Update(ctx, st.Batch); err != nil || sent.failed {
		return drainStop
	}
	refused.at = time.Now()
	next := drainSkip
	if sent.takesOthers {
		if refused.wait == 0 {
			slog.Warn("log flusher: the webhook refuses these spooled logs, each on its own, and takes others; they wait and are sent again, less and less often",
				"status", sent.status, "count", len(left))
		}
		refused.wait = min(max(refusedWait, 2*refused.wait), refusedMaxWait)
		next = drainOn
	}
	if f.refusals == nil {
		f.refusals = map[string]refusal{}
	}
	f.refusals[st.ID] = refused
	return next
}

// spooledItem is a log entry or an event of a spooled batch.
type spooledItem struct {
	raw   json.RawMessage
	event bool
}

func entriesAndEvents(items []spooledItem) (entries, events []json.RawMessage) {
	for _, item := range items {
		if item.event {
			events = append(events, item.raw)
		} else {
			entries = append(entries, item.raw)
		}
	}
	return entries, events
}

// sentItems is what became of a spooled batch's items.
type sentItems struct {
	malformed []spooledItem // the webhook calls these so, each on its own: it will never take them
	refused   []spooledItem // it refuses these, each on its own
	status    int           // with this status
	left      []spooledItem // not sent, or not answered
	failed    bool          // a send got no answer, or an error that is not about its items
	unsure    bool          // and the webhook may have it

	// takesOthers is set when the webhook took others of the batch, or other
	// logs after it had last refused the batch.
	takesOthers bool
}

// sendItems sends items in one batch, and the two halves of it when the
// webhook refuses it as malformed or too large.
func (f *LogFlusher) sendItems(ctx context.Context, items []spooledItem, s *sentItems) {
	if s.failed || (len(s.refused) >= refusalsInARow && !s.takesOthers) {
		s.left = append(s.left, items...)
		return
	}
	entries, events := entriesAndEvents(items)
	body, err := (&logspool.Batch{Entries: entries, Events: events}).Body()
	status, code := 0, ""
	if err == nil {
		postCtx, cancel := f.batchContext(ctx, len(items))
		status, code, err = f.post(postCtx, body)
		cancel()
	}
	switch {
	case err == nil && status < 400:
		s.takesOthers = true
		f.noteAccepted(len(entries))
	case err == nil && (status == http.StatusBadRequest || status == http.StatusRequestEntityTooLarge):
		if len(items) == 1 {
			s.status = status
			if permanentRefusal(status, code) {
				s.malformed = append(s.malformed, items[0])
			} else {
				s.refused = append(s.refused, items[0])
			}
			return
		}
		half := len(items) / 2
		f.sendItems(ctx, items[:half], s)
		f.sendItems(ctx, items[half:], s)
	default:
		s.failed = true
		s.unsure = mayHave(status, err)
		s.left = append(s.left, items...)
	}
}

// setAside gives up log entries that the webhook calls malformed, each on its
// own: they are not sent again. A folder spool keeps some for the operator.
func (f *LogFlusher) setAside(ctx context.Context, status int, entries []json.RawMessage) {
	if len(entries) == 0 {
		return
	}
	f.countDropped(logspool.ReasonRefused, 1)
	f.loseEntries(entries)
	attrs := []any{"status", status, "count", len(entries)}
	folder, err := f.spool.KeepRefused(ctx, entries)
	if err != nil {
		attrs = append(attrs, "not_kept", err)
	} else if folder != "" {
		attrs = append(attrs, "kept_in", folder)
	}
	slog.Error("log flusher: the webhook calls these request logs malformed, each on its own; they are not sent again", attrs...)
}

func (f *LogFlusher) refreshStats(ctx context.Context) {
	if stats, err := f.spool.Stats(ctx); err == nil {
		f.noteStats(stats)
	}
}

func (f *LogFlusher) noteStats(stats logspool.Stats) {
	f.spoolMu.Lock()
	f.spoolSeen = stats
	old := stats.Pending > 0 && !stats.Oldest.IsZero() && time.Since(stats.Oldest) > spoolOldestWarn &&
		time.Since(f.oldWarned) > spoolOldestWarn
	if old {
		f.oldWarned = time.Now()
	}
	f.spoolMu.Unlock()
	if old {
		slog.Warn("log flusher: the oldest spooled batch is over an hour old",
			"pending_batches", stats.Pending, "oldest_age_seconds", int64(time.Since(stats.Oldest).Seconds()))
	}
}

// FlusherMetrics exposes Prometheus telemetry for the in-memory request-log
// webhook flusher (dropped records, buffered records, and spill queue depth)
// regardless of whether the Redis spool is enabled.
func (f *LogFlusher) FlusherMetrics() []metrics.Family {
	f.mu.Lock()
	bufLen := len(f.buffer)
	spillLen := len(f.spill)
	f.mu.Unlock()
	return []metrics.Family{
		{
			Name:    "agentcc_log_flusher_dropped_records_total",
			Type:    "counter",
			Help:    "Total request-log records dropped by the webhook flusher due to overflow, marshal errors, 4xx refusals, or retry exhaustion",
			Samples: []metrics.Sample{{Value: float64(f.droppedRecords.Load())}},
		},
		{
			Name:    "agentcc_log_flusher_buffer_records",
			Type:    "gauge",
			Help:    "Current number of request-log records buffered in memory awaiting webhook flush",
			Samples: []metrics.Sample{{Value: float64(bufLen)}},
		},
		{
			Name:    "agentcc_log_flusher_spill_records",
			Type:    "gauge",
			Help:    "Current number of overflow request-log records waiting to be spooled",
			Samples: []metrics.Sample{{Value: float64(spillLen)}},
		},
	}
}

// SpoolMetrics are the spool's gauges and counters (a metrics collector):
// batches waiting, their bytes, the oldest one's age, batches spooled, and
// batches dropped by reason. Read from the last drain, never from Redis at
// scrape time.
func (f *LogFlusher) SpoolMetrics() []metrics.Family {
	f.spoolMu.Lock()
	defer f.spoolMu.Unlock()
	age := 0.0
	if f.spoolSeen.Pending > 0 && !f.spoolSeen.Oldest.IsZero() {
		age = time.Since(f.spoolSeen.Oldest).Seconds()
	}
	dropped := metrics.Family{Name: "agentcc_logspool_dropped_batches_total", Type: "counter",
		Help: "Spooled request-log batches dropped undelivered, by reason"}
	for reason, n := range f.dropped {
		dropped.Samples = append(dropped.Samples, metrics.Sample{Labels: map[string]string{"reason": reason}, Value: float64(n)})
	}
	return []metrics.Family{
		{Name: "agentcc_logspool_pending_batches", Type: "gauge", Help: "Request-log batches waiting in the spool",
			Samples: []metrics.Sample{{Value: float64(f.spoolSeen.Pending)}}},
		{Name: "agentcc_logspool_bytes", Type: "gauge", Help: "Bytes the spooled request-log batches take",
			Samples: []metrics.Sample{{Value: float64(f.spoolSeen.Bytes)}}},
		{Name: "agentcc_logspool_oldest_age_seconds", Type: "gauge", Help: "Age of the oldest spooled request-log batch",
			Samples: []metrics.Sample{{Value: age}}},
		{Name: "agentcc_logspool_spooled_batches_total", Type: "counter", Help: "Request-log batches written to the spool",
			Samples: []metrics.Sample{{Value: float64(f.spooled)}}},
		dropped,
	}
}

// FormatLogsWebhookURL returns the request-log webhook endpoint for base,
// which is either a control plane root or a dedicated logs webhook URL that
// may already end in the webhook path. Surrounding space and trailing
// slashes are ignored, so "http://h/" and "http://h/agentcc/webhook/logs"
// both give "http://h/agentcc/webhook/logs/".
func FormatLogsWebhookURL(base string) string {
	base = strings.TrimRight(strings.TrimSpace(base), "/")
	if strings.HasSuffix(base, logsWebhookPath) {
		return base + "/"
	}
	return base + logsWebhookPath + "/"
}

const logsWebhookPath = "/agentcc/webhook/logs"

// refusedConnection reports whether err indicates a refused TCP connection.
func refusedConnection(err error) bool {
	return errors.Is(err, syscall.ECONNREFUSED) || errors.Is(err, syscall.Errno(10061))
}
