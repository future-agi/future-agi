package guardrails

import (
	"errors"
	"fmt"
	"hash/fnv"
	"io"
	"log/slog"
	"strings"
	"sync"
	"unicode/utf8"
)

// ErrGuardrailMisconfigured marks a check that can never run as configured: a
// missing credential, id or URL, a configured value the check rejects before
// any call, or, for an external provider that needs a credential, an endpoint
// other than the provider's default that refuses the call as unauthorized
// (401 or 403). It is not an outage: misconfigured_action decides what
// fail_open does with it. A cause known before any call (an unknown provider,
// a missing credential, key, id or url, an unusable endpoint) is decided
// before the check runs instead, by misconfigured_action alone (see
// unusableCheck); this error is what is left for a failure only a call finds.
var ErrGuardrailMisconfigured = errors.New("guardrail misconfigured")

// UnknownProviderCheck is implemented by a check that can be built from a
// config naming a provider the gateway has no implementation for.
// UnknownProvider reports whether this check is such a one. It can never run,
// and misconfigured_action alone decides what happens to it, whatever
// fail_open says: warn (the default) leaves it out of the request and
// reports it; block runs it, where it fails as misconfigured and is refused
// (a check whose action is warn or log still lets the request through, and
// is reported).
type UnknownProviderCheck interface {
	UnknownProvider() bool
}

// hasUnknownProvider reports whether g is a check whose provider is unknown.
func hasUnknownProvider(g Guardrail) bool {
	u, ok := g.(UnknownProviderCheck)
	return ok && u.UnknownProvider()
}

// ConfigurationProblemCheck is implemented by a check that can tell, once it
// is built and without any call, that its own config keeps it from ever
// running: an expression that is empty or does not parse, a webhook url that
// is missing or unusable or a webhook method net/http refuses, an evaluation
// check with no keys or ids, an external check missing a credential or with an
// unusable (or empty) endpoint, and a webhook, evaluation or external check
// whose negative retry count leaves no attempt.
// ConfigurationProblem reports whether this check is such a one. It must be
// true only when Check fails as misconfigured on every request it has
// something to check in (one with no text to send may pass before then).
// misconfigured_action alone decides it, as it decides a check that cannot be
// built: warn leaves it out of the request and reports it, block refuses it.
type ConfigurationProblemCheck interface {
	ConfigurationProblem() bool
}

// hasConfigurationProblem reports whether g is a check whose own config keeps
// it from running (see ConfigurationProblemCheck).
func hasConfigurationProblem(g Guardrail) bool {
	c, ok := g.(ConfigurationProblemCheck)
	return ok && c.ConfigurationProblem()
}

// credentialCheck is implemented by a check that knows, once built, whether
// it lacks a credential its provider needs (an external check calling the
// provider's own service).
type credentialCheck interface {
	MissingCredential() bool
}

// lacksCredential reports whether g is a check missing a credential its
// provider needs.
func lacksCredential(g Guardrail) bool {
	c, ok := g.(credentialCheck)
	return ok && c.MissingCredential()
}

// unusableCheck reports whether g is known, before it runs, never to run as
// configured: a stand-in for a check or rule that cannot be built, or whose
// config, threshold or stage cannot be used, a check whose own config keeps
// it from running, one missing a credential its provider needs, or one whose
// provider is unknown. It is the one test of a configuration known to fail
// before any call: the engine's stage and mode, the org and key-policy paths
// and speech sessions all decide by it, and none starts a check it holds.
// misconfigured_action alone decides such a check, never fail_open: warn
// leaves it out of the request and reports it, block refuses it (at the pre
// stage, before a stream sends anything). A runtime outage is not one of
// these, and fail_open still decides it.
func unusableCheck(g Guardrail) bool {
	switch g.(type) {
	case unbuildableRule, unbuildableOrgCheck, unavailableKeyPolicyCheck, invalidSelectedThreshold:
		return true
	}
	return hasConfigurationProblem(g) || lacksCredential(g) || hasUnknownProvider(g)
}

// errCannotRun is the failure of a check unusableCheck decides without running
// it. It wraps ErrGuardrailMisconfigured and names no configured value.
var errCannotRun = fmt.Errorf("%w: configured guardrail cannot run", ErrGuardrailMisconfigured)

// MisconfiguredMetadataKey counts, on a request, the checks left out of it
// because they can never run (a provider the gateway does not know, a check
// or rule that cannot be built or whose config cannot be used, or one missing
// a credential, key, id or url, see unusableCheck) under misconfigured_action
// warn. The
// server returns it in the x-agentcc-guardrail-misconfigured response header,
// on an error response too, and a speech session in its upgrade response.
// Callers cannot set it: guardrail_ metadata keys are reserved.
const MisconfiguredMetadataKey = "guardrail_misconfigured"

// ExecutionFailure carries an unavailable verdict to the engine's failure policy.
// It must never be interpreted as a scored content decision.
func ExecutionFailure(message string) *CheckResult {
	return &CheckResult{Err: fmt.Errorf("%s", message), Pass: false, Score: 1, Message: message}
}

// ConfigurationFailure is an ExecutionFailure for a check that can never run as
// configured. Its Err wraps ErrGuardrailMisconfigured, so under fail_open it is
// admitted and reported (misconfigured_action warn) or refused (block). message
// must not carry a configured value.
func ConfigurationFailure(message string) *CheckResult {
	return &CheckResult{
		Err:     fmt.Errorf("%w: %s", ErrGuardrailMisconfigured, message),
		Pass:    false,
		Score:   1,
		Message: message,
	}
}

// What fail_open does with a misconfigured check (guardrails
// misconfigured_action). Warn admits it as it admits an outage, and reports
// it; block refuses it. Without fail_open a failed check is never admitted.
// A check whose provider is unknown follows misconfigured_action alone: warn
// leaves it out and reports it, with or without fail_open; block refuses it.
const (
	MisconfiguredWarn  = "warn"
	MisconfiguredBlock = "block"
)

// admitFailure reports whether a failed check is admitted: only under
// fail_open, and a misconfigured one only when action is warn.
func admitFailure(failOpen bool, action string, err error) bool {
	if !failOpen {
		return false
	}
	return action != MisconfiguredBlock || !errors.Is(err, ErrGuardrailMisconfigured)
}

// CounterSink counts events by name and labels. *metrics.Registry satisfies it.
type CounterSink interface {
	CounterInc(name, help string, labels map[string]string)
}

const (
	misconfiguredCounter     = "agentcc_guardrail_misconfigured_total"
	misconfiguredCounterHelp = "Misconfigured guardrail checks admitted (fail_open with misconfigured_action=warn, a monitor policy, or a check whose action does not block; reason=admitted, each time) or skipped under misconfigured_action=warn (a check or rule that cannot be built or is known before any call never to run, such as one missing a credential, key, id or url, reason=skipped; a check whose provider is unknown, reason=unknown_provider; each once per config change)"

	// The counter is labelled with a reason only, never with the check's
	// name, which the organization chooses; the name goes in the log line,
	// capped in length.
	//
	// admittedReason labels a misconfigured check that was run, failed and
	// let the request through.
	admittedReason = "admitted"
	// skippedReason labels a check that cannot be built and is skipped.
	skippedReason = "skipped"
	// unknownProviderReason labels a check left out because its provider is
	// unknown.
	unknownProviderReason = "unknown_provider"
	// unknownProviderLogReason is the reason a log line gives for such a check.
	unknownProviderLogReason = "guardrail misconfigured: unknown provider"
	// maxLoggedNameLen caps the check name a skipped report logs.
	maxLoggedNameLen = 128
	// maxSkippedEntries bounds the skipped-report memory, which holds
	// fixed-size hashes only. Past it the memory is cleared, so a skipped
	// check may be reported once more.
	maxSkippedEntries = 10000
)

// misconfiguredPolicy applies misconfigured_action and reports each
// misconfigured check it admits. The engine and the plugin share one.
type misconfiguredPolicy struct {
	action string
	mu     sync.RWMutex
	sink   CounterSink

	// skipped remembers, per organization, the config revision its skipped
	// checks were reported under and which checks were reported, so each is
	// reported once per config change instead of on every request. Keys are
	// FNV-64a hashes of the organization ID and the check name, so an entry's
	// size does not depend on either; skippedN counts the checks remembered.
	skippedMu sync.Mutex
	skipped   map[uint64]*orgSkips
	skippedN  int
}

// orgSkips is one organization's skipped-report memory: the config revision it
// belongs to and the hashed names of the checks reported under it.
type orgSkips struct {
	revision uint64
	checks   map[uint64]struct{}
}

func newMisconfiguredPolicy(action string) *misconfiguredPolicy {
	if strings.EqualFold(strings.TrimSpace(action), MisconfiguredBlock) {
		return &misconfiguredPolicy{action: MisconfiguredBlock}
	}
	return &misconfiguredPolicy{action: MisconfiguredWarn}
}

func (m *misconfiguredPolicy) setSink(sink CounterSink) {
	if m == nil {
		return
	}
	m.mu.Lock()
	m.sink = sink
	m.mu.Unlock()
}

// admit applies admitFailure. A misconfigured check it admits (warn mode) is
// logged at error level and counted. The log carries the organization, the
// check's name and the sentinel reason only, never the check's message,
// which could name a configured value. A nil policy is warn with no counter.
func (m *misconfiguredPolicy) admit(failOpen bool, orgID, guardrail string, err error) bool {
	action, sink := m.settings()
	admitted := admitFailure(failOpen, action, err)
	if !admitted || !errors.Is(err, ErrGuardrailMisconfigured) {
		return admitted
	}
	reportMisconfigured(sink, orgID, guardrail, action)
	return admitted
}

// reportMonitor reports a misconfigured check on a monitor policy that admit
// refused (block mode). A monitor policy admits it all the same, since it only
// records, so it is logged and counted as warn mode would: block mode must not
// hide it.
func (m *misconfiguredPolicy) reportMonitor(orgID, guardrail string) {
	action, sink := m.settings()
	reportMisconfigured(sink, orgID, guardrail, action)
}

// reportUnrefused reports a misconfigured check (cr) that admit refused
// (block mode, or no fail_open) but whose effective action does not block
// (warn or log), so it lets the request through all the same. It is logged
// and counted as warn mode would: neither setting may hide it. A check admit
// admitted was reported there, and one whose action blocks refuses the
// request, so neither is reported here.
func (m *misconfiguredPolicy) reportUnrefused(orgID, guardrail string, cr *CheckResult, action Action) {
	if cr == nil || cr.FailureAdmitted || action == ActionBlock || !errors.Is(cr.Err, ErrGuardrailMisconfigured) {
		return
	}
	reportedAction, sink := m.settings()
	reportMisconfigured(sink, orgID, guardrail, reportedAction)
}

// reportSkipped reports an enabled check that is not run because it cannot be
// built (an org check, a key policy's check, a static rule or one bound to a
// speech session), under misconfigured_action=warn (block mode refuses such a
// check instead; see orgChecks). It is logged once per organization, check
// name and revision of the organization's config: a request after the first,
// or the other stage of the same request, reports nothing until that config
// changes. The log names the check, capped in length; the counter is labelled
// reason="skipped" only, since the organization chooses the name.
func (m *misconfiguredPolicy) reportSkipped(orgID, guardrail string, revision uint64) {
	m.reportSkippedAs(orgID, guardrail, guardrail, revision)
}

// reportSkippedAs is reportSkipped with the report memory keyed by key rather
// than by the check's name, for a check that can share its name with another
// one of the same organization (a key policy's check, see keyPolicySkipKey).
func (m *misconfiguredPolicy) reportSkippedAs(orgID, guardrail, key string, revision uint64) {
	if m != nil && !m.firstSkip(orgID, key, revision) {
		return
	}
	action, sink := m.settings()
	slog.Error("guardrail_misconfigured",
		"org_id", orgID,
		"guardrail", capName(guardrail),
		"reason", ErrGuardrailMisconfigured.Error(),
		"misconfigured_action", action,
		"skipped", true,
	)
	if sink != nil {
		sink.CounterInc(misconfiguredCounter, misconfiguredCounterHelp, map[string]string{"reason": skippedReason})
	}
}

// skipUnknownProvider reports whether a check whose provider is unknown is left
// out of the request. fail_open plays no part. In warn mode it is left out
// (the request goes on without it) and reported like a skipped check: a
// warning log line with the organization, the check's name capped in length
// and the reason, and a count labelled reason="unknown_provider", once per
// organization, check name and revision of the organization's config. In
// block mode it is not left out: it runs and fails as misconfigured, and block
// mode refuses that failure as it refuses any other misconfigured check. orgID
// is "" and revision 0 for the gateway's own rules, reported once per engine.
func (m *misconfiguredPolicy) skipUnknownProvider(orgID, guardrail string, revision uint64) bool {
	return m.skipUnknownProviderAs(orgID, guardrail, guardrail, revision)
}

// skipUnknownProviderAs is skipUnknownProvider with the report memory keyed by
// key rather than by the check's name (see reportSkippedAs).
func (m *misconfiguredPolicy) skipUnknownProviderAs(orgID, guardrail, key string, revision uint64) bool {
	action, sink := m.settings()
	if action == MisconfiguredBlock {
		return false
	}
	if m != nil && !m.firstSkip(orgID, key, revision) {
		return true
	}
	slog.Warn("guardrail_misconfigured",
		"org_id", orgID,
		"guardrail", capName(guardrail),
		"reason", unknownProviderLogReason,
		"misconfigured_action", action,
		"skipped", true,
	)
	if sink != nil {
		sink.CounterInc(misconfiguredCounter, misconfiguredCounterHelp, map[string]string{"reason": unknownProviderReason})
	}
	return true
}

// firstSkip reports whether the org's check has not been reported yet under
// revision of the org's config, and records it as reported. An org seen with
// a newer revision than the one recorded (any config change: an edit, a check
// disabled and enabled again, a revert to an earlier config, each of which
// gets a new, larger revision) forgets every check reported for it, so each is
// reported again. An older revision than the one recorded comes from a request
// that read the config before a change: it reports nothing and changes
// nothing, so it cannot roll the org's memory back. Once maxSkippedEntries
// checks are remembered, the memory is cleared before the next one is added.
func (m *misconfiguredPolicy) firstSkip(orgID, guardrail string, revision uint64) bool {
	orgKey, checkKey := skipHash(orgID), skipHash(guardrail)
	m.skippedMu.Lock()
	defer m.skippedMu.Unlock()
	org := m.skipped[orgKey]
	if org != nil && revision < org.revision {
		return false
	}
	if org != nil && org.revision == revision {
		if _, ok := org.checks[checkKey]; ok {
			return false
		}
	}
	if m.skipped == nil || m.skippedN >= maxSkippedEntries {
		m.skipped = make(map[uint64]*orgSkips)
		m.skippedN = 0
		org = nil
	}
	if org == nil || org.revision != revision {
		if org != nil {
			m.skippedN -= len(org.checks)
		}
		org = &orgSkips{revision: revision, checks: make(map[uint64]struct{})}
		m.skipped[orgKey] = org
	}
	org.checks[checkKey] = struct{}{}
	m.skippedN++
	return true
}

// skipHash is the FNV-64a hash of s, the key the skipped-report memory keeps
// in place of an organization ID or check name.
func skipHash(s string) uint64 {
	h := fnv.New64a()
	h.Write([]byte(s))
	return h.Sum64()
}

// capName shortens a check name for a log line to maxLoggedNameLen bytes,
// without splitting a UTF-8 sequence.
func capName(name string) string {
	if len(name) <= maxLoggedNameLen {
		return name
	}
	cut := maxLoggedNameLen
	for cut > 0 && !utf8.RuneStart(name[cut]) {
		cut--
	}
	return name[:cut]
}

// blocks reports whether misconfigured_action is block.
func (m *misconfiguredPolicy) blocks() bool {
	action, _ := m.settings()
	return action == MisconfiguredBlock
}

func (m *misconfiguredPolicy) settings() (string, CounterSink) {
	if m == nil {
		return MisconfiguredWarn, nil
	}
	m.mu.RLock()
	defer m.mu.RUnlock()
	return m.action, m.sink
}

// reportMisconfigured logs an admitted misconfigured check at error level and
// counts it. The log carries the organization, the check's name (capped in
// length) and the sentinel reason only, never the check's message, which could
// name a configured value. The counter is labelled reason="admitted" only:
// the organization chooses the name.
func reportMisconfigured(sink CounterSink, orgID, guardrail, action string) {
	slog.Error("guardrail_misconfigured",
		"org_id", orgID,
		"guardrail", capName(guardrail),
		"reason", ErrGuardrailMisconfigured.Error(),
		"misconfigured_action", action,
	)
	if sink != nil {
		sink.CounterInc(misconfiguredCounter, misconfiguredCounterHelp, map[string]string{"reason": admittedReason})
	}
}

// ReadResponseBody rejects an oversized envelope instead of accepting a valid
// prefix followed by truncated data. All HTTP verdict adapters share this limit.
func ReadResponseBody(body io.Reader) ([]byte, error) {
	const limit = 1 << 20
	data, err := io.ReadAll(io.LimitReader(body, limit+1))
	if err != nil {
		return nil, err
	}
	if len(data) > limit {
		return nil, fmt.Errorf("guardrail response exceeds %d bytes", limit)
	}
	return data, nil
}
