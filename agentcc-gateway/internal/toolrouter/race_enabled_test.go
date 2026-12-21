//go:build race

package toolrouter

import "time"

const coldCatalogLoadBudget = 5 * time.Second
