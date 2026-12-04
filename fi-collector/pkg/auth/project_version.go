package auth

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"
	"go.opentelemetry.io/collector/pdata/pcommon"
)

// ErrProjectVersionIgnored leaves a resource unversioned: the requested version
// is invalid, deleted, or outside the authenticated project. It carries no
// request values.
var ErrProjectVersionIgnored = errors.New("project version ignored")

type projectVersionResolver interface {
	GetOrCreateProjectVersion(ctx context.Context, org, workspace, project, id, name string) (string, error)
}

// stampProjectVersion sets fi.project_version_id from a scoped, primary-backed
// resolution, never from the producer. Observe projects stay unversioned.
func (a *Authenticator) stampProjectVersion(ctx context.Context, cacheKey string, result *ResolveResult, projectID string, attrs pcommon.Map) error {
	id, name := getStrAttr(attrs, "project_version_id"), getStrAttr(attrs, "project_version_name")
	if a == nil || (id == "" && name == "") || result.ProjectTypeInWorkspace(result.WorkspaceID, projectID) == ProjectTypeObserve {
		return nil
	}
	resolver, ok := a.projects.(projectVersionResolver)
	if !ok && a.pg != nil {
		resolver = a.pg
	}
	if resolver == nil {
		return fmt.Errorf("%w: project version resolver unavailable", ErrProjectResolutionUnavailable)
	}
	resolved, err := resolver.GetOrCreateProjectVersion(ctx, result.OrgID, result.WorkspaceID, projectID, id, name)
	// Auth revoked or replaced while the database was in flight: publish nothing.
	if current, present := result.GetProjectInWorkspace(result.WorkspaceID, getStrAttr(attrs, "project_name")); a.cache.projectEntry(cacheKey, result) == nil || !present || current != projectID {
		return &ProjectAuthChangedError{}
	}
	if errors.Is(err, ErrProjectVersionIgnored) {
		a.log.Warn("project version ignored")
		return nil
	}
	if err != nil {
		return fmt.Errorf("%w: resolve project version: %w", ErrProjectResolutionUnavailable, err)
	}
	if resolved != "" {
		attrs.PutStr("fi.project_version_id", resolved)
	}
	return nil
}

// GetOrCreateProjectVersion finds or creates the version row under the project
// row lock, which Django's select_for_update shares. A name-only request reuses
// the newest live version with that name instead of creating one per batch.
func (r *PGResolver) GetOrCreateProjectVersion(ctx context.Context, orgID, workspaceID, projectID, id, name string) (string, error) {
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
	tx, err := r.write.BeginTx(ctx, pgx.TxOptions{IsoLevel: pgx.ReadCommitted}) // a waiter must see the prior holder's commit
	if err != nil {
		return "", err
	}
	defer tx.Rollback(ctx)
	var traceType string
	err = tx.QueryRow(ctx, `SELECT trace_type FROM tracer_project WHERE id=$1 AND organization_id=$2 AND workspace_id=$3 AND NOT deleted FOR UPDATE`,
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
		err := tx.QueryRow(ctx, `SELECT project_id::text, deleted FROM tracer_project_version WHERE id=$1`, id).Scan(&owner, &deleted)
		if err == nil && (owner != projectID || deleted) {
			return "", ErrProjectVersionIgnored
		} else if err == nil {
			return id, nil
		} else if !errors.Is(err, pgx.ErrNoRows) {
			return "", err
		}
	} else {
		var existing string
		err := tx.QueryRow(ctx, `SELECT id::text FROM tracer_project_version WHERE project_id=$1 AND name=$2 AND NOT deleted
 ORDER BY created_at DESC, id DESC LIMIT 1`, projectID, name).Scan(&existing)
		if err == nil {
			return existing, nil
		} else if !errors.Is(err, pgx.ErrNoRows) {
			return "", err
		}
		id = uuid.NewString()
	}
	var previous string
	err = tx.QueryRow(ctx, `SELECT version FROM tracer_project_version WHERE project_id=$1 AND NOT deleted ORDER BY created_at DESC, id DESC LIMIT 1`,
		projectID).Scan(&previous)
	if err != nil && !errors.Is(err, pgx.ErrNoRows) {
		return "", err
	}
	version, err := nextProjectVersionNumber(previous)
	if err != nil {
		return "", err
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
