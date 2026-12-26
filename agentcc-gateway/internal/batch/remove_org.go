package batch

import (
	"errors"
	"fmt"
	"os"

	"github.com/futureagi/agentcc-gateway/internal/statedir"
)

var errOrgRemoved = fmt.Errorf("%w: the organization is being removed", ErrStateUnavailable)

// RefuseOrg makes this gateway take no new batch of orgID for
// statedir.RefuseFor, or take them again. Call it before RemoveOrg: a submit
// that is under way then leaves nothing behind. Batches in Redis are not
// refused.
func (p *Processor) RefuseOrg(orgID string, refuse bool) {
	if p.Shared() {
		return
	}
	p.refusedMu.Lock()
	defer p.refusedMu.Unlock()
	p.refused.Set(orgID, refuse)
}

func (p *Processor) refuses(orgID string) bool {
	p.refusedMu.Lock()
	defer p.refusedMu.Unlock()
	return p.refused.Has(orgID)
}

// RemoveOrg stops every batch of orgID that this gateway keeps, in memory or in
// the state folder, and removes it with its results. damaged counts the files
// that do not say whose they are. After an error the call can be repeated.
// Batches in Redis stay until they expire.
func (p *Processor) RemoveOrg(orgID string) (removed, damaged int, err error) {
	if p.Shared() || orgID == "" {
		return 0, 0, nil
	}
	p.batches.Range(func(_, value any) bool {
		if b := value.(*Batch); b.OrgID == orgID {
			p.drop(b)
			removed++
		}
		return true
	})
	if p.disk == nil {
		return removed, 0, nil
	}
	stored, damaged, err := p.disk.RemoveOrg(orgID)
	return removed + stored, damaged, err
}

// drop stops b and forgets it: the items that still run write nothing of it any
// more.
func (p *Processor) drop(b *Batch) {
	defer p.lockKeyed(b.ID)()
	p.stop(b, "cancelled", "")
	b.publishMu.Lock()
	defer b.publishMu.Unlock()
	b.finalStored = true
	b.mu.Lock()
	b.unstored = true
	b.mu.Unlock()
	b.written.Broadcast()
	p.batches.Delete(b.ID)
	if p.disk != nil {
		p.disk.Remove(b.ID)
	}
}

// RemoveOrg removes the batches of orgID. None of them may run.
func (s *DiskStore) RemoveOrg(orgID string) (removed, damaged int, err error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	for id, b := range s.batches {
		if b.orgID == orgID {
			s.remove(id, b)
			removed++
		}
	}
	for id := range s.leftovers {
		is, known, readErr := statedir.IsOf(s.file(id), orgID)
		switch {
		case errors.Is(readErr, os.ErrNotExist):
			s.take(id)
		case readErr != nil:
			err = readErr
		case !known:
			damaged++
		case is:
			if unlinkErr := s.unlink(id); unlinkErr != nil {
				err = unlinkErr
				continue
			}
			s.take(id)
		}
	}
	return removed, damaged, errors.Join(err, s.sync())
}
