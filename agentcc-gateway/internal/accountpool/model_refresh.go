package accountpool

import (
	"context"
	"crypto/rand"
	"errors"
	"hash/fnv"
	"log/slog"
	"net/http"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

const (
	// DefaultModelRefreshInterval is how often an account's models and usage
	// are read again without anyone asking for it.
	DefaultModelRefreshInterval = 45 * time.Minute

	modelRefreshWake      = 5 * time.Minute  // how often the scheduler looks for accounts that are due
	accountRefreshLockTTL = 10 * time.Minute // one replica refreshes an account at a time
	accountRefreshLimit   = 30 * time.Second // the model list of one account, in the background
	oneAccountModelsLimit = 10 * time.Second // the same while a person waits for that account
	workspaceModelsLimit  = 5 * time.Second  // the same for each account of a whole workspace
	connectDiscoveryWait  = 4 * time.Second  // how long a new connection waits for its models
	connectRetryDelay     = 2 * time.Second

	maxRefreshes            = 8
	maxRefreshesPerProvider = 2

	refusedRetryWait     = 6 * time.Hour // after 401 and 403, which time alone does not cure
	rateLimitedRetryWait = 15 * time.Minute
)

// How the last read of an account's models went, for AccountView.ModelsSync.
const (
	modelsSyncOK      = "ok"
	modelsSyncPending = "pending"
	modelsSyncFailed  = "failed"
	modelsSyncStatic  = "static" // the provider has no list; the models are suggestions
)

func modelsSyncState(a *Account) string {
	switch {
	case a.LastModelsSyncError != "":
		return modelsSyncFailed
	case a.ModelsVerified:
		return modelsSyncOK
	case IsGitHubCopilotOAuthAccount(a, CredentialMaterial{}):
		return modelsSyncStatic
	}
	return modelsSyncPending
}

// signInRefused reports whether a token refresh failed because the provider no
// longer accepts the sign-in, so that only a new one helps.
func signInRefused(err error) bool {
	if err == nil {
		return false
	}
	msg := strings.ToLower(err.Error())
	return strings.Contains(msg, "invalid_grant") || strings.Contains(msg, "status 401") || strings.Contains(msg, "http 401")
}

// freshCredentials is a's credentials, renewed when the token is about to
// expire or force is set. Renewed ones are stored and sent to the control plane:
// the old refresh token may be spent. With an error it returns the old ones,
// empty when they cannot be read.
func (m *Manager) freshCredentials(ctx context.Context, a *Account, force bool) (mat CredentialMaterial, renewed bool, err error) {
	mat, err = m.vault.Decrypt(a.WorkspaceID, a.ID, a.Ciphertext)
	if err != nil {
		return CredentialMaterial{}, false, err
	}
	if !force && (mat.RefreshToken == "" || mat.ExpiresAt == nil || m.now().Add(defaultRefreshBuffer).Before(*mat.ExpiresAt)) {
		return mat, false, nil
	}
	refresh := m.oauth.EnsureFreshTokenLatest
	if force {
		refresh = m.oauth.ForceRefreshTokenLatest
	}
	got, err := refresh(ctx, a.ID, func() (CredentialMaterial, error) {
		latest, ok := m.store.Get(a.ID)
		if !ok || latest.WorkspaceID != a.WorkspaceID {
			return CredentialMaterial{}, ErrNotFound
		}
		latestMat, err := m.vault.Decrypt(latest.WorkspaceID, latest.ID, latest.Ciphertext)
		if err == nil && latestMat.TokenURL == "" {
			if spec, ok := m.oauth.SpecFor(NormalizeOAuthProviderID(latest.OAuthProvider)); ok {
				latestMat.TokenURL = spec.TokenURL
			}
		}
		return latestMat, err
	}, func(updated CredentialMaterial) error {
		ct, err := m.vault.Encrypt(a.WorkspaceID, a.ID, updated)
		if err != nil {
			return err
		}
		if _, err := m.store.Update(a.ID, func(cur *Account) error {
			if cur.WorkspaceID != a.WorkspaceID {
				return ErrNotFound
			}
			cur.Ciphertext = ct
			cur.KeyFingerprint = MaskSecret(updated.ActiveSecret())
			cur.TokenExpiresAt = updated.ExpiresAt
			cur.ReauthRequired = false
			cur.UpdatedAt = m.now()
			return nil
		}); err != nil {
			return err
		}
		m.notifyAccountChanged(a.WorkspaceID, a.ID)
		m.notifyCredentialsRefreshed(a.WorkspaceID, a.ID, updated)
		return nil
	})
	if err != nil {
		return mat, false, err
	}
	return got, got.ActiveSecret() != mat.ActiveSecret(), nil
}

type accountRefreshOutcome struct {
	account        *Account
	liveSynced     bool
	staticFallback bool
	failed         bool
	unconfirmed    bool     // the provider's list lost most of its models; the old one stays until it does so again
	discovered     []string // the models that the account has now
	added, removed []string
	errMsg         string
	status         int // the provider's HTTP status when it refused, else 0
	retryAfter     time.Duration
}

// refreshSingleAccount reads the models of a from its provider and stores them.
// After a failure the list that was read before stays, with its verification.
func (m *Manager) refreshSingleAccount(ctx context.Context, a *Account) accountRefreshOutcome {
	out := accountRefreshOutcome{account: a}
	if a == nil || a.Paused || !IsOAuthAuthType(a.AuthType) {
		return out
	}
	ctx, cancel := context.WithTimeout(ctx, accountRefreshLimit)
	defer cancel()

	// Renew an expiring token first, so that a sign-in that can still be renewed does
	// not fail with 401.
	mat, _, err := m.freshCredentials(ctx, a, false)
	switch {
	case mat.ActiveSecret() == "":
		out.errMsg = "failed to decrypt account credentials"
	case signInRefused(err):
		m.MarkReauthRequired(a.ID, true)
		out.errMsg, out.status = "the provider no longer renews the sign-in; connect the account again", http.StatusUnauthorized
	}
	if out.errMsg != "" {
		m.recordModelsFailure(&out)
		return out
	}
	res, err := m.discoverModels(ctx, a, mat)
	if err != nil {
		out.errMsg = err.Error()
		var refused *upstreamRefusal
		if errors.As(err, &refused) {
			out.status, out.retryAfter = refused.status, refused.retryAfter
		}
		m.recordModelsFailure(&out)
		return out
	}

	now := m.now()
	updated, err := m.store.Update(a.ID, func(cur *Account) error {
		out.unconfirmed, out.added, out.removed = false, nil, nil // the store can call this again
		if cur.WorkspaceID != a.WorkspaceID || cur.Paused {
			return ErrNotFound
		}
		attempt := now
		cur.LastModelsAttemptAt, cur.NextModelsAttemptAt = &attempt, nil
		cur.ModelsSyncFailures, cur.LastModelsSyncError = 0, ""
		if res.Static {
			if !cur.ExplicitModels && len(cur.Models) == 0 {
				cur.Models = res.Models
			}
			cur.ModelsVerified = false
			return nil
		}
		cur.ReauthRequired = false
		before := cur.DiscoveredModels
		if cur.ModelsVerified && !cur.ModelsDropSeen && 2*len(res.Models) < len(before) {
			next := now.Add(modelsFailureWait(1, 0, 0))
			cur.ModelsDropSeen, cur.NextModelsAttemptAt = true, &next
			out.unconfirmed = true
			return nil
		}
		cur.ModelsDropSeen = false
		out.added, out.removed = modelChanges(before, res.Models)
		if len(out.added)+len(out.removed) > 0 || !cur.ModelsVerified {
			cur.ModelsMirrorPending = true
		}
		dropSavedDefaults(cur)
		cur.DiscoveredModels = res.Models
		cur.ModelsFiltered, cur.ModelsTruncated = res.Filtered, res.Truncated
		// Replace stale/unverified default catalog entries with the live provider response.
		had := cur.Models
		cur.Models = append([]string(nil), res.Models...)
		if cur.ExplicitModels {
			if len(cur.UserModels) == 0 {
				cur.UserModels = had
			}
			cur.Models = sanitizeModels(append(append([]string(nil), cur.UserModels...), res.Models...))
		}
		cur.ModelsVerified = true
		cur.LastModelsSyncAt = &attempt
		cur.UpdatedAt = now
		return nil
	})
	if err != nil {
		out.failed = true
		out.errMsg = "failed to persist discovered models"
		return out
	}
	out.account = updated
	if res.Static {
		out.staticFallback, out.discovered = true, res.Models
		return out
	}
	if out.unconfirmed {
		m.forgetDiscoveredModels(a.ID) // the second read must be the provider's
		slog.Warn("provider lists far fewer models than before; keeping the previous list until a second read",
			"account_id", a.ID, "provider", a.Provider, "before", len(updated.DiscoveredModels), "now", len(res.Models))
	}
	out.liveSynced = true
	out.discovered = updated.DiscoveredModels
	return out
}

// recordModelsFailure notes out's failure on its account and when to try again.
// A provider that limits the rate is left alone for all of its accounts.
func (m *Manager) recordModelsFailure(out *accountRefreshOutcome) {
	out.failed = true
	a, now := out.account, m.now()
	_, _ = m.store.Update(a.ID, func(cur *Account) error {
		if cur.WorkspaceID != a.WorkspaceID {
			return ErrNotFound
		}
		attempt := now
		cur.LastModelsSyncError = out.errMsg
		cur.LastModelsAttemptAt = &attempt
		cur.ModelsSyncFailures++
		next := now.Add(modelsFailureWait(cur.ModelsSyncFailures, out.status, out.retryAfter))
		cur.NextModelsAttemptAt = &next
		return nil
	})
	if out.status == http.StatusTooManyRequests {
		ctx, cancel := context.WithTimeout(context.Background(), redisOpTimeout)
		defer cancel()
		_ = m.shared.SetShared(ctx, providerPauseKey(a), "1", modelsFailureWait(1, out.status, out.retryAfter))
	}
}

func providerPauseKey(a *Account) string {
	return "models_paused:" + canonicalCatalogProvider(a.Provider)
}

// modelsFailureWait is how long to wait after the given number of failures in a
// row, of which the last had the HTTP status.
func modelsFailureWait(failures, status int, retryAfter time.Duration) time.Duration {
	switch status {
	case http.StatusUnauthorized, http.StatusForbidden:
		return refusedRetryWait
	case http.StatusTooManyRequests:
		return min(max(retryAfter, rateLimitedRetryWait), refusedRetryWait)
	}
	switch failures {
	case 0, 1:
		return 5 * time.Minute
	case 2:
		return 15 * time.Minute
	case 3:
		return time.Hour
	}
	return refusedRetryWait
}

// clearModelsBackoff makes the models of an account with new credentials due now.
func clearModelsBackoff(a *Account) {
	if a.ModelsSyncFailures > 0 {
		a.ModelsSyncFailures = 0
		a.LastModelsAttemptAt, a.NextModelsAttemptAt = nil, nil
	}
}

// modelsDue reports whether a's models are to be read again at now. The wait
// differs by up to 20% per account, always the same for one, so that accounts
// that were connected or restored together do not stay in step.
func modelsDue(a *Account, now time.Time, interval time.Duration) bool {
	if a.NextModelsAttemptAt != nil {
		return !now.Before(*a.NextModelsAttemptAt)
	}
	last := a.LastModelsAttemptAt
	if last == nil {
		last = a.LastModelsSyncAt
	}
	if last == nil {
		return true
	}
	spread := time.Duration(float64(interval) * (0.8 + 0.4*idFraction(a.ID)))
	return !now.Before(last.Add(spread))
}

// idFraction is a number in [0, 1) that is always the same for id.
func idFraction(id string) float64 {
	h := fnv.New32a()
	_, _ = h.Write([]byte(id))
	return float64(h.Sum32()%1000) / 1000
}

// StartModelRefreshTicker keeps the models and the usage of connected accounts
// current: each account about once per interval, never with an interval of 0. It
// also sweeps expired OAuth pending states every minute.
func (m *Manager) StartModelRefreshTicker(ctx context.Context, interval time.Duration) {
	ctx, cancel := context.WithCancel(ctx)
	context.AfterFunc(m.background, cancel)
	go func() {
		sweep := time.NewTicker(time.Minute)
		defer sweep.Stop()
		for {
			select {
			case <-ctx.Done():
				return
			case <-sweep.C:
				if m.oauth != nil {
					m.oauth.SweepExpired()
				}
			}
		}
	}()
	if interval <= 0 {
		return
	}
	wake := min(interval, modelRefreshWake)
	// Replicas that start together do not all begin at once.
	first := wake
	if wake == modelRefreshWake {
		first = time.Minute + time.Duration(idFraction(m.instanceID)*float64(2*time.Minute))
	}
	go func() {
		timer := time.NewTimer(first)
		defer timer.Stop()
		for {
			select {
			case <-ctx.Done():
				return
			case <-timer.C:
				m.refreshDueAccounts(ctx, interval, wake)
				timer.Reset(wake)
			}
		}
	}()
}

// refreshDueAccounts refreshes every account that is due. With a store that
// replicas share, only the leader does.
func (m *Manager) refreshDueAccounts(ctx context.Context, interval, wake time.Duration) {
	var accounts []*Account
	if rc, ok := m.store.(RefreshCoordinator); ok {
		// The leader renews its lease at each wake-up, so it must outlast one.
		leader, err := rc.TryAcquireRefreshLeader(ctx, m.instanceID, wake+time.Minute)
		if err != nil || !leader {
			return
		}
		workspaces, err := rc.ListWorkspaces(ctx)
		if err != nil {
			return
		}
		for _, ws := range workspaces {
			accounts = append(accounts, m.store.List(ws)...)
		}
	} else {
		accounts = m.store.List("")
	}

	now := m.now()
	byProvider := make(map[string][]*Account)
	for _, a := range accounts {
		if a != nil && a.WorkspaceID != "" && !a.Paused && IsOAuthAuthType(a.AuthType) && modelsDue(a, now, interval) {
			canon := canonicalCatalogProvider(a.Provider)
			byProvider[canon] = append(byProvider[canon], a)
		}
	}

	var wg sync.WaitGroup
	var mu sync.Mutex
	outcomes := make(map[string][]accountRefreshOutcome) // by workspace
	slots := make(chan struct{}, maxRefreshes)
	for _, due := range byProvider {
		var next atomic.Int64
		for range min(maxRefreshesPerProvider, len(due)) {
			wg.Add(1)
			go func() {
				defer wg.Done()
				for i := next.Add(1) - 1; int(i) < len(due); i = next.Add(1) - 1 {
					select {
					case slots <- struct{}{}:
					case <-ctx.Done():
						return
					}
					out, done := m.refreshDueAccount(ctx, due[i], interval)
					<-slots
					if done {
						mu.Lock()
						outcomes[due[i].WorkspaceID] = append(outcomes[due[i].WorkspaceID], out)
						mu.Unlock()
					}
				}
			}()
		}
	}
	wg.Wait()
	for ws, outs := range outcomes {
		m.recordWorkspaceRefresh(ws, outs)
	}
}

// refreshDueAccount refreshes one account that was due when it was listed. done
// is false when somebody else has done it, or does now, or its provider rests.
func (m *Manager) refreshDueAccount(ctx context.Context, a *Account, interval time.Duration) (out accountRefreshOutcome, done bool) {
	if _, paused, err := m.shared.GetShared(ctx, providerPauseKey(a)); err != nil || paused {
		return out, false
	}
	lock, owner := "refresh_lock:"+a.ID, rand.Text()
	if ok, err := m.shared.AcquireLock(ctx, lock, owner, accountRefreshLockTTL); err != nil || !ok {
		return out, false
	}
	defer func() {
		ctx, cancel := context.WithTimeout(context.WithoutCancel(ctx), redisOpTimeout)
		defer cancel()
		m.shared.ReleaseLock(ctx, lock, owner)
	}()
	latest, ok := m.store.Get(a.ID)
	if !ok || latest.Paused || !modelsDue(latest, m.now(), interval) {
		return out, false
	}
	out = m.refreshSingleAccount(ctx, latest)
	m.mirrorModels(out)
	if m.usageProbes.Load() && out.status != http.StatusUnauthorized {
		if latest, ok = m.store.Get(a.ID); ok {
			usageCtx, cancel := context.WithTimeout(ctx, usageProbeTimeout)
			defer cancel()
			if _, _, source, err := m.refreshUsage(usageCtx, latest); err != nil {
				slog.Debug("account usage probe failed", "account_id", a.ID, "reason", sanitizeUsageProbeError(source, err))
			}
		}
	}
	return out, true
}

// recordWorkspaceRefresh notes on workspaceID when its models were last read,
// and why that failed. It returns the time of the last read that worked.
func (m *Manager) recordWorkspaceRefresh(workspaceID string, outcomes []accountRefreshOutcome) (last *time.Time, now time.Time) {
	now = m.now()
	synced, errMsg := false, ""
	for _, o := range outcomes {
		if o.liveSynced {
			synced = true
		} else if o.failed && errMsg == "" {
			errMsg = o.errMsg
		}
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	m.wsLastModelsRefreshAttemptAt[workspaceID] = now
	if synced {
		m.wsLastModelsRefreshAt[workspaceID] = now
		m.wsLastModelsRefreshError[workspaceID] = ""
	} else if errMsg != "" {
		m.wsLastModelsRefreshError[workspaceID] = errMsg
	}
	if at, ok := m.wsLastModelsRefreshAt[workspaceID]; ok {
		last = timePtr(at)
	}
	return last, now
}

// SetOnModelsDiscovered registers a hook that gets an account's list of models
// when the control plane may not have it. It calls ConfirmModelsMirrored once
// the control plane has saved the list; until then the hook gets it again at
// each refresh.
func (m *Manager) SetOnModelsDiscovered(fn func(workspaceID, accountID string, models []string)) {
	m.mu.Lock()
	m.onModelsDiscovered = fn
	m.mu.Unlock()
}

// mirrorModels gives the models of a refreshed account to the control plane,
// unless it has them.
func (m *Manager) mirrorModels(out accountRefreshOutcome) {
	a := out.account
	if !out.liveSynced || !a.ModelsMirrorPending {
		return
	}
	m.mu.RLock()
	fn := m.onModelsDiscovered
	m.mu.RUnlock()
	if fn != nil {
		fn(a.WorkspaceID, a.ID, append([]string(nil), a.DiscoveredModels...))
	}
}

// ConfirmModelsMirrored notes that the control plane holds models for the
// account. A list that has changed since is still to be sent.
func (m *Manager) ConfirmModelsMirrored(accountID string, models []string) {
	errUnchanged := errors.New("nothing to confirm")
	_, _ = m.store.Update(accountID, func(cur *Account) error {
		if !cur.ModelsMirrorPending || !sameModels(cur.DiscoveredModels, models) {
			return errUnchanged
		}
		cur.ModelsMirrorPending = false
		return nil
	})
}

// LatestCredentials is the stored credential material of an account, for a
// control plane that did not get it at first.
func (m *Manager) LatestCredentials(workspaceID, accountID string) (CredentialMaterial, bool) {
	a, ok := m.store.Get(accountID)
	if !ok || a.WorkspaceID != workspaceID {
		return CredentialMaterial{}, false
	}
	mat, err := m.vault.Decrypt(a.WorkspaceID, a.ID, a.Ciphertext)
	return mat, err == nil && mat.ActiveSecret() != ""
}

// discoverOnConnect reads the models of the account in view, which was just
// connected, and waits a few seconds for them. When they take longer or fail,
// the account stays connected, view says that they are pending, and the read
// goes on in the background, then to the control plane. Only a gateway that
// serves does this (EnableUsageProbes).
func (m *Manager) discoverOnConnect(ctx context.Context, view *AccountView) *AccountView {
	if view == nil || !m.usageProbes.Load() {
		return view
	}
	a, ok := m.store.Get(view.ID)
	if !ok {
		return view
	}
	done := make(chan accountRefreshOutcome, 1)
	// Set by the side that decides first whether the answer has the models. The
	// control plane saves those of the answer; the others are sent to it.
	var decided atomic.Bool
	go func() {
		out := m.refreshSingleAccount(m.background, a)
		inAnswer := !out.failed && decided.CompareAndSwap(false, true)
		done <- out
		if inAnswer {
			return
		}
		if out.failed && out.status != http.StatusUnauthorized && out.status != http.StatusForbidden && out.status != http.StatusTooManyRequests {
			select {
			case <-m.background.Done():
				return
			case <-time.After(connectRetryDelay):
			}
			out = m.refreshSingleAccount(m.background, a)
		}
		m.mirrorModels(out)
	}()

	pending := func() *AccountView {
		v := *view
		v.ModelsSync = modelsSyncPending
		return &v
	}
	timer := time.NewTimer(connectDiscoveryWait)
	defer timer.Stop()
	var out accountRefreshOutcome
	select {
	case out = <-done:
	case <-timer.C:
		if decided.CompareAndSwap(false, true) {
			return pending()
		}
		out = <-done
	case <-ctx.Done():
		if decided.CompareAndSwap(false, true) {
			return pending()
		}
		out = <-done
	}
	if out.failed {
		return pending()
	}
	return m.toView(out.account)
}

// AccountRefreshResult is the answer of POST /-/account-pools/{id}/refresh: one
// result for each part, so that a failure of one does not hide the others.
type AccountRefreshResult struct {
	Account     *AccountView        `json:"account"`
	Credentials string              `json:"credentials"` // ok, renewed, reauth_required or failed; never a token
	Models      ModelsRefreshStatus `json:"models"`
	Usage       UsageRefreshStatus  `json:"usage"`
	// MirrorCredentials is set only for the control plane, and only when the token was renewed.
	MirrorCredentials *CredentialMaterial `json:"mirror_credentials,omitempty"`
}

// ModelsRefreshStatus says how a read of an account's models went: ok, static,
// failed, skipped (a paused account) or unconfirmed (far fewer models than
// before, which a second read must confirm).
type ModelsRefreshStatus struct {
	Status  string   `json:"status"`
	Count   int      `json:"count"`
	Added   []string `json:"added"`
	Removed []string `json:"removed"`
	Error   string   `json:"error,omitempty"`
}

// UsageRefreshStatus says how a read of an account's usage went: ok, failed,
// skipped or unsupported (the provider has no usage to read).
type UsageRefreshStatus struct {
	Status string `json:"status"`
	Error  string `json:"error,omitempty"`
}

// RefreshAccount brings one account up to date for a person who may manage it:
// it renews a token that is about to expire, or that the provider has refused,
// and then reads the models and the usage at the same time.
func (m *Manager) RefreshAccount(ctx context.Context, caller Caller, id string) (*AccountRefreshResult, error) {
	a, err := m.accountToManage(caller, id)
	if err != nil {
		return nil, err
	}
	res := &AccountRefreshResult{
		Credentials: "ok",
		Models:      ModelsRefreshStatus{Status: "skipped", Count: len(a.DiscoveredModels), Added: []string{}, Removed: []string{}},
		Usage:       UsageRefreshStatus{Status: "skipped"},
	}
	if a.Paused {
		res.Account = m.toView(a)
		return res, nil
	}
	mat, renewed, err := m.freshCredentials(ctx, a, a.ReauthRequired)
	switch {
	case renewed:
		res.Credentials, res.MirrorCredentials = "renewed", &mat
	case signInRefused(err):
		m.MarkReauthRequired(a.ID, true)
		res.Credentials = "reauth_required"
	case err != nil:
		res.Credentials = "failed"
	}
	if latest, ok := m.store.Get(a.ID); ok {
		a = latest
	}
	if res.Credentials == "reauth_required" {
		const reason = "the provider no longer renews the sign-in; connect the account again"
		res.Models.Status, res.Models.Error = "failed", reason
		res.Usage.Status, res.Usage.Error = "failed", reason
		res.Account = m.toView(a)
		return res, nil
	}

	var wg sync.WaitGroup
	wg.Add(1)
	go func() {
		defer wg.Done()
		usageCtx, cancel := context.WithTimeout(ctx, usageProbeTimeout)
		defer cancel()
		// Not a failure that was kept from before the token was renewed.
		_, _, source, err := m.readUsage(usageCtx, a, renewed)
		switch {
		case err == nil:
			res.Usage.Status = "ok"
		case source == "unsupported_provider":
			res.Usage.Status = "unsupported"
		default:
			res.Usage = UsageRefreshStatus{Status: "failed", Error: sanitizeUsageProbeError(source, err)}
		}
	}()
	modelsCtx, cancel := context.WithTimeout(ctx, oneAccountModelsLimit)
	defer cancel()
	out := m.refreshSingleAccount(modelsCtx, a)
	wg.Wait()
	m.mirrorModels(out)
	m.recordWorkspaceRefresh(a.WorkspaceID, []accountRefreshOutcome{out})

	switch {
	case out.failed:
		res.Models.Status, res.Models.Error = "failed", out.errMsg
	case out.unconfirmed:
		res.Models.Status = "unconfirmed"
	case out.staticFallback:
		res.Models.Status = "static"
	default:
		res.Models.Status = "ok"
	}
	if !out.failed {
		res.Models.Count = len(out.discovered)
	}
	if len(out.added) > 0 {
		res.Models.Added = out.added
	}
	if len(out.removed) > 0 {
		res.Models.Removed = out.removed
	}
	latest, ok := m.store.Get(a.ID)
	if !ok {
		return nil, ErrNotFound
	}
	res.Account = m.toView(latest)
	return res, nil
}

// accountToManage is the OAuth account id when caller may manage it.
func (m *Manager) accountToManage(caller Caller, id string) (*Account, error) {
	if !caller.Valid() {
		return nil, ErrUnauthenticated
	}
	a, ok := m.store.Get(id)
	if !ok || a.WorkspaceID != caller.WorkspaceID {
		return nil, ErrNotFound
	}
	if !CanMutate(caller, a) {
		return nil, ErrForbidden
	}
	if !IsOAuthAuthType(a.AuthType) {
		return nil, ErrOAuthOnly
	}
	return a, nil
}
