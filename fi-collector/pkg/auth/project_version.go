package auth

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"sort"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"
	"go.opentelemetry.io/collector/pdata/pcommon"
	"go.opentelemetry.io/collector/pdata/ptrace"
)

// MaxNewProjectVersionsPerRequest is how many project versions one request
// may create. Each is a transaction under the project row lock, run one after
// the other while the request waits.
const MaxNewProjectVersionsPerRequest = 16

// ErrTooManyNewProjectVersions reports a request that names more new project
// versions than MaxNewProjectVersionsPerRequest. The first of them (in key
// order) were created before it was returned, so a retry makes progress:
// callers answer it as retryable.
var ErrTooManyNewProjectVersions = errors.New("stamp: too many new project versions in one request; retry")

// ErrProjectVersionIgnored leaves a resource unversioned: the requested version
// is invalid, deleted, or outside the authenticated project. It carries no
// request values.
var ErrProjectVersionIgnored = errors.New("project version ignored")

// errProjectVersionMissing means the version does not exist yet and must be created.
var errProjectVersionMissing = errors.New("project version missing")

type projectVersionResolver interface {
	// FindProjectVersion reads without the project row lock. It returns
	// errProjectVersionMissing when the version must be created.
	FindProjectVersion(ctx context.Context, org, workspace, project, id, name string) (string, error)
	GetOrCreateProjectVersion(ctx context.Context, org, workspace, project, id, name string) (string, error)
}

// projectVersionKey is one distinct version asked for in a request.
type projectVersionKey struct{ project, id, name string }

// projectVersionKeyOf returns the version key of a resource stamped with
// projectID, or false when it asks for none or its project is an Observe one.
func projectVersionKeyOf(result *ResolveResult, projectID string, attrs pcommon.Map) (projectVersionKey, bool) {
	id, name := getStrAttr(attrs, "project_version_id"), getStrAttr(attrs, "project_version_name")
	if (id == "" && name == "") || result.ProjectTypeInWorkspace(result.WorkspaceID, projectID) == ProjectTypeObserve {
		return projectVersionKey{}, false
	}
	return projectVersionKey{project: projectID, id: id, name: name}, true
}

// resolveProjectVersions resolves each distinct version key of the request
// once, from a scoped, primary-backed lookup. Existing versions are read
// without a lock. When more than MaxNewProjectVersionsPerRequest are new, the
// first of them (in key order) are created and ErrTooManyNewProjectVersions is
// returned. An ignored key maps to "".
func (a *Authenticator) resolveProjectVersions(ctx context.Context, cacheKey string, result *ResolveResult, rss ptrace.ResourceSpansSlice) (map[projectVersionKey]string, error) {
	if a == nil {
		return nil, nil
	}
	keys := make(map[projectVersionKey]struct{})
	for i := 0; i < rss.Len(); i++ {
		attrs := rss.At(i).Resource().Attributes()
		projectID, ok := result.GetProjectInWorkspace(result.WorkspaceID, getStrAttr(attrs, "project_name"))
		if !ok || projectID == "" {
			continue
		}
		if k, ok := projectVersionKeyOf(result, projectID, attrs); ok {
			keys[k] = struct{}{}
		}
	}
	if len(keys) == 0 {
		return nil, nil
	}
	resolver, ok := a.projects.(projectVersionResolver)
	if !ok && a.pg != nil {
		resolver = a.pg
	}
	if resolver == nil {
		return nil, fmt.Errorf("%w: project version resolver unavailable", ErrProjectResolutionUnavailable)
	}
	resolved := make(map[projectVersionKey]string, len(keys))
	ignored := 0
	keep := func(k projectVersionKey, id string, err error) error {
		// Auth revoked or replaced while the database was in flight: publish nothing.
		if a.cache.projectEntry(cacheKey, result) == nil {
			return &ProjectAuthChangedError{}
		}
		if errors.Is(err, ErrProjectVersionIgnored) {
			ignored++
			id, err = "", nil
		}
		if err != nil {
			return fmt.Errorf("%w: resolve project version: %w", ErrProjectResolutionUnavailable, err)
		}
		resolved[k] = id
		return nil
	}
	var missing []projectVersionKey
	for k := range keys {
		id, err := resolver.FindProjectVersion(ctx, result.OrgID, result.WorkspaceID, k.project, k.id, k.name)
		if errors.Is(err, errProjectVersionMissing) {
			missing = append(missing, k)
			continue
		}
		if err := keep(k, id, err); err != nil {
			return nil, err
		}
	}
	sort.Slice(missing, func(i, j int) bool {
		x, y := missing[i], missing[j]
		if x.project != y.project {
			return x.project < y.project
		}
		if x.id != y.id {
			return x.id < y.id
		}
		return x.name < y.name
	})
	tooMany := len(missing) > MaxNewProjectVersionsPerRequest
	if tooMany {
		missing = missing[:MaxNewProjectVersionsPerRequest]
	}
	for _, k := range missing {
		id, err := resolver.GetOrCreateProjectVersion(ctx, result.OrgID, result.WorkspaceID, k.project, k.id, k.name)
		if err := keep(k, id, err); err != nil {
			return nil, err
		}
	}
	if ignored > 0 {
		a.log.Warn("project version ignored", "count", ignored)
	}
	if tooMany {
		return nil, ErrTooManyNewProjectVersions
	}
	return resolved, nil
}

// stampProjectVersion sets fi.project_version_id from the request's resolved
// versions, never from the producer. Observe projects stay unversioned.
func (a *Authenticator) stampProjectVersion(result *ResolveResult, projectID string, attrs pcommon.Map, versions map[projectVersionKey]string) error {
	if a == nil {
		return nil
	}
	k, ok := projectVersionKeyOf(result, projectID, attrs)
	if !ok {
		return nil
	}
	resolved, ok := versions[k]
	if !ok { // the project changed while versions were resolved
		return &ProjectAuthChangedError{}
	}
	if resolved != "" {
		attrs.PutStr("fi.project_version_id", resolved)
	}
	return nil
}

// FindProjectVersion looks the version up as GetOrCreateProjectVersion does,
// without the project row lock. It returns errProjectVersionMissing when
// GetOrCreateProjectVersion would create it.
func (r *PGResolver) FindProjectVersion(ctx context.Context, orgID, workspaceID, projectID, id, name string) (string, error) {
	return r.projectVersion(ctx, orgID, workspaceID, projectID, id, name, false)
}

// GetOrCreateProjectVersion finds or creates the version row under the project
// row lock, which Django's select_for_update shares. A name-only request reuses
// the newest live version with that name instead of creating one per batch.
func (r *PGResolver) GetOrCreateProjectVersion(ctx context.Context, orgID, workspaceID, projectID, id, name string) (string, error) {
	return r.projectVersion(ctx, orgID, workspaceID, projectID, id, name, true)
}

func (r *PGResolver) projectVersion(ctx context.Context, orgID, workspaceID, projectID, id, name string, create bool) (string, error) {
	if id == "" && name == "" {
		return "", nil
	}
	if id != "" {
		parsed, err := uuid.Parse(id)
		if err != nil || parsed == uuid.Nil {
			return "", ErrProjectVersionIgnored
		}
		id = parsed.String()
	}
	if !utf8.ValidString(name) || utf8.RuneCountInString(name) > 255 || strings.ContainsRune(name, 0) {
		return "", ErrProjectVersionIgnored
	}
	ctx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	// Reads go to the primary, so a version created moments ago is found.
	var q interface {
		QueryRow(ctx context.Context, sql string, args ...any) pgx.Row
	} = r.write
	var tx pgx.Tx
	var err error
	lock := ""
	if create {
		tx, err = r.write.BeginTx(ctx, pgx.TxOptions{IsoLevel: pgx.ReadCommitted}) // a waiter must see the prior holder's commit
		if err != nil {
			return "", err
		}
		defer tx.Rollback(ctx)
		q, lock = tx, " FOR UPDATE"
	}
	var traceType string
	err = q.QueryRow(ctx, `SELECT trace_type FROM tracer_project WHERE id=$1 AND organization_id=$2 AND workspace_id=$3 AND NOT deleted`+lock,
		projectID, orgID, workspaceID).Scan(&traceType)
	if errors.Is(err, pgx.ErrNoRows) {
		return "", ErrProjectVersionIgnored
	}
	if err != nil || traceType != "experiment" { // Observe projects are unversioned
		return "", err
	}
	if id != "" {
		var owner string
		var deleted bool
		err := q.QueryRow(ctx, `SELECT project_id::text, deleted FROM tracer_project_version WHERE id=$1`, id).Scan(&owner, &deleted)
		if err == nil && (owner != projectID || deleted) {
			return "", ErrProjectVersionIgnored
		} else if err == nil {
			return id, nil
		} else if !errors.Is(err, pgx.ErrNoRows) {
			return "", err
		}
	} else {
		var existing string
		err := q.QueryRow(ctx, `SELECT id::text FROM tracer_project_version WHERE project_id=$1 AND name=$2 AND NOT deleted
 ORDER BY created_at DESC, id DESC LIMIT 1`, projectID, name).Scan(&existing)
		if err == nil {
			return existing, nil
		} else if !errors.Is(err, pgx.ErrNoRows) {
			return "", err
		}
		id = uuid.NewString()
	}
	var previous string
	err = q.QueryRow(ctx, `SELECT version FROM tracer_project_version WHERE project_id=$1 AND NOT deleted ORDER BY created_at DESC, id DESC LIMIT 1`,
		projectID).Scan(&previous)
	if err != nil && !errors.Is(err, pgx.ErrNoRows) {
		return "", err
	}
	// Checked before the lock too, so a version that can never be created
	// does not take a create slot on every retry.
	version, err := nextProjectVersionNumber(previous)
	if err != nil {
		return "", err
	}
	if !create {
		return "", errProjectVersionMissing
	}
	if name == "" {
		name = "Version " + version
	}
	config, err := defaultVersionTraceConfig()
	if err != nil {
		return "", err
	}
	// clock_timestamp, not now(): a late lock holder must sort after the version it follows.
	var created string
	err = tx.QueryRow(ctx, `INSERT INTO tracer_project_version (id, project_id, name, version, start_time, metadata, eval_tags, config, created_at, updated_at, deleted)
 VALUES ($1, $2, $3, $4, clock_timestamp(), '{}'::jsonb, '[]'::jsonb, $5::jsonb, clock_timestamp(), clock_timestamp(), false)
 ON CONFLICT (id) DO NOTHING RETURNING id::text`, id, projectID, name, version, string(config)).Scan(&created)
	if errors.Is(err, pgx.ErrNoRows) { // another project won this new id while we held only our own row lock
		return "", ErrProjectVersionIgnored
	}
	if err != nil {
		return "", err
	}
	return created, tx.Commit(ctx)
}

// nextProjectVersionNumber follows the legacy vN / custom_vN grammar.
func nextProjectVersionNumber(previous string) (string, error) {
	version := "v1"
	if n, err := strconv.ParseInt(strings.ReplaceAll(previous, "v", ""), 10, 64); previous != "" && err == nil {
		version = fmt.Sprintf("v%d", n+1)
	} else if parts := strings.Split(previous, "_v"); previous != "" && len(parts) > 1 {
		if n, err := strconv.ParseInt(parts[1], 10, 64); err == nil {
			version = fmt.Sprintf("%s_v%d", parts[0], n+1)
		} else {
			return "", ErrProjectVersionIgnored
		}
	} else if previous != "" {
		version = previous + "_v2"
	}
	if len(version) > 10 { // varchar(10)
		return "", ErrProjectVersionIgnored
	}
	return version, nil
}

// defaultVersionTraceConfig mirrors Django's get_default_trace_config columns.
func defaultVersionTraceConfig() ([]byte, error) {
	var config []map[string]any
	for i, f := range [][2]string{{"trace_name", "Trace Name"}, {"input", "Input"}, {"output", "Output"}, {"start_time", "Timestamp"},
		{"status", "Status"}, {"latency", "Latency"}, {"total_tokens", "Tokens"}, {"cost", "Total Cost"}, {"model", "Model"},
		{"tags", "Tags"}, {"user_id", "User Id"}, {"trace_id", "Trace Id"}, {"prompt_tokens", "Prompt Tokens"},
		{"completion_tokens", "Completion Tokens"}, {"provider", "Provider"}, {"session_id", "Session Id"}} {
		canonical := strings.NewReplacer("user_id", "user", "session_id", "session").Replace(f[0])
		config = append(config, map[string]any{"id": f[0], "name": f[1], "is_visible": i < 11, "choices": []any{nil}, "group_by": nil, "output_type": nil, "reverse_output": nil, "annotation_label_type": nil, "settings": nil,
			"choices_map": nil, "eval_template_id": nil, "target_type": nil, "annotators": nil, "source_field": nil, "parent_eval_id": nil,
			"property_id": "system_attribute:traces:" + canonical, "property_kind": "system_attribute", "property_source": "traces"})
	}
	return json.Marshal(config)
}
