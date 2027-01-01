package auth

import (
	"context"
	"crypto/sha256"
	"errors"
	"fmt"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
	"github.com/jackc/pgx/v5/pgtype"
	"github.com/jackc/pgx/v5/pgxpool"
)

// ResolveResult is the cached output of a successful key validation.
// The Projects map is protected by mu for concurrent access.
type ResolveResult struct {
	OrgID       string
	WorkspaceID string
	UserID      string
	KeyType     string // "system", "user", "mcp", "ingest"
	// Immutable expiry accompanies the cache entry; nil means never expires.
	ExpiresAt *time.Time
	// SimulationAgent is the agent an "ingest" key names; its ID is empty for
	// every other key and for an ingest key made for no agent. It is set once
	// before the result is cached and never changed.
	SimulationAgent SimulationAgent
	// columnsMissing marks an ingest key read without the agent column, so
	// routing cannot know its agent.
	columnsMissing bool
	mu             sync.RWMutex
	Projects       map[string]string // project_name → project_id
	// typedProjects maps project_name → trace_type → project_id for every
	// live project a lookup found under the name, so a resource that names
	// its project_type reaches the project of that type
	// (GetProjectOfTypeInWorkspace).
	typedProjects map[string]map[string]string
	// projectTypes maps a project_id to its trace_type ("observe",
	// "experiment") for the projects whose type resolution learned. A
	// project missing here has an unknown type.
	projectTypes map[string]string
	// piiRedaction maps a project_id to its PII redaction setting for the
	// projects whose setting resolution or auto-create read. False is stored
	// too: a project missing here has an unknown setting.
	piiRedaction map[string]bool
	// finding is why routing refused this key's agent. It is kept under mu
	// for as long as this result is cached, so a refused agent costs no
	// database statement per request; a new result starts without one.
	finding *routeFinding
	// failed holds digests of names with deterministic value/check failures
	// until their retry time (failedProjectRetry).
	failed map[[sha256.Size]byte]time.Time
}

// Expired reports whether the key expires at or before now.
func (r *ResolveResult) Expired(now time.Time) bool {
	return r != nil && keyExpired(r.ExpiresAt, now)
}

func keyExpired(expiresAt *time.Time, now time.Time) bool {
	return expiresAt != nil && !expiresAt.After(now)
}

// failedProjectRetry is how long a project name with a permanent value failure is
// not tried again for the same key: its spans are dropped as unresolvable
// meanwhile. Only fixed-size SHA-256 digests and expiry times are retained,
// never request strings. maxFailedProjects also bounds the map allocation.
const (
	failedProjectRetry = time.Minute
	maxFailedProjects  = 4096
)

// markFailed records that creating name failed.
func (r *ResolveResult) markFailed(name string, now time.Time) {
	if validateProjectName(name, "project_name") != nil {
		return
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.failed == nil || len(r.failed) >= maxFailedProjects {
		for n, until := range r.failed {
			if !now.Before(until) {
				delete(r.failed, n)
			}
		}
		if r.failed == nil || len(r.failed) >= maxFailedProjects {
			r.failed = map[[sha256.Size]byte]time.Time{}
		}
	}
	r.failed[sha256.Sum256([]byte(name))] = now.Add(failedProjectRetry)
}

// SimulationAgent is what key validation reads about the agent of a sandbox
// key. A key whose agent row is gone has Deleted set and no OrgID.
type SimulationAgent struct {
	ID      string
	OrgID   string
	Deleted bool
}

// GetProject returns the project ID for a given name, thread-safe.
func (r *ResolveResult) GetProject(name string) (string, bool) {
	r.mu.RLock()
	defer r.mu.RUnlock()
	id, ok := r.Projects[name]
	return id, ok
}

// GetProjectInWorkspace refuses to read a project mapping through any scope
// other than the immutable workspace carried by this authentication result.
func (r *ResolveResult) GetProjectInWorkspace(workspaceID, name string) (string, bool) {
	if r == nil || workspaceID == "" || workspaceID != r.WorkspaceID {
		return "", false
	}
	return r.GetProject(name)
}

// GetProjectOfTypeInWorkspace returns the project a resource that names name
// and projectType resolves to. An Experiment resource needs an Experiment
// project: the one a lookup found for the name, else the name's own project
// when its recorded type is experiment. An Observe resource takes the Observe
// project a lookup found for the name, else the name's own project. Any other
// projectType takes the name's own project (GetProjectInWorkspace).
func (r *ResolveResult) GetProjectOfTypeInWorkspace(workspaceID, name, projectType string) (string, bool) {
	if r == nil || workspaceID == "" || workspaceID != r.WorkspaceID {
		return "", false
	}
	r.mu.RLock()
	defer r.mu.RUnlock()
	id, ok := r.Projects[name]
	switch projectType {
	case ProjectTypeExperiment:
		if typed := r.typedProjects[name][ProjectTypeExperiment]; typed != "" {
			return typed, true
		}
		if !ok || r.projectTypes[id] != ProjectTypeExperiment {
			return "", false
		}
	case ProjectTypeObserve:
		if typed := r.typedProjects[name][ProjectTypeObserve]; typed != "" {
			return typed, true
		}
	}
	return id, ok
}

// SetTypedProjectsInWorkspace records the project id of each trace_type found
// for a name, under the same workspace-scope proof as SetProjectsInWorkspace.
// Empty names, types and ids are skipped.
func (r *ResolveResult) SetTypedProjectsInWorkspace(workspaceID string, typed map[string]map[string]string) bool {
	if r == nil || workspaceID == "" || workspaceID != r.WorkspaceID {
		return false
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	for name, byType := range typed {
		for traceType, id := range byType {
			if name == "" || traceType == "" || id == "" {
				continue
			}
			if r.typedProjects == nil {
				r.typedProjects = make(map[string]map[string]string, len(typed))
			}
			if r.typedProjects[name] == nil {
				r.typedProjects[name] = make(map[string]string, len(byType))
			}
			r.typedProjects[name][traceType] = id
		}
	}
	return true
}

// SetProject sets a single project mapping, thread-safe.
func (r *ResolveResult) SetProject(name, id string) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.Projects[name] = id
}

// SetProjects merges multiple project mappings, thread-safe.
func (r *ResolveResult) SetProjects(projects map[string]string) {
	r.mu.Lock()
	defer r.mu.Unlock()
	for name, id := range projects {
		r.Projects[name] = id
	}
}

// SetProjectsInWorkspace merges only when the caller proves the same
// workspace scope as the authentication result.
func (r *ResolveResult) SetProjectsInWorkspace(workspaceID string, projects map[string]string) bool {
	if r == nil || workspaceID == "" || workspaceID != r.WorkspaceID {
		return false
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.Projects == nil {
		r.Projects = make(map[string]string, len(projects))
	}
	for name, id := range projects {
		r.Projects[name] = id
	}
	return true
}

// SetProjectTypesInWorkspace records trace_types by project id, under the
// same workspace-scope proof as SetProjectsInWorkspace. Empty types are
// skipped.
func (r *ResolveResult) SetProjectTypesInWorkspace(workspaceID string, types map[string]string) bool {
	if r == nil || workspaceID == "" || workspaceID != r.WorkspaceID {
		return false
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	for id, traceType := range types {
		if id == "" || traceType == "" {
			continue
		}
		if r.projectTypes == nil {
			r.projectTypes = make(map[string]string, len(types))
		}
		r.projectTypes[id] = traceType
	}
	return true
}

// ProjectTypeInWorkspace returns the recorded trace_type of projectID, or ""
// when it is unknown or the workspace is not this result's.
func (r *ResolveResult) ProjectTypeInWorkspace(workspaceID, projectID string) string {
	if r == nil || workspaceID == "" || workspaceID != r.WorkspaceID {
		return ""
	}
	r.mu.RLock()
	defer r.mu.RUnlock()
	return r.projectTypes[projectID]
}

// projectLookup is what one project lookup found: ids maps name → default
// project id, byType maps name → trace_type → project id, types maps project
// id → trace_type and piiRedaction maps project id → setting. A resolver that
// cannot read types or settings leaves those maps nil.
type projectLookup struct {
	ids          map[string]string
	byType       map[string]map[string]string
	types        map[string]string
	piiRedaction map[string]bool
}

// SetProjectPIIRedactionInWorkspace records PII redaction settings by project
// id, under the same workspace-scope proof as SetProjectsInWorkspace. A false
// setting is recorded like a true one.
func (r *ResolveResult) SetProjectPIIRedactionInWorkspace(workspaceID string, settings map[string]bool) bool {
	if r == nil || workspaceID == "" || workspaceID != r.WorkspaceID {
		return false
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	for id, enabled := range settings {
		if id == "" {
			continue
		}
		if r.piiRedaction == nil {
			r.piiRedaction = make(map[string]bool, len(settings))
		}
		r.piiRedaction[id] = enabled
	}
	return true
}

// ProjectPIIRedactionInWorkspace returns the recorded PII redaction setting of
// projectID. The setting is required, not a hint: when it is unknown, or the
// workspace is not this result's, it returns ErrProjectResolutionUnavailable
// so the batch is retried rather than written under a guessed setting.
//
// Serving a last-known setting after a failed lookup is deferred; until then
// an unknown setting always fails.
func (r *ResolveResult) ProjectPIIRedactionInWorkspace(workspaceID, projectID string) (bool, error) {
	if r == nil || workspaceID == "" || workspaceID != r.WorkspaceID || projectID == "" {
		return false, fmt.Errorf("%w: project PII redaction setting out of scope", ErrProjectResolutionUnavailable)
	}
	r.mu.RLock()
	defer r.mu.RUnlock()
	enabled, ok := r.piiRedaction[projectID]
	if !ok {
		return false, fmt.Errorf("%w: project PII redaction setting unknown", ErrProjectResolutionUnavailable)
	}
	return enabled, nil
}

// MissingProjectsInWorkspace prevents a cached name from one workspace from
// satisfying a lookup for another workspace.
func (r *ResolveResult) MissingProjectsInWorkspace(workspaceID string, names []string) ([]string, bool) {
	if r == nil || workspaceID == "" || workspaceID != r.WorkspaceID {
		return nil, false
	}
	return r.MissingProjects(names), true
}

// missingProjectsInWorkspace is MissingProjectsInWorkspace that also returns
// a cached name whose request the cached projects cannot answer
// (projectRequest.lookup), under the same workspace-scope proof.
func (r *ResolveResult) missingProjectsInWorkspace(workspaceID string, names []string, requests map[string]projectRequest) ([]string, bool) {
	if r == nil || workspaceID == "" || workspaceID != r.WorkspaceID {
		return nil, false
	}
	return r.missingProjects(names, requests), true
}

// ProjectIDsInWorkspace snapshots the ids of the visible projects that were
// resolved through this authentication result. The server uses it as an
// in-memory sidecar proof before handing canonical rows to the optional
// property writer. A project under a reserved hidden name is left out.
func (r *ResolveResult) ProjectIDsInWorkspace(workspaceID string) (map[string]struct{}, bool) {
	return r.projectIDsInWorkspace(workspaceID, false)
}

// HiddenProjectIDsInWorkspace snapshots the ids of the projects resolved under
// a reserved hidden name, which never feed the catalog or the notifier.
func (r *ResolveResult) HiddenProjectIDsInWorkspace(workspaceID string) (map[string]struct{}, bool) {
	return r.projectIDsInWorkspace(workspaceID, true)
}

func (r *ResolveResult) projectIDsInWorkspace(workspaceID string, hidden bool) (map[string]struct{}, bool) {
	if r == nil || workspaceID == "" || workspaceID != r.WorkspaceID {
		return nil, false
	}
	r.mu.RLock()
	defer r.mu.RUnlock()
	result := make(map[string]struct{}, len(r.Projects))
	for name, id := range r.Projects {
		if id != "" && isReservedProjectName(name) == hidden {
			result[id] = struct{}{}
		}
	}
	// A project reached by its type is resolved through this result as well.
	for name, byType := range r.typedProjects {
		if isReservedProjectName(name) != hidden {
			continue
		}
		for _, id := range byType {
			if id != "" {
				result[id] = struct{}{}
			}
		}
	}
	return result, true
}

// MissingProjects returns project names not yet in the map, thread-safe,
// leaving out names whose permanent value failure was less than failedProjectRetry
// ago.
func (r *ResolveResult) MissingProjects(names []string) []string {
	return r.missingProjects(names, nil)
}

// missingProjects also returns a cached name whose request the cached
// projects cannot answer (projectRequest.lookup).
func (r *ResolveResult) missingProjects(names []string, requests map[string]projectRequest) []string {
	r.mu.RLock()
	defer r.mu.RUnlock()
	now := time.Now()
	var missing []string
	for _, name := range names {
		if _, ok := r.Projects[name]; ok && !requests[name].lookup {
			continue
		}
		if until, failed := r.failed[sha256.Sum256([]byte(name))]; failed && now.Before(until) {
			continue
		}
		missing = append(missing, name)
	}
	return missing
}

// DeleteProjectByID removes every name mapped to projectID, thread-safe.
// Matching by id (not name) stays correct across orgs and same-name recreates.
func (r *ResolveResult) DeleteProjectByID(projectID string) bool {
	r.mu.Lock()
	defer r.mu.Unlock()
	removed := false
	for name, id := range r.Projects {
		if id == projectID {
			delete(r.Projects, name)
			removed = true
		}
	}
	for name, byType := range r.typedProjects {
		for traceType, id := range byType {
			if id == projectID {
				delete(byType, traceType)
				removed = true
			}
		}
		if len(byType) == 0 {
			delete(r.typedProjects, name)
		}
	}
	delete(r.projectTypes, projectID)
	delete(r.piiRedaction, projectID)
	return removed
}

// PGResolver validates API keys and resolves projects directly against PG.
type PGResolver struct {
	read  *pgxpool.Pool
	write *pgxpool.Pool
	// columns picks the key statement; nil behaves as "not checked yet", which
	// reads keys without the agent column.
	columns *routingColumns
	// hashRetryAtUnixNano rate-limits probes for accounts_orgapikey.secret_key_hash
	// before migration 0044 has been applied.
	hashRetryAtUnixNano      atomic.Int64
	scopeRetryAtUnixNano     atomic.Int64
	retiredAtRetryAtUnixNano atomic.Int64
	matcher                  *secretMatcher
}

// NewPGResolver opens read and write connection pools.
func NewPGResolver(ctx context.Context, cfg Config) (*PGResolver, error) {
	cfg.defaults()
	matcher, err := newSecretMatcher(cfg.APISecretPepper, cfg.APISecretPeppersRetired)
	if err != nil {
		return nil, err
	}

	readCfg, err := pgxpool.ParseConfig(cfg.PGRead)
	if err != nil {
		return nil, fmt.Errorf("parse pg_read: %w", err)
	}
	readCfg.MaxConns = int32(cfg.PGPoolRead)

	readPool, err := pgxpool.NewWithConfig(ctx, readCfg)
	if err != nil {
		return nil, fmt.Errorf("connect pg_read: %w", err)
	}

	var writePool *pgxpool.Pool
	if cfg.PGWrite == cfg.PGRead {
		writePool = readPool
	} else {
		writeCfg, err := pgxpool.ParseConfig(cfg.PGWrite)
		if err != nil {
			readPool.Close()
			return nil, fmt.Errorf("parse pg_write: %w", err)
		}
		writeCfg.MaxConns = int32(cfg.PGPoolWrite)
		writePool, err = pgxpool.NewWithConfig(ctx, writeCfg)
		if err != nil {
			readPool.Close()
			return nil, fmt.Errorf("connect pg_write: %w", err)
		}
	}

	return &PGResolver{read: readPool, write: writePool, matcher: matcher}, nil
}

// ReadPool returns the read connection pool.
func (r *PGResolver) ReadPool() *pgxpool.Pool { return r.read }

// Close releases both connection pools.
func (r *PGResolver) Close() {
	if r.write != r.read {
		r.write.Close()
	}
	r.read.Close()
}

const encryptedSecretPrefix = "enc::"

func isLowerHex(s string, expectedLen int) bool {
	if len(s) != expectedLen {
		return false
	}
	for i := 0; i < len(s); i++ {
		c := s[i]
		if !((c >= '0' && c <= '9') || (c >= 'a' && c <= 'f')) {
			return false
		}
	}
	return true
}

func (r *PGResolver) secretMatcher() *secretMatcher {
	if r != nil && r.matcher != nil {
		return r.matcher
	}
	return &secretMatcher{}
}

const ownerMemberActiveSQL = `COALESCE(
		         k.user_id IS NULL
		         OR (
		           u.is_active = true
		           AND (
		             EXISTS (
		               SELECT 1 FROM accounts_organization_membership m
		               WHERE m.user_id = k.user_id
		                 AND m.organization_id = k.organization_id
		                 AND m.is_active = true
		                 AND m.deleted = false
		             )
		             OR (
		               u.organization_id = k.organization_id
		               AND NOT EXISTS (
		                 SELECT 1 FROM accounts_organization_membership m2
		                 WHERE m2.user_id = k.user_id
		                   AND m2.organization_id = k.organization_id
		               )
		             )
		           )
		         ),
		         false
		       ) AS owner_member_active`

const keyScopeFull = "full"

// keyScopeAllowsIngest reports whether an OrgApiKey scope permits OTLP
// ingestion. NULL, empty string, and "full" represent full access (matching
// Python's pre-migration and default semantics); any narrower scope such as
// "observe:read" or "evaluations:run" is refused as an invalid key.
func keyScopeAllowsIngest(scope *string) bool {
	return scope == nil || *scope == "" || *scope == keyScopeFull
}

// buildValidateKeyQuery constructs the validate-key SELECT statement for the
// active set of optional columns. The joins are left joins so that unbound
// keys and system keys whose workspace is unusable resolve the default
// workspace, expired keys retain ErrKeyExpired, and a key whose agent row was
// deleted is told apart from an invalid key.
func buildValidateKeyQuery(withAgent, withHash, withScope, withRetiredAt bool) string {
	var cols strings.Builder
	cols.WriteString("k.organization_id, k.workspace_id, k.user_id, k.type, k.enabled, k.expires_at,\n")
	cols.WriteString("\t\t       w.id, w.organization_id, w.is_active, w.deleted,\n")
	cols.WriteString("\t\t       " + ownerMemberActiveSQL)
	if withAgent {
		cols.WriteString(",\n\t\t       k.simulation_agent_id, a.organization_id, a.deleted")
	}
	if withHash {
		cols.WriteString(",\n\t\t       k.secret_key, COALESCE(k.secret_key_hash, '')")
	}
	if withScope {
		cols.WriteString(",\n\t\t       k.scope")
	}
	if withRetiredAt {
		cols.WriteString(",\n\t\t       k.retired_at")
	}

	var joins strings.Builder
	joins.WriteString("FROM accounts_orgapikey k\n")
	joins.WriteString("\t\tLEFT JOIN accounts_workspace w\n\t\t  ON w.id = k.workspace_id\n")
	joins.WriteString("\t\tLEFT JOIN accounts_user u\n\t\t  ON u.id = k.user_id")
	if withAgent {
		joins.WriteString("\n\t\tLEFT JOIN simulate_agent_definition a\n\t\t  ON a.id = k.simulation_agent_id AND k.type = 'ingest'")
	}

	where := "WHERE k.api_key = $1 AND k.secret_key = $2"
	if withHash {
		where = "WHERE k.api_key = $1"
	}

	return "SELECT " + cols.String() + "\n\t\t" + joins.String() + "\n\t\t" + where + "\n\t\t  AND k.deleted = false\n\t\tLIMIT 1"
}

var validateKeyQueries = func() [16]string {
	var q [16]string
	for mask := 0; mask < 16; mask++ {
		q[mask] = buildValidateKeyQuery(
			mask&1 != 0,
			mask&2 != 0,
			mask&4 != 0,
			mask&8 != 0,
		)
	}
	return q
}()

func validateKeyQueryFor(withAgent, withHash, withScope, withRetiredAt bool) string {
	mask := 0
	if withAgent {
		mask |= 1
	}
	if withHash {
		mask |= 2
	}
	if withScope {
		mask |= 4
	}
	if withRetiredAt {
		mask |= 8
	}
	return validateKeyQueries[mask]
}

const systemKeyFounderQuery = `
		SELECT u.is_active,
		       EXISTS(
		           SELECT 1 FROM accounts_organization_membership m
		           WHERE m.user_id = u.id AND m.organization_id = $1
		             AND m.is_active = true AND m.deleted = false
		       )
		FROM accounts_user u
		WHERE u.organization_id = $1
		ORDER BY u.created_at, u.id
		LIMIT 1`

// ownerGrantSource is the collector's one rule for which workspace grants g of
// $1 user count in $2 org, for bound and unbound keys: active grants linked to
// the user's active org membership m, or unlinked, as Django's
// _key_workspace_permissions (accounts/authentication.py) reads them. With no
// active membership row no grant counts. workspaceGrantWritable then decides
// whether a counted grant is writable.
const ownerGrantSource = `
		FROM accounts_workspacemembership g
		JOIN accounts_organization_membership m
		  ON m.user_id = g.user_id AND m.user_id = $1 AND m.organization_id = $2
		 AND m.is_active = true AND m.deleted = false
		 AND (g.organization_membership_id = m.id OR g.organization_membership_id IS NULL)
		 AND g.is_active = true AND g.deleted = false`

// ownerWorkspaceGrantQuery reads, for $1 user, $2 org, $3 workspace, the
// counted grant's role and level (see ownerGrantSource).
const ownerWorkspaceGrantQuery = `
		SELECT COALESCE(g.role, ''), g.level` + ownerGrantSource + `
		WHERE g.workspace_id = $3
		LIMIT 1`

// ownerWorkspaceGrantLegacyQuery is ownerWorkspaceGrantQuery for a schema
// without accounts_workspacemembership.level.
const ownerWorkspaceGrantLegacyQuery = `
		SELECT COALESCE(g.role, '')` + ownerGrantSource + `
		WHERE g.workspace_id = $3
		LIMIT 1`

func (r *PGResolver) shouldQueryScope(nowUnixNano int64) bool {
	if r.columns != nil {
		return r.columns.scopeState() != columnsMissing
	}
	return nowUnixNano >= r.scopeRetryAtUnixNano.Load()
}

func (r *PGResolver) markScopeMissing() {
	if r.columns != nil {
		r.columns.setScope(columnsMissing)
	} else {
		r.scopeRetryAtUnixNano.Store(time.Now().Add(columnRetryInterval).UnixNano())
	}
}

func (r *PGResolver) shouldQueryRetiredAt(nowUnixNano int64) bool {
	if r.columns != nil {
		return r.columns.retiredAtState() != columnsMissing
	}
	return nowUnixNano >= r.retiredAtRetryAtUnixNano.Load()
}

func (r *PGResolver) markRetiredAtMissing() {
	if r.columns != nil {
		r.columns.setRetiredAt(columnsMissing)
	} else {
		r.retiredAtRetryAtUnixNano.Store(time.Now().Add(columnRetryInterval).UnixNano())
	}
}

// ValidateKey checks an API key pair and returns the associated org context.
// Returns nil, nil for unknown/disabled/scoped/retired keys and ErrKeyExpired
// for expired keys.
// Do not filter enabled in SQL: auto-disabled expired keys retain their error.
func (r *PGResolver) ValidateKey(ctx context.Context, apiKey, secretKey string) (*ResolveResult, error) {
	now := time.Now().UnixNano()
	withAgent := r.columns.state() == columnsPresent
	withHash := now >= r.hashRetryAtUnixNano.Load()
	withScope := r.shouldQueryScope(now)
	withRetiredAt := r.shouldQueryRetiredAt(now)

	for {
		res, err := r.validateKey(ctx, apiKey, secretKey, withAgent, withHash, withScope, withRetiredAt)
		if !isUndefinedColumn(err) {
			return res, err
		}
		dropped := false
		if missingCol := undefinedColumnName(err); missingCol != "" {
			switch missingCol {
			case "simulation_agent_id":
				if withAgent {
					withAgent = false
					r.columns.set(columnsMissing)
					dropped = true
				}
			case "secret_key_hash":
				if withHash {
					withHash = false
					r.hashRetryAtUnixNano.Store(time.Now().Add(columnRetryInterval).UnixNano())
					dropped = true
				}
			case "scope":
				if withScope {
					withScope = false
					r.markScopeMissing()
					dropped = true
				}
			case "retired_at":
				if withRetiredAt {
					withRetiredAt = false
					r.markRetiredAtMissing()
					dropped = true
				}
			}
		}
		if dropped {
			continue
		}
		switch {
		case withScope:
			withScope = false
			r.markScopeMissing()
		case withRetiredAt:
			withRetiredAt = false
			r.markRetiredAtMissing()
		case withAgent:
			withAgent = false
			r.columns.set(columnsMissing)
		case withHash:
			withHash = false
			r.hashRetryAtUnixNano.Store(time.Now().Add(columnRetryInterval).UnixNano())
		default:
			return res, err
		}
	}
}

func isUndefinedColumn(err error) bool {
	var pgErr *pgconn.PgError
	return errors.As(err, &pgErr) && pgErr.Code == "42703"
}

func isUndefinedTable(err error) bool {
	var pgErr *pgconn.PgError
	return errors.As(err, &pgErr) && pgErr.Code == "42P01"
}

const (
	orgLevelViewer   = 1
	orgLevelOperator = 2
	orgLevelMember   = 3
	orgLevelAdmin    = 8
	orgLevelOwner    = 15
)

// orgMembershipLevel mirrors Django's OrganizationMembership.level_or_legacy.
// Unknown or viewer roles fail closed at orgLevelViewer.
func orgMembershipLevel(role string, level *int) int {
	normalized := strings.ToLower(strings.TrimSpace(role))
	if level != nil {
		if *level == orgLevelAdmin && normalized == "workspace_admin" {
			return orgLevelMember
		}
		return *level
	}
	switch normalized {
	case "owner":
		return orgLevelOwner
	case "admin":
		return orgLevelAdmin
	case "member", "workspace_admin", "workspace admin", "workspace_member", "workspace member":
		return orgLevelMember
	case "operator", "workspace_operator", "workspace operator":
		return orgLevelOperator
	case "viewer", "workspace_viewer", "workspace viewer":
		return orgLevelViewer
	default:
		return orgLevelViewer
	}
}

func workspaceSeatTextLevel(role string) int {
	switch strings.ToLower(strings.TrimSpace(role)) {
	case "owner", "admin", "workspace_admin", "workspace admin":
		return orgLevelAdmin
	case "member", "workspace_member", "workspace member":
		return orgLevelMember
	case "operator", "workspace_operator", "workspace operator":
		return orgLevelOperator
	default:
		return orgLevelViewer
	}
}

// workspaceMembershipWritable mirrors Django's effective_seat_level write check:
// effective level is min(level, seat_text_level(role)), so either a lowered role
// string or a lowered stored level makes the seat read-only, and unknown role
// strings fail closed.
func workspaceMembershipWritable(role string, level *int) bool {
	effective := workspaceSeatTextLevel(role)
	if level != nil && *level < effective {
		effective = *level
	}
	return effective > orgLevelViewer
}

// grantWriteRoles is RolePermissions.WRITE_ACCESS_ROLES (tfc/constants/roles.py).
var grantWriteRoles = map[string]bool{
	"Owner": true, "Admin": true, "Member": true,
	"workspace_admin": true, "workspace_member": true,
}

// workspaceGrantWritable is the collector's one rule for whether a counted
// workspace grant (ownerGrantSource) lets a personal key below org Admin
// write, for bound and unbound keys.
// It is Django's grant rule in _key_workspace_permissions
// (accounts/authentication.py): level Viewer is read-only, Member and Admin
// are writable, any other level (or none) is writable when the role is in
// WRITE_ACCESS_ROLES. A role text that caps a stale level below writable
// (workspaceMembershipWritable) also makes it read-only.
func workspaceGrantWritable(role string, level *int) bool {
	if !workspaceMembershipWritable(role, level) {
		return false
	}
	if level != nil {
		switch *level {
		case orgLevelViewer:
			return false
		case orgLevelMember, orgLevelAdmin:
			return true
		}
	}
	return grantWriteRoles[role]
}

const personalKeyOrgRoleWithLevelQuery = `
		SELECT m.role, m.level
		FROM accounts_organization_membership m
		WHERE m.user_id = $1
		  AND m.organization_id = $2
		  AND m.is_active = true
		  AND m.deleted = false
		LIMIT 1`

const personalKeyOrgRoleLegacyQuery = `
		SELECT m.role
		FROM accounts_organization_membership m
		WHERE m.user_id = $1
		  AND m.organization_id = $2
		  AND m.is_active = true
		  AND m.deleted = false
		LIMIT 1`

// personalKeyWorkspacesWithLevelQuery lists, for $1 user and $2 org, the
// active workspaces of org with a counted grant (see ownerGrantSource),
// default workspace first.
const personalKeyWorkspacesWithLevelQuery = `
		SELECT w.id, COALESCE(g.role, ''), g.level` + ownerGrantSource + `
		JOIN accounts_workspace w ON w.id = g.workspace_id
		WHERE w.organization_id = $2
		  AND w.is_active = true
		  AND w.deleted = false
		ORDER BY w.is_default DESC, w.created_at ASC, w.id ASC`

// personalKeyWorkspacesLegacyQuery is personalKeyWorkspacesWithLevelQuery for
// a schema without accounts_workspacemembership.level.
const personalKeyWorkspacesLegacyQuery = `
		SELECT w.id, COALESCE(g.role, '')` + ownerGrantSource + `
		JOIN accounts_workspace w ON w.id = g.workspace_id
		WHERE w.organization_id = $2
		  AND w.is_active = true
		  AND w.deleted = false
		ORDER BY w.is_default DESC, w.created_at ASC, w.id ASC`

func (r *PGResolver) resolvePersonalKeyOrgLevel(ctx context.Context, pool *pgxpool.Pool, userID, orgID string) (int, bool, error) {
	var role string
	var level *int
	err := pool.QueryRow(ctx, personalKeyOrgRoleWithLevelQuery, userID, orgID).Scan(&role, &level)
	if err == nil {
		return orgMembershipLevel(role, level), true, nil
	}
	if err == pgx.ErrNoRows {
		return orgLevelMember, false, nil
	}
	if !isUndefinedColumn(err) {
		return 0, false, err
	}

	err = pool.QueryRow(ctx, personalKeyOrgRoleLegacyQuery, userID, orgID).Scan(&role)
	if err == nil {
		return orgMembershipLevel(role, nil), true, nil
	}
	if err == pgx.ErrNoRows || isUndefinedColumn(err) {
		return orgLevelMember, false, nil
	}
	return 0, false, err
}

func (r *PGResolver) resolvePersonalKeyDefaultWorkspace(ctx context.Context, pool *pgxpool.Pool, userID, orgID string) (string, bool, error) {
	rows, err := pool.Query(ctx, personalKeyWorkspacesWithLevelQuery, userID, orgID)
	hasLevel := true
	if isUndefinedColumn(err) {
		hasLevel = false
		rows, err = pool.Query(ctx, personalKeyWorkspacesLegacyQuery, userID, orgID)
	}
	if err != nil {
		if isUndefinedTable(err) {
			return "", false, nil
		}
		return "", false, err
	}
	defer rows.Close()

	for rows.Next() {
		var wsID, role string
		var level *int
		if hasLevel {
			if err := rows.Scan(&wsID, &role, &level); err != nil {
				return "", false, err
			}
		} else {
			if err := rows.Scan(&wsID, &role); err != nil {
				return "", false, err
			}
		}
		if workspaceGrantWritable(role, level) {
			return wsID, true, nil
		}
	}
	if err := rows.Err(); err != nil {
		return "", false, err
	}
	return "", false, nil
}

func undefinedColumnName(err error) string {
	var pgErr *pgconn.PgError
	if !errors.As(err, &pgErr) || pgErr.Code != "42703" {
		return ""
	}
	msg := pgErr.Message
	for _, col := range []string{"scope", "retired_at", "simulation_agent_id", "secret_key_hash"} {
		if strings.Contains(msg, "k."+col+" ") ||
			strings.Contains(msg, `"`+col+`"`) ||
			strings.HasSuffix(msg, "k."+col) {
			return col
		}
	}
	return ""
}

// credentialPool returns the primary pool for credential state validation so
// revocation checks read committed state even when a read replica lags.
func (r *PGResolver) credentialPool() *pgxpool.Pool {
	if r.write != nil {
		return r.write
	}
	return r.read
}

func (r *PGResolver) validateKey(ctx context.Context, apiKey, secretKey string, withAgent, withHash, withScope, withRetiredAt bool) (*ResolveResult, error) {
	var orgID, keyType string
	var rowSecret, rowSecretHash string
	var workspaceID, userID *string
	var wsRowID, wsOrgID *string
	var wsActive, wsDeleted *bool
	var agentID, agentOrgID *string
	var agentDeleted *bool
	var scope *string
	var retiredAt *time.Time
	var enabled bool
	var ownerMemberActive bool
	var expiresAt *time.Time

	query := validateKeyQueryFor(withAgent, withHash, withScope, withRetiredAt)
	args := []any{apiKey}
	if !withHash {
		args = append(args, secretKey)
	}
	dest := []any{
		&orgID, &workspaceID, &userID, &keyType, &enabled, &expiresAt,
		&wsRowID, &wsOrgID, &wsActive, &wsDeleted, &ownerMemberActive,
	}
	if withAgent {
		dest = append(dest, &agentID, &agentOrgID, &agentDeleted)
	}
	if withHash {
		dest = append(dest, &rowSecret, &rowSecretHash)
	}
	if withScope {
		dest = append(dest, &scope)
	}
	if withRetiredAt {
		dest = append(dest, &retiredAt)
	}

	pool := r.credentialPool()
	err := pool.QueryRow(ctx, query, args...).Scan(dest...)
	if err != nil {
		if err == pgx.ErrNoRows {
			r.secretMatcher().dummyVerify(secretKey)
			return nil, nil // invalid key
		}
		return nil, fmt.Errorf("validate key: %w", err)
	}
	if withHash && !r.secretMatcher().verify(rowSecret, rowSecretHash, secretKey) {
		return nil, nil
	}
	// A coding agent's or RL trainer's key reads as an invalid key here, whichever
	// statement read it.
	if keyType == keyTypeCodingAgent || keyType == keyTypeRLTrainer {
		return nil, nil
	}

	if keyExpired(expiresAt, time.Now()) {
		return nil, ErrKeyExpired
	}
	if !enabled || !ownerMemberActive {
		return nil, nil
	}
	if withRetiredAt && retiredAt != nil {
		return nil, nil
	}
	if withScope && !keyScopeAllowsIngest(scope) {
		return nil, nil
	}
	if keyType == "system" {
		ok, err := r.systemKeyFounderActive(ctx, pool, orgID)
		if err != nil {
			return nil, fmt.Errorf("validate system key founder: %w", err)
		}
		if !ok {
			return nil, nil
		}
	}

	personalKey := userID != nil && *userID != "" && keyType != keyTypeSystem
	orgLevel := orgLevelMember
	if personalKey {
		var hasMembership bool
		orgLevel, hasMembership, err = r.resolvePersonalKeyOrgLevel(ctx, pool, *userID, orgID)
		if err != nil {
			return nil, fmt.Errorf("validate key organization role: %w", err)
		}
		if hasMembership && orgLevel <= orgLevelViewer {
			return nil, nil
		}
	}

	// A key bound to a workspace that is missing, inactive, soft-deleted or in
	// another organization is invalid. The system key is the exception: its
	// workspace is only a default, so it falls back to the organization's
	// default workspace, as the API does.
	effectiveWorkspace := ""
	bound := workspaceID != nil && *workspaceID != ""
	if bound && boundWorkspaceUsable(orgID, wsRowID, wsOrgID, wsActive, wsDeleted) {
		// A personal key bound to a workspace writes only while its owner may
		// write there: as org Admin or Owner, or with a writable grant on it.
		// System keys act as the org founder (checked above).
		if personalKey && orgLevel < orgLevelAdmin {
			ok, gErr := r.ownerCanWriteWorkspace(ctx, pool, orgID, *userID, *workspaceID)
			if gErr != nil {
				// %v, not %w: an undefined-column error from this query must not
				// reach the key-column fallback in ValidateKey.
				return nil, fmt.Errorf("validate key workspace grant: %v", gErr)
			}
			if !ok {
				return nil, nil
			}
		}
		effectiveWorkspace = *workspaceID
	} else if bound && keyType != keyTypeSystem {
		return nil, nil
	} else if personalKey && orgLevel < orgLevelAdmin {
		wsID, ok, err := r.resolvePersonalKeyDefaultWorkspace(ctx, pool, *userID, orgID)
		if err != nil {
			// %v, as for the bound grant check above.
			return nil, fmt.Errorf("validate key workspace membership: %v", err)
		}
		if !ok {
			return nil, nil
		}
		effectiveWorkspace = wsID
	} else {
		effectiveWorkspace, err = r.resolveDefaultWorkspace(ctx, orgID)
		if err != nil {
			return nil, fmt.Errorf("validate key workspace: %w", err)
		}
	}
	res := &ResolveResult{
		OrgID: orgID, WorkspaceID: effectiveWorkspace,
		KeyType: keyType, ExpiresAt: expiresAt, Projects: make(map[string]string),
	}
	if userID != nil {
		res.UserID = *userID
	}
	if keyType == keyTypeIngest {
		if !withAgent {
			res.columnsMissing = true
		} else if agentID != nil && *agentID != "" {
			res.SimulationAgent = SimulationAgent{ID: *agentID}
			if agentOrgID != nil {
				res.SimulationAgent.OrgID = *agentOrgID
			}
			// No agent row (hard-deleted) reads as deleted.
			res.SimulationAgent.Deleted = agentOrgID == nil || agentDeleted == nil || *agentDeleted
		}
	}
	return res, nil
}

// systemKeyFounderActive reports whether a system key of orgID may be used.
// It refuses the key only when the org's founding user (the earliest user
// whose own organization is orgID) exists and is deactivated or no longer an
// active member. An org with no such user, for example one created through
// "create additional organization" by a user whose own organization is
// another org, keeps its system key accepted as before this check existed.
// Django's system_key_user refuses that case for API calls; the collector
// deliberately does not, so OTLP ingestion for those orgs keeps working.
// It reads the same pool as the key itself, so a lagging replica cannot
// accept a key whose founder was just deactivated.
func (r *PGResolver) systemKeyFounderActive(ctx context.Context, pool *pgxpool.Pool, orgID string) (bool, error) {
	var isActive, hasActiveMembership bool
	err := pool.QueryRow(ctx, systemKeyFounderQuery, orgID).Scan(
		&isActive, &hasActiveMembership,
	)
	if err != nil {
		if err == pgx.ErrNoRows {
			return true, nil
		}
		return false, err
	}
	return isActive && hasActiveMembership, nil
}

// ownerCanWriteWorkspace reports whether userID, below org Admin, may write
// to workspaceID of orgID through a grant (see ownerWorkspaceGrantQuery),
// decided by workspaceGrantWritable. No grant, or no grant table, is no write
// access; a schema without the grant level column reads the role only, as
// resolvePersonalKeyDefaultWorkspace does. It reads the same pool as the key.
func (r *PGResolver) ownerCanWriteWorkspace(ctx context.Context, pool *pgxpool.Pool, orgID, userID, workspaceID string) (bool, error) {
	var role string
	var level *int
	err := pool.QueryRow(ctx, ownerWorkspaceGrantQuery, userID, orgID, workspaceID).Scan(&role, &level)
	if isUndefinedColumn(err) {
		err = pool.QueryRow(ctx, ownerWorkspaceGrantLegacyQuery, userID, orgID, workspaceID).Scan(&role)
	}
	if err == pgx.ErrNoRows || isUndefinedTable(err) {
		return false, nil
	}
	if err != nil {
		return false, err
	}
	return workspaceGrantWritable(role, level), nil
}

// projectPIIRedactionExpr reads a tracer_project row's PII redaction setting,
// metadata["pii_redaction_enabled"], as a non-null bool computed the way the
// Python ingest path computes it: metadata is read as `metadata or {}`, then
// the setting is bool(metadata.get("pii_redaction_enabled", False)). When
// that lookup raises, Python redacts the project, so such a row reads true.
// So:
//   - NULL metadata, or metadata that is JSON null, false, 0, "" or []: false
//   - any other metadata that is not an object (Python's lookup raises): true
//   - an object without the key, or with a JSON null value: false
//   - a JSON boolean value: its value
//   - a string value: true unless empty, so the string "false" is true
//   - a number value: true unless zero
//   - an array or object value: true unless empty
const projectPIIRedactionExpr = `
		CASE
		  WHEN jsonb_typeof(metadata) = 'object' THEN
		    CASE jsonb_typeof(metadata -> 'pii_redaction_enabled')
		      WHEN 'boolean' THEN metadata -> 'pii_redaction_enabled' = 'true'::jsonb
		      WHEN 'string' THEN metadata -> 'pii_redaction_enabled' <> '""'::jsonb
		      WHEN 'number' THEN (metadata ->> 'pii_redaction_enabled')::numeric <> 0
		      WHEN 'array' THEN metadata -> 'pii_redaction_enabled' <> '[]'::jsonb
		      WHEN 'object' THEN metadata -> 'pii_redaction_enabled' <> '{}'::jsonb
		      ELSE false
		    END
		  ELSE
		    CASE jsonb_typeof(metadata)
		      WHEN 'boolean' THEN metadata = 'true'::jsonb
		      WHEN 'string' THEN metadata <> '""'::jsonb
		      WHEN 'number' THEN (metadata #>> '{}')::numeric <> 0
		      WHEN 'array' THEN metadata <> '[]'::jsonb
		      ELSE false
		    END
		END`

// insertQ creates an observe project, or touches the existing one, and returns
// its id and PII redaction setting. DO UPDATE SET updated_at (a no-op touch)
// makes RETURNING fire on conflict too, giving the existing row's id and
// setting without a second query. DO NOTHING would return no row, forcing a
// fallback SELECT that can't scope by workspace_id + trace_type and may return
// the wrong project when an org has two projects with the same name in
// different workspaces.
//
// It is one literal because tests outside this package read it from the
// source; its RETURNING expression is projectPIIRedactionExpr verbatim, which
// TestInsertQueryReturnsTheSharedPIIRedactionExpr checks.
const insertQ = `
		INSERT INTO tracer_project (
			id, name, organization_id, workspace_id, trace_type,
			model_type, source, tags, deleted, created_at, updated_at
		) VALUES ($1, $2, $3, $4, $5, 'GenerativeLLM', 'prototype', '[]', false, now(), now())
		ON CONFLICT (name, trace_type, organization_id, workspace_id) WHERE NOT deleted
		DO UPDATE SET updated_at = EXCLUDED.updated_at
		RETURNING id,
		CASE
		  WHEN jsonb_typeof(metadata) = 'object' THEN
		    CASE jsonb_typeof(metadata -> 'pii_redaction_enabled')
		      WHEN 'boolean' THEN metadata -> 'pii_redaction_enabled' = 'true'::jsonb
		      WHEN 'string' THEN metadata -> 'pii_redaction_enabled' <> '""'::jsonb
		      WHEN 'number' THEN (metadata ->> 'pii_redaction_enabled')::numeric <> 0
		      WHEN 'array' THEN metadata -> 'pii_redaction_enabled' <> '[]'::jsonb
		      WHEN 'object' THEN metadata -> 'pii_redaction_enabled' <> '{}'::jsonb
		      ELSE false
		    END
		  ELSE
		    CASE jsonb_typeof(metadata)
		      WHEN 'boolean' THEN metadata = 'true'::jsonb
		      WHEN 'string' THEN metadata <> '""'::jsonb
		      WHEN 'number' THEN (metadata #>> '{}')::numeric <> 0
		      WHEN 'array' THEN metadata <> '[]'::jsonb
		      ELSE false
		    END
		END`

// resolveProjectsQuery also reads a PII redaction setting for each name. The
// lookup is by name only, so one name can match live projects of several
// trace_types; the caller keeps the Observe one (lowest id on a tie) for the
// name, and each of them for its own type (ResolveProjectsByType). The
// setting read on every row is therefore that of the name, not of the row:
// true when any live project of that name in the same organization and
// workspace has redaction on, whichever trace_type it has. The rows returned,
// and so the project id kept for a name, are the same as without the setting:
// the correlated subquery reads other rows but does not change the outer
// FROM or WHERE. Unqualified metadata in projectPIIRedactionExpr binds to the
// subquery's own row.
const resolveProjectsQuery = `
		SELECT p.id, p.name, p.trace_type, EXISTS (
		  SELECT 1 FROM tracer_project o
		  WHERE o.organization_id = $1 AND o.workspace_id = $2
		    AND o.name = p.name AND o.deleted = false
		    AND (` + projectPIIRedactionExpr + `)
		)
		FROM tracer_project p
		WHERE p.organization_id = $1 AND p.workspace_id = $2
		  AND p.name = ANY($3) AND p.deleted = false
		ORDER BY p.name, (p.trace_type = 'observe') DESC, p.id`

// ResolvedProject is the project a name resolved to, its trace_type
// ("observe", "experiment") and the PII redaction setting of its name: on
// when any live project of that name in the same organization and workspace,
// of any trace_type, has it on.
type ResolvedProject struct {
	ID           string
	TraceType    string
	PIIRedaction bool
}

// ResolveProjects batch-resolves project names to IDs for one exact
// organization/workspace. A workspace-less lookup is always refused.
// Returns a map of name → id for projects that exist.
func (r *PGResolver) ResolveProjects(
	ctx context.Context, orgID, workspaceID string, names []string,
) (map[string]string, error) {
	typed, err := r.ResolveProjectsWithTypes(ctx, orgID, workspaceID, names)
	if err != nil || typed == nil {
		return nil, err
	}
	result := make(map[string]string, len(typed))
	for name, p := range typed {
		result[name] = p.ID
	}
	return result, nil
}

// ResolveProjectsWithTypes is ResolveProjects plus each project's
// trace_type and its name's PII redaction setting, read in the same
// statement.
func (r *PGResolver) ResolveProjectsWithTypes(
	ctx context.Context, orgID, workspaceID string, names []string,
) (map[string]ResolvedProject, error) {
	result, _, err := r.ResolveProjectsByType(ctx, orgID, workspaceID, names)
	return result, err
}

// ResolveProjectsByType is ResolveProjectsWithTypes plus, from the same
// statement, every live project of each name keyed by trace_type: the
// unique index on live (name, trace_type) per organization and workspace
// leaves at most one of each. A resource that names its project_type is
// stamped with the project of that type, except that an experiment resource
// whose name has no Experiment project on the read pool or the writer takes
// the name's own project; one that names none takes the name's project,
// the Observe one.
func (r *PGResolver) ResolveProjectsByType(
	ctx context.Context, orgID, workspaceID string, names []string,
) (map[string]ResolvedProject, map[string]map[string]ResolvedProject, error) {
	return resolveProjectsByType(ctx, r.read, orgID, workspaceID, names)
}

// ResolveProjectsByTypeOnPrimary is ResolveProjectsByType on the write pool,
// the primary, which project auto-create already requires. The read pool may
// lag behind it: a project it does not show yet is not proof that none exists.
// It runs the same statement, with the same organization, workspace and name
// arguments, as ResolveProjectsByType.
func (r *PGResolver) ResolveProjectsByTypeOnPrimary(
	ctx context.Context, orgID, workspaceID string, names []string,
) (map[string]ResolvedProject, map[string]map[string]ResolvedProject, error) {
	return resolveProjectsByType(ctx, r.write, orgID, workspaceID, names)
}

func resolveProjectsByType(
	ctx context.Context, q pgQuerier, orgID, workspaceID string, names []string,
) (map[string]ResolvedProject, map[string]map[string]ResolvedProject, error) {
	for _, name := range names {
		if err := validateProjectName(name, "project_name"); err != nil {
			return nil, nil, err
		}
	}
	if len(names) == 0 {
		return nil, nil, nil
	}
	if orgID == "" || workspaceID == "" {
		return nil, nil, fmt.Errorf("resolve projects requires organization and workspace scope")
	}

	rows, err := q.Query(ctx, resolveProjectsQuery, orgID, workspaceID, names)
	if err != nil {
		return nil, nil, fmt.Errorf("resolve projects: %w", err)
	}
	defer rows.Close()

	result := make(map[string]ResolvedProject, len(names))
	byType := make(map[string]map[string]ResolvedProject, len(names))
	for rows.Next() {
		var id, name, traceType string
		var piiRedaction bool
		if err := rows.Scan(&id, &name, &traceType, &piiRedaction); err != nil {
			return nil, nil, fmt.Errorf("scan project: %w", err)
		}
		p := ResolvedProject{ID: id, TraceType: traceType, PIIRedaction: piiRedaction}
		if byType[name] == nil {
			byType[name] = make(map[string]ResolvedProject, 2)
		}
		if _, seen := byType[name][traceType]; !seen {
			byType[name][traceType] = p
		}
		// Rows are ordered so the first one per name is the Observe project
		// (lowest id on a tie); a later duplicate must not replace it.
		if _, seen := result[name]; seen {
			continue
		}
		result[name] = p
	}
	return result, byType, rows.Err()
}

func (r *PGResolver) resolveDefaultWorkspace(ctx context.Context, orgID string) (string, error) {
	if r == nil || r.read == nil || ctx == nil || orgID == "" {
		return "", fmt.Errorf("default workspace resolution requires a resolver context")
	}
	const query = `SELECT id FROM accounts_workspace
		WHERE organization_id = $1 AND is_default = true AND is_active = true AND deleted = false
		ORDER BY id LIMIT 2`
	rows, err := r.read.Query(ctx, query, orgID)
	if err != nil {
		return "", fmt.Errorf("resolve default workspace: %w", err)
	}
	defer rows.Close()
	ids := make([]string, 0, 2)
	for rows.Next() {
		var id string
		if err := rows.Scan(&id); err != nil {
			return "", fmt.Errorf("scan default workspace: %w", err)
		}
		ids = append(ids, id)
	}
	if err := rows.Err(); err != nil {
		return "", err
	}
	return requireExactlyOneDefaultWorkspace(orgID, ids)
}

func requireExactlyOneDefaultWorkspace(orgID string, ids []string) (string, error) {
	if orgID == "" || len(ids) != 1 || ids[0] == "" {
		return "", fmt.Errorf("org %s requires exactly one active default workspace", orgID)
	}
	return ids[0], nil
}

// GetOrCreateProject creates a project if it doesn't exist (via write pool)
// and returns its ID. Mirrors the Django get_or_create_project() in
// tracer/utils/otel.py — same defaults, same unique constraint.
func (r *PGResolver) GetOrCreateProject(ctx context.Context, orgID, workspaceID, name, traceType string) (string, error) {
	id, _, err := r.GetOrCreateProjectWithPIIRedaction(ctx, orgID, workspaceID, name, traceType)
	return id, err
}

// GetOrCreateProjectWithPIIRedaction is GetOrCreateProject plus the PII
// redaction setting of the row it returns, read in the same statement. A new
// row has no metadata, so its setting is false; an existing row the insert
// met returns its own setting.
func (r *PGResolver) GetOrCreateProjectWithPIIRedaction(
	ctx context.Context, orgID, workspaceID, name, traceType string,
) (string, bool, error) {
	if err := validateProjectName(name, "project_name"); err != nil {
		return "", false, err
	}
	if traceType == "" {
		traceType = ProjectTypeObserve
	}

	// Legacy null-workspace callers resolve the one unambiguous active default
	// workspace. Zero or multiple defaults fail closed.
	if workspaceID == "" {
		var err error
		workspaceID, err = r.resolveDefaultWorkspace(ctx, orgID)
		if err != nil {
			return "", false, err
		}
	}

	newID := uuid.New().String()

	var wsPtr *string
	if workspaceID != "" {
		wsPtr = &workspaceID
	}

	var returnedID string
	var piiRedaction bool
	err := r.write.QueryRow(ctx, insertQ, newID, name, orgID, wsPtr, traceType).Scan(&returnedID, &piiRedaction)
	if err != nil {
		return "", false, fmt.Errorf("create project: %w", err)
	}
	return returnedID, piiRedaction, nil
}

// PIIRead is what one read of a project's effective PII redaction setting
// found. Known is false when the project row is deleted or missing, or when
// its setting could not be evaluated; Enabled is then false. HideIO is set
// only with Enabled: the redaction mode is hide_io. Hidden marks a hidden
// simulation project.
type PIIRead struct {
	Enabled bool
	HideIO  bool
	Known   bool
	Hidden  bool
}

// piiReadChunk is the most ids one statement reads.
const piiReadChunk = 1000

// piiEffectiveQuery reads the effective PII redaction setting of each project
// id in $1. It is on when either holds:
//   - name-wide: a live project with the same organization, the same
//     workspace (NULL matching NULL, plus the organization's active default
//     workspace when the project has no workspace) and the same name, of any
//     trace_type, has the flag on; the row itself is one of them while it is
//     live.
//   - hidden simulation project (simulation_agent_id set): a live source
//     project of its agent has the flag on, or a live project with that
//     source's organization, workspace (NULL matching NULL, plus the
//     organization's active default workspace when the source has no
//     workspace) and name has it on. The sources are the agent's production project and the project of
//     its observability provider. The name-wide set of a live source
//     includes the source row, so the source's own flag counts.
//
// The redaction mode is hide_io when any of the projects that turn the setting
// on also has metadata["pii_redaction_mode"] set to "hide_io". The stricter
// mode wins, as an on setting wins over an off one.
//
// The columns are the project id, deleted, name, whether it is a hidden
// simulation project, whether the mode is hide_io, and the setting, which
// stays last. A deleted row is unknown, as is an id with no row.
//
// Tables and columns, as the Django models name them (db_table, and FK
// columns as the field name plus _id; no field sets db_column):
//   - tracer_project (futureagi/tracer/models/project.py): id, name,
//     organization_id, workspace_id (nullable), metadata, deleted (from
//     tfc/utils/base_model.py BaseModel), simulation_agent_id (OneToOneField
//     simulation_agent).
//   - simulate_agent_definition (futureagi/simulate/models/agent_definition.py):
//     id, production_project_id (ForeignKey production_project, nullable),
//     observability_provider_id (OneToOneField observability_provider,
//     nullable).
//   - tracer_observability_provider
//     (futureagi/tracer/models/observability_provider.py): id, project_id
//     (ForeignKey project).
//
// The source ids of an agent are first listed in a lateral subquery, and
// tracer_project is joined on its primary key to each of them, so a source is
// looked up by index; an IN under OR would leave it a per-row filter over
// every project.
//
// The flag is projectPIIRedactionExpr verbatim. Its unqualified metadata
// binds to the innermost tracer_project, which is unaliased and the only table
// in the FROM of each subquery that uses it; columns of outer rows there are
// qualified by alias. tracer_observability_provider has a metadata column of
// its own, and is in scope only inside the lateral subquery, so the
// expression is never evaluated where that table is in scope.
//
// It is one literal with one parameter because a test outside this package
// reads it from the source and runs it against the migrated schema;
// TestPIIEffectiveQueryUsesTheSharedPIIRedactionExpr checks the expression.
const piiEffectiveQuery = `
		SELECT p.id, p.deleted, p.name, p.simulation_agent_id IS NOT NULL,
		EXISTS (
		  SELECT 1 FROM tracer_project
		  WHERE organization_id = p.organization_id
		    AND (
		      workspace_id IS NOT DISTINCT FROM p.workspace_id
		      OR (
		        p.workspace_id IS NULL
		        AND workspace_id IN (
		          SELECT w.id FROM accounts_workspace w
		          WHERE w.organization_id = p.organization_id
		            AND w.is_default = true
		            AND w.is_active = true
		            AND w.deleted = false
		        )
		      )
		    )
		    AND name = p.name AND deleted = false
		    AND metadata -> 'pii_redaction_mode' = '"hide_io"'::jsonb
		    AND (
		CASE
		  WHEN jsonb_typeof(metadata) = 'object' THEN
		    CASE jsonb_typeof(metadata -> 'pii_redaction_enabled')
		      WHEN 'boolean' THEN metadata -> 'pii_redaction_enabled' = 'true'::jsonb
		      WHEN 'string' THEN metadata -> 'pii_redaction_enabled' <> '""'::jsonb
		      WHEN 'number' THEN (metadata ->> 'pii_redaction_enabled')::numeric <> 0
		      WHEN 'array' THEN metadata -> 'pii_redaction_enabled' <> '[]'::jsonb
		      WHEN 'object' THEN metadata -> 'pii_redaction_enabled' <> '{}'::jsonb
		      ELSE false
		    END
		  ELSE
		    CASE jsonb_typeof(metadata)
		      WHEN 'boolean' THEN metadata = 'true'::jsonb
		      WHEN 'string' THEN metadata <> '""'::jsonb
		      WHEN 'number' THEN (metadata #>> '{}')::numeric <> 0
		      WHEN 'array' THEN metadata <> '[]'::jsonb
		      ELSE false
		    END
		END)
		) OR EXISTS (
		  SELECT 1
		  FROM simulate_agent_definition a
		  CROSS JOIN LATERAL (
		    SELECT a.production_project_id AS project_id
		    UNION ALL
		    SELECT op.project_id FROM tracer_observability_provider op
		    WHERE op.id = a.observability_provider_id
		  ) src
		  JOIN tracer_project s ON s.id = src.project_id AND s.deleted = false
		  WHERE a.id = p.simulation_agent_id
		    AND EXISTS (
		      SELECT 1 FROM tracer_project
		      WHERE organization_id = s.organization_id
		        AND (
		          workspace_id IS NOT DISTINCT FROM s.workspace_id
		          OR (
		            s.workspace_id IS NULL
		            AND workspace_id IN (
		              SELECT w.id FROM accounts_workspace w
		              WHERE w.organization_id = s.organization_id
		                AND w.is_default = true
		                AND w.is_active = true
		                AND w.deleted = false
		            )
		          )
		        )
		        AND name = s.name AND deleted = false
		        AND metadata -> 'pii_redaction_mode' = '"hide_io"'::jsonb
		        AND (
		CASE
		  WHEN jsonb_typeof(metadata) = 'object' THEN
		    CASE jsonb_typeof(metadata -> 'pii_redaction_enabled')
		      WHEN 'boolean' THEN metadata -> 'pii_redaction_enabled' = 'true'::jsonb
		      WHEN 'string' THEN metadata -> 'pii_redaction_enabled' <> '""'::jsonb
		      WHEN 'number' THEN (metadata ->> 'pii_redaction_enabled')::numeric <> 0
		      WHEN 'array' THEN metadata -> 'pii_redaction_enabled' <> '[]'::jsonb
		      WHEN 'object' THEN metadata -> 'pii_redaction_enabled' <> '{}'::jsonb
		      ELSE false
		    END
		  ELSE
		    CASE jsonb_typeof(metadata)
		      WHEN 'boolean' THEN metadata = 'true'::jsonb
		      WHEN 'string' THEN metadata <> '""'::jsonb
		      WHEN 'number' THEN (metadata #>> '{}')::numeric <> 0
		      WHEN 'array' THEN metadata <> '[]'::jsonb
		      ELSE false
		    END
		END)
		    )
		),
		EXISTS (
		  SELECT 1 FROM tracer_project
		  WHERE organization_id = p.organization_id
		    AND (
		      workspace_id IS NOT DISTINCT FROM p.workspace_id
		      OR (
		        p.workspace_id IS NULL
		        AND workspace_id IN (
		          SELECT w.id FROM accounts_workspace w
		          WHERE w.organization_id = p.organization_id
		            AND w.is_default = true
		            AND w.is_active = true
		            AND w.deleted = false
		        )
		      )
		    )
		    AND name = p.name AND deleted = false
		    AND (
		CASE
		  WHEN jsonb_typeof(metadata) = 'object' THEN
		    CASE jsonb_typeof(metadata -> 'pii_redaction_enabled')
		      WHEN 'boolean' THEN metadata -> 'pii_redaction_enabled' = 'true'::jsonb
		      WHEN 'string' THEN metadata -> 'pii_redaction_enabled' <> '""'::jsonb
		      WHEN 'number' THEN (metadata ->> 'pii_redaction_enabled')::numeric <> 0
		      WHEN 'array' THEN metadata -> 'pii_redaction_enabled' <> '[]'::jsonb
		      WHEN 'object' THEN metadata -> 'pii_redaction_enabled' <> '{}'::jsonb
		      ELSE false
		    END
		  ELSE
		    CASE jsonb_typeof(metadata)
		      WHEN 'boolean' THEN metadata = 'true'::jsonb
		      WHEN 'string' THEN metadata <> '""'::jsonb
		      WHEN 'number' THEN (metadata #>> '{}')::numeric <> 0
		      WHEN 'array' THEN metadata <> '[]'::jsonb
		      ELSE false
		    END
		END)
		) OR EXISTS (
		  SELECT 1
		  FROM simulate_agent_definition a
		  CROSS JOIN LATERAL (
		    SELECT a.production_project_id AS project_id
		    UNION ALL
		    SELECT op.project_id FROM tracer_observability_provider op
		    WHERE op.id = a.observability_provider_id
		  ) src
		  JOIN tracer_project s ON s.id = src.project_id AND s.deleted = false
		  WHERE a.id = p.simulation_agent_id
		    AND EXISTS (
		      SELECT 1 FROM tracer_project
		      WHERE organization_id = s.organization_id
		        AND (
		          workspace_id IS NOT DISTINCT FROM s.workspace_id
		          OR (
		            s.workspace_id IS NULL
		            AND workspace_id IN (
		              SELECT w.id FROM accounts_workspace w
		              WHERE w.organization_id = s.organization_id
		                AND w.is_default = true
		                AND w.is_active = true
		                AND w.deleted = false
		            )
		          )
		        )
		        AND name = s.name AND deleted = false
		        AND (
		CASE
		  WHEN jsonb_typeof(metadata) = 'object' THEN
		    CASE jsonb_typeof(metadata -> 'pii_redaction_enabled')
		      WHEN 'boolean' THEN metadata -> 'pii_redaction_enabled' = 'true'::jsonb
		      WHEN 'string' THEN metadata -> 'pii_redaction_enabled' <> '""'::jsonb
		      WHEN 'number' THEN (metadata ->> 'pii_redaction_enabled')::numeric <> 0
		      WHEN 'array' THEN metadata -> 'pii_redaction_enabled' <> '[]'::jsonb
		      WHEN 'object' THEN metadata -> 'pii_redaction_enabled' <> '{}'::jsonb
		      ELSE false
		    END
		  ELSE
		    CASE jsonb_typeof(metadata)
		      WHEN 'boolean' THEN metadata = 'true'::jsonb
		      WHEN 'string' THEN metadata <> '""'::jsonb
		      WHEN 'number' THEN (metadata #>> '{}')::numeric <> 0
		      WHEN 'array' THEN metadata <> '[]'::jsonb
		      ELSE false
		    END
		END)
		    )
		)
		FROM tracer_project p
		WHERE p.id = ANY($1::uuid[])`

// piiNameWideQuery is piiEffectiveQuery without the hidden-project sources,
// for a schema that lacks a column or table they need. It names no
// simulation column either. Live projects with a reserved name redact because
// their source settings cannot be checked.
const piiNameWideQuery = `
		SELECT p.id, p.deleted, p.name, false,
		EXISTS (
		  SELECT 1 FROM tracer_project
		  WHERE organization_id = p.organization_id
		    AND (
		      workspace_id IS NOT DISTINCT FROM p.workspace_id
		      OR (
		        p.workspace_id IS NULL
		        AND workspace_id IN (
		          SELECT w.id FROM accounts_workspace w
		          WHERE w.organization_id = p.organization_id
		            AND w.is_default = true
		            AND w.is_active = true
		            AND w.deleted = false
		        )
		      )
		    )
		    AND name = p.name AND deleted = false
		    AND metadata -> 'pii_redaction_mode' = '"hide_io"'::jsonb
		    AND (` + projectPIIRedactionExpr + `)
		),
		EXISTS (
		  SELECT 1 FROM tracer_project
		  WHERE organization_id = p.organization_id
		    AND (
		      workspace_id IS NOT DISTINCT FROM p.workspace_id
		      OR (
		        p.workspace_id IS NULL
		        AND workspace_id IN (
		          SELECT w.id FROM accounts_workspace w
		          WHERE w.organization_id = p.organization_id
		            AND w.is_default = true
		            AND w.is_active = true
		            AND w.deleted = false
		        )
		      )
		    )
		    AND name = p.name AND deleted = false
		    AND (` + projectPIIRedactionExpr + `)
		)
		FROM tracer_project p
		WHERE p.id = ANY($1::uuid[])`

// pgQuerier is a pool, or one connection acquired from it.
type pgQuerier interface {
	Query(ctx context.Context, sql string, args ...any) (pgx.Rows, error)
}

// ReadProjectPIIRedaction reads the effective PII redaction setting of each
// id (piiEffectiveQuery) on the write pool. That pool is the primary, which
// project auto-create already requires, so no replica lag applies. Every id
// asked for is in the answer; one that is not a canonical UUID is unknown.
func (r *PGResolver) ReadProjectPIIRedaction(ctx context.Context, ids []string) (map[string]PIIRead, error) {
	return readProjectPIIRedaction(ctx, r.write, ids)
}

// ReadProjectPIIRedactionIfIdle is ReadProjectPIIRedaction for the background
// refresh. The write pool is small and shared with project auto-create, so it
// does not wait in line for it. It takes an idle connection when there is one
// (after pgxpool's usual liveness ping), or with none idle and the pool below
// capacity opens one, both within piiStatementTimeout so a slow ping or
// connect is not mistaken for a busy pool. Only with the pool at capacity and nothing idle does it
// return errPIIPoolBusy, having sent nothing; a failure to open a connection
// is returned as an error. Its statements run under piiStatementTimeout.
func (r *PGResolver) ReadProjectPIIRedactionIfIdle(ctx context.Context, ids []string) (map[string]PIIRead, error) {
	conn, err := r.acquireForPIIRefresh(ctx)
	if err != nil {
		return nil, err
	}
	defer conn.Release()
	stmtCtx, cancel := context.WithTimeout(ctx, piiStatementTimeout)
	defer cancel()
	return readProjectPIIRedaction(stmtCtx, conn, ids)
}

// acquireForPIIRefresh takes one write-pool connection for the background
// refresh, as ReadProjectPIIRedactionIfIdle describes.
func (r *PGResolver) acquireForPIIRefresh(ctx context.Context) (*pgxpool.Conn, error) {
	// Busy only when every connection is taken and the pool is at capacity;
	// TotalConns counts connections being opened too.
	if stat := r.write.Stat(); stat.IdleConns() == 0 && stat.TotalConns() >= stat.MaxConns() {
		return nil, errPIIPoolBusy
	}
	// An idle connection is handed over after pgxpool's liveness ping, and
	// below capacity a new one is opened; the budget is sized for a connect
	// or a slow ping, so neither is mistaken for a busy pool. Only the one
	// connection used is touched, so the others keep their idle times. It
	// waits in line only if other callers fill the pool between the check
	// above and this call. The open is bounded: pgxpool never holds more
	// than MaxConns, this runs once per refresh tick with no retry loop, so a
	// tick opens at most one connection and waits at most
	// piiStatementTimeout, and each replica runs one refresh loop.
	acquireCtx, cancel := context.WithTimeout(ctx, piiStatementTimeout)
	defer cancel()
	conn, err := r.write.Acquire(acquireCtx)
	if err != nil {
		return nil, fmt.Errorf("acquire for project PII settings: %w", err)
	}
	return conn, nil
}

func readProjectPIIRedaction(ctx context.Context, q pgQuerier, ids []string) (map[string]PIIRead, error) {
	out := make(map[string]PIIRead, len(ids))
	valid := make([]pgtype.UUID, 0, len(ids))
	for _, id := range ids {
		if _, seen := out[id]; seen {
			continue
		}
		out[id] = PIIRead{}
		// Only the canonical form, which is how PostgreSQL returns the id.
		if parsed, err := uuid.Parse(id); err == nil && parsed.String() == id {
			valid = append(valid, pgtype.UUID{Bytes: parsed, Valid: true})
		}
	}
	for start := 0; start < len(valid); start += piiReadChunk {
		chunk := valid[start:min(start+piiReadChunk, len(valid))]
		err := scanProjectPIIRedaction(ctx, q, piiEffectiveQuery, chunk, out, true)
		if isUndefinedColumnOrTable(err) {
			// A migration that adds the source links has not run, or was
			// rolled back: read without them.
			err = scanProjectPIIRedaction(ctx, q, piiNameWideQuery, chunk, out, false)
		}
		if err != nil {
			return nil, fmt.Errorf("read project PII settings: %w", err)
		}
	}
	return out, nil
}

// scanProjectPIIRedaction runs query for ids and records each row it returns
// in out, only once every row was read. withSources is false for
// piiNameWideQuery, which cannot establish that a hidden project is off.
func scanProjectPIIRedaction(
	ctx context.Context, q pgQuerier, query string, ids []pgtype.UUID, out map[string]PIIRead, withSources bool,
) error {
	rows, err := q.Query(ctx, query, ids)
	if err != nil {
		return err
	}
	defer rows.Close()
	found := make(map[string]PIIRead, len(ids))
	for rows.Next() {
		var id, name string
		var deleted, hidden, hideIO, enabled bool
		if err := rows.Scan(&id, &deleted, &name, &hidden, &hideIO, &enabled); err != nil {
			return err
		}
		if !withSources {
			hidden = isReservedProjectName(name)
		}
		read := piiRowSetting(deleted, hidden, enabled, withSources)
		// A hidden project redacts without source links, but its mode is known
		// only from its own name then.
		read.HideIO = read.Enabled && hideIO
		found[id] = read
	}
	if err := rows.Err(); err != nil {
		return err
	}
	for id, read := range found {
		out[id] = read
	}
	return nil
}

// isUndefinedColumnOrTable reports a missing column (42703) or table (42P01).
func isUndefinedColumnOrTable(err error) bool {
	var pgErr *pgconn.PgError
	return errors.As(err, &pgErr) && (pgErr.Code == "42703" || pgErr.Code == "42P01")
}

// boundWorkspaceUsable reports whether a key's bound workspace row exists,
// belongs to the key's organization, is active, and is not soft-deleted.
func boundWorkspaceUsable(orgID string, wsID, wsOrgID *string, wsActive, wsDeleted *bool) bool {
	return wsID != nil && *wsID != "" &&
		wsOrgID != nil && *wsOrgID == orgID &&
		wsActive != nil && *wsActive &&
		wsDeleted != nil && !*wsDeleted
}
