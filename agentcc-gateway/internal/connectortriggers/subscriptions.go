package connectortriggers

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"maps"
	"math/big"
	"reflect"
	"slices"
	"sort"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"

	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
)

const MaxStateBytes = 16 << 20

// maxTriggers is how many triggers an organization can have.
const maxTriggers = 100
const triggerStatePurpose = "connector_trigger" // mcp.StatePurposeConnectorTrigger; interface avoids an import cycle.
type Scope struct{ Org, Agent, Actor string }   // Authenticated control-plane scope, never request-body fields.
type Endpoint struct{ Org, Account, ConnectorID, ProviderID, ID, KeyEpoch, Event string }
type Binding struct {
	Endpoint                             Endpoint
	Agent, Owner, Destination, SecretRef string
	Active, Personal                     bool
	App                                  *manifest.App                    `json:"-"`
	Provider                             *manifest.Provider               `json:"-"`
	AdapterAuthorized                    func(manifest.TriggerEvent) bool `json:"-"`
}

// Resolve authorizes the agent/actor and connection, and provisions a dedicated
// subscription key reference/target. Empty event/id is discovery, not provisioning.
type BindingResolver interface {
	Resolve(context.Context, Scope, string, string, string) (Binding, error)
}
type SnapshotStore interface {
	Load(context.Context, string) ([]byte, error)
	CompareSwap(context.Context, string, []byte, []byte) (bool, error)
}
type StateCodec interface {
	Seal(string, []byte, time.Duration) (string, error)
	Open(string, string) ([]byte, error)
}

const defaultReplayTTL = 24 * time.Hour
const minReplayRetentionWindow = 10 * time.Minute

type Service struct {
	Store     SnapshotStore
	Resolver  BindingResolver
	Codec     StateCodec
	Now       func() time.Time
	ReplayTTL time.Duration
}

func (s *Service) replayTTL() time.Duration {
	if s != nil && s.ReplayTTL > 0 {
		return s.ReplayTTL
	}
	return defaultReplayTTL
}

type Subscription struct {
	ID          string         `json:"id"`
	ConnectorID string         `json:"connectorId"`
	Event       string         `json:"event"`
	Filter      map[string]any `json:"filter,omitempty"`
	Enabled     bool           `json:"enabled"`
	CreatedAt   time.Time      `json:"createdAt"`
	LastFiredAt *time.Time     `json:"lastFiredAt,omitempty"`
	LastStatus  string         `json:"lastStatus,omitempty"`
}
type Delivery struct {
	ID     string    `json:"id"`
	At     time.Time `json:"at"`
	Status string    `json:"status"`
	RunID  string    `json:"runId,omitempty"`
	Error  string    `json:"error,omitempty"`
	// ReceivedAt and Attempts are missing when the first attempt delivered the
	// event, and in receipts from before they were kept.
	ReceivedAt time.Time `json:"receivedAt,omitzero"`
	Attempts   int       `json:"attempts,omitempty"`
	// SentAgain is there when somebody had the event sent once more.
	SentAgain *SentAgain `json:"sentAgain,omitempty"`
	// SendAgainUntil is set in a page, never stored: until then somebody can.
	SendAgainUntil time.Time `json:"sendAgainUntil,omitzero"`
}

// DeliveryPage lists what became of the events. What still waits is on the
// first page only, beside the receipts: it has no status of its own, so a
// reader that knows only receipts is not surprised by one.
type DeliveryPage struct {
	Items        []Delivery        `json:"items"`
	NextCursor   string            `json:"nextCursor,omitempty"`
	Waiting      []WaitingDelivery `json:"waiting,omitempty"`
	WaitingCount int               `json:"waitingCount,omitempty"`
	TurnedAway   *TurnedAway       `json:"turnedAway,omitempty"`
}
type EventDescriptor struct {
	Event        string          `json:"event"`
	Description  string          `json:"description"`
	FilterSchema json.RawMessage `json:"filterSchema,omitempty"`
}
type SubscriptionRecord struct {
	DTO     Subscription
	Scope   Scope
	Binding Binding
	Version uint64
}
type Job struct {
	ID, SubscriptionID, Org, Agent, Sealed, Lease string
	Version                                       uint64
	StartedAt, DueAt, Deadline, LeaseUntil        time.Time
	Attempts                                      int
	// LastError is the code of the last failed attempt. Sealed is empty while
	// the body is in the BodyStore; BodyBytes is then its size.
	LastError string `json:",omitempty"`
	BodyBytes int    `json:",omitempty"`
	// Waits says that the job has a place among those that wait. BroughtForward
	// is the time at which it was due before it was sent earlier.
	Waits          bool      `json:",omitempty"`
	BroughtForward time.Time `json:",omitzero"`
	// Again counts how often somebody had it sent once more, SentAgain says who
	// did last.
	Again     int        `json:",omitempty"`
	SentAgain *SentAgain `json:",omitempty"`
}
type State struct {
	Subscriptions map[string]SubscriptionRecord
	Endpoints     map[string]Endpoint
	Replays       map[string]string
	ReplayAt      map[string]time.Time `json:"ReplayAt,omitempty"`
	StickyReplays map[string]bool      `json:"StickyReplays,omitempty"`
	Jobs          map[string]Job
	Receipts      map[string][]Delivery
	PollCursors   map[string]PollCursor `json:"PollCursors,omitempty"`
	TurnedAway    map[string]TurnedAway `json:"TurnedAway,omitempty"`
	// Kept holds failed events that can be sent once more, by their id. Their
	// bodies are in the BodyStore. A gateway that does not know them drops them
	// with its next change, and their bodies expire.
	Kept map[string]Job `json:"Kept,omitempty"`
}

// isReplayKeyActiveEpoch reports whether replay key k belongs to a currently
// active endpoint signing key epoch. Keys without signed timestamp freshness
// (StickyReplays) must never be pruned while their signing key is still active.
func isReplayKeyActiveEpoch(endpoints map[string]Endpoint, k string) bool {
	var parts []string
	if err := json.Unmarshal([]byte(k), &parts); err != nil || len(parts) != 5 {
		return false
	}
	ep, ok := endpoints[parts[2]]
	return ok && ep.Account == parts[1] && ep.KeyEpoch == parts[3]
}

type jobPayload struct {
	Org, SubscriptionID, DeliveryID string
	Envelope                        []byte
}

var unavailable = &Error{503, "trigger_unavailable"}
var notFound = &Error{404, "trigger_not_found"}

// switchedOff is the answer of a connection that is there and is switched off.
// It is notFound for everybody who does not ask for the difference.
var switchedOff = fmt.Errorf("the connection is switched off: %w", notFound)
var unchanged = errors.New("trigger state unchanged")

func (s *Service) now() time.Time {
	if s.Now != nil {
		return s.Now().UTC()
	}
	return time.Now().UTC()
}
func decodeTrigger(raw []byte, out any) error {
	d := json.NewDecoder(bytes.NewReader(raw))
	d.UseNumber()
	if err := d.Decode(out); err != nil {
		return err
	}
	var tail any
	if d.Decode(&tail) != io.EOF {
		return errors.New("trailing JSON")
	}
	return nil
}
func triggerState(raw []byte) (*State, error) {
	state := &State{}
	if raw == nil {
		return &State{Subscriptions: map[string]SubscriptionRecord{}, Endpoints: map[string]Endpoint{}, Replays: map[string]string{}, Jobs: map[string]Job{}, Receipts: map[string][]Delivery{}}, nil
	}
	if len(raw) > MaxStateBytes || decodeTrigger(raw, state) != nil || state.Subscriptions == nil || state.Endpoints == nil || state.Replays == nil || state.Jobs == nil || state.Receipts == nil {
		return nil, unavailable
	}
	return state, nil
}
func (s *Service) Snapshot(ctx context.Context, org string) (*State, error) {
	if s == nil || s.Store == nil || !validID(org) {
		return nil, unavailable
	}
	raw, err := s.Store.Load(ctx, org)
	if err != nil {
		return nil, unavailable
	}
	return triggerState(raw)
}

// Update is the worker's fenced-transition primitive. The callback may repeat;
// it must do no network I/O or external side effects. All state commits together.
func (s *Service) Update(ctx context.Context, org string, apply func(*State) error) error {
	return s.update(ctx, org, MaxStateBytes, unavailable, apply)
}

// update refuses with tooBig a result of more than maxBytes.
func (s *Service) update(ctx context.Context, org string, maxBytes int, tooBig *Error, apply func(*State) error) error {
	if s == nil || s.Store == nil || !validID(org) {
		return unavailable
	}
	for range 128 {
		if ctx.Err() != nil {
			return unavailable
		}
		raw, err := s.Store.Load(ctx, org)
		if err != nil {
			return unavailable
		}
		state, err := triggerState(raw)
		if err != nil {
			return err
		}
		if state.ReplayAt == nil {
			state.ReplayAt = map[string]time.Time{}
		}
		jobsBefore, ephemeralBefore := len(state.Jobs), 0
		for k := range state.Replays {
			if !(state.StickyReplays[k] && isReplayKeyActiveEpoch(state.Endpoints, k)) {
				ephemeralBefore++
			}
		}
		if err = apply(state); errors.Is(err, unchanged) {
			return nil
		} else if err != nil {
			return err
		}
		now := s.now()
		gone := state.boundKept(now)
		cutoff := now.Add(-receiptRetention)
		for id, row := range state.TurnedAway {
			if !row.LastAt.After(cutoff) {
				delete(state.TurnedAway, id)
			}
		}
		for id, rows := range state.Receipts {
			kept := rows[:0]
			for _, row := range rows {
				if row.At.After(cutoff) {
					kept = append(kept, row)
				}
			}
			if len(kept) == 0 {
				delete(state.Receipts, id)
			} else {
				state.Receipts[id] = kept
			}
		}
		// Prune expired replay tombstones past ReplayTTL so orgs are never
		// permanently locked out after 10,000 lifetime keys (DJ-005).
		// Formats without signed timestamp freshness (StickyReplays) are kept
		// until their signing key epoch is retired or the endpoint is deleted.
		if len(state.ReplayAt) > 0 {
			replayCutoff := now.Add(-s.replayTTL())
			for k, recordedAt := range state.ReplayAt {
				if state.StickyReplays[k] && isReplayKeyActiveEpoch(state.Endpoints, k) {
					continue
				}
				if !recordedAt.After(replayCutoff) {
					delete(state.Replays, k)
					delete(state.ReplayAt, k)
					delete(state.StickyReplays, k)
				}
			}
		}
		// Under sustained high volume (>10k keys within ReplayTTL), evict the
		// oldest evictable tombstones past the vendor replay window (10m)
		// before refusing with trigger_queue_full. Active-key StickyReplays are
		// never evicted while their signing key remains active.
		if len(state.Replays) > 10000 && len(state.ReplayAt) > 0 {
			minRetentionCutoff := now.Add(-minReplayRetentionWindow)
			type replayEntry struct {
				key string
				at  time.Time
			}
			evictable := make([]replayEntry, 0)
			for k, recordedAt := range state.ReplayAt {
				if state.StickyReplays[k] && isReplayKeyActiveEpoch(state.Endpoints, k) {
					continue
				}
				if !recordedAt.After(minRetentionCutoff) {
					evictable = append(evictable, replayEntry{key: k, at: recordedAt})
				}
			}
			if len(evictable) > 0 {
				sort.Slice(evictable, func(i, j int) bool {
					if evictable[i].at.Equal(evictable[j].at) {
						return evictable[i].key < evictable[j].key
					}
					return evictable[i].at.Before(evictable[j].at)
				})
				need := len(state.Replays) - 10000
				for i := 0; i < len(evictable) && i < need; i++ {
					delete(state.Replays, evictable[i].key)
					delete(state.ReplayAt, evictable[i].key)
					delete(state.StickyReplays, evictable[i].key)
				}
			}
		}
		ephemeralAfter := 0
		for k := range state.Replays {
			if !(state.StickyReplays[k] && isReplayKeyActiveEpoch(state.Endpoints, k)) {
				ephemeralAfter++
			}
		}
		if (len(state.Jobs) > jobsBefore && state.queued() > maxKeptEvents+firstWaitingEvents) || ephemeralAfter > 10000 || (len(state.Replays) > 10000 && ephemeralAfter > ephemeralBefore) {
			return queueFull
		}
		next, err := json.Marshal(state)
		if err != nil {
			return unavailable
		}
		// Old receipts make room for new work. A little more than needed goes, so
		// that this is not done again for every event.
		for len(next) > maxBytes && state.dropReceipts(now, len(next)-maxBytes+receiptsDropped) {
			if next, err = json.Marshal(state); err != nil {
				return unavailable
			}
		}
		// Then what somebody may send again: it was promised for a day, and these
		// receipts are older.
		for len(next) > maxBytes && len(state.Kept) > 0 {
			gone = append(gone, state.dropKept()...)
			if next, err = json.Marshal(state); err != nil {
				return unavailable
			}
		}
		if len(next) > maxBytes {
			return tooBig
		}
		ok, err := s.Store.CompareSwap(ctx, org, raw, next)
		if err != nil {
			return unavailable
		}
		if ok {
			s.forgetBodies(ctx, org, gone...)
			return nil
		}
	}
	return unavailable
}
func owns(record SubscriptionRecord, scope Scope) bool {
	return record.Scope.Org == scope.Org && record.Scope.Agent == scope.Agent && (!record.Binding.Personal || (scope.Actor != "" && record.Binding.Owner == scope.Actor))
}
func (s *Service) record(ctx context.Context, scope Scope, id string) (SubscriptionRecord, error) {
	state, err := s.Snapshot(ctx, scope.Org)
	if err != nil {
		return SubscriptionRecord{}, err
	}
	record, ok := state.Subscriptions[id]
	if !ok || !owns(record, scope) {
		return SubscriptionRecord{}, notFound
	}
	return record, nil
}
func (s *Service) Get(ctx context.Context, scope Scope, id string) (Subscription, error) {
	r, err := s.record(ctx, scope, id)
	return r.DTO, err
}
func (s *Service) List(ctx context.Context, scope Scope) ([]Subscription, error) {
	state, err := s.Snapshot(ctx, scope.Org)
	if err != nil {
		return nil, err
	}
	out := []Subscription{}
	for _, r := range state.Subscriptions {
		if owns(r, scope) {
			out = append(out, r.DTO)
		}
	}
	sort.Slice(out, func(i, j int) bool {
		if out[i].CreatedAt.Equal(out[j].CreatedAt) {
			return out[i].ID < out[j].ID
		}
		return out[i].CreatedAt.Before(out[j].CreatedAt)
	})
	return out, nil
}
func (s *Service) binding(ctx context.Context, scope Scope, connector, event, id string) (Binding, []manifest.TriggerEvent, error) {
	if s == nil || s.Resolver == nil || !validID(scope.Org) || (!validID(scope.Agent) && (scope.Agent != "" || event != "")) {
		return Binding{}, nil, unavailable
	}
	b, err := s.Resolver.Resolve(ctx, scope, connector, event, id)
	if err != nil {
		if errors.Is(err, switchedOff) {
			return b, nil, switchedOff
		}
		var e *Error
		if errors.As(err, &e) && e.Status == 404 {
			return b, nil, notFound
		}
		return b, nil, unavailable
	}
	if b.Endpoint.Org != scope.Org || b.Agent != scope.Agent || b.Endpoint.ConnectorID != connector || (b.Personal && (scope.Actor == "" || b.Owner != scope.Actor)) {
		return b, nil, notFound
	}
	if !b.Active {
		return b, nil, &Error{409, "connector_not_connected"}
	}
	if event != "" && (b.Endpoint.Event != event || !validID(b.Endpoint.ID) || !validID(b.Endpoint.Account) || !validID(b.Endpoint.ProviderID) || !validID(b.Endpoint.KeyEpoch) || b.SecretRef == "" || !strings.HasPrefix(b.Destination, "https://")) {
		return b, nil, &Error{409, "connector_not_connected"}
	}
	return b, manifest.TriggerEvents(b.App, b.Provider, b.AdapterAuthorized), nil
}
func (s *Service) Events(ctx context.Context, scope Scope, connector string) ([]EventDescriptor, error) {
	_, events, err := s.binding(ctx, scope, connector, "", "")
	if err != nil {
		return nil, err
	}
	out := []EventDescriptor{}
	for _, e := range events {
		out = append(out, EventDescriptor{e.Event, e.Description, e.FilterSchema})
	}
	return out, nil
}
func requestFields(raw []byte, allowed string) (map[string]json.RawMessage, error) {
	bad := &Error{400, "invalid_body"}
	if len(raw) > 16384 {
		return nil, bad
	}
	d := json.NewDecoder(bytes.NewReader(raw))
	opening, err := d.Token()
	if err != nil || opening != json.Delim('{') {
		return nil, bad
	}
	fields := map[string]json.RawMessage{}
	for d.More() {
		token, err := d.Token()
		key, ok := token.(string)
		if err != nil || !ok {
			return nil, bad
		}
		var value json.RawMessage
		if d.Decode(&value) != nil {
			return nil, bad
		}
		known := false
		for _, name := range strings.Split(allowed, "|") {
			known = known || key == name
		}
		if _, duplicate := fields[key]; duplicate || !known || bytes.Equal(bytes.TrimSpace(value), []byte("null")) {
			return nil, bad
		}
		fields[key] = value
	}
	closing, err := d.Token()
	var tail any
	if err != nil || closing != json.Delim('}') || d.Decode(&tail) != io.EOF || len(fields) == 0 {
		return nil, bad
	}
	return fields, nil
}
func triggerNumber(v any) (*big.Rat, bool) {
	n, ok := v.(json.Number)
	if !ok || len(n) > 256 {
		return nil, false
	}
	if i := strings.IndexAny(string(n), "eE"); i >= 0 {
		exponent, err := strconv.Atoi(string(n)[i+1:])
		if err != nil || exponent < -4096 || exponent > 4096 {
			return nil, false
		}
	}
	return new(big.Rat).SetString(string(n))
}
func scalarEqual(a, b any) bool {
	if x, ok := triggerNumber(a); ok {
		y, ok := triggerNumber(b)
		return ok && x.Cmp(y) == 0
	}
	return reflect.DeepEqual(a, b)
}
func subscriptionFilter(raw json.RawMessage, events []manifest.TriggerEvent, event string) (map[string]any, error) {
	var schema json.RawMessage
	found := false
	for _, e := range events {
		if e.Event == event {
			schema, found = e.FilterSchema, true
			break
		}
	}
	if !found {
		return nil, &Error{400, "event_unknown"}
	}
	filter := map[string]any{}
	bad := &Error{400, "filter_invalid"}
	if len(raw) != 0 && (decodeTrigger(raw, &filter) != nil || filter == nil) {
		return nil, bad
	}
	if len(filter) == 0 {
		return filter, nil
	}
	if len(filter) > 16 || len(schema) == 0 {
		return nil, bad
	}
	var rules struct{ Properties map[string]map[string]any }
	if decodeTrigger(schema, &rules) != nil {
		return nil, bad
	}
	for path, value := range filter {
		rule, ok := rules.Properties[path]
		if !ok {
			return nil, bad
		}
		kind := ""
		switch v := value.(type) {
		case nil:
			kind = "null"
		case bool:
			kind = "boolean"
		case string:
			if utf8.RuneCountInString(v) <= 256 {
				kind = "string"
			}
		case json.Number:
			if _, ok := triggerNumber(v); ok {
				kind = "number"
			}
		}
		if kind == "" {
			return nil, bad
		}
		if want, ok := rule["type"]; ok {
			if want == "integer" {
				n, ok := triggerNumber(value)
				if !ok || !n.IsInt() {
					return nil, bad
				}
			} else if want != kind {
				return nil, bad
			}
		}
		if want, ok := rule["const"]; ok && !scalarEqual(value, want) {
			return nil, bad
		}
		if values, ok := rule["enum"].([]any); ok {
			match := false
			for _, v := range values {
				match = match || scalarEqual(value, v)
			}
			if !match {
				return nil, bad
			}
		}
	}
	return filter, nil
}
func (s *Service) Create(ctx context.Context, scope Scope, raw []byte) (Subscription, error) {
	fields, err := requestFields(raw, "connectorId|event|filter")
	if err != nil {
		return Subscription{}, err
	}
	var connector, event string
	if json.Unmarshal(fields["connectorId"], &connector) != nil || json.Unmarshal(fields["event"], &event) != nil || !validID(connector) || !validID(event) || len(event) > 128 {
		return Subscription{}, &Error{400, "invalid_body"}
	}
	if s == nil || s.Codec == nil {
		return Subscription{}, unavailable
	}
	id := rand.Text()
	b, events, err := s.binding(ctx, scope, connector, event, id)
	if err != nil {
		return Subscription{}, err
	}
	filter, err := subscriptionFilter(fields["filter"], events, event)
	if err != nil {
		return Subscription{}, err
	}
	sub := Subscription{ID: id, ConnectorID: connector, Event: event, Filter: filter, Enabled: true, CreatedAt: s.now()}
	err = s.Update(ctx, scope.Org, func(state *State) error {
		count := 0
		for _, r := range state.Subscriptions {
			if r.Scope.Agent == scope.Agent {
				count++
			}
		}
		if len(state.Subscriptions) >= maxTriggers || count >= 20 {
			return &Error{429, "trigger_limit_reached"}
		}
		if old, ok := state.Endpoints[b.Endpoint.ID]; ok && old != b.Endpoint {
			return &Error{409, "binding_changed"}
		}
		state.Endpoints[b.Endpoint.ID] = b.Endpoint
		state.Subscriptions[id] = SubscriptionRecord{DTO: sub, Scope: scope, Binding: b, Version: 1}
		return nil
	})
	if err != nil {
		return Subscription{}, err
	}
	return sub, nil
}
func (s *Service) Patch(ctx context.Context, scope Scope, id string, raw []byte) (Subscription, error) {
	old, err := s.record(ctx, scope, id)
	if err != nil {
		return Subscription{}, err
	}
	fields, err := requestFields(raw, "enabled|filter")
	if err != nil {
		return Subscription{}, err
	}
	next := old
	if value, ok := fields["enabled"]; ok {
		if json.Unmarshal(value, &next.DTO.Enabled) != nil {
			return Subscription{}, &Error{400, "invalid_body"}
		}
	}
	if _, filterChanged := fields["filter"]; filterChanged || next.DTO.Enabled {
		b, events, err := s.binding(ctx, scope, old.DTO.ConnectorID, old.DTO.Event, id)
		if err != nil {
			return Subscription{}, err
		}
		value := fields["filter"]
		if !filterChanged {
			value, _ = json.Marshal(old.DTO.Filter)
			if old.DTO.Filter == nil {
				value = nil
			}
		}
		next.DTO.Filter, err = subscriptionFilter(value, events, old.DTO.Event)
		if err != nil {
			return Subscription{}, err
		}
		next.Binding = b
	}
	next.Version++
	var aside []Job
	err = s.Update(ctx, scope.Org, func(state *State) error {
		aside = nil
		current, ok := state.Subscriptions[id]
		if !ok || !owns(current, scope) {
			return notFound
		}
		if current.Version != old.Version {
			return &Error{409, "trigger_conflict"}
		}
		if current.Binding.Endpoint != next.Binding.Endpoint {
			return &Error{409, "binding_changed"}
		}
		next.DTO.LastFiredAt, next.DTO.LastStatus = current.DTO.LastFiredAt, current.DTO.LastStatus
		state.Subscriptions[id] = next
		// The events that wait matched when they came. They go on after a pause
		// or with another filter, but never over another connection.
		if sameDeliveryBinding(old.Binding, next.Binding) {
			for jobID, job := range state.Jobs {
				if job.SubscriptionID == id && job.Version == old.Version {
					job.Version = next.Version
					state.Jobs[jobID] = job
				}
			}
			for jobID, job := range state.Kept {
				if job.SubscriptionID == id && job.Version == old.Version {
					job.Version = next.Version
					state.Kept[jobID] = job
				}
			}
		}
		if !next.DTO.Enabled {
			aside = state.aside(s.now())
		}
		return nil
	})
	if err != nil {
		return Subscription{}, err
	}
	s.putAside(ctx, scope.Org, aside)
	return next.DTO, nil
}
func (s *Service) Delete(ctx context.Context, scope Scope, id string) error {
	var purged []string
	err := s.Update(ctx, scope.Org, func(state *State) error {
		purged = nil
		r, ok := state.Subscriptions[id]
		if !ok || !owns(r, scope) {
			return notFound
		}
		epID := r.Binding.Endpoint.ID
		delete(state.Subscriptions, id)
		delete(state.Receipts, id)
		delete(state.TurnedAway, id)
		// Purge queued jobs belonging to the deleted subscription so workers
		// cannot execute or resurrect zombie receipts for it (DJ-005).
		for jobID, job := range state.Jobs {
			if job.SubscriptionID == id {
				delete(state.Jobs, jobID)
				purged = append(purged, jobID)
			}
		}
		// Garbage-collect endpoint if no remaining subscription references it.
		if epID != "" {
			referenced := false
			for _, other := range state.Subscriptions {
				if other.Binding.Endpoint.ID == epID {
					referenced = true
					break
				}
			}
			if !referenced {
				delete(state.Endpoints, epID)
			}
		}
		return nil
	})
	if err == nil {
		s.forgetBodies(ctx, scope.Org, purged...)
	}
	return err
}

// OrgRemover is a store that can forget an organization. ids names the jobs and
// the endpoints of the snapshot it is given, whose records go as well. After an
// error the call can be made again.
type OrgRemover interface {
	RemoveOrg(ctx context.Context, org string, ids func(snapshot []byte) (jobs, endpoints []string, err error)) error
}

// RemoveOrg forgets the triggers of an organization that is erased, with the
// events that are not delivered yet, and returns how many those were.
func (s *Service) RemoveOrg(ctx context.Context, org string) (events int, err error) {
	if s == nil || s.Store == nil {
		return 0, nil
	}
	store, ok := s.Store.(OrgRemover)
	if !ok {
		return 0, unavailable
	}
	err = store.RemoveOrg(ctx, org, func(snapshot []byte) (jobs, endpoints []string, err error) {
		state, err := triggerState(snapshot)
		if err != nil {
			return nil, nil, err
		}
		events = len(state.Jobs) + len(state.Kept)
		return slices.AppendSeq(slices.Collect(maps.Keys(state.Jobs)), maps.Keys(state.Kept)), slices.Collect(maps.Keys(state.Endpoints)), nil
	})
	if err != nil {
		return events, fmt.Errorf("the connector triggers: %w", err)
	}
	return events, nil
}
func filterMatches(data any, filter map[string]any) bool {
	for path, want := range filter {
		i := strings.LastIndex(path, "/")
		if i < 0 {
			return false
		}
		parent := data
		if i > 0 {
			parent = pointer(data, path[:i])
		}
		field := strings.ReplaceAll(strings.ReplaceAll(path[i+1:], "~1", "/"), "~0", "~")
		var value any
		exists := false
		switch v := parent.(type) {
		case map[string]any:
			value, exists = v[field]
		case []any:
			index, err := strconv.Atoi(field)
			if err == nil && index >= 0 && index < len(v) && strconv.Itoa(index) == field {
				value, exists = v[index], true
			}
		}
		if !exists || !scalarEqual(value, want) {
			return false
		}
	}
	return true
}
func replayKey(kind string, ep Endpoint, id string) string {
	raw, _ := json.Marshal([]string{kind, ep.Account, ep.ID, ep.KeyEpoch, id})
	return string(raw)
}

// Accept must follow raw-byte signature verification and a fresh active endpoint
// resolution. Payload routing fields are ignored. Tombstones never auto-expire;
// key retirement/drained-job cleanup is an explicit control-plane operation.
func (s *Service) Accept(ctx context.Context, ep Endpoint, event VerifiedEvent) ([]string, bool, error) {
	if s == nil || s.Codec == nil {
		return nil, false, unavailable
	}
	var envelope struct {
		Event, ConnectorID string
		Data               map[string]any
	}
	digest, err := hex.DecodeString(event.Digest)
	if !validID(event.ID) || err != nil || len(digest) != 32 || len(event.Envelope) > MaxBodyBytes || decodeTrigger(event.Envelope, &envelope) != nil || envelope.Data == nil || envelope.Event != ep.Event || envelope.ConnectorID != ep.ConnectorID {
		return nil, false, &Error{400, "event_invalid"}
	}
	var ids, matched []string
	duplicate := false
	err = s.update(ctx, ep.Org, acceptStateBytes, queueFull, func(state *State) error {
		ids, matched, duplicate = nil, nil, false
		if bound, ok := state.Endpoints[ep.ID]; !ok || bound != ep {
			return notFound
		}
		key, bodyKey := replayKey("id", ep, event.ID), replayKey("digest", ep, event.Digest)
		if previous, ok := state.Replays[key]; ok {
			if previous != event.Digest {
				return &Error{409, "event_conflict"}
			}
			duplicate = true
			return unchanged
		}
		if event.DigestReplay {
			if _, ok := state.Replays[bodyKey]; ok {
				state.Replays[key] = event.Digest
				if state.ReplayAt == nil {
					state.ReplayAt = map[string]time.Time{}
				}
				state.ReplayAt[key] = s.now()
				duplicate = true
				return nil
			}
		}
		at, full := s.now(), false
		for id, r := range state.Subscriptions {
			if !r.DTO.Enabled || !r.Binding.Active || r.Binding.Endpoint != ep || !filterMatches(envelope.Data, r.DTO.Filter) {
				continue
			}
			jobID := rand.Text()
			payload, err := json.Marshal(jobPayload{ep.Org, id, jobID, event.Envelope})
			if err != nil {
				return unavailable
			}
			keep := deliveryWindow + deliveryGrace
			sealed, err := s.Codec.Seal(triggerStatePurpose, payload, keep+sealGrace)
			if err != nil {
				return unavailable
			}
			matched = append(matched, id)
			full = full || !state.hasRoom(id, len(sealed))
			ids = append(ids, jobID)
			state.Jobs[jobID] = Job{ID: jobID, SubscriptionID: id, Org: ep.Org, Agent: r.Scope.Agent, Version: r.Version, Sealed: sealed, StartedAt: at, DueAt: at, Deadline: at.Add(keep)}
		}
		// For all its triggers or for none: the sender sends it again or not.
		if full {
			return queueFull
		}
		if state.ReplayAt == nil {
			state.ReplayAt = map[string]time.Time{}
		}
		state.Replays[key] = event.Digest
		state.ReplayAt[key] = at
		if event.StickyReplay || event.DigestReplay {
			if state.StickyReplays == nil {
				state.StickyReplays = map[string]bool{}
			}
			state.StickyReplays[key] = true
		}
		if event.DigestReplay {
			state.Replays[bodyKey] = event.Digest
			state.ReplayAt[bodyKey] = at
			state.StickyReplays[bodyKey] = true
		}
		return nil
	})
	if err != nil {
		if isQueueFull(err) {
			_ = s.Update(ctx, ep.Org, func(state *State) error {
				if !state.turnAway(s.now(), matched) {
					return unchanged
				}
				return nil
			})
		}
		return nil, false, err
	}
	return ids, duplicate, nil
}
func (s *Service) OpenJob(job Job) ([]byte, error) {
	if s == nil || s.Codec == nil {
		return nil, unavailable
	}
	raw, err := s.Codec.Open(triggerStatePurpose, job.Sealed)
	var payload jobPayload
	if err != nil || decodeTrigger(raw, &payload) != nil || payload.Org != job.Org || payload.SubscriptionID != job.SubscriptionID || payload.DeliveryID != job.ID || len(payload.Envelope) > MaxBodyBytes {
		return nil, unavailable
	}
	return payload.Envelope, nil
}
func (s *Service) Complete(ctx context.Context, org, id, lease string, receipt Delivery) error {
	if receipt.Status != "delivered" && receipt.Status != "failed" && receipt.Status != "rejected" {
		return &Error{400, "delivery_invalid"}
	}
	if (receipt.RunID != "" && (!validID(receipt.RunID) || len(receipt.RunID) > 128)) || len(receipt.Error) > 64 || strings.Trim(receipt.Error, "abcdefghijklmnopqrstuvwxyz0123456789_") != "" {
		return &Error{400, "delivery_invalid"}
	}
	// Written first, as in wait: a kept event always has its body.
	sealed := s.bodyAside(ctx, org, id, receipt)
	kept, gone := false, false
	err := s.Update(ctx, org, func(state *State) error {
		job, ok := state.Jobs[id]
		gone = !state.holds(id)
		if !ok || lease == "" || job.Lease != lease || !s.now().Before(job.LeaseUntil) {
			return &Error{409, "lease_lost"}
		}
		state.finish(job, receipt, s.now())
		if kept = sealed != ""; kept {
			state.keep(job, len(sealed))
		}
		if receipt.Status == "delivered" {
			state.bringForward(job.SubscriptionID, s.now())
		}
		return nil
	})
	// Gone: the trigger was deleted during the attempt, and its bodies with it.
	if err == nil && !kept || sealed != "" && gone {
		s.forgetBodies(ctx, org, id)
	}
	return err
}

// finish puts the receipt in the place of the job.
func (state *State) finish(job Job, receipt Delivery, now time.Time) {
	// A receipt is kept for days, so it says no more than there is to say.
	receipt.ID, receipt.At = job.ID, now.Truncate(time.Millisecond)
	if receipt.Status != "delivered" || job.Attempts > 1 {
		receipt.ReceivedAt, receipt.Attempts = job.StartedAt.Truncate(time.Millisecond), job.Attempts
	}
	receipt.SentAgain = job.SentAgain
	delete(state.Jobs, job.ID)
	// Never resurrect zombie receipts for subscriptions that were deleted
	// while a delivery was in flight (DJ-005).
	if r, ok := state.Subscriptions[job.SubscriptionID]; ok {
		state.Receipts[job.SubscriptionID] = append(state.Receipts[job.SubscriptionID], receipt)
		r.DTO.LastFiredAt, r.DTO.LastStatus = &receipt.At, receipt.Status
		state.Subscriptions[job.SubscriptionID] = r
	}
}
func (s *Service) Deliveries(ctx context.Context, scope Scope, id, cursor string, limit int) (DeliveryPage, error) {
	page := DeliveryPage{Items: []Delivery{}}
	bad := &Error{400, "cursor_invalid"}
	if limit == 0 {
		limit = 50
	}
	if limit < 1 || limit > 50 || len(cursor) > 4096 {
		return page, bad
	}
	state, err := s.Snapshot(ctx, scope.Org)
	if err != nil {
		return page, err
	}
	r, ok := state.Subscriptions[id]
	if !ok || !owns(r, scope) {
		return page, notFound
	}
	var position struct {
		Scope        Scope
		Subscription string
		At           time.Time
		ID           string
	}
	if cursor != "" {
		raw, err := base64.RawURLEncoding.DecodeString(cursor)
		if err != nil || decodeTrigger(raw, &position) != nil || position.Scope != scope || position.Subscription != id || position.At.IsZero() || !validID(position.ID) {
			return page, bad
		}
	}
	if cursor == "" {
		page.Waiting, page.WaitingCount = state.waiting(id)
		if row, ok := state.TurnedAway[id]; ok && row.LastAt.After(s.now().Add(-receiptRetention)) {
			page.TurnedAway = &row
		}
	}
	for _, row := range state.Receipts[id] {
		if row.At.After(s.now().Add(-receiptRetention)) && (cursor == "" || row.At.Before(position.At) || (row.At.Equal(position.At) && row.ID < position.ID)) {
			if job, ok := state.Kept[row.ID]; ok && r.DTO.Enabled && s.now().Before(job.keptUntil()) {
				row.SendAgainUntil = job.keptUntil()
			}
			page.Items = append(page.Items, row)
		}
	}
	sort.Slice(page.Items, func(i, j int) bool {
		if page.Items[i].At.Equal(page.Items[j].At) {
			return page.Items[i].ID > page.Items[j].ID
		}
		return page.Items[i].At.After(page.Items[j].At)
	})
	if len(page.Items) > limit {
		page.Items = page.Items[:limit]
		last := page.Items[limit-1]
		position.Scope, position.Subscription, position.At, position.ID = scope, id, last.At, last.ID
		raw, _ := json.Marshal(position)
		page.NextCursor = base64.RawURLEncoding.EncodeToString(raw)
	}
	return page, nil
}

// GetPollCursor loads the durable poll cursor for org and cursorKey.
func (s *Service) GetPollCursor(ctx context.Context, org, cursorKey string) (PollCursor, bool, error) {
	if s == nil || !validID(org) || !validID(cursorKey) {
		return PollCursor{}, false, unavailable
	}
	state, err := s.Snapshot(ctx, org)
	if err != nil {
		return PollCursor{}, false, err
	}
	cur, ok := state.PollCursors[cursorKey]
	return cur, ok, nil
}

// SetPollCursor atomically persists the durable poll cursor for org and cursorKey.
func (s *Service) SetPollCursor(ctx context.Context, org, cursorKey string, cur PollCursor) error {
	if s == nil || !validID(org) || !validID(cursorKey) {
		return unavailable
	}
	if len(cur.Cursor) > 512 || len(cur.LastError) > 128 {
		return &Error{400, "cursor_invalid"}
	}
	return s.Update(ctx, org, func(state *State) error {
		if state.PollCursors == nil {
			state.PollCursors = map[string]PollCursor{}
		}
		if _, exists := state.PollCursors[cursorKey]; !exists && len(state.PollCursors) >= 10000 {
			return &Error{503, "trigger_queue_full"}
		}
		state.PollCursors[cursorKey] = cur
		return nil
	})
}
