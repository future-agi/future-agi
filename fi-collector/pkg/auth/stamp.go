package auth

import (
	"context"
	"errors"
	"fmt"
	"sort"
	"strings"

	"go.opentelemetry.io/collector/pdata/pcommon"
	"go.opentelemetry.io/collector/pdata/ptrace"
)

// MaxNewProjectsPerRequest is how many project names one request may add to
// a key's project map. Each new name is a Postgres lookup, and a project is
// created when none exists, one after the other while the request waits.
const MaxNewProjectsPerRequest = 16

// ErrTooManyNewProjects reports a request that names more projects new to its
// key than MaxNewProjectsPerRequest. The first of them (in name order) were
// resolved, and created where needed, before it was returned; a name that
// failed a permanent value constraint is not tried again for a while; its spans are
// reported as rejected in OTLP partial success. So a retry makes
// progress: callers answer it as retryable.
var ErrTooManyNewProjects = errors.New("stamp: too many new project names in one request; retry")

// StampResourceAttrs walks all ResourceSpans in the traces, resolves
// project_name -> project_id from the auth result, and stamps fi.project_id
// + fi.org_id onto each ResourceSpans' resource attributes.
//
// ResourceSpans with an unresolvable project name are dropped.
// Returns the number of dropped ResourceSpans (0 in the happy path).
func StampResourceAttrs(ctx context.Context, a *Authenticator, cacheKey string, traces ptrace.Traces, result *ResolveResult) (int, error) {
	if result == nil {
		return 0, nil
	}

	rss := traces.ResourceSpans()
	if rss.Len() == 0 {
		return 0, nil
	}
	if result.OrgID == "" || result.WorkspaceID == "" {
		return 0, fmt.Errorf("stamp: authenticated organization/workspace scope is incomplete")
	}

	// Fail-fast: every ResourceSpan must carry project_name.
	var missing []int
	// Keep every name with the project types its resources ask for. A
	// resource that names project_type experiment while the name has no cached
	// Experiment project asks for a lookup even if the name is cached. Project
	// resolution marks on it the names whose experiment resources take the
	// name's own project (projectRequest.noExperiment).
	requests := make(map[string]projectRequest)
	for i := 0; i < rss.Len(); i++ {
		attrs := rss.At(i).Resource().Attributes()
		pn := getStrAttr(attrs, "project_name")
		if pn == "" {
			missing = append(missing, i)
			continue
		}
		if err := validateProjectName(pn, "project_name"); err != nil {
			return 0, err
		}
		req := requests[pn]
		switch getStrAttr(attrs, resourceProjectTypeKey) {
		case ProjectTypeExperiment:
			req.experiment = true
			if _, found := result.GetProjectOfTypeInWorkspace(result.WorkspaceID, pn, ProjectTypeExperiment); !found {
				if a != nil && a.hasNoExperimentProject(result.OrgID, result.WorkspaceID, pn) {
					req.noExperiment = true
				} else {
					req.lookup = true
				}
			}
		case ProjectTypeObserve:
			req.observe = true
		default:
			req.untyped = true
		}
		requests[pn] = req
	}
	if len(missing) > 0 {
		return 0, fmt.Errorf("stamp: %d ResourceSpan(s) have no project_name (indices: %s)",
			len(missing), formatIndices(missing))
	}

	names := make([]string, 0, len(requests))
	for n := range requests {
		names = append(names, n)
	}
	if a != nil {
		if missing, ok := result.MissingProjectsInWorkspace(result.WorkspaceID, names); ok && len(missing) > MaxNewProjectsPerRequest {
			// The first names, in order, are added; deterministic value
			// failures are skipped for a while, so each retry
			// gets further either way.
			sort.Strings(missing)
			if err := a.resolveProjectsForKey(ctx, cacheKey, result, missing[:MaxNewProjectsPerRequest], requests); err != nil {
				return 0, fmt.Errorf("stamp: resolve projects: %w", err)
			}
			return 0, ErrTooManyNewProjects
		}
	}

	if err := a.resolveProjectsForKey(ctx, cacheKey, result, names, requests); err != nil {
		return 0, fmt.Errorf("stamp: resolve projects: %w", err)
	}
	versions, err := a.resolveProjectVersions(ctx, cacheKey, result, rss, requests)
	if err != nil {
		return 0, err
	}

	// Stamp resolvable spans, collect unresolvable project names.
	unresolvable := make(map[string]struct{})
	for i := 0; i < rss.Len(); i++ {
		attrs := rss.At(i).Resource().Attributes()
		// Only the scoped resolver may set the internal stamp; clear every repeated copy.
		attrs.RemoveIf(func(k string, _ pcommon.Value) bool { return k == "fi.project_version_id" })
		projectName := getStrAttr(attrs, "project_name")
		projectID, ok := resourceProjectID(result, attrs, requests)
		if !ok || projectID == "" {
			unresolvable[projectName] = struct{}{}
			continue
		}

		attrs.PutStr("fi.project_id", projectID)
		attrs.PutStr("fi.org_id", result.OrgID)
		stampObserveProjectType(attrs, result, projectID)
		if err := a.stampProjectVersion(result, projectID, attrs, versions); err != nil {
			return 0, err
		}
	}

	if len(unresolvable) == 0 {
		return 0, nil
	}

	// Drop all unresolvable spans.
	before := rss.Len()
	rss.RemoveIf(func(rs ptrace.ResourceSpans) bool {
		attrs := rs.Resource().Attributes()
		name := getStrAttr(attrs, "project_name")
		_, drop := unresolvable[name]
		return drop
	})

	return before - rss.Len(), nil
}

// resourceProjectTypeKey is the resource attribute the fi_instrumentation SDK
// sets to the project's type; the converter links user.id to an end user only
// when it reads "observe" there.
const resourceProjectTypeKey = "project_type"

// resourceProjectID is the project a resource is stamped with; the stamp and
// version resolution both use it, with the request's requests. A resource
// without a supported project_type takes the name's default project, an
// "observe" one the name's Observe project, and an "experiment" one the
// project experimentProjectID gives.
func resourceProjectID(result *ResolveResult, attrs pcommon.Map, requests map[string]projectRequest) (string, bool) {
	name, projectType := getStrAttr(attrs, "project_name"), getStrAttr(attrs, resourceProjectTypeKey)
	if projectType == ProjectTypeExperiment {
		return experimentProjectID(result, name, requests)
	}
	return result.GetProjectOfTypeInWorkspace(result.WorkspaceID, name, projectType)
}

// experimentProjectID is the project an "experiment" resource of name takes:
// the name's Experiment project, else, when resolveProjectsForKey marked the
// name noExperiment for this request, the name's own project in the same
// workspace. The resource keeps the project_type it was sent with. The retry
// decision in resolveProjectsForKey uses it too, so a name it lets through is
// stamped.
func experimentProjectID(result *ResolveResult, name string, requests map[string]projectRequest) (string, bool) {
	if id, ok := result.GetProjectOfTypeInWorkspace(result.WorkspaceID, name, ProjectTypeExperiment); ok {
		return id, true
	}
	if !requests[name].noExperiment {
		return "", false
	}
	id, ok := result.GetProjectInWorkspace(result.WorkspaceID, name)
	return id, ok && id != ""
}

// stampObserveProjectType writes project_type "observe" onto a resource that
// sends none (absent or an empty string) when its stamped project is known to
// be an Observe project. Exporters that cannot set resource attributes, such
// as OpenRouter Broadcast naming its project with X-Project-Name, send no
// project_type, yet their project is an Observe one, and Django links user.id
// on the project's own type. A project_type the sender set is never changed,
// and a project of another or unknown type gets none.
func stampObserveProjectType(attrs pcommon.Map, result *ResolveResult, projectID string) {
	if v, ok := attrs.Get(resourceProjectTypeKey); ok &&
		(v.Type() != pcommon.ValueTypeStr || v.Str() != "") {
		return
	}
	if result.ProjectTypeInWorkspace(result.WorkspaceID, projectID) != ProjectTypeObserve {
		return
	}
	attrs.PutStr(resourceProjectTypeKey, ProjectTypeObserve)
}

// getStrAttr returns the string value of key from attrs, or "" if absent/wrong type.
func getStrAttr(attrs pcommon.Map, key string) string {
	v, ok := attrs.Get(key)
	if !ok || v.Type() != pcommon.ValueTypeStr {
		return ""
	}
	return v.Str()
}

func formatIndices(indices []int) string {
	if len(indices) <= 5 {
		return fmt.Sprintf("%v", indices)
	}
	strs := make([]string, 5)
	for i := 0; i < 5; i++ {
		strs[i] = fmt.Sprintf("%d", indices[i])
	}
	return strings.Join(strs, ", ") + fmt.Sprintf(" ... (%d total)", len(indices))
}
