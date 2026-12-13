// Package rpm describes the request budgets checked together on admission.
package rpm

type Budget struct {
	Key   string
	Limit int
}

type Decision struct {
	Allowed      bool
	Limit        int
	Remaining    int
	ResetSeconds int
}

// Binding returns the last exhausted budget to reopen. If neither is
// exhausted it reports the one with fewer requests left after admission.
func (d Decision) Binding(other Decision) Decision {
	switch {
	case d.Allowed != other.Allowed:
		if !other.Allowed {
			return other
		}
	case !d.Allowed:
		if other.ResetSeconds > d.ResetSeconds {
			return other
		}
	case other.Remaining < d.Remaining:
		return other
	}
	return d
}
