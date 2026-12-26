package auth

import "time"

// SetOnNewOrg has fn told of each organization whose first key comes to this
// store from a list or from another replica's copy, and since when it can be
// here: now, or for the first list since its oldest key was made (the zero time
// when the list does not say). The organization's settings come from elsewhere
// and may not be here yet (tenant.Store.MeetOrg). A key the control plane pushes
// here is not told of: it pushes the settings here too. fn runs before the key
// can be used and with the store's lock held, so it must not call the store.
func (ks *KeyStore) SetOnNewOrg(fn func(orgID string, since time.Time)) {
	ks.mu.Lock()
	defer ks.mu.Unlock()
	ks.onNewOrg = fn
}

// noteOrgLocked records that a key of orgID is here, and reports whether it is
// the organization's first.
func (ks *KeyStore) noteOrgLocked(orgID string) bool {
	if orgID == "" {
		return false
	}
	if _, met := ks.orgsMet[orgID]; met {
		return false
	}
	if ks.orgsMet == nil {
		ks.orgsMet = map[string]struct{}{}
	}
	ks.orgsMet[orgID] = struct{}{}
	return true
}

// meetOrgLocked is noteOrgLocked for a key that the control plane did not push
// here itself.
func (ks *KeyStore) meetOrgLocked(orgID string, since time.Time) {
	if ks.noteOrgLocked(orgID) && ks.onNewOrg != nil {
		ks.onNewOrg(orgID, since)
	}
}

// meetListLocked is meetOrgLocked for a control-plane list.
func (ks *KeyStore) meetListLocked(keys []SyncedKey) {
	since := map[string]time.Time{}
	for _, sk := range keys {
		orgID, made := sk.Metadata["org_id"], time.Time{}
		if ks.listMet {
			made = ks.now()
		} else if sk.CreatedAt != nil {
			made = *sk.CreatedAt
		}
		if oldest, seen := since[orgID]; !seen || made.Before(oldest) {
			since[orgID] = made
		}
	}
	for orgID, at := range since {
		ks.meetOrgLocked(orgID, at)
	}
	ks.listMet = true
}
