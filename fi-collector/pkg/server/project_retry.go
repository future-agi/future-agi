package server

import (
	"context"
	"errors"
	"net/http"
	"time"

	"github.com/future-agi/future-agi/fi-collector/pkg/auth"
	"github.com/future-agi/future-agi/fi-collector/pkg/normalization"
	"github.com/future-agi/future-agi/fi-collector/pkg/pricing"
	"go.opentelemetry.io/collector/pdata/ptrace"
	"go.opentelemetry.io/collector/pdata/ptrace/ptraceotlp"
	"google.golang.org/grpc/codes"
)

// One internal restart, only for a lost authentication generation. Persistence
// failures and admission refusals still go back to the exporter as retryable.
const maxProjectAuthRestarts = 1

type preparedExport struct {
	ctx                     context.Context
	req                     ptraceotlp.ExportRequest
	routed                  auth.RouteOutcome
	rejectedSpans           int64
	originalSpans           int64
	ingestionHold           string
	organization, workspace string
	projects, hidden        map[string]struct{}
	// piiOff holds the fi.project_ids whose PII redaction is known off. The
	// converter treats every other project of the request as redacting.
	piiOff map[string]struct{}
}

type exportDecoder func() (ptraceotlp.ExportRequest, error)

// prepareExport owns the pre-enqueue boundary for both transports. decode must
// return a new request from the original, immutable wire bytes on EVERY call:
// routing may have renamed resources or removed spans before the stamp fails.
// The failed attempt's pdata is unreachable before decoding again. Keep the
// original wire/work leases: they are global, not tenant leases. Reprice the
// final authenticated shape before conversion, retaining the high-water lease
// across attempts. Never lease a second decoded copy or reset the shared wait
// budget. Recheck the fresh tenant's
// quota before restarting; conversion, enqueue and billing happen only once.
func (s *Server) prepareExport(ctx context.Context, decode exportDecoder, headers auth.ProjectNameValues, held *exportWork) (preparedExport, *rejection) {
	for attempt := 0; ; attempt++ {
		prepared, err := s.prepareExportAttempt(ctx, decode, headers, held)
		if err == nil {
			return prepared, nil
		}
		var changed *auth.ProjectAuthChangedError
		if !errors.As(err, &changed) || attempt == maxProjectAuthRestarts {
			return preparedExport{}, projectPreparationRejection(err)
		}
		var authErr error
		ctx, authErr = s.auth.Reauthenticate(ctx)
		if authErr != nil {
			if errors.Is(authErr, auth.ErrUnauthenticated) {
				return preparedExport{}, &rejection{reason: "auth", status: http.StatusUnauthorized, code: codes.Unauthenticated, msg: "authentication failed"}
			}
			return preparedExport{}, rejectProjectUnavailable
		}
		if check, ok := s.checkUsage(ctx); !ok {
			return preparedExport{}, quotaRejection(check.Reason)
		}
	}
}

func (s *Server) prepareExportAttempt(ctx context.Context, decode exportDecoder, headers auth.ProjectNameValues, held *exportWork) (preparedExport, error) {
	// All attempts share the caller's deadline and cancellation, including a
	// cache-hit reauthentication. Do not enqueue after either has ended.
	if err := ctx.Err(); err != nil {
		return preparedExport{}, err
	}
	req, err := decode()
	if err != nil {
		return preparedExport{}, &rejection{reason: "malformed", msg: err.Error()}
	}
	if _, err := auth.ApplyProjectNameHeader(req.Traces(), headers); err != nil {
		return preparedExport{}, &rejection{reason: "project", msg: err.Error()}
	}
	out := preparedExport{ctx: ctx, req: req, originalSpans: int64(req.Traces().SpanCount()), ingestionHold: normalization.IngestionHold(req.Traces())}
	if result := auth.FromContext(ctx); result != nil {
		out.organization, out.workspace = result.OrgID, result.WorkspaceID
		ck := auth.CacheKeyFromContext(ctx)
		// Check even if routing would drop everything (Stamp skips empty
		// requests). A stale key must not acknowledge a permanent routing drop.
		if err := s.auth.ResolveProjectsForKey(ctx, ck, result, nil); err != nil {
			return preparedExport{}, err
		}
		out.routed, err = s.routeSimulation(ctx, result, req.Traces())
		if err != nil {
			var changed *auth.ProjectAuthChangedError
			if errors.As(err, &changed) {
				return preparedExport{}, err
			}
			return preparedExport{}, &rejection{reason: "routing", kind: rejectBusy, retryAfter: "5", logged: true, msg: "simulation routing temporarily unavailable"}
		}
		before := req.Traces().SpanCount()
		dropped, err := auth.StampResourceAttrs(ctx, s.auth, ck, req.Traces(), result)
		if err != nil {
			return preparedExport{}, err
		}
		out.rejectedSpans = int64(before - req.Traces().SpanCount())
		if dropped > 0 {
			s.log.Warn("dropped ResourceSpans with unresolvable project", "dropped", dropped)
		}
		// Recheck after routing/stamping, including all-drop outcomes. Never
		// carry an old generation's routing, drops or tenant sidecars forward.
		if err := s.auth.ResolveProjectsForKey(ctx, ck, result, nil); err != nil {
			return preparedExport{}, err
		}
		var scoped bool
		out.projects, scoped = result.ProjectIDsInWorkspace(out.workspace)
		out.hidden, _ = result.HiddenProjectIDsInWorkspace(out.workspace)
		if !scoped {
			return preparedExport{}, &rejection{reason: "project", msg: "auth project/workspace scope mismatch"}
		}
	}
	if err := ctx.Err(); err != nil {
		return preparedExport{}, err
	}
	if rej := s.pricePreparedExport(ctx, req.Traces(), held); rej != nil {
		return preparedExport{}, rej
	}
	// Growing a final-shape reservation may have waited. Do not carry that
	// attempt's tenant stamps past an invalidation during the wait.
	if result := auth.FromContext(ctx); result != nil {
		if err := s.auth.ResolveProjectsForKey(ctx, auth.CacheKeyFromContext(ctx), result, nil); err != nil {
			return preparedExport{}, err
		}
	}
	// Looked up after the last scope check, on the final stamped project ids.
	// A held request is answered before any conversion, so it needs none.
	if out.ingestionHold == "" {
		out.piiOff = s.piiOffProjects(ctx, req.Traces())
	}
	out.ctx = pricing.WithProjectTypes(ctx, req.Traces())
	return out, nil
}

// piiOffProjects returns the fi.project_ids in traces whose PII redaction is
// known off (piiOff). A project left out redacts, so a request with no
// authentication result, as on a collector with auth disabled, redacts every
// project.
//
// A fresh reading is answered from memory. A project without one is read
// from the primary first, bounded by the read timeout, so a project with
// redaction off keeps its end_user_id from its first request; while the
// primary is down that read fails and the project redacts.
func (s *Server) piiOffProjects(ctx context.Context, traces ptrace.Traces) map[string]struct{} {
	result := auth.FromContext(ctx)
	if result == nil {
		return nil
	}
	rss := traces.ResourceSpans()
	ids := make([]string, 0, rss.Len())
	for i := 0; i < rss.Len(); i++ {
		// AsString, as the converter reads fi.project_id, so the keys match.
		if v, ok := rss.At(i).Resource().Attributes().Get("fi.project_id"); ok {
			ids = append(ids, v.AsString())
		}
	}
	off := make(map[string]struct{}, len(ids))
	for id, reading := range s.auth.ProjectPIIRedactions(ctx, auth.CacheKeyFromContext(ctx), result, ids) {
		if piiOff(reading) {
			off[id] = struct{}{}
		}
	}
	return off
}

// piiOff reports whether a reading lets a project's spans be converted as not
// redacting PII. Only a fresh reading of off does: auth.PIIReading requires
// every other state, the zero value included, to redact.
func piiOff(r auth.PIIReading) bool {
	return r.State == auth.PIIFresh && !r.Enabled
}

func projectPreparationRejection(err error) *rejection {
	var rej *rejection
	switch {
	case errors.As(err, &rej):
		return rej
	case errors.Is(err, auth.ErrProjectResolutionUnavailable), errors.Is(err, context.Canceled), errors.Is(err, context.DeadlineExceeded):
		return rejectProjectUnavailable
	case errors.Is(err, auth.ErrTooManyNewProjects):
		return rejectNewProjects
	case errors.Is(err, auth.ErrTooManyNewProjectVersions):
		return rejectNewProjectVersions
	default:
		return &rejection{reason: "project", msg: "auth stamp: " + err.Error()}
	}
}

// One deadline spans body reception, project resolution and any auth restart.
// An earlier caller deadline always wins. No per-attempt timeout is renewed.
func ingestContext(ctx context.Context) (context.Context, context.CancelFunc) {
	return context.WithTimeout(ctx, 30*time.Second)
}
