// Package normalization applies only explicitly qualified producer semantics.
// The embedded registry is generated from the Python ingestion contract. Neither
// model names nor operation names alone identify a producer or a schema version.
package normalization

import (
	"encoding/json"
	"path"
	"slices"
	"strings"

	"go.opentelemetry.io/collector/pdata/pcommon"
	"go.opentelemetry.io/collector/pdata/ptrace"
)

type Profile struct {
	ID                 string            `json:"id"`
	ScopeName          string            `json:"scope_name"`
	ScopeVersions      []string          `json:"scope_versions"`
	Operations         map[string]string `json:"operations"`
	SessionFallback    string            `json:"session_fallback"`
	SessionPresence    bool              `json:"session_presence"`
	ContentPresence    bool              `json:"content_presence"`
	SummaryOperations  []string          `json:"summary_operations"`
	TimingNames        []string          `json:"timing_names"`
	TimingPrefixes     []string          `json:"timing_prefixes"`
	TimingNamePatterns []string          `json:"timing_name_patterns"`
}

type contract struct {
	Profiles       []Profile `json:"profiles"`
	UsagePrefixes  []string  `json:"usage_prefixes"`
	UsageKeys      []string  `json:"usage_keys"`
	EventKeys      []string  `json:"event_attribute_keys"`
	LinkKeys       []string  `json:"link_attribute_keys"`
	AdmissionKeys  []string  `json:"reserved_admission_keys"`
	AdmissionError string    `json:"admission_error"`
}

var registry = func() contract {
	var r contract
	if err := json.Unmarshal([]byte(profileJSON), &r); err != nil {
		panic(err)
	}
	return r
}()

var kindKeys = []string{"fi.span.kind", "gen_ai.span.kind", "traceloop.span.kind", "llm.request.type", "openinference.span.kind"}

func ProfileFor(scope pcommon.InstrumentationScope) *Profile {
	for i := range registry.Profiles {
		p := &registry.Profiles[i]
		if scope.Name() == p.ScopeName && slices.Contains(p.ScopeVersions, scope.Version()) {
			return p
		}
	}
	return nil
}

func String(attrs pcommon.Map, key string) string {
	if v, ok := attrs.Get(key); ok && v.Type() == pcommon.ValueTypeStr {
		return v.Str()
	}
	return ""
}

func NonAdditive(attrs pcommon.Map) bool { return String(attrs, "fi.usage.contribution") == "none" }

// Normalize preserves native trace/span/parent IDs and original operation and
// conversation attributes. It is idempotent, including across adapter passes.
func Normalize(attrs pcommon.Map, profile *Profile, names ...string) {
	normalizeProfile(attrs, profile, names...)
	// A Langfuse span is qualified by its own langfuse.* namespace, not by
	// scope, and only fills keys the profile pass above left absent.
	normalizeLangfuse(attrs)
	moveSummaryUsage(attrs)
}

func normalizeProfile(attrs pcommon.Map, profile *Profile, names ...string) {
	NormalizeAttachmentRefs(attrs)
	op := String(attrs, "gen_ai.operation.name")
	if profile != nil {
		attrs.PutStr("fi.normalization.profile", profile.ID)
		explicitKind := false
		for _, key := range kindKeys {
			if String(attrs, key) != "" {
				explicitKind = true
				break
			}
		}
		if kind := profile.Operations[op]; !explicitKind && kind != "" {
			attrs.PutStr("fi.span.kind", strings.ToUpper(kind))
			attrs.PutStr("fi.source.operation", op)
		}
		if !explicitKind && op == "" && len(names) > 0 && timingOnly(attrs, profile, names[0]) {
			attrs.PutStr("fi.span.kind", "INTERNAL")
			attrs.PutStr("fi.observation.category", "timing")
		}
		// By default only a non-empty string session.id blocks the fallback.
		// With SessionPresence, any explicit session.id blocks it; an empty
		// (null) value is still absent, matching OTLP ingestion, which drops it.
		var hasSession bool
		if profile.SessionPresence {
			current, ok := attrs.Get("session.id")
			hasSession = ok && current.Type() != pcommon.ValueTypeEmpty
		} else {
			hasSession = String(attrs, "session.id") != ""
		}
		if session := String(attrs, profile.SessionFallback); !hasSession && len(session) > 0 && len(session) <= 4096 {
			attrs.PutStr("session.id", session)
		}
		contribution, hasContribution := attrs.Get("fi.usage.contribution")
		if slices.Contains(profile.SummaryOperations, op) && (!hasContribution || (contribution.Type() == pcommon.ValueTypeStr && contribution.Str() == "none")) {
			attrs.PutStr("fi.usage.contribution", "none")
			attrs.PutStr("fi.usage.scope", "turn")
		}
	} else {
		// Honor OTel GenAI gen_ai.conversation.id as a generic session fallback
		// when no named profile matches and session.id is absent or empty.
		if session := String(attrs, "gen_ai.conversation.id"); String(attrs, "session.id") == "" && len(session) > 0 && len(session) <= 4096 {
			attrs.PutStr("session.id", session)
		}
	}
}

// moveSummaryUsage keeps the usage of a span that repeats its children's under
// fi.source.summary.*, so it is not counted twice.
func moveSummaryUsage(attrs pcommon.Map) {
	if !NonAdditive(attrs) {
		return
	}
	// Do not insert while ranging a pdata map: append can invalidate its backing.
	var keys []string
	attrs.Range(func(key string, _ pcommon.Value) bool {
		match := slices.Contains(registry.UsageKeys, key)
		for _, prefix := range registry.UsagePrefixes {
			match = match || strings.HasPrefix(key, prefix)
		}
		if match {
			keys = append(keys, key)
		}
		return true
	})
	for _, key := range keys {
		value, _ := attrs.Get(key)
		raw := pcommon.NewValueEmpty()
		value.CopyTo(raw)
		attrs.Remove(key)
		raw.CopyTo(attrs.PutEmpty("fi.source.summary." + key))
	}
	attrs.PutStr("fi.cost.kind", "unknown")
}

// RequiresAdmission detects reserved v1 immutable-work/usage-plan semantics.
// Until durable admission is implemented, accepting these into last-write-wins
// storage would silently violate the sender's replay and accounting contract.
func RequiresAdmission(td ptrace.Traces) bool {
	rss := td.ResourceSpans()
	for i := 0; i < rss.Len(); i++ {
		scopes := rss.At(i).ScopeSpans()
		for j := 0; j < scopes.Len(); j++ {
			spans := scopes.At(j).Spans()
			for k := 0; k < spans.Len(); k++ {
				if v, ok := spans.At(k).Attributes().Get("fi.usage.contribution"); ok && (v.Type() != pcommon.ValueTypeStr || (v.Str() != "none" && v.Str() != "additive")) {
					return true
				}
				for _, key := range registry.AdmissionKeys {
					if _, ok := spans.At(k).Attributes().Get(key); ok {
						return true
					}
				}
			}
		}
	}
	return false
}

func AdmissionError() string { return registry.AdmissionError }

// IngestionHold checks explicit contract activation on the original batch,
// before routing can drop a marked span. A qualified native producer or cache/
// reasoning counter alone is not opt-in to immutable accounting. Legacy native
// exports must not be rejected for missing new cost coverage: standard OTLP
// exporters treat partial_success as final and would permanently lose the batch.
// This is read-only; normalization growth belongs to the budgeted pass.
func IngestionHold(td ptrace.Traces) string {
	if RequiresAdmission(td) {
		return AdmissionError()
	}
	return ""
}

// Prepare is shared by the authenticated ingestion budget pass and converter.
// Conversion also invokes it for callers using the converter without a server.
//
// It returns the OTLP protobuf bytes that the Langfuse mapping added: second
// copies, under our names, of values the sender's langfuse.* attributes hold.
// Usage leaves them out (see measuredBytes in pkg/server). A second pass adds
// nothing and returns 0.
func Prepare(td ptrace.Traces) int64 {
	langfuse := false
	eachSpan(td, func(span ptrace.Span, profile *Profile) {
		normalizeProfile(span.Attributes(), profile, span.Name())
		langfuse = langfuse || isLangfuse(span.Attributes())
	})
	var added int64
	if langfuse {
		sizer := &ptrace.ProtoMarshaler{}
		before := sizer.TracesSize(td)
		eachSpan(td, func(span ptrace.Span, _ *Profile) { normalizeLangfuse(span.Attributes()) })
		added = int64(sizer.TracesSize(td) - before)
	}
	eachSpan(td, func(span ptrace.Span, _ *Profile) {
		moveSummaryUsage(span.Attributes())
		StoreDetails(span)
	})
	return added
}

func eachSpan(td ptrace.Traces, visit func(ptrace.Span, *Profile)) {
	rss := td.ResourceSpans()
	for i := 0; i < rss.Len(); i++ {
		scopes := rss.At(i).ScopeSpans()
		for j := 0; j < scopes.Len(); j++ {
			ss := scopes.At(j)
			profile := ProfileFor(ss.Scope())
			for k := 0; k < ss.Spans().Len(); k++ {
				visit(ss.Spans().At(k), profile)
			}
		}
	}
}

// timingOnly never classifies usage-bearing work by a coincidentally matching name.
func timingOnly(attrs pcommon.Map, profile *Profile, name string) bool {
	usage := false
	attrs.Range(func(key string, _ pcommon.Value) bool {
		usage = slices.Contains(registry.UsageKeys, key)
		for _, prefix := range registry.UsagePrefixes {
			usage = usage || strings.HasPrefix(key, prefix)
		}
		return !usage
	})
	if usage {
		return false
	}
	if slices.Contains(profile.TimingNames, name) {
		return true
	}
	for _, prefix := range profile.TimingPrefixes {
		if strings.HasPrefix(name, prefix) {
			return true
		}
	}
	for _, pattern := range profile.TimingNamePatterns {
		if matches, _ := path.Match(pattern, name); matches {
			return true
		}
	}
	return false
}
