package auth

import (
	"crypto/sha256"
	"sync"
	"time"
)

// noExperimentProjectTTL is how long a workspace remembers that a project name
// has no Experiment project after both the read pool and the writer answered
// without one. Only fixed-size SHA-256 digests and expiry times are retained,
// never request strings, and entries are bounded per workspace and globally.
const (
	noExperimentProjectTTL      = 30 * time.Second
	maxNoExperimentPerWorkspace = 256
	maxNoExperimentWorkspaces   = 1024
)

type noExperimentEntry struct {
	until time.Time
	orgID string
	epoch projectEpoch
}

// noExperimentCache is a bounded per-workspace negative cache of project names
// confirmed to have no Experiment project. Entries are fenced by organization
// project epoch so an invalidation makes prior negative entries invisible
// immediately.
type noExperimentCache struct {
	mu         sync.Mutex
	workspaces map[string]map[[sha256.Size]byte]noExperimentEntry
}

func (c *noExperimentCache) has(orgID, workspaceID, name string, now time.Time, currentEpoch projectEpoch) bool {
	if c == nil || orgID == "" || workspaceID == "" || name == "" {
		return false
	}
	digest := sha256.Sum256([]byte(name))
	c.mu.Lock()
	defer c.mu.Unlock()
	entries := c.workspaces[workspaceID]
	if entries == nil {
		return false
	}
	entry, ok := entries[digest]
	if !ok {
		return false
	}
	if !now.Before(entry.until) || entry.orgID != orgID || entry.epoch != currentEpoch {
		delete(entries, digest)
		if len(entries) == 0 {
			delete(c.workspaces, workspaceID)
		}
		return false
	}
	return true
}

func (c *noExperimentCache) mark(orgID, workspaceID, name string, now time.Time, epoch projectEpoch) {
	if c == nil || orgID == "" || workspaceID == "" || validateProjectName(name, "project_name") != nil {
		return
	}
	digest := sha256.Sum256([]byte(name))
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.workspaces == nil {
		c.workspaces = make(map[string]map[[sha256.Size]byte]noExperimentEntry)
	}
	entries := c.workspaces[workspaceID]
	if entries == nil {
		if len(c.workspaces) >= maxNoExperimentWorkspaces {
			for ws, wsEntries := range c.workspaces {
				for k, e := range wsEntries {
					if !now.Before(e.until) {
						delete(wsEntries, k)
					}
				}
				if len(wsEntries) == 0 {
					delete(c.workspaces, ws)
				}
			}
			if len(c.workspaces) >= maxNoExperimentWorkspaces {
				return
			}
		}
		entries = make(map[[sha256.Size]byte]noExperimentEntry)
		c.workspaces[workspaceID] = entries
	}
	if len(entries) >= maxNoExperimentPerWorkspace {
		for k, e := range entries {
			if !now.Before(e.until) {
				delete(entries, k)
			}
		}
		if len(entries) >= maxNoExperimentPerWorkspace {
			entries = make(map[[sha256.Size]byte]noExperimentEntry)
			c.workspaces[workspaceID] = entries
		}
	}
	entries[digest] = noExperimentEntry{
		until: now.Add(noExperimentProjectTTL),
		orgID: orgID,
		epoch: epoch,
	}
}

func (c *noExperimentCache) clear(workspaceID, name string) {
	if c == nil || workspaceID == "" || name == "" {
		return
	}
	digest := sha256.Sum256([]byte(name))
	c.mu.Lock()
	defer c.mu.Unlock()
	entries := c.workspaces[workspaceID]
	if entries == nil {
		return
	}
	delete(entries, digest)
	if len(entries) == 0 {
		delete(c.workspaces, workspaceID)
	}
}

func (a *Authenticator) hasNoExperimentProject(orgID, workspaceID, name string) bool {
	if a == nil || a.cache == nil || orgID == "" || workspaceID == "" || name == "" {
		return false
	}
	epoch := a.cache.projectEpoch(orgID)
	return a.noExperiment.has(orgID, workspaceID, name, a.now(), epoch)
}

func (a *Authenticator) markNoExperimentProject(cacheKey string, result *ResolveResult, name string, epoch projectEpoch) bool {
	if a == nil || a.cache == nil || result == nil {
		return false
	}
	if a.cache.projectEntry(cacheKey, result) == nil || !a.cache.projectEpochMatches(result.OrgID, epoch) {
		return false
	}
	// Record outside projectGenMu so pruning never stalls other tenants.
	// Because the entry carries epoch, any concurrent invalidation bumping
	// the organization's project generation makes it invisible on read.
	a.noExperiment.mark(result.OrgID, result.WorkspaceID, name, a.now(), epoch)
	return a.cache.projectEntry(cacheKey, result) != nil && a.cache.projectEpochMatches(result.OrgID, epoch)
}

func (a *Authenticator) clearNoExperimentProject(workspaceID, name string) {
	if a == nil {
		return
	}
	a.noExperiment.clear(workspaceID, name)
}
