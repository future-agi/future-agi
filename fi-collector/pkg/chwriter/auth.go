package chwriter

import (
	"fmt"
	"net/http"
	"os"
	"strings"
)

const (
	AuthModePassword = "password"
	AuthModeToken    = "token"
)

func normalizeAuthMode(raw string) (string, error) {
	mode := strings.ToLower(strings.TrimSpace(raw))
	if mode == "" {
		return AuthModePassword, nil
	}
	switch mode {
	case AuthModePassword, AuthModeToken:
		return mode, nil
	default:
		return "", fmt.Errorf("chwriter: unsupported auth_mode %q (expected %q or %q)", raw, AuthModePassword, AuthModeToken)
	}
}

func validateAuthConfig(authMode, tokenFile string) error {
	mode, err := normalizeAuthMode(authMode)
	if err != nil {
		return err
	}
	if mode == AuthModeToken && strings.TrimSpace(tokenFile) == "" {
		return fmt.Errorf("chwriter: token_file is required when auth_mode is %q", AuthModeToken)
	}
	return nil
}

func readTokenFile(path string) (string, error) {
	trimmedPath := strings.TrimSpace(path)
	if trimmedPath == "" {
		return "", fmt.Errorf("chwriter: token_file is required when auth_mode is %q", AuthModeToken)
	}
	raw, err := os.ReadFile(trimmedPath)
	if err != nil {
		return "", fmt.Errorf("chwriter: failed to read token_file: %w", err)
	}
	token := strings.TrimSpace(string(raw))
	if token == "" {
		return "", fmt.Errorf("chwriter: token_file is empty")
	}
	return token, nil
}

// applyAuth attaches ClickHouse authentication to req.
// In password mode (the default), BasicAuth is set when Username is non-empty.
// In token mode, the token file is freshly read on every request so mounted
// secret rotations take effect immediately without logging the token value.
func (w *Writer) applyAuth(req *http.Request) error {
	mode, err := normalizeAuthMode(w.cfg.AuthMode)
	if err != nil {
		return err
	}
	if mode == AuthModeToken {
		token, err := readTokenFile(w.cfg.TokenFile)
		if err != nil {
			return err
		}
		if w.cfg.Username != "" {
			req.SetBasicAuth(w.cfg.Username, token)
		} else {
			req.Header.Set("Authorization", "Bearer "+token)
		}
		return nil
	}
	if w.cfg.Username != "" {
		req.SetBasicAuth(w.cfg.Username, w.cfg.Password)
	}
	return nil
}
