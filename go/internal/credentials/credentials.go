package credentials

import (
	"bytes"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/letsfuckuestc/fuckuestc-cli/go/internal/config"
	clierr "github.com/letsfuckuestc/fuckuestc-cli/go/internal/errors"
)

var (
	sensitiveHeaderNames = map[string]struct{}{
		"authorization":       {},
		"proxy-authorization": {},
		"cookie":              {},
		"set-cookie":          {},
		"x-csrf-token":        {},
		"x-api-key":           {},
	}
	credRegexOnce     sync.Once
	tokenPrefixRE     *regexp.Regexp
	bearerBasicRE     *regexp.Regexp
	jsonSecretFieldRE *regexp.Regexp
	formSecretFieldRE *regexp.Regexp
)

func initCredRegexes() {
	credRegexOnce.Do(func() {
		tokenPrefixRE = regexp.MustCompile(`\b(mcp_oauth_|mcp_refresh_|mcp_dev_|fuk_|bbs_)[A-Za-z0-9._~+/=-]{4,}`)
		bearerBasicRE = regexp.MustCompile(`(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]+`)
		jsonSecretFieldRE = regexp.MustCompile(`(?i)("(?:access_token|refresh_token|device_code|client_secret|password|token|key)"\s*:\s*")([^"]+)(")`)
		formSecretFieldRE = regexp.MustCompile(`(?i)\b(access_token|refresh_token|device_code|client_secret|password)=([^&\s]+)`)
	})
}

func MaskTokenPreview(token string) any {
	cleaned := strings.TrimSpace(token)
	if cleaned == "" {
		return nil
	}
	for _, prefix := range []string{"mcp_oauth_", "mcp_refresh_", "fuk_", "bbs_"} {
		if strings.HasPrefix(cleaned, prefix) {
			rest := cleaned[len(prefix):]
			if len(rest) > 4 {
				rest = rest[:4]
			}
			return prefix + rest + "..."
		}
	}
	if len(cleaned) <= 8 {
		return "***"
	}
	return cleaned[:4] + "..."
}

func RedactText(text string) string {
	if text == "" {
		return text
	}
	initCredRegexes()
	out := bearerBasicRE.ReplaceAllString(text, `$1 [REDACTED]`)
	out = tokenPrefixRE.ReplaceAllString(out, `$1[REDACTED]`)
	out = jsonSecretFieldRE.ReplaceAllString(out, `${1}[REDACTED]${3}`)
	out = formSecretFieldRE.ReplaceAllString(out, `${1}=[REDACTED]`)
	return out
}

func RedactHeaders(headers map[string]string) map[string]string {
	safe := make(map[string]string, len(headers))
	for k, v := range headers {
		low := strings.ToLower(k)
		if _, sensitive := sensitiveHeaderNames[low]; sensitive {
			if low == "authorization" && strings.Contains(v, " ") {
				scheme := strings.SplitN(v, " ", 2)[0]
				safe[k] = scheme + " [REDACTED]"
			} else {
				safe[k] = "[REDACTED]"
			}
		} else {
			safe[k] = RedactText(v)
		}
	}
	return safe
}

func InferAuthKind(token string, hasRefresh bool) string {
	if hasRefresh || strings.HasPrefix(token, "mcp_oauth_") {
		return "oauth"
	}
	if strings.HasPrefix(token, "fuk_") || strings.HasPrefix(token, "bbs_") {
		return "api_key"
	}
	return "token"
}

type StoredCredentials struct {
	AccessToken   string   `json:"access_token"`
	RefreshToken  *string  `json:"refresh_token"`
	TokenType     string   `json:"token_type"`
	AuthKind      string   `json:"auth_kind"`
	Scope         *string  `json:"scope"`
	ExpiresAt     *float64 `json:"expires_at"`
	ClientID      *string  `json:"client_id"`
	TokenEndpoint *string  `json:"token_endpoint"`
	Issuer        *string  `json:"issuer"`
	UpdatedAt     *float64 `json:"updated_at"`
}

func StrPtr(s string) *string {
	if strings.TrimSpace(s) == "" {
		return nil
	}
	v := strings.TrimSpace(s)
	return &v
}

func FloatPtr(f float64) *float64 {
	return &f
}

func (c *StoredCredentials) IsExpired(skewSeconds float64) bool {
	if c == nil || c.ExpiresAt == nil {
		return false
	}
	return float64(time.Now().UnixNano())/1e9+skewSeconds >= *c.ExpiresAt
}

func (c *StoredCredentials) RefreshTokenStr() string {
	if c == nil || c.RefreshToken == nil {
		return ""
	}
	return strings.TrimSpace(*c.RefreshToken)
}

func (c *StoredCredentials) ClientIDStr() string {
	if c == nil || c.ClientID == nil || strings.TrimSpace(*c.ClientID) == "" {
		return "fuckuestc-cli"
	}
	return strings.TrimSpace(*c.ClientID)
}

func (c *StoredCredentials) TokenEndpointStr() string {
	if c == nil || c.TokenEndpoint == nil {
		return ""
	}
	return strings.TrimSpace(*c.TokenEndpoint)
}

func (c *StoredCredentials) IssuerStr() string {
	if c == nil || c.Issuer == nil {
		return ""
	}
	return strings.TrimSpace(*c.Issuer)
}

func FromOAuthResponse(
	payload map[string]any,
	existing *StoredCredentials,
	clientID, tokenEndpoint, issuer, defaultScope string,
) (*StoredCredentials, error) {
	accessToken := strings.TrimSpace(strVal(payload["access_token"]))
	if accessToken == "" {
		return nil, clierr.New("OAuth token response missing access_token.", clierr.Auth)
	}

	var refreshToken *string
	if rt := strings.TrimSpace(strVal(payload["refresh_token"])); rt != "" {
		refreshToken = &rt
	} else if existing != nil {
		refreshToken = existing.RefreshToken
	}

	now := float64(time.Now().UnixNano()) / 1e9
	var expiresAt *float64
	if rawExp, ok := payload["expires_in"]; ok && rawExp != nil {
		if expSec, ok2 := parseFloatAny(rawExp); ok2 && expSec > 0 {
			v := now + expSec
			expiresAt = &v
		}
	}

	var scope *string
	if sc := strings.TrimSpace(strVal(payload["scope"])); sc != "" {
		scope = &sc
	} else if existing != nil && existing.Scope != nil && *existing.Scope != "" {
		scope = existing.Scope
	} else if strings.TrimSpace(defaultScope) != "" {
		s := strings.TrimSpace(defaultScope)
		scope = &s
	}

	tokenType := strings.TrimSpace(strVal(payload["token_type"]))
	if tokenType == "" {
		tokenType = "Bearer"
	}
	if clientID == "" {
		clientID = "fuckuestc-cli"
	}
	cid := clientID

	var te *string
	if tokenEndpoint != "" {
		te = &tokenEndpoint
	} else if existing != nil {
		te = existing.TokenEndpoint
	}

	var iss *string
	if issuer != "" {
		iss = &issuer
	} else if existing != nil {
		iss = existing.Issuer
	}

	return &StoredCredentials{
		AccessToken:   accessToken,
		RefreshToken:  refreshToken,
		TokenType:     tokenType,
		AuthKind:      "oauth",
		Scope:         scope,
		ExpiresAt:     expiresAt,
		ClientID:      &cid,
		TokenEndpoint: te,
		Issuer:        iss,
		UpdatedAt:     &now,
	}, nil
}

type ResolvedToken struct {
	Token  string
	Source string // "override" | "flag" | "env" | "file" | "none"
	Stored *StoredCredentials
}

func (r ResolvedToken) CanRefresh() bool {
	return r.Source == "file" && r.Stored != nil && r.Stored.RefreshTokenStr() != ""
}

func GetCredentialsPath(profileName, configDir string) (string, error) {
	safeProfile, err := config.ValidateProfileName(profileName)
	if err != nil {
		return "", err
	}
	base := configDir
	if base == "" {
		base = config.GetConfigDir()
	}
	return filepath.Join(base, fmt.Sprintf("credentials.%s.json", safeProfile)), nil
}

func LoadCredentials(profileName, configDir string) (*StoredCredentials, error) {
	path, err := GetCredentialsPath(profileName, configDir)
	if err != nil {
		return nil, err
	}
	rawBytes, err := os.ReadFile(path)
	if err != nil {
		if os.IsNotExist(err) {
			return nil, nil
		}
		return nil, clierr.New(fmt.Sprintf("Failed to read credentials file '%s': %v", path, err), clierr.Error)
	}

	var raw map[string]any
	if err := json.Unmarshal(rawBytes, &raw); err != nil {
		return nil, clierr.New(fmt.Sprintf("Failed to read credentials file '%s': %v", path, err), clierr.Error)
	}
	if raw == nil {
		return nil, nil
	}

	accessToken := strings.TrimSpace(strVal(raw["access_token"]))
	if accessToken == "" {
		return nil, nil
	}
	rt := StrPtr(strVal(raw["refresh_token"]))
	var expiresAt *float64
	if f, ok := parseFloatAny(raw["expires_at"]); ok {
		expiresAt = &f
	}
	var updatedAt *float64
	if f, ok := parseFloatAny(raw["updated_at"]); ok {
		updatedAt = &f
	}
	tokenType := strings.TrimSpace(strVal(raw["token_type"]))
	if tokenType == "" {
		tokenType = "Bearer"
	}
	authKind := strings.TrimSpace(strVal(raw["auth_kind"]))
	if authKind == "" {
		authKind = InferAuthKind(accessToken, rt != nil)
	}
	cid := StrPtr(strVal(raw["client_id"]))
	if cid == nil {
		def := "fuckuestc-cli"
		cid = &def
	}

	return &StoredCredentials{
		AccessToken:   accessToken,
		RefreshToken:  rt,
		TokenType:     tokenType,
		AuthKind:      authKind,
		Scope:         StrPtr(strVal(raw["scope"])),
		ExpiresAt:     expiresAt,
		ClientID:      cid,
		TokenEndpoint: StrPtr(strVal(raw["token_endpoint"])),
		Issuer:        StrPtr(strVal(raw["issuer"])),
		UpdatedAt:     updatedAt,
	}, nil
}

func SaveCredentials(profileName string, creds *StoredCredentials, configDir string) (string, error) {
	safeProfile, err := config.ValidateProfileName(profileName)
	if err != nil {
		return "", err
	}
	base, err := config.EnsureConfigDir(configDir)
	if err != nil {
		return "", err
	}
	target := filepath.Join(base, fmt.Sprintf("credentials.%s.json", safeProfile))
	tmpPath := filepath.Join(base, fmt.Sprintf(".credentials.%s.json.tmp.%d", safeProfile, os.Getpid()))

	if creds.UpdatedAt == nil {
		now := float64(time.Now().UnixNano()) / 1e9
		creds.UpdatedAt = &now
	}

	var buf bytes.Buffer
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	enc.SetIndent("", "  ")
	if err := enc.Encode(creds); err != nil {
		return "", clierr.New(fmt.Sprintf("Failed to serialize credentials: %v", err), clierr.Error)
	}

	f, err := os.OpenFile(tmpPath, os.O_WRONLY|os.O_CREATE|os.O_TRUNC, 0o600)
	if err != nil {
		return "", clierr.New(fmt.Sprintf("Failed to write credentials: %v", err), clierr.Error)
	}
	_, wErr := f.Write(buf.Bytes())
	cErr := f.Close()
	if wErr != nil || cErr != nil {
		_ = os.Remove(tmpPath)
		return "", clierr.New("Failed to write credentials file.", clierr.Error)
	}
	_ = os.Chmod(tmpPath, 0o600)
	if err := os.Rename(tmpPath, target); err != nil {
		_ = os.Remove(tmpPath)
		return "", clierr.New(fmt.Sprintf("Failed to persist credentials: %v", err), clierr.Error)
	}
	_ = os.Chmod(target, 0o600)
	return target, nil
}

func DeleteCredentials(profileName, configDir string) (bool, error) {
	path, err := GetCredentialsPath(profileName, configDir)
	if err != nil {
		return false, err
	}
	if err := os.Remove(path); err != nil {
		if os.IsNotExist(err) {
			return false, nil
		}
		return false, clierr.New(fmt.Sprintf("Failed to remove credentials file: %v", err), clierr.Error)
	}
	return true, nil
}

func ResolveActiveToken(profileName, tokenOverride, cliToken, configDir string) (ResolvedToken, error) {
	if s := strings.TrimSpace(tokenOverride); s != "" {
		return ResolvedToken{Token: s, Source: "override"}, nil
	}
	if s := strings.TrimSpace(cliToken); s != "" {
		return ResolvedToken{Token: s, Source: "flag"}, nil
	}
	if s := strings.TrimSpace(os.Getenv("FUCKUESTC_TOKEN")); s != "" {
		return ResolvedToken{Token: s, Source: "env"}, nil
	}
	stored, err := LoadCredentials(profileName, configDir)
	if err != nil {
		return ResolvedToken{}, err
	}
	if stored != nil && stored.AccessToken != "" {
		return ResolvedToken{Token: stored.AccessToken, Source: "file", Stored: stored}, nil
	}
	return ResolvedToken{Token: "", Source: "none"}, nil
}

func strVal(v any) string {
	if v == nil {
		return ""
	}
	if s, ok := v.(string); ok {
		return s
	}
	return ""
}

func parseFloatAny(v any) (float64, bool) {
	switch x := v.(type) {
	case float64:
		return x, true
	case int:
		return float64(x), true
	case int64:
		return float64(x), true
	case json.Number:
		f, err := x.Float64()
		return f, err == nil
	case string:
		f, err := strconv.ParseFloat(strings.TrimSpace(x), 64)
		return f, err == nil
	default:
		return 0, false
	}
}
