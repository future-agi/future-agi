package auth

import "time"

// appClockMargin is how far the control plane's clock may be behind this
// gateway's: a first list says when its keys were made by the former, and the
// time is compared with the latter. Too much of it costs a question for each
// organization that is that young, too little would miss one that is new.
const appClockMargin = 10 * time.Minute

// SetOnNewOrg has fn told of each organization whose first key comes to this
// store, and since when it can be here by this gateway's clock: now, or for the
// first list since its oldest key was made (the zero time when the list does not
// say). The organization's settings come from elsewhere and may not be here yet
// (tenant.Store.MeetOrg): the control plane pushes keys and settings one by one,
// and each to one replica. fn runs before the key can be used and with the
// store's lock held, so it must not call the store.
func (ks *KeyStore) SetOnNewOrg(fn func(orgID string, since time.Time)) {
	ks.mu.Lock()
	defer ks.mu.Unlock()
	ks.onNewOrg = fn
}

// meetOrgLocked tells onNewOrg of orgID if no key of it was ever here.
func (ks *KeyStore) meetOrgLocked(orgID string, since time.Time) {
	if _, met := ks.orgsMet[orgID]; met || orgID == "" {
		return
	}
	if ks.orgsMet == nil {
		ks.orgsMet = map[string]struct{}{}
	}
	ks.orgsMet[orgID] = struct{}{}
	if ks.onNewOrg != nil {
		ks.onNewOrg(orgID, since)
	}
}

// meetListLocked is meetOrgLocked for the keys of a control-plane list.
func (ks *KeyStore) meetListLocked(keys []SyncedKey) {
	now := ks.now()
	since := map[string]time.Time{}
	for _, sk := range keys {
		orgID, made := sk.Metadata["org_id"], time.Time{}
		if ks.listMet {
			made = now
		} else if sk.CreatedAt != nil {
			if made = sk.CreatedAt.Add(appClockMargin); made.After(now) {
				made = now
			}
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
