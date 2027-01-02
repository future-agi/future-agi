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

// MaxProjectVersionKeysPerRequest is the default number of distinct versions
// (project, version id, version name) one request may resolve
// (Config.MaxProjectVersionKeys). Keys past it, in key order, stay unversioned
// and cost no database read. A batch normally names a few versions; 256 leaves
// wide headroom and bounds the reads a request can cost, at two per project.
const MaxProjectVersionKeysPerRequest = 256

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

type projectVersionResolver interface {
	// FindProjectVersions reads one project's keys without the project row
	// lock. found maps each key that needs no create to its version, or to ""
	// to leave it unversioned; ignored counts the refused keys among them. A
	// key not in found must be created.
	FindProjectVersions(ctx context.Context, org, workspace, project string, keys []ProjectVersionKey) (found map[ProjectVersionKey]string, ignored int, err error)
	GetOrCreateProjectVersion(ctx context.Context, org, workspace, project, id, name string) (string, error)
}

type projectVersionEvalTagsResolver interface {
	GetOrCreateProjectVersionWithEvalTags(ctx context.Context, org, workspace, project, id, name string, evalTags []EvalTagInput) (string, int, error)
}

// ProjectVersionKey is one distinct version asked for in a request.
type ProjectVersionKey struct {
	Project string
	ID      string
	Name    string
}

func (k ProjectVersionKey) less(o ProjectVersionKey) bool {
	if k.Project != o.Project {
		return k.Project < o.Project
	}
	if k.ID != o.ID {
		return k.ID < o.ID
	}
	return k.Name < o.Name
}

// projectVersionKeyOf returns the version key of a resource stamped with
// projectID, or false when it asks for none or its project is an Observe one.
func projectVersionKeyOf(result *ResolveResult, projectID string, attrs pcommon.Map) (ProjectVersionKey, bool) {
	id, name := getStrAttr(attrs, "project_version_id"), getStrAttr(attrs, "project_version_name")
	if (id == "" && name == "") || result.ProjectTypeInWorkspace(result.WorkspaceID, projectID) == ProjectTypeObserve {
		return ProjectVersionKey{}, false
	}
	return ProjectVersionKey{Project: projectID, ID: id, Name: name}, true
}

// projectVersionKeyLimit is Config.MaxProjectVersionKeys; unset, zero or
// negative means MaxProjectVersionKeysPerRequest.
func (a *Authenticator) projectVersionKeyLimit() int {
	if a.cfg.MaxProjectVersionKeys > 0 {
		return a.cfg.MaxProjectVersionKeys
	}
	return MaxProjectVersionKeysPerRequest
}

// resolveProjectVersions resolves each distinct version key of the request
// once, from scoped, primary-backed reads without a lock, one batch per
// project. Invalid keys are ignored first; the rest are taken in key order,
// and those past projectVersionKeyLimit stay unversioned unread. When more than MaxNewProjectVersionsPerRequest are new,
// the first of them are created and ErrTooManyNewProjectVersions is returned.
// A key left unversioned maps to "". Each resource's key is read against the
// project the stamp gives it (resourceProjectID with the request's requests).
func (a *Authenticator) resolveProjectVersions(ctx context.Context, cacheKey string, result *ResolveResult, rss ptrace.ResourceSpansSlice, requests map[string]projectRequest) (map[ProjectVersionKey]string, error) {
	if a == nil {
		return nil, nil
	}
	set := make(map[ProjectVersionKey]struct{})
	evalTagAttrs := make(map[ProjectVersionKey]pcommon.Value)
	for i := 0; i < rss.Len(); i++ {
		attrs := rss.At(i).Resource().Attributes()
		projectID, ok := resourceProjectID(result, attrs, requests)
		if !ok || projectID == "" {
			continue
		}
		if k, ok := projectVersionKeyOf(result, projectID, attrs); ok {
			set[k] = struct{}{}
			if _, seen := evalTagAttrs[k]; !seen {
				if v, has := attrs.Get(resourceEvalTagsKey); has && hasNonEmptyEvalTagsValue(v) {
					evalTagAttrs[k] = v
				}
			}
		}
	}
	if len(set) == 0 {
		return nil, nil
	}
	resolved := make(map[ProjectVersionKey]string, len(set))
	ignored := 0
	keys := make([]ProjectVersionKey, 0, len(set))
	for k := range set {
		// Invalid input is ignored before the cap, so it cannot push valid keys past it.
		if _, err := projectVersionInput(k.ID, k.Name); err != nil {
			resolved[k] = ""
			ignored++
			continue
		}
		keys = append(keys, k)
	}
	sort.Slice(keys, func(i, j int) bool { return keys[i].less(keys[j]) })
	if limit := a.projectVersionKeyLimit(); len(keys) > limit {
		for _, k := range keys[limit:] {
			resolved[k] = ""
		}
		a.logger().Warn("project versions over the per-request cap left unversioned", "count", len(keys)-limit, "cap", limit)
		keys = keys[:limit]
	}
	if len(keys) == 0 {
		a.logger().Warn("project version ignored", "count", ignored)
		return resolved, nil
	}
	resolver, ok := a.projects.(projectVersionResolver)
	if !ok && a.pg != nil {
		resolver = a.pg
	}
	if resolver == nil {
		return nil, fmt.Errorf("%w: project version resolver unavailable", ErrProjectResolutionUnavailable)
	}
	// Auth revoked or replaced while the database was in flight: publish nothing.
	authChanged := func() bool { return a.cache.projectEntry(cacheKey, result) == nil }
	var missing []ProjectVersionKey // in key order
	for start, end := 0, 0; start < len(keys); start = end {
		for end = start + 1; end < len(keys) && keys[end].Project == keys[start].Project; end++ {
		}
		batch := keys[start:end]
		found, n, err := resolver.FindProjectVersions(ctx, result.OrgID, result.WorkspaceID, batch[0].Project, batch)
		if authChanged() {
			return nil, &ProjectAuthChangedError{}
		}
		if err != nil {
			return nil, fmt.Errorf("%w: resolve project version: %w", ErrProjectResolutionUnavailable, err)
		}
		ignored += n
		for _, k := range batch {
			if id, ok := found[k]; ok {
				resolved[k] = id
			} else {
				missing = append(missing, k)
			}
		}
	}
	tooMany := len(missing) > MaxNewProjectVersionsPerRequest
	if tooMany {
		missing = missing[:MaxNewProjectVersionsPerRequest]
	}
	evalTagsResolver, hasEvalTagsResolver := resolver.(projectVersionEvalTagsResolver)
	evalTagsSkipped := 0
	for _, k := range missing {
		var evalTags []EvalTagInput
		if raw, ok := evalTagAttrs[k]; ok {
			var skipped int
			evalTags, skipped = parseEvalTagsValue(raw)
			evalTagsSkipped += skipped
		}
		var id string
		var err error
		if hasEvalTagsResolver {
			var skipped int
			id, skipped, err = evalTagsResolver.GetOrCreateProjectVersionWithEvalTags(ctx, result.OrgID, result.WorkspaceID, k.Project, k.ID, k.Name, evalTags)
			evalTagsSkipped += skipped
		} else {
			id, err = resolver.GetOrCreateProjectVersion(ctx, result.OrgID, result.WorkspaceID, k.Project, k.ID, k.Name)
		}
		if authChanged() {
			return nil, &ProjectAuthChangedError{}
		}
		if errors.Is(err, ErrProjectVersionIgnored) {
			ignored++
			id, err = "", nil
		}
		if err != nil {
			return nil, fmt.Errorf("%w: resolve project version: %w", ErrProjectResolutionUnavailable, err)
		}
		resolved[k] = id
	}
	if ignored > 0 {
		a.logger().Warn("project version ignored", "count", ignored)
	}
	if evalTagsSkipped > 0 {
		a.logger().Warn("project version eval_tags skipped", "count", evalTagsSkipped)
	}
	if tooMany {
		return nil, ErrTooManyNewProjectVersions
	}
	return resolved, nil
}

// stampProjectVersion sets fi.project_version_id from the request's resolved
// versions, never from the producer. Observe projects stay unversioned.
func (a *Authenticator) stampProjectVersion(result *ResolveResult, projectID string, attrs pcommon.Map, versions map[ProjectVersionKey]string) error {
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

// projectVersionInput returns the canonical version id, or
// ErrProjectVersionIgnored for an invalid id or name.
func projectVersionInput(id, name string) (string, error) {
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
	return id, nil
}

// projectVersionsQuery reads, for one project, the versions with the given ids
// (any project, any state), the newest live version of each given name, and
// the newest live version, which numbers the next one.
const projectVersionsQuery = `
(SELECT 'id'::text, id::text, project_id::text, deleted FROM tracer_project_version WHERE id = ANY($2::text[]::uuid[]))
UNION ALL
(SELECT DISTINCT ON (name) 'name'::text, id::text, name::text, false FROM tracer_project_version
 WHERE project_id = $1 AND name = ANY($3::text[]) AND NOT deleted ORDER BY name, created_at DESC, id DESC)
UNION ALL
(SELECT 'previous'::text, id::text, version::text, false FROM tracer_project_version
 WHERE project_id = $1 AND NOT deleted ORDER BY created_at DESC, id DESC LIMIT 1)`

// FindProjectVersions looks keys of one project up as GetOrCreateProjectVersion
// does, without the project row lock: one read of the project row and one of
// its versions, on the primary so a version created moments ago is found. A
// key whose version could never be numbered is refused here, so it takes no
// create slot.
func (r *PGResolver) FindProjectVersions(ctx context.Context, orgID, workspaceID, projectID string, keys []ProjectVersionKey) (map[ProjectVersionKey]string, int, error) {
	found := make(map[ProjectVersionKey]string, len(keys))
	ignored := 0
	ids := make(map[ProjectVersionKey]string)
	var pending []ProjectVersionKey
	idList, names := []string{}, []string{}
	for _, k := range keys {
		id, err := projectVersionInput(k.ID, k.Name)
		if err != nil {
			found[k] = ""
			ignored++
			continue
		}
		pending = append(pending, k)
		if id != "" {
			ids[k] = id
			idList = append(idList, id)
		} else {
			names = append(names, k.Name)
		}
	}
	if len(pending) == 0 {
		return found, ignored, nil
	}
	ctx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	var traceType string
	err := r.write.QueryRow(ctx, `SELECT trace_type FROM tracer_project WHERE id=$1 AND organization_id=$2 AND workspace_id=$3 AND NOT deleted`,
		projectID, orgID, workspaceID).Scan(&traceType)
	if err != nil && !errors.Is(err, pgx.ErrNoRows) {
		return nil, 0, err
	}
	if err != nil || traceType != "experiment" { // Observe projects are unversioned
		if err != nil {
			ignored += len(pending)
		}
		for _, k := range pending {
			found[k] = ""
		}
		return found, ignored, nil
	}
	type versionRow struct {
		owner   string
		deleted bool
	}
	byID, byName, previous := make(map[string]versionRow), make(map[string]string), ""
	rows, err := r.write.Query(ctx, projectVersionsQuery, projectID, idList, names)
	if err != nil {
		return nil, 0, err
	}
	defer rows.Close()
	for rows.Next() {
		var kind, id, value string
		var deleted bool
		if err := rows.Scan(&kind, &id, &value, &deleted); err != nil {
			return nil, 0, err
		}
		switch kind {
		case "id":
			byID[id] = versionRow{owner: value, deleted: deleted}
		case "name":
			byName[value] = id
		case "previous":
			previous = value
		}
	}
	if err := rows.Err(); err != nil {
		return nil, 0, err
	}
	_, numberErr := nextProjectVersionNumber(previous)
	for _, k := range pending {
		if id, ok := ids[k]; ok {
			if v, ok := byID[id]; ok {
				if v.owner != projectID || v.deleted {
					found[k] = ""
					ignored++
				} else {
					found[k] = id
				}
				continue
			}
		} else if id, ok := byName[k.Name]; ok {
			found[k] = id
			continue
		}
		if numberErr != nil {
			found[k] = ""
			ignored++
		}
	}
	return found, ignored, nil
}

// GetOrCreateProjectVersion finds or creates the version row under the project
// row lock, which Django's select_for_update shares. A name-only request reuses
// the newest live version with that name instead of creating one per batch.
func (r *PGResolver) GetOrCreateProjectVersion(ctx context.Context, orgID, workspaceID, projectID, id, name string) (string, error) {
	created, _, err := r.GetOrCreateProjectVersionWithEvalTags(ctx, orgID, workspaceID, projectID, id, name, nil)
	return created, err
}

// GetOrCreateProjectVersionWithEvalTags finds or creates the version row under
// the project row lock, resolving eval_tags into CustomEvalConfig rows and
// persisting them on tracer_project_version when creating a new version.
// Existing versions are returned without modifying their eval_tags.
func (r *PGResolver) GetOrCreateProjectVersionWithEvalTags(ctx context.Context, orgID, workspaceID, projectID, id, name string, evalTags []EvalTagInput) (string, int, error) {
	if id == "" && name == "" {
		return "", 0, nil
	}
	id, err := projectVersionInput(id, name)
	if err != nil {
		return "", 0, err
	}
	ctx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	tx, err := r.write.BeginTx(ctx, pgx.TxOptions{IsoLevel: pgx.ReadCommitted}) // a waiter must see the prior holder's commit
	if err != nil {
		return "", 0, err
	}
	defer tx.Rollback(ctx)
	var traceType string
	err = tx.QueryRow(ctx, `SELECT trace_type FROM tracer_project WHERE id=$1 AND organization_id=$2 AND workspace_id=$3 AND NOT deleted FOR UPDATE`,
		projectID, orgID, workspaceID).Scan(&traceType)
	if errors.Is(err, pgx.ErrNoRows) {
		return "", 0, ErrProjectVersionIgnored
	}
	if err != nil || traceType != "experiment" { // Observe projects are unversioned
		return "", 0, err
	}
	if id != "" {
		var owner string
		var deleted bool
		err := tx.QueryRow(ctx, `SELECT project_id::text, deleted FROM tracer_project_version WHERE id=$1`, id).Scan(&owner, &deleted)
		if err == nil && (owner != projectID || deleted) {
			return "", 0, ErrProjectVersionIgnored
		} else if err == nil {
			return id, 0, nil
		} else if !errors.Is(err, pgx.ErrNoRows) {
			return "", 0, err
		}
	} else {
		var existing string
		err := tx.QueryRow(ctx, `SELECT id::text FROM tracer_project_version WHERE project_id=$1 AND name=$2 AND NOT deleted
 ORDER BY created_at DESC, id DESC LIMIT 1`, projectID, name).Scan(&existing)
		if err == nil {
			return existing, 0, nil
		} else if !errors.Is(err, pgx.ErrNoRows) {
			return "", 0, err
		}
		id = uuid.NewString()
	}
	var previous string
	err = tx.QueryRow(ctx, `SELECT version FROM tracer_project_version WHERE project_id=$1 AND NOT deleted ORDER BY created_at DESC, id DESC LIMIT 1`,
		projectID).Scan(&previous)
	if err != nil && !errors.Is(err, pgx.ErrNoRows) {
		return "", 0, err
	}
	version, err := nextProjectVersionNumber(previous)
	if err != nil {
		return "", 0, err
	}
	if name == "" {
		name = "Version " + version
	}
	config, err := defaultVersionTraceConfig()
	if err != nil {
		return "", 0, err
	}
	evalTagsJSON, skipped, err := resolveAndCreateEvalTags(ctx, tx, orgID, workspaceID, projectID, evalTags)
	if err != nil {
		return "", skipped, err
	}
	// clock_timestamp, not now(): a late lock holder must sort after the version it follows.
	var created string
	err = tx.QueryRow(ctx, `INSERT INTO tracer_project_version (id, project_id, name, version, start_time, metadata, eval_tags, config, created_at, updated_at, deleted)
 VALUES ($1, $2, $3, $4, clock_timestamp(), '{}'::jsonb, $5::jsonb, $6::jsonb, clock_timestamp(), clock_timestamp(), false)
 ON CONFLICT (id) DO NOTHING RETURNING id::text`, id, projectID, name, version, string(evalTagsJSON), string(config)).Scan(&created)
	if errors.Is(err, pgx.ErrNoRows) { // another project won this new id while we held only our own row lock
		return "", 0, ErrProjectVersionIgnored
	}
	if err != nil {
		return "", skipped, err
	}
	if err := tx.Commit(ctx); err != nil {
		return "", 0, err
	}
	return created, skipped, nil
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
