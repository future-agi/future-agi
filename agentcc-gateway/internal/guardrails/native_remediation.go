package guardrails

import (
	"context"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// Routes that forward the client's own body (/v1/responses, native Messages and
// GenAI, native legacy completions, embeddings, speech) check a projection of
// it. A remediator that rewrites that projection changes nothing the upstream
// receives. An Enforce redact/mask must never forward the raw text, so the
// gateway rewrites the handler's own request when it can (see
// models.NativeInputRewriter) and refuses the request otherwise.
//
// The projection org and static checks read can omit forwarded text (it has
// no embeddings or speech input and no legacy suffix). On a route with a
// rewriter every org/static remediator that ran is therefore replayed on the
// forwarded text, whether or not the projection run changed anything.

const unwrittenRemediationReason = "this route forwards the request body unchanged, so the remediation cannot apply; refused instead of sending unredacted content"

type nativeRemediation struct {
	name    string
	g       Guardrail
	timeout time.Duration
	rewrote bool // the projection run changed content
	// org is the org check's settings, so a replay that redacts text the
	// projection did not hold is attributed; recorded means it already was.
	org      *tenant.GuardrailCheck
	recorded bool
}

// nativeRemediationLog collects, for one ProcessRequest, the remediations
// still to apply to the natively forwarded request, in the order they ran.
type nativeRemediationLog struct {
	mu      sync.Mutex
	static  []nativeRemediation // static remediators that ran on their working view
	pending []nativeRemediation // remediations to replay on the native request
}

type nativeRemediationKey struct{}

func withNativeRemediationLog(ctx context.Context) (context.Context, *nativeRemediationLog) {
	log := &nativeRemediationLog{}
	return context.WithValue(ctx, nativeRemediationKey{}, log), log
}

func nativeRemediationLogFrom(ctx context.Context) *nativeRemediationLog {
	log, _ := ctx.Value(nativeRemediationKey{}).(*nativeRemediationLog)
	return log
}

// noteStaticRemediation is called by the static engine after a sync
// remediator ran on its working view. Only ProcessRequest installs a log, so
// post checks and other callers record nothing.
func noteStaticRemediation(ctx context.Context, rule resolvedRule, rewrote bool) {
	if log := nativeRemediationLogFrom(ctx); log != nil {
		log.mu.Lock()
		log.static = append(log.static, nativeRemediation{name: rule.guardrail.Name(), g: rule.guardrail, timeout: rule.timeout, rewrote: rewrote})
		log.mu.Unlock()
	}
}

// workingViewForwarded reports whether org/static remediation, which edits
// rc.Request or else rc.GuardrailRequest, edits the body the route forwards.
func workingViewForwarded(rc *models.RequestContext) bool {
	return rc.Request != nil && !rc.GuardrailInspectionOnly
}

// deferNativeRemediation queues a remediation the forwarded body did not
// receive, to replay on the handler's own request. It reports false when the
// route has no rewriter; a caller whose remediation changed content must then
// refuse the request.
func deferNativeRemediation(ctx context.Context, rc *models.RequestContext, r nativeRemediation) bool {
	log := nativeRemediationLogFrom(ctx)
	if rc.GuardrailNativeRewriter == nil || log == nil {
		return false
	}
	log.mu.Lock()
	log.pending = append(log.pending, r)
	log.mu.Unlock()
	return true
}

func unwrittenRemediationError(name string) *models.APIError {
	return models.ErrGuardrailBlocked("input_guardrail_unsupported", "input_guardrail_unsupported: "+name+": "+unwrittenRemediationReason)
}

func refuseUnwritten(rc *models.RequestContext, name string) *models.APIError {
	rc.Flags.GuardrailTriggered = true
	rc.Flags.GuardrailRefused = true
	rc.Metadata["guardrail_name"] = name
	rc.Metadata["guardrail_action"] = "blocked"
	return unwrittenRemediationError(name)
}

// settleStaticRewrites runs after the static pre rules. A rule that rewrote a
// projection the route does not forward is replayed on the native request, or
// refuses the request when there is no rewriter.
func settleStaticRewrites(ctx context.Context, rc *models.RequestContext, log *nativeRemediationLog) *models.APIError {
	log.mu.Lock()
	static := log.static
	log.static = nil
	log.mu.Unlock()
	if workingViewForwarded(rc) {
		return nil
	}
	for _, r := range static {
		if !deferNativeRemediation(ctx, rc, r) && r.rewrote {
			return refuseUnwritten(rc, r.name)
		}
	}
	return nil
}

// applyNativeRemediations replays the queued remediators, in the order they
// first ran, on one fresh copy of the forwarded text so their edits compose,
// then writes that copy into the request the handler sends. Any failure
// refuses the request: the raw text is never forwarded.
func (p *GuardrailPlugin) applyNativeRemediations(ctx context.Context, rc *models.RequestContext, log *nativeRemediationLog) *models.APIError {
	log.mu.Lock()
	pending := log.pending
	log.pending = nil
	log.mu.Unlock()
	if len(pending) == 0 {
		return nil
	}
	view := rc.GuardrailNativeRewriter.RewriteView()
	if view == nil {
		return refuseUnwritten(rc, pending[0].name)
	}
	input := &CheckInput{Request: view, Metadata: rc.Metadata, CallerMetadataKeys: rc.CustomMetadataKeys}
	changed := false
	result := &PipelineResult{}
	for _, r := range pending {
		cr := p.runOrgCheck(ctx, r.g, input, r.timeout, false)
		if cr == nil || cr.Err != nil {
			return refuseUnwritten(rc, r.name)
		}
		changed = changed || cr.InputRewritten
		if r.org != nil && !r.recorded && cr.InputRewritten && shouldTrigger(cr, r.org.ConfidenceThreshold) {
			result.Triggered = append(result.Triggered, TriggeredGuardrail{
				Name: r.name, Score: cr.Score, Threshold: r.org.ConfidenceThreshold, Action: parseAction(r.org.Action),
				Message: cr.Message, PolicyName: "Organization guardrails", PolicyScope: "org", Mode: "enforce", Outcome: "redacted",
			})
		}
	}
	if !changed {
		return nil // nothing to redact: the request is forwarded unchanged
	}
	if !rc.GuardrailNativeRewriter.ApplyRewrite(view) {
		return refuseUnwritten(rc, pending[0].name)
	}
	if len(result.Triggered) > 0 {
		storeGuardrailResults(rc, result)
		rc.Flags.GuardrailTriggered = true
	}
	return nil
}
