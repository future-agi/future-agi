// Package auth provides API key authentication, project resolution,
// rate limiting, and usage metering for the fi-collector.
//
// All state is in-process (sync.Map cache + singleflight). PG is queried
// directly — no Django dependency.
package auth

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"strconv"
	"strings"
	"sync/atomic"
	"time"

	"github.com/jackc/pgx/v5/pgconn"
	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/redis/go-redis/v9"
	"golang.org/x/sync/singleflight"
)

const (
	revocationChannel          = "fi:auth:revoke"
	revokedKeyPrefix           = "fi:auth:revoked:"
	projectInvalidateChannel   = "fi:project:invalidate"
	defaultRevokeCheckInterval = 2 * time.Second
)

var (
	ErrUnauthenticated = errors.New("invalid or missing API key")
	// ErrKeyExpired also matches generic unauthenticated handling.
	ErrKeyExpired = fmt.Errorf("%w: API key has expired", ErrUnauthenticated)
	// ErrProjectResolutionUnavailable must be retried, not acknowledged as a drop.
	ErrProjectResolutionUnavailable = errors.New("project resolution temporarily unavailable")
)

// Match the Django API expiry error across transports.
const (
	ExpiredKeyMessage = "API key has expired"
	ExpiredKeyCode    = "api_key_expired"
)

// ProjectAuthChangedError means the authenticated cache entry disappeared or
// was replaced while project persistence was in flight. The attempt must fail
// closed, but retry with fresh authentication rather than permanently drop data.
type ProjectAuthChangedError struct{}

func (*ProjectAuthChangedError) Error() string {
	return "project resolution authentication cache missing or replaced; retry"
}
func (*ProjectAuthChangedError) Unwrap() error { return ErrProjectResolutionUnavailable }

// Authenticator is the top-level auth facade. Safe for concurrent use.
type Authenticator struct {
	cfg  Config
	pg   *PGResolver
	keys interface {
		ValidateKey(context.Context, string, string) (*ResolveResult, error)
	}
	projects projectResolver
	cache    *cache
	rdb      *redis.Client
	sfKey    singleflight.Group // dedup concurrent key lookups
	sfProj   singleflight.Group // dedup concurrent project lookups
	log      *slog.Logger

	// Simulation routing. sim makes a sandbox key's hidden project; columns is
	// the last known state of the columns routing depends on, checked through
	// checker.
	sim     simulationProjectResolver
	columns *routingColumns
	checker columnChecker

	dropped             [len(dropReasons)]atomic.Int64
	dropLog             LogLimiter
	clock               func() time.Time // nil: time.Now
	revokedChecker      func(context.Context, string) int64
	revokeCheckInterval time.Duration
	onProjectInvalidate func(string)

	// Project PII redaction settings: the store, the reader that fills it
	// from the primary (nil: every read fails, so callers redact), and the
	// limiter of its failure logs.
	pii       piiStore
	piiReader piiSettingsReader
	piiLog    LogLimiter

	// Auth refusals of the HTTP middleware and the gRPC interceptor, by
	// transport and reason (AuthSnapshot).
	refusals authRefusals

	// Per-workspace negative cache of project names confirmed to have no
	// Experiment project so experiment-typed spans do not keep hitting PG.
	noExperiment noExperimentCache
}

// OnProjectInvalidate registers a callback invoked whenever a project ID is
// invalidated on `fi:project:invalidate` (e.g., to evict per-project trajectory
// SeenStore LRU entries). Must be called before WatchRevocations starts.
func (a *Authenticator) OnProjectInvalidate(fn func(string)) {
	if a != nil {
		a.onProjectInvalidate = fn
	}
}

// Resolver provides key and project persistence. Authentication, caching,
// stamping and request middleware remain owned by Authenticator.
type Resolver interface {
	ValidateKey(context.Context, string, string) (*ResolveResult, error)
	projectResolver
}

type projectResolver interface {
	ResolveProjects(context.Context, string, string, []string) (map[string]string, error)
	GetOrCreateProject(context.Context, string, string, string, string) (string, error)
}

// typedProjectResolver is a projectResolver that also reads each project's
// trace_type (PGResolver does). With a resolver that does not, the types of
// looked-up projects stay unknown.
type typedProjectResolver interface {
	ResolveProjectsWithTypes(context.Context, string, string, []string) (map[string]ResolvedProject, error)
}

// typeScopedProjectResolver is a typedProjectResolver that also returns, in
// the same lookup, every live project of each name keyed by trace_type
// (PGResolver does), so a resource that names its project_type reaches the
// project of that type; an experiment resource whose name has none, on the
// read pool and the writer, takes the name's own project. A resolver that
// does not cannot show that no project of a type exists: a resource whose
// project_type it leaves unanswered is retried
// (ErrProjectResolutionUnavailable), never dropped or given the project of
// another type.
type typeScopedProjectResolver interface {
	ResolveProjectsByType(context.Context, string, string, []string) (map[string]ResolvedProject, map[string]map[string]ResolvedProject, error)
}

// primaryProjectResolver is a typeScopedProjectResolver that can repeat the
// lookup on the primary (PGResolver does). Its read pool may lag: when a
// requested Experiment project is not on the read pool, the writer is read
// once with the same organization and workspace predicates. When the writer
// shows no Experiment project for the name either, the name's experiment
// resources take the name's own project (experimentProjectID); a name with no
// project of its own is handed to the retry path.
type primaryProjectResolver interface {
	ResolveProjectsByTypeOnPrimary(context.Context, string, string, []string) (map[string]ResolvedProject, map[string]map[string]ResolvedProject, error)
}

// projectRequest is what a request's resources ask of one project name.
type projectRequest struct {
	// untyped: a resource names no supported project_type, so it takes the
	// name's default project.
	untyped bool
	// observe, experiment: a resource names that project_type.
	observe, experiment bool
	// lookup: set only when a resource names project_type experiment and the
	// name has no cached Experiment project, so the name is looked up even
	// when it is cached.
	lookup bool
	// noExperiment: set from the per-workspace negative cache or by
	// resolveProjectsForKey when the type-scoped lookup and the writer read
	// have both answered that the name has no Experiment project. The name's
	// experiment resources then take the name's own project (experimentProjectID).
	noExperiment bool
}

// requestFor is the request for name; a caller that names no types asks for
// each name's default project.
func requestFor(requests map[string]projectRequest, name string) projectRequest {
	if req, ok := requests[name]; ok {
		return req
	}
	return projectRequest{untyped: true}
}

// piiProjectCreator is a projectResolver whose auto-create also reads the PII
// redaction setting of the project it returns (PGResolver does). With a
// resolver that does not, an auto-created project has no recorded setting,
// so reading it fails closed.
type piiProjectCreator interface {
	GetOrCreateProjectWithPIIRedaction(context.Context, string, string, string, string) (string, bool, error)
}

// ProjectTypeObserve is tracer_project.trace_type for an Observe project, the
// type the collector auto-creates projects with.
const ProjectTypeObserve = "observe"

// ProjectTypeExperiment is tracer_project.trace_type for an Experiment
// project. When a name has projects of both types, a resource reaches the
// Experiment one only by naming this project_type.
const ProjectTypeExperiment = "experiment"

// New creates an Authenticator. If cfg.PGWrite is empty, returns nil
// (all interceptor/middleware checks become no-ops).
// rdb is optional — when non-nil, WatchRevocations can be called to enable
// instant cache eviction on key disable/delete.
func New(ctx context.Context, cfg Config, rdb *redis.Client, log *slog.Logger) (*Authenticator, error) {
	if !cfg.IsEnabled() {
		return nil, nil
	}
	cfg.defaults()

	pg, err := NewPGResolver(ctx, cfg)
	if err != nil {
		return nil, fmt.Errorf("auth pg resolver: %w", err)
	}

	a, err := NewWithResolver(cfg, pg, rdb, log)
	if err != nil {
		pg.Close()
		return nil, err
	}
	a.pg = pg
	// Simulation routing needs the PostgreSQL resolver itself: it makes a
	// sandbox key's hidden project and checks the routing columns, whose
	// state also picks the key statement.
	a.sim = pg
	a.checker = pg
	a.columns = newRoutingColumns(log)
	pg.columns = a.columns
	return a, nil
}

// NewWithResolver constructs the real authentication pipeline with an injected
// persistence implementation. It owns no database pool; callers own resolver's
// lifetime. Tests can exercise cold/warm cache and middleware without a database.
func NewWithResolver(cfg Config, resolver Resolver, rdb *redis.Client, log *slog.Logger) (*Authenticator, error) {
	if resolver == nil {
		return nil, errors.New("auth requires a resolver")
	}
	cfg.defaults()
	if log == nil {
		log = slog.Default()
	}
	a := &Authenticator{cfg: cfg, keys: resolver, projects: resolver,
		cache: newCache(cfg.CacheTTL, cfg.WarmTTL), rdb: rdb, log: log,
		revokeCheckInterval: defaultRevokeCheckInterval}
	if reader, ok := resolver.(piiSettingsReader); ok {
		a.piiReader = reader
	}
	return a, nil
}

// keyResolver keeps the in-package PG-backed constructors compatible.
func (a *Authenticator) keyResolver() interface {
	ValidateKey(context.Context, string, string) (*ResolveResult, error)
} {
	if a.keys != nil {
		return a.keys
	}
	return a.pg
}

// InvalidateKey removes cached entries after revocation or explicit
// invalidation. Accepts either a pair CacheKey or a plaintext-independent
// “apikey:<sha256(api_key)>“ revocation token.
func (a *Authenticator) InvalidateKey(cacheKey string) {
	if a == nil {
		return
	}
	if strings.HasPrefix(cacheKey, revocationIDPrefix) {
		a.cache.invalidateByAPIKeyID(cacheKey)
		return
	}
	a.cache.invalidateKey(cacheKey)
}

// projectInvalidationMessage is the structured JSON wire payload published on
// fi:project:invalidate. Legacy single-ID plain-string payloads are also
// accepted by parseProjectInvalidation for rolling-upgrade compatibility.
type projectInvalidationMessage struct {
	ProjectID      string   `json:"project_id,omitempty"`
	ProjectIDs     []string `json:"project_ids,omitempty"`
	OrganizationID string   `json:"organization_id,omitempty"`
	WorkspaceID    string   `json:"workspace_id,omitempty"`
}

func parseProjectInvalidation(payload string) (orgID, workspaceID string, projectIDs []string, ok bool) {
	trimmed := strings.TrimSpace(payload)
	if trimmed == "" {
		return "", "", nil, false
	}
	if !strings.HasPrefix(trimmed, "{") {
		return "", "", []string{trimmed}, true
	}
	var msg projectInvalidationMessage
	if err := json.Unmarshal([]byte(trimmed), &msg); err != nil {
		return "", "", nil, false
	}
	seen := make(map[string]struct{}, len(msg.ProjectIDs)+1)
	appendID := func(id string) {
		id = strings.TrimSpace(id)
		if id == "" {
			return
		}
		if _, dup := seen[id]; dup {
			return
		}
		seen[id] = struct{}{}
		projectIDs = append(projectIDs, id)
	}
	appendID(msg.ProjectID)
	for _, id := range msg.ProjectIDs {
		appendID(id)
	}
	orgID = strings.TrimSpace(msg.OrganizationID)
	workspaceID = strings.TrimSpace(msg.WorkspaceID)
	if len(projectIDs) == 0 && orgID == "" {
		return "", "", nil, false
	}
	return orgID, workspaceID, projectIDs, true
}

func (a *Authenticator) invalidateProjects(orgID string, projectIDs []string) int {
	if a == nil {
		return 0
	}
	touched := a.cache.invalidateProjectIDs(orgID, projectIDs)
	if touched > 0 {
		a.logger().Debug("deleted projects evicted from cache",
			"org_id", orgID, "project_count", len(projectIDs), "entries", touched)
	}
	if a.onProjectInvalidate != nil {
		for _, pid := range projectIDs {
			if pid != "" {
				a.onProjectInvalidate(pid)
			}
		}
	}
	return touched
}

// WatchRevocations evicts cache entries on two Redis channels: fi:auth:revoke
// (payload = cache key) drops the whole entry; fi:project:invalidate (JSON
// batch carrying organization_id, optional workspace_id and project_ids, or a
// legacy plain project_id) advances the org's project generation and drops
// those mappings. Blocks until ctx is cancelled; no-op if Redis is unconfigured.
func (a *Authenticator) WatchRevocations(ctx context.Context) {
	if a == nil || a.rdb == nil {
		return
	}
	pubsub := a.rdb.Subscribe(ctx, revocationChannel, projectInvalidateChannel)
	defer pubsub.Close()

	for {
		select {
		case msg, ok := <-pubsub.Channel():
			if !ok {
				return
			}
			switch msg.Channel {
			case revocationChannel:
				a.InvalidateKey(msg.Payload)
				a.log.Debug("revoked key evicted from cache", "cache_key", msg.Payload[:min(len(msg.Payload), 8)]+"…")
			case projectInvalidateChannel:
				orgID, _, projectIDs, valid := parseProjectInvalidation(msg.Payload)
				if !valid {
					a.logger().Warn("ignoring malformed project invalidation payload")
					continue
				}
				a.invalidateProjects(orgID, projectIDs)
			}
		case <-ctx.Done():
			return
		}
	}
}

// PGRead returns the read connection pool for direct queries (e.g. metering).
func (a *Authenticator) PGRead() *pgxpool.Pool {
	if a == nil || a.pg == nil {
		return nil
	}
	return a.pg.ReadPool()
}

// Close releases PG pools.
func (a *Authenticator) Close() {
	if a != nil && a.pg != nil {
		a.pg.Close()
	}
}

// Authenticate validates an API key pair and returns the resolve result.
// On cache hit, returns immediately. On miss, queries PG (deduplicated
// by singleflight). Returns ErrUnauthenticated for invalid keys.
func (a *Authenticator) Authenticate(ctx context.Context, apiKey, secretKey string) (*ResolveResult, error) {
	if a == nil {
		return nil, nil // auth disabled
	}

	ck := CacheKey(apiKey, secretKey)
	apiKeyID := APIKeyRevocationID(apiKey)
	// At most one revalidation, with the original caller deadline. Repeated
	// invalidation fails closed rather than retrying indefinitely.
	for attempt := 0; attempt < 2; attempt++ {
		if err := ctx.Err(); err != nil {
			return nil, err
		}
		entry, status := a.cache.get(ck)
		if entry != nil && entry.result.Expired(time.Now()) {
			a.cache.invalidateKey(ck)
			return nil, ErrKeyExpired
		}
		switch status {
		case "fresh", "warm":
			if status == "warm" || a.shouldCheckRevocation(entry) {
				if revokedMs := a.revokedAtMs(ctx, ck, apiKeyID); revokedMs > 0 && revokedMs >= entry.fetchedAt.UnixMilli() {
					a.cache.invalidateKey(ck)
					break
				}
			}
			if status == "fresh" {
				return entry.result, nil
			}
			go a.sfKey.Do(ck+":refresh", func() (any, error) {
				a.refreshKey(context.Background(), apiKey, secretKey)
				return nil, nil
			})
			return entry.result, nil
		}

		result, err := a.authenticateUncached(ctx, apiKey, secretKey, ck, apiKeyID)
		var changed *ProjectAuthChangedError
		if errors.As(err, &changed) {
			continue
		}
		return result, err
	}
	return nil, &ProjectAuthChangedError{}
}

// shouldCheckRevocation rate-limits durable Redis revocation checks on fresh
// L1 hits using an atomic CAS on the cache entry so high-RPS ingest traffic
// stays zero-I/O between intervals while converging within revokeCheckInterval
// if a Pub/Sub eviction message is missed.
func (a *Authenticator) shouldCheckRevocation(entry *cacheEntry) bool {
	if a == nil || entry == nil {
		return false
	}
	if a.revokedChecker == nil && a.rdb == nil {
		return false
	}
	intervalMs := a.revokeCheckInterval.Milliseconds()
	if intervalMs <= 0 {
		return true
	}
	nowMs := time.Now().UnixMilli()
	lastMs := entry.lastRevokeCheckMs.Load()
	if nowMs-lastMs < intervalMs {
		return false
	}
	return entry.lastRevokeCheckMs.CompareAndSwap(lastMs, nowMs)
}

func parseRevocationTimestamp(raw any, fallbackMs int64) int64 {
	s, ok := raw.(string)
	if !ok || s == "" {
		return 0
	}
	if ms, parseErr := strconv.ParseInt(s, 10, 64); parseErr == nil && ms > 0 {
		return ms
	}
	return fallbackMs
}

func (a *Authenticator) revokedAtMs(ctx context.Context, cacheKey, apiKeyID string) int64 {
	if a == nil {
		return 0
	}
	if a.revokedChecker != nil {
		return a.revokedChecker(ctx, cacheKey)
	}
	if a.rdb == nil {
		return 0
	}
	checkCtx, cancel := context.WithTimeout(ctx, 250*time.Millisecond)
	defer cancel()
	redisKeys := []string{revokedKeyPrefix + cacheKey}
	if apiKeyID != "" {
		redisKeys = append(redisKeys, revokedKeyPrefix+apiKeyID)
	}
	vals, err := a.rdb.MGet(checkCtx, redisKeys...).Result()
	if err != nil {
		return 0
	}
	fallbackMs := time.Now().UnixMilli()
	var newestMs int64
	for _, raw := range vals {
		if ts := parseRevocationTimestamp(raw, fallbackMs); ts > newestMs {
			newestMs = ts
		}
	}
	return newestMs
}

func (a *Authenticator) authenticateUncached(ctx context.Context, apiKey, secretKey, ck, apiKeyID string) (*ResolveResult, error) {
	ckEpoch, akEpoch := a.cache.keyGenerations(ck, apiKeyID)
	// A request after invalidation must not join a lookup started before it.
	lookup := a.sfKey.DoChan(fmt.Sprintf("%s:%d:%d", ck, ckEpoch, akEpoch), func() (any, error) {
		sfCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), 10*time.Second)
		defer cancel()
		result, err := a.keyResolver().ValidateKey(sfCtx, apiKey, secretKey)
		if err != nil {
			return nil, err
		}
		if result.Expired(time.Now()) {
			return nil, ErrKeyExpired
		}
		if !a.cache.publishValidatedWithKey(ck, apiKeyID, result, ckEpoch, akEpoch) {
			return nil, &ProjectAuthChangedError{}
		}
		if result == nil {
			return nil, ErrUnauthenticated
		}
		// Publish once inside singleflight, not once per waiter: a late waiter
		// must not overwrite a more recent cache refresh.
		return result, nil
	})
	var resolved singleflight.Result
	select {
	case <-ctx.Done():
		return nil, ctx.Err()
	case resolved = <-lookup:
	}
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if resolved.Err != nil {
		return nil, fmt.Errorf("auth resolve: %w", resolved.Err)
	}
	result, _ := resolved.Val.(*ResolveResult)
	if result.Expired(time.Now()) {
		a.cache.invalidateGeneration(ck, ckEpoch)
		return nil, ErrKeyExpired
	}
	entry, _ := a.cache.peek(ck)
	if entry == nil || entry.result != result {
		return nil, &ProjectAuthChangedError{}
	}
	return result, nil
}

// ResolveProjectsForKey resolves project names for an already-authenticated key.
// cacheKey is the hashed key from CacheKey(). Uses the cached project map
// first, queries PG for unknown names, and auto-creates projects that don't exist.
func (a *Authenticator) ResolveProjectsForKey(ctx context.Context, cacheKey string, result *ResolveResult, names []string) error {
	return a.resolveProjectsForKey(ctx, cacheKey, result, names, nil)
}

// resolveProjectsForKey is ResolveProjectsForKey for the project types each
// name's resources ask for (requests; nil asks for each name's default). It
// marks projectRequest.noExperiment on the requests of the names it shows have
// no Experiment project.
func (a *Authenticator) resolveProjectsForKey(ctx context.Context, cacheKey string, result *ResolveResult, names []string, requests map[string]projectRequest) error {
	if a == nil || result == nil {
		return nil
	}

	for _, name := range names {
		if err := validateProjectName(name, "project_name"); err != nil {
			return err
		}
	}
	if result.OrgID == "" || result.WorkspaceID == "" {
		return errors.New("resolve projects requires authenticated organization and workspace scope")
	}
	if a.cache.projectEntry(cacheKey, result) == nil {
		return &ProjectAuthChangedError{}
	}
	missing, scoped := result.missingProjectsInWorkspace(result.WorkspaceID, names, requests)
	if !scoped {
		return errors.New("resolve projects workspace scope does not match authentication result")
	}
	if len(missing) == 0 {
		return nil
	}
	resolver := a.projects
	if resolver == nil {
		resolver = a.pg
	}
	if resolver == nil {
		return errors.New("resolve projects requires a PostgreSQL project resolver")
	}

	// A sandbox key's hidden name is put in its map by routing alone; looking
	// it up here could bind it to a visible project of the same name.
	if result.KeyType == keyTypeIngest {
		missing = withoutReservedNames(missing)
		if len(missing) == 0 {
			return nil
		}
	}

	// Capture the organization's project generation before querying PG so an
	// invalidation for this org fences stale in-flight lookups without disturbing
	// unrelated organizations.
	epoch := a.cache.projectEpoch(result.OrgID)

	// Batch resolve from PG read pool
	lookup, err := resolveProjectsTyped(ctx, resolver, result.OrgID, result.WorkspaceID, missing)
	if err != nil {
		return fmt.Errorf("%w: %w", ErrProjectResolutionUnavailable, err)
	}
	if !a.publishProjectLookup(cacheKey, result, lookup, epoch) {
		return &ProjectAuthChangedError{}
	}
	for _, name := range missing {
		if _, ok := result.GetProjectOfTypeInWorkspace(result.WorkspaceID, name, ProjectTypeExperiment); ok {
			a.clearNoExperimentProject(result.WorkspaceID, name)
		}
	}

	// The read pool may lag the writer. The Experiment projects that resources
	// ask for and the read pool does not show yet are read once more, on the
	// writer, in one statement with the same organization and workspace
	// predicates. Only counts are logged. A name that a type-scoped read pool
	// lookup and the writer both show without an Experiment project is marked
	// noExperiment.
	var unconfirmed []string
	for _, name := range missing {
		req := requestFor(requests, name)
		if !req.experiment || req.noExperiment {
			continue
		}
		if _, ok := result.GetProjectOfTypeInWorkspace(result.WorkspaceID, name, ProjectTypeExperiment); !ok {
			unconfirmed = append(unconfirmed, name)
		}
	}
	checkedNoExperiment := make(map[string]bool)
	if primary, ok := resolver.(primaryProjectResolver); ok && len(unconfirmed) > 0 {
		found, foundByType, err := primary.ResolveProjectsByTypeOnPrimary(ctx, result.OrgID, result.WorkspaceID, unconfirmed)
		if err != nil {
			return fmt.Errorf("%w: typed project lookup on the writer: %w", ErrProjectResolutionUnavailable, err)
		}
		if !a.publishProjectLookup(cacheKey, result, lookupFromTyped(found, foundByType), epoch) {
			return &ProjectAuthChangedError{}
		}
		_, typeScoped := resolver.(typeScopedProjectResolver)
		n := 0
		for _, name := range unconfirmed {
			if _, ok := result.GetProjectOfTypeInWorkspace(result.WorkspaceID, name, ProjectTypeExperiment); ok {
				a.clearNoExperimentProject(result.WorkspaceID, name)
				n++
			} else if req, listed := requests[name]; listed && typeScoped && !isReservedProjectName(name) {
				req.noExperiment = true
				requests[name] = req
				checkedNoExperiment[name] = true
			}
		}
		a.logger().Info("typed project lookup read the writer", "names", len(unconfirmed), "found", n)
	}

	// Auto-create via the write pool: an Observe project, for a name whose
	// untyped or "observe" resources find no project at all. A name only
	// Experiment resources ask for is never created.
	failed := make(map[string]bool)
	for _, name := range missing {
		req := requestFor(requests, name)
		if _, ok := result.GetProjectInWorkspace(result.WorkspaceID, name); ok || !(req.untyped || req.observe) {
			continue
		}
		// A hidden-project name that no key's routing has put in the map is
		// never created here: this would make a visible twin of the hidden
		// project. The name stays unresolved and the stamp drops its spans.
		if isReservedProjectName(name) {
			continue
		}
		// Deduplicate only within this authenticated result and project generation.
		// A fresh request must not inherit an old in-flight create after same-scope
		// replacement or a project invalidation for this organization.
		sfKey := strings.Join(
			[]string{
				cacheKey,
				fmt.Sprintf("%p", result),
				fmt.Sprintf("%d:%d", epoch.org, epoch.global),
				result.OrgID,
				result.WorkspaceID,
				name,
				ProjectTypeObserve,
			}, "\x00",
		)
		val, err, _ := a.sfProj.Do(sfKey, func() (any, error) {
			return getOrCreateObserveProject(ctx, resolver, result.OrgID, result.WorkspaceID, name)
		})
		// A stale authentication result or invalidated project generation must not
		// acknowledge a permanent drop either. Retry under the current scope.
		if a.cache.projectEntry(cacheKey, result) == nil || !a.cache.projectEpochMatches(result.OrgID, epoch) {
			return &ProjectAuthChangedError{}
		}
		if err != nil {
			a.log.Warn("project auto-create failed", "name", name, "org", result.OrgID, "err", err)
			// Only deterministic value/check failures are negatively cached.
			// Unique/FK conflicts, context cancellation and unknown errors may
			// recover; do not cache or acknowledge any of their spans.
			var pgErr *pgconn.PgError
			if errors.As(err, &pgErr) && (pgErr.Code == "22001" || pgErr.Code == "23514") {
				result.markFailed(name, time.Now())
				failed[name] = true
				continue
			}
			return fmt.Errorf("%w: %w", ErrProjectResolutionUnavailable, err)
		}
		project := val.(createdProject)
		id := project.id
		// GetOrCreateProject returns the Observe project of that name, new
		// or existing. Record PII settings and type before the name atomically
		// under the project generation fence.
		created := map[string]string{name: id}
		if !a.cache.publishForProjectEpoch(cacheKey, result, epoch, func() bool {
			if project.piiKnown && !result.SetProjectPIIRedactionInWorkspace(result.WorkspaceID, map[string]bool{id: project.piiRedaction}) {
				return false
			}
			result.SetProjectTypesInWorkspace(result.WorkspaceID, map[string]string{id: ProjectTypeObserve})
			return result.SetProjectsInWorkspace(result.WorkspaceID, created)
		}) {
			return &ProjectAuthChangedError{}
		}
	}

	// Remember per workspace that a name with its own project has no
	// Experiment project so subsequent experiment-typed spans do not keep
	// hitting the read pool and writer. Names with no project at all are never
	// negatively cached and continue to retry below.
	for _, name := range missing {
		if isReservedProjectName(name) || failed[name] {
			continue
		}
		if checkedNoExperiment[name] {
			if _, hasOwn := result.GetProjectInWorkspace(result.WorkspaceID, name); hasOwn {
				if !a.markNoExperimentProject(cacheKey, result, name, epoch) {
					return &ProjectAuthChangedError{}
				}
			}
		} else if req := requestFor(requests, name); req.experiment && req.noExperiment {
			if _, hasOwn := result.GetProjectInWorkspace(result.WorkspaceID, name); !hasOwn {
				a.clearNoExperimentProject(result.WorkspaceID, name)
			}
		}
	}

	// A requested Experiment project that neither the read pool nor the writer
	// shows, or that a resolver unable to read projects by type cannot show, is
	// not proof that none will exist: the request is retried, never dropped.
	// The one exception is a name marked noExperiment that has its own project
	// (found, cached or created above): its experiment resources take that
	// project (experimentProjectID, which the stamp uses too). A name whose
	// create failed permanently is dropped as before.
	pending := 0
	for _, name := range missing {
		if isReservedProjectName(name) || failed[name] || !requestFor(requests, name).experiment {
			continue
		}
		if _, ok := experimentProjectID(result, name, requests); !ok {
			pending++
		}
	}
	if pending > 0 {
		// Every such retryable refusal is logged: the resource kind and a
		// count, never a name, id, organization or workspace.
		a.logger().Info("typed project lookup found no experiment project; retrying",
			"kind", ProjectTypeExperiment, "names", pending)
		return fmt.Errorf("%w: %d typed project(s) not visible yet", ErrProjectResolutionUnavailable, pending)
	}

	return nil
}

// publishProjectLookup records one lookup on the request's result and its
// cache entry: settings, then types, then the projects by type, then the
// names, so a project id found through the map already has its setting and
// type. A false answer means the authenticated cache entry disappeared or was
// replaced, or the organization's project generation advanced meanwhile.
func (a *Authenticator) publishProjectLookup(cacheKey string, result *ResolveResult, l projectLookup, epoch projectEpoch) bool {
	return a.cache.publishForProjectEpoch(cacheKey, result, epoch, func() bool {
		if len(l.piiRedaction) > 0 && !result.SetProjectPIIRedactionInWorkspace(result.WorkspaceID, l.piiRedaction) {
			return false
		}
		if len(l.types) > 0 {
			result.SetProjectTypesInWorkspace(result.WorkspaceID, l.types)
		}
		if len(l.byType) > 0 && !result.SetTypedProjectsInWorkspace(result.WorkspaceID, l.byType) {
			return false
		}
		return result.SetProjectsInWorkspace(result.WorkspaceID, l.ids)
	})
}

// createdProject is the project an auto-create returned, new or existing, and
// its PII redaction setting. piiKnown is false when the resolver could not
// read the setting; piiRedaction is then meaningless and nothing is recorded.
type createdProject struct {
	id           string
	piiRedaction bool
	piiKnown     bool
}

// getOrCreateObserveProject auto-creates name as an Observe project. When the
// insert meets an existing row (a concurrent create, or a row the read pool
// did not see yet), the setting read is that row's own. A resolver that cannot
// read the setting reports it unknown rather than guessing off: the returned
// id may be an existing row with redaction on, so its setting stays unrecorded
// and reading it fails closed.
func getOrCreateObserveProject(
	ctx context.Context, resolver projectResolver, orgID, workspaceID, name string,
) (createdProject, error) {
	if creator, ok := resolver.(piiProjectCreator); ok {
		id, enabled, err := creator.GetOrCreateProjectWithPIIRedaction(ctx, orgID, workspaceID, name, ProjectTypeObserve)
		return createdProject{id: id, piiRedaction: enabled, piiKnown: true}, err
	}
	id, err := resolver.GetOrCreateProject(ctx, orgID, workspaceID, name, ProjectTypeObserve)
	return createdProject{id: id}, err
}

// resolveProjectsTyped looks names up through resolver, reading their
// trace_types and PII redaction settings too when the resolver can. types
// maps project id → trace_type and piiRedaction maps project id → setting;
// both are nil when the resolver cannot read them. byType maps name →
// trace_type → project id for every live project of the name, when the
// resolver can read them (typeScopedProjectResolver); every project in it has
// its type and setting in types and piiRedaction too.
func resolveProjectsTyped(
	ctx context.Context, resolver projectResolver, orgID, workspaceID string, names []string,
) (projectLookup, error) {
	var found map[string]ResolvedProject
	var foundByType map[string]map[string]ResolvedProject
	var err error
	if scoped, ok := resolver.(typeScopedProjectResolver); ok {
		found, foundByType, err = scoped.ResolveProjectsByType(ctx, orgID, workspaceID, names)
	} else if typed, ok := resolver.(typedProjectResolver); ok {
		found, err = typed.ResolveProjectsWithTypes(ctx, orgID, workspaceID, names)
	} else {
		ids, err := resolver.ResolveProjects(ctx, orgID, workspaceID, names)
		return projectLookup{ids: ids}, err
	}
	if err != nil {
		return projectLookup{}, err
	}
	return lookupFromTyped(found, foundByType), nil
}

// lookupFromTyped is the projectLookup of a typed lookup's projects.
func lookupFromTyped(found map[string]ResolvedProject, foundByType map[string]map[string]ResolvedProject) projectLookup {
	l := projectLookup{
		ids:          make(map[string]string, len(found)),
		types:        make(map[string]string, len(found)),
		piiRedaction: make(map[string]bool, len(found)),
	}
	for name, p := range found {
		l.ids[name] = p.ID
		l.types[p.ID] = p.TraceType
		l.piiRedaction[p.ID] = p.PIIRedaction
	}
	for name, projects := range foundByType {
		for traceType, p := range projects {
			if l.byType == nil {
				l.byType = make(map[string]map[string]string, len(foundByType))
			}
			if l.byType[name] == nil {
				l.byType[name] = make(map[string]string, len(projects))
			}
			l.byType[name][traceType] = p.ID
			l.types[p.ID] = p.TraceType
			l.piiRedaction[p.ID] = p.PIIRedaction
		}
	}
	return l
}

// recordProjectPIIRedaction keeps the PII redaction settings of resolved
// projects on the request's result and its cache entry. Unlike a trace_type,
// a setting is required, so failing to keep one fails the request as a
// retryable change of authentication.
func (a *Authenticator) recordProjectPIIRedaction(cacheKey string, result *ResolveResult, settings map[string]bool) bool {
	if len(settings) == 0 {
		return true
	}
	return a.cache.addProjectPIIRedactionScoped(cacheKey, result, settings)
}

// recordProjectTypes keeps the trace_types of resolved projects on the
// request's result and its cache entry. A type is a hint for the resource
// stamp (StampResourceAttrs), so failing to keep one only leaves that
// project's type unknown; it never fails the request.
func (a *Authenticator) recordProjectTypes(cacheKey string, result *ResolveResult, types map[string]string) {
	if len(types) == 0 {
		return
	}
	a.cache.addProjectTypesScoped(cacheKey, result, types)
}

// refreshKey re-validates a key in the background (warm stale refresh).
func (a *Authenticator) refreshKey(ctx context.Context, apiKey, secretKey string) {
	ctx, cancel := context.WithTimeout(ctx, 5*time.Second)
	defer cancel()

	ck := CacheKey(apiKey, secretKey)
	apiKeyID := APIKeyRevocationID(apiKey)
	ckEpoch, akEpoch := a.cache.keyGenerations(ck, apiKeyID)

	result, err := a.keyResolver().ValidateKey(ctx, apiKey, secretKey)
	if errors.Is(err, ErrKeyExpired) || result.Expired(time.Now()) {
		a.cache.invalidateGeneration(ck, ckEpoch)
		return
	}
	if err != nil {
		a.log.Debug("background key refresh failed", "err", err)
		return
	}
	if result == nil {
		a.cache.invalidateGeneration(ck, ckEpoch)
		return
	}
	a.cache.publishValidatedWithKey(ck, apiKeyID, result, ckEpoch, akEpoch)
}
