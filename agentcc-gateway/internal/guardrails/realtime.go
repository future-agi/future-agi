package guardrails

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"maps"
	"math"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/guardrails/policy"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// ErrRealtimeUnavailable marks a supported checker whose required dependency
// configuration is unavailable. Unsupported protocols or invalid local rules do
// not use this classification.
var ErrRealtimeUnavailable = errors.New("realtime guardrail unavailable")

// RealtimePolicy is an immutable session snapshot. Blocking checks run synchronously,
// fail closed, and never share a request with another check or with the relay.
//
// A session is bound to one revision of its org's guardrail config. Org checks
// stay on that snapshot, while key policies may be selected from the store when
// a newer config awaits its org checks. It is not rebound mid-session: the
// pre-dial refusals (an unreadable blocking direction, an unavailable checker)
// were decided for this binding, and changing rules under an open vendor
// connection would skip them. Instead, once the org's published revision
// differs from the bound one in what the session binds from (realtimeDigest),
// Current fails and the session refuses every later frame and text unit with
// guardrail_unavailable; the client reconnects to bind the new revision.
// Changes to what the session does not bind from (another key's policies,
// settings the binding does not read) leave it running.
type RealtimePolicy struct {
	rules      [2][]resolvedRule
	metadata   map[string]string
	callerKeys []string // CheckInput.CallerMetadataKeys
	model      string

	// The bound revision, watched by Current: the snapshot the session bound
	// from, the org checks of that snapshot that were unbuilt stand-ins, and
	// the digest of what the session binds from. followStore is set when
	// owner publishes nothing after the bind (a stand-in plugin), so the
	// session compares against the store instead. owner is nil when the
	// session has no org config to follow.
	owner          *GuardrailPlugin
	orgID          string
	keyID          string
	followStore    bool
	boundSnap      *orgSnapshot
	boundUnbuilt   []string
	boundConfig    *tenant.OrgConfig
	boundRules     [32]byte
	boundKeyRules  [32]byte
	followKeyStore bool

	// Current's memo of the last published snapshot it found to bind the same
	// rules (read without the lock), and whether it found a change (which is
	// final). watchMu serialises the comparisons that set them.
	seen    atomic.Pointer[orgSnapshot]
	watchMu sync.Mutex
	changed bool
}

// errRealtimeRevisionChanged ends a session whose bound guardrail revision is
// no longer the org's. It uses the existing unavailable classification: the
// bound checks can no longer decide for the configured policy.
var errRealtimeRevisionChanged = errors.New("guardrail_unavailable")

// Current reports whether the session's bound guardrail revision is still the
// one the org serves. Org checks compare against the published snapshot, while
// a key-policy selection that follows the store compares against the store.
// A config that has not been published yet can still supply key policies, so it
// is checked for those sessions. While the bound snapshot
// is still published, or the published one was already found to bind the
// same rules, it costs one read-locked map lookup of the org's slot and two
// atomic loads. The slot is looked up on every call, not kept from the bind:
// a deleted org's slot is dropped and a recreated org gets a new one, and a
// snapshot is published into one slot only, so a snapshot found in a dropped
// slot never matches the org's current one. After a publish it compares what
// the session binds from (realtimeDigest) once per published snapshot, so a
// change to anything else does not end the session.
//
// An org with no published snapshot (no config, or its first build failed),
// and every session bound by a stand-in plugin (followStore: nothing is
// published into its slots after the bind), is compared against the store's
// config, which those requests build from, under the lock on every call. No
// snapshot is built there, so the build state compared is the bound one: an
// unbuilt check counts as unbuilt until a snapshot is published. A change is
// final for the session.
func (p *RealtimePolicy) Current() error {
	if p == nil || p.owner == nil {
		return nil
	}
	if !p.followStore && !p.followKeyStore {
		if slot := p.owner.slotFor(p.orgID); slot != nil {
			if cur := slot.current.Load(); cur == p.boundSnap || (cur != nil && cur == p.seen.Load()) {
				return nil
			}
		}
	}
	p.watchMu.Lock()
	defer p.watchMu.Unlock()
	if p.changed {
		return errRealtimeRevisionChanged
	}
	var storeConfig *tenant.OrgConfig
	var storeHash [32]byte
	var storeHas bool
	if p.followKeyStore && p.owner.tenantStore != nil {
		storeConfig, storeHash, storeHas = p.owner.tenantStore.GetWithHash(p.orgID)
		keyConfig := currentGuardrailConfig(storeConfig)
		if p.boundSnap != nil {
			keyConfig = mergeMovedKeyPolicies(p.boundSnap.guardrailConfig(), keyConfig, p.keyID)
		}
		if realtimeKeyDigest(&tenant.OrgConfig{Guardrails: keyConfig}, p.keyID) != p.boundKeyRules {
			p.changed = true
			return errRealtimeRevisionChanged
		}
	}
	var published *orgSnapshot
	if !p.followStore {
		published = p.owner.publishedOrgSnapshot(p.orgID)
	}
	var cfg *tenant.OrgConfig
	unbuilt := p.boundUnbuilt
	if published != nil {
		if published == p.boundSnap || published == p.seen.Load() {
			return nil
		}
		cfg, unbuilt = published.config, unbuiltChecks(published)
		if p.followKeyStore && p.owner.tenantStore != nil {
			keyConfig := currentGuardrailConfig(storeConfig)
			keyConfig = mergeMovedKeyPolicies(p.boundSnap.guardrailConfig(), keyConfig, p.keyID)
			cfg = realtimeConfigWithKeyPolicies(cfg, keyConfig)
		}
	} else {
		var hash [32]byte
		var ok bool
		if p.followKeyStore {
			cfg, hash, ok = storeConfig, storeHash, storeHas
		} else {
			cfg, hash, ok = p.owner.tenantStore.GetWithHash(p.orgID)
		}
		if ok == p.boundSnap.hasConfig && hash == p.boundSnap.configHash {
			return nil
		}
	}
	if realtimeDigest(cfg, p.keyID, unbuilt) != p.boundRules {
		p.changed = true
		slog.Warn("realtime session refused: org guardrail config changed since it was bound",
			"org_id", p.orgID,
		)
		return errRealtimeRevisionChanged
	}
	if published != nil {
		p.seen.Store(published)
	}
	return nil
}

// realtimeView is the part of an org's config a realtime session on one key
// binds from (realtimeDigest).
type realtimeView struct {
	Checks    map[string]*tenant.GuardrailCheck `json:"checks"`
	KeyChecks []realtimeKeyCheck                `json:"key_checks"`
	FailOpen  *bool                             `json:"fail_open,omitempty"`
	TimeoutMs int                               `json:"timeout_ms"`
	Unbuilt   []string                          `json:"unbuilt,omitempty"`
}

type realtimeKeyCheck struct {
	Policy string                 `json:"policy"`
	Name   string                 `json:"name"`
	Check  *tenant.GuardrailCheck `json:"check"`
}

// realtimeDigest identifies what a realtime session on keyID binds from in
// cfg: every org check entry (enabled ones are bound in both directions, and
// every entry, disabled ones included, is also an override of the static
// rule of that name, see OrgConfig.GuardrailPolicy), the checks of
// the key's Enforce policies that a session binds (bindsRealtime),
// and, if either exists, the org settings binding reads (fail_open,
// timeout_ms). Other keys' policies, Monitor policies, non-blocking
// key-policy checks and the rest of the config are left out, so changing
// them does not end the session. Key-policy checks are included whatever
// their stage, since the stage is known only from a built checker; a change
// to one the session skipped as unreadable still ends it.
//
// unbuilt names the org checks whose build failed in the snapshot the
// digest stands for (unbuiltChecks). Binding skips such a check when the
// org's fail_open admits it or it does not block, so a later snapshot that
// builds it binds one more rule from the same config: the build state is
// part of what a session binds from.
func realtimeDigest(cfg *tenant.OrgConfig, keyID string, unbuilt []string) [32]byte {
	view := realtimeView{Unbuilt: unbuilt}
	if cfg != nil && cfg.Guardrails != nil {
		gc := cfg.Guardrails
		for name, check := range gc.Checks {
			if check == nil {
				continue
			}
			if view.Checks == nil {
				view.Checks = make(map[string]*tenant.GuardrailCheck)
			}
			view.Checks[name] = check
		}
		for _, pol := range sortedKeyPolicies(gc.KeyPoliciesFor(keyID)) {
			if strings.EqualFold(pol.Mode, "monitor") {
				continue
			}
			for _, name := range sortedCheckNames(pol.Checks) {
				check := pol.Checks[name]
				if check == nil || !check.Enabled || !bindsRealtime(parseAction(check.Action)) {
					continue
				}
				view.KeyChecks = append(view.KeyChecks, realtimeKeyCheck{Policy: pol.ID, Name: name, Check: check})
			}
		}
		if len(view.Checks) > 0 || len(view.KeyChecks) > 0 {
			view.FailOpen, view.TimeoutMs = gc.FailOpen, gc.TimeoutMs
		}
	}
	body, err := json.Marshal(view)
	if err != nil {
		// Only the same config object compares equal.
		body = []byte(fmt.Sprintf("unencodable-%p", cfg))
	}
	return sha256.Sum256(body)
}

func realtimeKeyDigest(cfg *tenant.OrgConfig, keyID string) [32]byte {
	if cfg == nil || cfg.Guardrails == nil {
		return realtimeDigest(nil, keyID, nil)
	}
	return realtimeDigest(&tenant.OrgConfig{Guardrails: &tenant.GuardrailConfig{
		KeyPolicies: cfg.Guardrails.KeyPolicies,
	}}, keyID, nil)
}

func currentGuardrailConfig(cfg *tenant.OrgConfig) *tenant.GuardrailConfig {
	if cfg == nil {
		return nil
	}
	return cfg.Guardrails
}

func realtimeConfigWithKeyPolicies(cfg *tenant.OrgConfig, key *tenant.GuardrailConfig) *tenant.OrgConfig {
	if cfg == nil {
		if key == nil {
			return nil
		}
		return &tenant.OrgConfig{Guardrails: &tenant.GuardrailConfig{KeyPolicies: key.KeyPolicies}}
	}
	copy := *cfg
	guardrails := tenant.GuardrailConfig{}
	if cfg.Guardrails != nil {
		guardrails = *cfg.Guardrails
	}
	if key == nil {
		guardrails.KeyPolicies = nil
	} else {
		guardrails.KeyPolicies = key.KeyPolicies
	}
	copy.Guardrails = &guardrails
	return &copy
}

// unbuiltChecks names, sorted, the org checks of snap that are unbuilt
// stand-ins (unbuiltOrgCheck). Only a first snapshot whose build failed has
// any, and such a snapshot is never published.
func unbuiltChecks(snap *orgSnapshot) []string {
	if snap == nil {
		return nil
	}
	var names []string
	for name, g := range snap.checks {
		if _, unbuilt := g.(unbuiltOrgCheck); unbuilt {
			names = append(names, name)
		}
	}
	slices.Sort(names)
	return names
}

// watchRevision records the snapshot the session was bound from and refuses a
// superseded binding ahead of the vendor connection. A published
// snapshot may remain behind the store while its rebuild is pending.
func (p *GuardrailPlugin) watchRevision(bound *RealtimePolicy, rc *models.RequestContext, snap *orgSnapshot) *models.APIError {
	if snap == nil {
		return nil
	}
	bound.owner, bound.orgID, bound.keyID = p, snap.orgID, rc.Metadata["auth_key_id"]
	bound.followStore = p.standIn
	bound.boundSnap, bound.boundUnbuilt = snap, unbuiltChecks(snap)
	if bound.boundConfig == nil {
		bound.boundConfig = snap.config
	}
	bound.boundRules = realtimeDigest(bound.boundConfig, bound.keyID, bound.boundUnbuilt)
	if bound.Current() != nil {
		return realtimeConfigUpdating()
	}
	return nil
}

// realtimeConfigUpdating refuses a realtime session ahead of the dial when the
// request holds a superseded guardrail revision. Nothing has reached the
// vendor, so it is retryable: it is not guardrail_unavailable, which the
// error writer marks x-should-retry: false (a refusal after a completed
// provider call must not replay it), and Retry-After asks for a short wait.
func realtimeConfigUpdating() *models.APIError {
	return &models.APIError{Status: 503, Type: models.ErrTypeGuardrail, Code: "guardrail_config_updating",
		Message: "org guardrail config is being updated; reconnect shortly", RetryAfter: "1"}
}

// RealtimeText names the directions in which a realtime session carries text
// that the gateway can read.
type RealtimeText [2]bool

// RealtimeTextBoth reads text in both directions.
var RealtimeTextBoth = RealtimeText{StagePre: true, StagePost: true}

// BindRealtime uses the same authenticated org/key/request policy precedence as chat
// and resolves configured checks before opening the speech session.
func (p *GuardrailPlugin) BindRealtime(rc *models.RequestContext, readableArgs ...RealtimeText) (*RealtimePolicy, *models.APIError) {
	readable := RealtimeTextBoth
	if len(readableArgs) > 0 {
		readable = readableArgs[0]
	}
	merged, requested, err := p.resolvePolicy(rc)
	if err != nil {
		return nil, err
	}
	bound := &RealtimePolicy{metadata: maps.Clone(rc.Metadata), callerKeys: slices.Clone(rc.CustomMetadataKeys), model: rc.Model}
	snap := p.orgSnapshotFor(rc, rc.Metadata["org_id"])
	var keyConfig *tenant.GuardrailConfig
	var keyStoreBehind bool
	if snap != nil {
		keyConfig, keyStoreBehind = p.keyPolicyConfigState(rc, rc.Metadata["org_id"], snap)
		bound.boundConfig = realtimeConfigWithKeyPolicies(snap.config, keyConfig)
		bound.followKeyStore = snap.incomplete || keyStoreBehind
	}
	bound.boundKeyRules = realtimeKeyDigest(&tenant.OrgConfig{Guardrails: keyConfig}, rc.Metadata["auth_key_id"])
	if err := p.watchRevision(bound, rc, snap); err != nil {
		return nil, err
	}
	if requested == policy.RequestPolicyDisabled {
		// A request override never turns off the key's own policies, as on chat.
		if err := p.bindRealtimeKeyPolicies(bound, rc, readable, snap, keyConfig); err != nil {
			return nil, err
		}
		return bound, validateRealtimeRules(bound)
	}
	add := func(stage Stage, rule resolvedRule) {
		if merged != nil {
			if ov, ok := merged.Overrides[rule.guardrail.Name()]; ok {
				if ov.Disabled {
					return
				}
				if ov.Action != "" {
					rule.action = parseAction(ov.Action)
				}
				if ov.Threshold != nil {
					rule.threshold = *ov.Threshold
				}
			}
		}
		switch requested {
		case policy.RequestPolicyLogOnly:
			rule.action = ActionLog
		case policy.RequestPolicyStrict:
			rule.action, rule.threshold = ActionBlock, 0
		}
		if rule.mode == "async" && rule.action == ActionRedact {
			rule.action = ActionLog // it only records, as on chat
		}
		rule.mode = "sync"
		bound.rules[stage] = append(bound.rules[stage], rule)
	}
	if p.engine != nil {
		for _, rule := range p.engine.unresolved {
			action := parseAction(rule.Action)
			if merged != nil {
				ov := merged.Overrides[rule.Name]
				if ov.Disabled {
					continue
				}
				if ov.Action != "" {
					action = parseAction(ov.Action)
				}
			}
			if requested == policy.RequestPolicyLogOnly {
				action = ActionLog
			}
			if requested == policy.RequestPolicyStrict {
				action = ActionBlock
			}
			if bindsRealtime(action) && (action == ActionBlock || rule.Mode != "async") {
				return nil, realtimeUnsupported("configured guardrail implementation or stage is unavailable")
			}
		}
		for _, rule := range p.engine.preGuardrails {
			add(StagePre, rule)
		}
		for _, rule := range p.engine.postGuardrails {
			add(StagePost, rule)
		}
	}
	if p.tenantStore != nil {
		// Settings and checks come from one snapshot.
		var org *tenant.OrgConfig
		if snap != nil {
			org = snap.orgConfig()
		}
		if org != nil && org.Guardrails != nil {
			for name, check := range org.Guardrails.Checks {
				if check == nil || !check.Enabled || (p.engine != nil && p.engine.HasRule(name)) {
					continue
				}
				if merged != nil && merged.Overrides[name].Disabled {
					continue
				}
				action := parseAction(check.Action)
				if merged != nil && merged.Overrides[name].Action != "" {
					action = parseAction(merged.Overrides[name].Action)
				}
				if requested == policy.RequestPolicyLogOnly {
					action = ActionLog
				}
				if requested == policy.RequestPolicyStrict {
					action = ActionBlock
				}
				g := snap.checks[name]
				orgFailOpen := p.engine != nil && p.engine.FailOpen()
				if org.Guardrails.FailOpen != nil {
					orgFailOpen = *org.Guardrails.FailOpen
				}
				if _, unbuilt := g.(unbuiltOrgCheck); unbuilt && (!bindsRealtime(action) || orgFailOpen && !needsRewrite(g, action)) {
					// A check whose first build failed: as on chat, the org's
					// fail_open admits it, unless it would redact, and a check
					// that only logs or warns is not bound either. A blocking one
					// is bound and refused before the dial by its RealtimeReady.
					continue
				}
				if g == nil || (g.Stage() != StagePre && g.Stage() != StagePost) {
					if bindsRealtime(action) {
						return nil, realtimeUnsupported("configured guardrail implementation or stage is unavailable")
					}
					continue
				}
				timeout := p.defaultTimeout
				if org.Guardrails.TimeoutMs > 0 {
					timeout = time.Duration(org.Guardrails.TimeoutMs) * time.Millisecond
				}
				add(g.Stage(), resolvedRule{guardrail: g, action: parseAction(check.Action), threshold: check.ConfidenceThreshold, timeout: timeout})
			}
		}
	}
	if err := p.bindRealtimeKeyPolicies(bound, rc, readable, snap, keyConfig); err != nil {
		return nil, err
	}
	if err := validateRealtimeRules(bound); err != nil {
		return nil, err
	}
	return bound, nil
}

// bindsRealtime says whether a session binds a key policy's check with this
// action: a blocking one, and redact, which refuses the session.
func bindsRealtime(action Action) bool { return action == ActionBlock || action == ActionRedact }

// redactsRealtime says whether rule would have to rewrite what the client
// sends for its action. The relay checks text and cannot rewrite it.
func redactsRealtime(rule resolvedRule, stage Stage) bool {
	return stage == StagePre && rule.action == ActionRedact && willMutateInput(rule.guardrail, rule.action)
}

// bindRealtimeKeyPolicies adds the checks (bindsRealtime) of the key's Enforce
// policies that apply to the session's key, after the org checks, in the
// order chat runs them.
func (p *GuardrailPlugin) bindRealtimeKeyPolicies(bound *RealtimePolicy, rc *models.RequestContext, readable RealtimeText, snap *orgSnapshot, keyConfig *tenant.GuardrailConfig) *models.APIError {
	if p.tenantStore == nil {
		return nil
	}
	orgID := rc.Metadata["org_id"]
	var org *tenant.OrgConfig
	if snap != nil {
		org = snap.orgConfig()
	}
	if keyConfig == nil {
		return nil
	}
	timeout := p.defaultTimeout
	if org != nil && org.Guardrails != nil && org.Guardrails.TimeoutMs > 0 {
		timeout = time.Duration(org.Guardrails.TimeoutMs) * time.Millisecond
	}
	for _, pol := range sortedKeyPolicies(keyConfig.KeyPoliciesFor(rc.Metadata["auth_key_id"])) {
		if strings.EqualFold(pol.Mode, "monitor") {
			continue
		}
		for _, name := range sortedCheckNames(pol.Checks) {
			check := pol.Checks[name]
			if check == nil || !check.Enabled {
				continue
			}
			action := parseAction(check.Action)
			if !bindsRealtime(action) {
				continue
			}
			g := p.getKeyPolicyGuardrail(orgID, name, keyPolicyCacheKey(name, pol.ID, check), check)
			if g == nil || (g.Stage() != StagePre && g.Stage() != StagePost) {
				return realtimeUnsupported("configured guardrail implementation or stage is unavailable")
			}
			if !readable[g.Stage()] || action == ActionRedact && !redactsRealtime(resolvedRule{guardrail: g, action: action}, g.Stage()) {
				continue
			}
			bound.rules[g.Stage()] = append(bound.rules[g.Stage()], resolvedRule{
				guardrail: g, mode: "sync", action: action, threshold: check.ConfidenceThreshold, timeout: timeout,
			})
		}
	}
	return nil
}

// validateRealtimeRules refuses a session whose blocking checks could not
// decide: an invalid threshold, or a checker that is not ready. It also refuses
// one with a check that redacts what the client sends (redactsRealtime).
func validateRealtimeRules(bound *RealtimePolicy) *models.APIError {
	for stage, rules := range bound.rules {
		for _, rule := range rules {
			if redactsRealtime(rule, Stage(stage)) {
				return realtimeUnsupported("a guardrail with the action redact applies, and this session cannot rewrite text; use the action block or log for it")
			}
			if rule.action != ActionBlock {
				continue
			}
			if math.IsNaN(rule.threshold) || math.IsInf(rule.threshold, 0) || rule.threshold < 0 || rule.threshold > 1 {
				return realtimeUnsupported("configured guardrail threshold is invalid")
			}
			if ready, ok := rule.guardrail.(interface{ RealtimeReady() error }); ok {
				if err := ready.RealtimeReady(); err != nil {
					if errors.Is(err, ErrRealtimeUnavailable) {
						return &models.APIError{Status: 503, Type: models.ErrTypeGuardrail,
							Code: "guardrail_unavailable", Message: "configured guardrail is unavailable for realtime checks"}
					}
					return realtimeUnsupported("configured guardrail is unavailable for realtime checks")
				}
			}
		}
	}
	return nil
}

func realtimeUnsupported(detail string) *models.APIError {
	return &models.APIError{Status: 403, Type: models.ErrTypeGuardrail, Code: "realtime_guardrail_unsupported", Message: detail}
}

// Has reports whether this direction has configured checks, including warn/log checks.
func (p *RealtimePolicy) Has(stage Stage) bool { return p != nil && len(p.rules[stage]) > 0 }
func (p *RealtimePolicy) Blocking(stage Stage) bool {
	if p != nil {
		for _, rule := range p.rules[stage] {
			if rule.action == ActionBlock {
				return true
			}
		}
	}
	return false
}

// Check inspects a complete text unit before the original frames can be forwarded.
// Rewriting a copy cannot redact the wire payload: a blocking rewrite is refused too.
func (p *RealtimePolicy) Check(ctx context.Context, stage Stage, text string) error {
	return p.CheckModel(ctx, stage, "", text)
}

// CheckModel is Check for a unit whose own request names its model, as Cartesia
// synthesis does in each message after the session was bound. An empty model
// means the session's model.
func (p *RealtimePolicy) CheckModel(ctx context.Context, stage Stage, model, text string) error {
	if p == nil {
		return nil
	}
	if err := p.Current(); err != nil {
		return err
	}
	if model == "" {
		model = p.model
	}
	for _, rule := range p.rules[stage] {
		content, _ := json.Marshal(text)
		// Post-stage text is vendor output: it is the response, and the request
		// keeps only the model, as a chat post check sees the text once. Checks
		// that read only request messages receive it as a request message.
		request := &models.ChatCompletionRequest{Model: model}
		input := &CheckInput{Request: request, Metadata: maps.Clone(p.metadata), CallerMetadataKeys: slices.Clone(p.callerKeys)}
		if _, requestOnly := rule.guardrail.(RequestTextChecker); stage == StagePost && !requestOnly {
			input.Response = &models.ChatCompletionResponse{Model: model, Choices: []models.Choice{{Message: models.Message{Role: "assistant", Content: content}}}}
		} else {
			request.Messages = []models.Message{{Role: "user", Content: content}}
		}
		result, err := runRealtimeCheck(ctx, rule, input)
		if err != nil || shouldTrigger(result, rule.threshold) {
			if rule.action == ActionBlock {
				if err != nil {
					// The connection is already upgraded: preserve the unavailable
					// classification in its terminal reason, not a content verdict.
					return errors.New("guardrail_unavailable")
				}
				return errors.New("realtime_guardrail_blocked")
			}
			slog.Info("realtime guardrail triggered", "guardrail", rule.guardrail.Name(), "action", actionString(rule.action))
		}
	}
	return nil
}

// A timed-out check owns its private input until it exits. Failure is separate
// from the scored result, so even threshold=1 cannot turn a timeout, panic,
// missing result or unapplied wire redaction into a pass.
func runRealtimeCheck(ctx context.Context, rule resolvedRule, input *CheckInput) (*CheckResult, error) {
	ctx, cancel := context.WithTimeout(ctx, rule.timeout)
	defer cancel()
	type outcome struct {
		result *CheckResult
		err    error
	}
	done := make(chan outcome, 1)
	go func() {
		result := outcome{}
		defer func() {
			if recover() != nil {
				result.err = errors.New("guardrail panicked")
			}
			done <- result
		}()
		before, _ := json.Marshal(input)
		result.result = rule.guardrail.Check(ctx, input)
		after, _ := json.Marshal(input)
		if result.result != nil {
			result.err = result.result.Err
			if result.err == nil {
				result.err = result.result.RealtimeErr
			}
			if math.IsNaN(result.result.Score) || math.IsInf(result.result.Score, 0) || result.result.Score < 0 || result.result.Score > 1 {
				result.err = errors.New("guardrail returned an invalid score")
			}
		}
		if result.result == nil || !bytes.Equal(before, after) {
			result.err = errors.New("guardrail did not approve original wire content")
		}
	}()
	select {
	case result := <-done:
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		return result.result, result.err
	case <-ctx.Done():
		return nil, ctx.Err()
	}
}
