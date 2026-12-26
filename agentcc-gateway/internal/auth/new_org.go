package auth

// SetOnNewOrg has fn told of each organization whose first key comes to this
// store after its first list, from a later list or from another replica's copy.
// The organization's settings come from elsewhere and may not be here yet
// (tenant.Store.MeetOrg). A key the control plane pushes here is not told of:
// it pushes the settings here too. fn runs before the key can be used and with
// the store's lock held, so it must not call the store.
func (ks *KeyStore) SetOnNewOrg(fn func(orgID string)) {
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
func (ks *KeyStore) meetOrgLocked(orgID string) {
	if ks.noteOrgLocked(orgID) && ks.listMet && ks.onNewOrg != nil {
		ks.onNewOrg(orgID)
	}
}

// meetListLocked is meetOrgLocked for a control-plane list. The settings are
// loaded beside the first one, so its organizations are not new.
func (ks *KeyStore) meetListLocked(keys []SyncedKey) {
	for _, sk := range keys {
		ks.meetOrgLocked(sk.Metadata["org_id"])
	}
	ks.listMet = true
}
