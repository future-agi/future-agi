package server

import (
	"context"
	"errors"
	"net/http"
	"time"

	"github.com/future-agi/future-agi/fi-collector/pkg/auth"
	"github.com/future-agi/future-agi/fi-collector/pkg/normalization"
	"github.com/future-agi/future-agi/fi-collector/pkg/pricing"
	"github.com/future-agi/future-agi/fi-collector/pkg/pricingname"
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
	// Only this attempt's counts are published on acceptance. Partial success
	// reports both rejected spans and warnings for accepted, work-limited values.
	pii piiOutcome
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
	// Each attempt gets a fresh scrub budget and discards its project caches.
	// With one permitted restart, at most 2 * MaxRequestFindings candidates
	// can be admitted, even if both generations require a full scan.
	//
	// The names pricing reads are saved once per request, before the first
	// scrub, and every attempt reuses that record: a restart adds spans it has
	// not seen but never replaces a saved name. The record stays in memory
	// with the request's context.
	ctx = pricingname.WithSavedNames(ctx, pricingname.NewSavedNames())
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
			return preparedExport{}, usageRejection(check)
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
		// The transport may have a more specific class and position; never
		// forward a decoder error (its text can contain request bytes).
		return preparedExport{}, &rejection{reason: "malformed", decodeClass: "decode", byteOffset: -1}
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
		// Every resource now carries its final project: scrub per project
		// before the final shape is priced and anything is converted.
		if out.ingestionHold == "" {
			out.pii, err = s.scrubPII(ctx, ck, result, req.Traces())
			if err != nil {
				return preparedExport{}, err
			}
		}
	}
	if err := ctx.Err(); err != nil {
		return preparedExport{}, err
	}
	// Stage only pending associations. Reconciliation requires persisted live
	// parents; a later admission/insert failure can never release media.
	if out.ingestionHold == "" {
		if err := s.stageAttachmentBindings(ctx, req.Traces()); err != nil {
			return preparedExport{}, &rejection{reason: "attachments", kind: rejectBusy, retryAfter: "5", msg: "attachment binding unavailable"}
		}
	}
	unmeasured := normalization.Prepare(req.Traces())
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
	out.ctx = withUnmeasuredBytes(pricing.WithProjectTypes(ctx, req.Traces()), unmeasured)
	return out, nil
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
// The returned cancel also releases a byte reservation that the request did
// not hand to its usage.
func ingestContext(ctx context.Context) (context.Context, context.CancelFunc) {
	ctx, slot := withIngestReservationSlot(ctx)
	ctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	return ctx, func() {
		cancel()
		slot.release()
	}
}
