// Package pricingname keeps, for one request, the model and provider names
// token pricing reads, as they were before the PII scrub. It depends on
// nothing but the attribute adapter, so conversion, pricing and the server
// can all share the record.
package pricingname

import (
	"context"

	"github.com/future-agi/future-agi/fi-collector/pkg/adapter"
	"go.opentelemetry.io/collector/pdata/pcommon"
	"go.opentelemetry.io/collector/pdata/ptrace"
)

// SavedNames holds, for the spans of projects whose PII redaction is on, the
// model and provider attributes token pricing reads, as they were before the
// scrub. Conversion prices those spans from them, so a model name the scrub
// masked is still priced, and stores the scrubbed values in the model and
// provider columns.
//
// The record lives only in the request's context. It is never written into
// the spans, the rows or a dead letter, and pricing never logs a name of a
// project recorded here (see Redacts). One request uses one record across
// every attempt of its preparation; it is not safe for concurrent use.
type SavedNames struct {
	spans    map[savedNameKey]savedName
	projects map[string]struct{}
}

type savedNameKey struct {
	project string
	trace   pcommon.TraceID
	span    pcommon.SpanID
}

type savedName struct {
	name adapter.PricingName
	// void marks spans of one project that share their trace and span IDs
	// but not their values; none of them is priced from a saved name.
	void bool
}

// NewSavedNames returns an empty record.
func NewSavedNames() *SavedNames { return &SavedNames{} }

// Save records, for one attempt, the pricing attributes of every span in
// groups, where groups[i] belongs to projects[i]. Call it before any of the
// attempt's values are scrubbed.
//
// A span that an earlier attempt of the request recorded keeps that record: a
// later attempt never replaces it, so a restart cannot record a scrubbed value
// as the name to price. Spans of one project that share their trace and span
// IDs within an attempt, with different values, are recorded as void, so that
// neither is priced from the other's name.
func (s *SavedNames) Save(projects []string, groups []ptrace.ResourceSpans) {
	if s == nil || len(groups) == 0 {
		return
	}
	attempt := make(map[savedNameKey]savedName)
	for i, rs := range groups {
		project := projects[i]
		if s.projects == nil {
			s.projects = make(map[string]struct{})
		}
		s.projects[project] = struct{}{}
		scopes := rs.ScopeSpans()
		for j := 0; j < scopes.Len(); j++ {
			spans := scopes.At(j).Spans()
			for k := 0; k < spans.Len(); k++ {
				sp := spans.At(k)
				key := savedNameKey{project: project, trace: sp.TraceID(), span: sp.SpanID()}
				name := adapter.ReadPricingName(sp.Attributes())
				if seen, ok := attempt[key]; ok {
					if !seen.void && !seen.name.Equal(name) {
						attempt[key] = savedName{void: true}
					}
					continue
				}
				attempt[key] = savedName{name: name}
			}
		}
	}
	if s.spans == nil {
		s.spans = make(map[savedNameKey]savedName, len(attempt))
	}
	for key, saved := range attempt {
		if _, ok := s.spans[key]; !ok {
			s.spans[key] = saved
		}
	}
}

// Lookup returns the pricing attributes saved for the span of project with
// the given trace and span IDs, and whether they are to be used in place of
// the span's current attributes. A record whose model is empty is still used:
// the span had no model name to price before the scrub.
func (s *SavedNames) Lookup(project string, trace pcommon.TraceID, span pcommon.SpanID) (adapter.PricingName, bool) {
	if s == nil {
		return adapter.PricingName{}, false
	}
	saved, ok := s.spans[savedNameKey{project: project, trace: trace, span: span}]
	if !ok || saved.void {
		return adapter.PricingName{}, false
	}
	return saved.name, true
}

// Redacts reports whether Save recorded spans of project, that is, whether
// project's values were scrubbed in this request.
func (s *SavedNames) Redacts(project string) bool {
	if s == nil {
		return false
	}
	_, ok := s.projects[project]
	return ok
}

type savedNamesKey struct{}

// WithSavedNames attaches s to ctx for conversion and pricing.
func WithSavedNames(ctx context.Context, s *SavedNames) context.Context {
	return context.WithValue(ctx, savedNamesKey{}, s)
}

// SavedNamesFrom returns the record attached by WithSavedNames, or nil.
func SavedNamesFrom(ctx context.Context) *SavedNames {
	s, _ := ctx.Value(savedNamesKey{}).(*SavedNames)
	return s
}
