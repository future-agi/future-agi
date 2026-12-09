// Package traceavailable announces stored, ended roots for Error Feed investigations.
// Notifications are best effort; a failed enqueue or publish can leave a gap.
package traceavailable

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"os"
	"sort"
	"strings"
	"sync"
	"time"

	"github.com/google/uuid"
	"github.com/twmb/franz-go/pkg/kgo"
)

const Topic = "error-feed.trace-available.v1"
const maxTraces = 100
const maxBytes = 64 << 10

type Root struct {
	OrganizationID string
	WorkspaceID    string
	ProjectID      string
	TraceID        string
	SpanID         string
	EndTime        time.Time
}

type Trace struct {
	TraceID     string    `json:"trace_id"`
	RootSpanID  string    `json:"root_span_id"`
	RootEndTime time.Time `json:"root_end_time"`
}

type Event struct {
	Version        int       `json:"version"`
	EventID        string    `json:"event_id"`
	OrganizationID string    `json:"organization_id"`
	WorkspaceID    *string   `json:"workspace_id"`
	ProjectID      string    `json:"project_id"`
	EventKind      string    `json:"event_kind"`
	Traces         []Trace   `json:"traces"`
	EmittedAt      time.Time `json:"emitted_at"`
}

const (
	simOriginKey   = "fi.simulation.origin"
	simCallIDKey   = "fi.simulator.call_execution_id"
	zeroUUIDString = "00000000-0000-0000-0000-000000000000"
)

// IsSimulatedRow reports whether a converted span row carries a canonical simulation mark
// on either its resource attributes or string span attributes.
func IsSimulatedRow(row map[string]any) bool {
	if res, ok := row["resource_attrs"].(map[string]any); ok {
		if _, marked := res[simOriginKey]; marked {
			return true
		}
	}
	if attrs, ok := row["attrs_string"].(map[string]string); ok {
		if _, marked := attrs[simOriginKey]; marked {
			return true
		}
		if _, marked := attrs[simCallIDKey]; marked {
			return true
		}
	}
	if attrs, ok := row["attrs_string"].(map[string]any); ok {
		if _, marked := attrs[simOriginKey]; marked {
			return true
		}
		if _, marked := attrs[simCallIDKey]; marked {
			return true
		}
	}
	return false
}

// TraceKey identifies a trace within one project. A trace ID is not unique
// across the projects of one payload, so a simulation mark is keyed by both.
type TraceKey struct {
	ProjectID string
	TraceID   string
}

// RowTraceKey returns the (project, trace) key of a converted span row.
func RowTraceKey(row map[string]any) TraceKey {
	projectID, _ := row["project_id"].(string)
	traceID, _ := row["trace_id"].(string)
	return TraceKey{ProjectID: projectID, TraceID: traceID}
}

// SimulatedTraceIDs returns the set of (project, non-zero trace ID) keys in
// rows that carry a canonical simulation mark on any span in the batch. A mark
// in one project never marks the same trace ID in another project.
func SimulatedTraceIDs(rows []map[string]any) map[TraceKey]struct{} {
	var simTraces map[TraceKey]struct{}
	for _, row := range rows {
		if !IsSimulatedRow(row) {
			continue
		}
		key := RowTraceKey(row)
		if key.TraceID == "" || key.TraceID == zeroUUIDString {
			continue
		}
		if simTraces == nil {
			simTraces = make(map[TraceKey]struct{})
		}
		simTraces[key] = struct{}{}
	}
	return simTraces
}

// ExtractRoots uses authenticated project scope and copies only small metadata.
// Simulated roots (including roots whose sibling/child span of the same project
// and trace in the batch is marked simulated) are excluded so Error Feed investigations never inspect them.
// The caller must wait for the corresponding canonical insert before enqueueing.
func ExtractRoots(rows []map[string]any, org, workspace string, projects map[string]struct{}) []Root {
	if _, err := uuid.Parse(org); err != nil {
		return nil
	}
	simTraces := SimulatedTraceIDs(rows)
	roots := make([]Root, 0)
	for _, row := range rows {
		trace, _ := row["trace_id"].(string)
		if _, markedTrace := simTraces[RowTraceKey(row)]; markedTrace || IsSimulatedRow(row) {
			continue
		}
		parent, ok := row["parent_span_id"].(string)
		if !ok || parent != "" {
			continue
		}
		project, _ := row["project_id"].(string)
		if _, allowed := projects[project]; !allowed {
			continue
		}
		span, _ := row["id"].(string)
		ended, _ := row["end_time"].(string)
		end, err := time.ParseInLocation("2006-01-02 15:04:05.999999", ended, time.UTC)
		if err != nil || span == "" || end.Unix() <= 0 {
			continue
		}
		if parsed, err := uuid.Parse(trace); err != nil || parsed == uuid.Nil {
			continue
		}
		roots = append(roots, Root{org, workspace, project, trace, span, end})
	}
	return roots
}

func BuildEvents(roots []Root, now time.Time) ([]Event, error) {
	groups := map[string][]Root{}
	for _, root := range roots {
		for _, id := range []string{root.OrganizationID, root.ProjectID, root.TraceID} {
			parsed, err := uuid.Parse(id)
			if err != nil || parsed == uuid.Nil {
				return nil, errors.New("trace notification has invalid scope or trace ID")
			}
		}
		if root.WorkspaceID != "" {
			if _, err := uuid.Parse(root.WorkspaceID); err != nil {
				return nil, errors.New("invalid workspace")
			}
		}
		if root.SpanID == "" || len(root.SpanID) > 64 || root.EndTime.IsZero() {
			return nil, errors.New("invalid ended root")
		}
		key := root.OrganizationID + "/" + root.WorkspaceID + "/" + root.ProjectID
		groups[key] = append(groups[key], root)
	}
	keys := make([]string, 0, len(groups))
	for key := range groups {
		keys = append(keys, key)
	}
	sort.Strings(keys)
	events := make([]Event, 0)
	for _, key := range keys {
		group := groups[key]
		seen := map[string]bool{}
		var event Event
		for _, root := range group {
			identity := root.TraceID + "/" + root.SpanID
			if seen[identity] {
				continue
			}
			seen[identity] = true
			if len(event.Traces) == 0 {
				event = Event{Version: 1, EventID: uuid.NewString(), OrganizationID: root.OrganizationID,
					ProjectID: root.ProjectID, EventKind: "root_span_written", EmittedAt: now.UTC()}
				if root.WorkspaceID != "" {
					workspace := root.WorkspaceID
					event.WorkspaceID = &workspace
				}
			}
			event.Traces = append(event.Traces, Trace{root.TraceID, root.SpanID, root.EndTime.UTC()})
			raw, err := json.Marshal(event)
			if err != nil || len(raw) > maxBytes {
				return nil, errors.New("trace notification exceeds byte limit")
			}
			if len(event.Traces) == maxTraces {
				events = append(events, event)
				event = Event{}
			}
		}
		if len(event.Traces) > 0 {
			events = append(events, event)
		}
	}
	return events, nil
}

type Publisher struct {
	client *kgo.Client
	topic  string
	queue  chan Event
	done   chan struct{}
	cancel context.CancelFunc
	mu     sync.Mutex
	closed bool
	log    *slog.Logger
}

// FromEnv leaves notifications disabled when no broker is configured.
// Authenticated production transport must be configured before exposing this path beyond a trusted network.
func FromEnv(log *slog.Logger) (*Publisher, error) {
	configured := strings.TrimSpace(os.Getenv("FI_ERROR_FEED_KAFKA_BROKERS"))
	if configured == "" {
		return nil, nil
	}
	brokers := strings.Split(configured, ",")
	for i, b := range brokers {
		brokers[i] = strings.TrimSpace(b)
		if brokers[i] == "" {
			return nil, errors.New("FI_ERROR_FEED_KAFKA_BROKERS required")
		}
	}
	topic := os.Getenv("FI_ERROR_FEED_KAFKA_TOPIC")
	if topic == "" {
		topic = Topic
	}
	client, err := kgo.NewClient(kgo.SeedBrokers(brokers...), kgo.ClientID("fi-error-feed-roots"),
		kgo.RequiredAcks(kgo.AllISRAcks()), kgo.RecordDeliveryTimeout(10*time.Second),
		kgo.MaxBufferedRecords(100), kgo.MaxBufferedBytes(1<<20))
	if err != nil {
		return nil, err
	}
	ctx, cancel := context.WithCancel(context.Background())
	p := &Publisher{client: client, topic: topic, queue: make(chan Event, 64), done: make(chan struct{}), cancel: cancel, log: log}
	go p.run(ctx)
	return p, nil
}

func (p *Publisher) EnqueueRoots(roots []Root) error {
	events, err := BuildEvents(roots, time.Now())
	if err != nil || len(events) == 0 {
		return err
	}
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.closed {
		return errors.New("trace notification publisher closed")
	}
	for _, event := range events {
		select {
		case p.queue <- event:
		default:
			return errors.New("trace notification queue full; remaining roots were not announced")
		}
	}
	return nil
}

func (p *Publisher) run(ctx context.Context) {
	defer close(p.done)
	defer p.client.Close()
	for event := range p.queue {
		batchCtx, cancel := context.WithTimeout(ctx, 10*time.Second)
		raw, _ := json.Marshal(event)
		workspace := ""
		if event.WorkspaceID != nil {
			workspace = *event.WorkspaceID
		}
		key := event.OrganizationID + "/" + workspace + "/" + event.ProjectID
		err := p.client.ProduceSync(batchCtx, &kgo.Record{Topic: p.topic, Key: []byte(key), Value: raw}).FirstErr()
		if err != nil {
			p.log.Warn("error feed notification gap", "event_id", event.EventID, "error", err)
		}
		cancel()
		if ctx.Err() != nil {
			return
		}
	}
}

func (p *Publisher) Shutdown(ctx context.Context) error {
	p.mu.Lock()
	if !p.closed {
		p.closed = true
		close(p.queue)
	}
	p.mu.Unlock()
	select {
	case <-p.done:
		p.cancel()
		return nil
	case <-ctx.Done():
		p.cancel()
		return fmt.Errorf("trace notification drain: %w", ctx.Err())
	}
}
