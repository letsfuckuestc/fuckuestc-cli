package config

import (
	"fmt"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"sync"

	"github.com/BurntSushi/toml"

	clierr "github.com/letsfuckuestc/fuckuestc-cli/go/internal/errors"
)

const (
	DefaultProfileName = "prod"
	DefaultAccountURL  = "https://account.fuckuestc.com"
	DefaultWikiURL     = "https://fuckuestc.com"
	DefaultBBSURL      = "https://bbs.fuckuestc.com"
)

var (
	ValidFormats      = []string{"auto", "table", "json", "jsonl", "markdown", "plain"}
	cfgRegexOnce      sync.Once
	profileNameRE     *regexp.Regexp
	bareTOMLKeyRE     *regexp.Regexp
	profileURLSetting *regexp.Regexp
)

func initCfgRegexes() {
	cfgRegexOnce.Do(func() {
		profileNameRE = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$`)
		bareTOMLKeyRE = regexp.MustCompile(`^[A-Za-z0-9_-]+$`)
		profileURLSetting = regexp.MustCompile(`^profiles\.([A-Za-z0-9._-]+)\.(account_url|wiki_url|bbs_url)$`)
	})
}

func IsValidFormat(fmtName string) bool {
	low := strings.ToLower(strings.TrimSpace(fmtName))
	for _, f := range ValidFormats {
		if f == low {
			return true
		}
	}
	return false
}

func IsNoProxyEnv() bool {
	val := strings.ToLower(strings.TrimSpace(os.Getenv("FUCKUESTC_NO_PROXY")))
	return val == "1" || val == "true" || val == "yes" || val == "on"
}

func ValidateProfileName(name string) (string, error) {
	initCfgRegexes()
	cleaned := strings.TrimSpace(name)
	if cleaned == "" || !profileNameRE.MatchString(cleaned) {
		return "", clierr.New(
			fmt.Sprintf("Invalid profile name '%s'. Use 1-64 alphanumeric, '.', '_', or '-' characters.", name),
			clierr.Usage,
		)
	}
	return cleaned, nil
}

func NormalizeBaseURL(raw string, fieldName string) (string, error) {
	if fieldName == "" {
		fieldName = "URL"
	}
	cleaned := strings.TrimRight(strings.TrimSpace(raw), "/")
	parsed, err := url.Parse(cleaned)
	if err != nil || (parsed.Scheme != "http" && parsed.Scheme != "https") || parsed.Host == "" {
		return "", clierr.New(
			fmt.Sprintf("Invalid %s '%s': must be an http:// or https:// URL.", fieldName, raw),
			clierr.Usage,
		)
	}
	return cleaned, nil
}

func expandHome(p string) string {
	if p == "~" || strings.HasPrefix(p, "~/") {
		if home, err := os.UserHomeDir(); err == nil {
			if p == "~" {
				return home
			}
			return filepath.Join(home, p[2:])
		}
	}
	return p
}

func GetConfigDir() string {
	if override := strings.TrimSpace(os.Getenv("FUCKUESTC_CONFIG_DIR")); override != "" {
		return expandHome(override)
	}
	if xdg := strings.TrimSpace(os.Getenv("XDG_CONFIG_HOME")); xdg != "" {
		return filepath.Join(expandHome(xdg), "fuckuestc")
	}
	home, err := os.UserHomeDir()
	if err != nil {
		return filepath.Join(".", ".config", "fuckuestc")
	}
	return filepath.Join(home, ".config", "fuckuestc")
}

func EnsureConfigDir(configDir string) (string, error) {
	target := configDir
	if target == "" {
		target = GetConfigDir()
	}
	if err := os.MkdirAll(target, 0o700); err != nil {
		return "", clierr.New(fmt.Sprintf("Failed to create config directory '%s': %v", target, err), clierr.Error)
	}
	_ = os.Chmod(target, 0o700)
	return target, nil
}

func GetConfigPath(configDir string) string {
	base := configDir
	if base == "" {
		base = GetConfigDir()
	}
	return filepath.Join(base, "config.toml")
}

type ProfileConfig struct {
	AccountURL string `json:"account_url"`
	WikiURL    string `json:"wiki_url"`
	BBSURL     string `json:"bbs_url"`
}

func DefaultProfileConfig() ProfileConfig {
	return ProfileConfig{
		AccountURL: DefaultAccountURL,
		WikiURL:    DefaultWikiURL,
		BBSURL:     DefaultBBSURL,
	}
}

func (p ProfileConfig) ServiceURL(service string) (string, error) {
	switch strings.ToLower(service) {
	case "account":
		return p.AccountURL, nil
	case "wiki":
		return p.WikiURL, nil
	case "bbs":
		return p.BBSURL, nil
	default:
		return "", clierr.New(
			fmt.Sprintf("Unknown service '%s'. Expected one of: account, wiki, bbs.", service),
			clierr.Usage,
		)
	}
}

func (p ProfileConfig) ToMap() map[string]string {
	return map[string]string{
		"account_url": p.AccountURL,
		"wiki_url":    p.WikiURL,
		"bbs_url":     p.BBSURL,
	}
}

type AppConfig struct {
	CurrentProfile  string
	DefaultFormat   string
	Timeout         float64
	Retries         int
	AutoUpdateCheck bool
	Profiles        map[string]ProfileConfig
}

func DefaultAppConfig() *AppConfig {
	return &AppConfig{
		CurrentProfile:  DefaultProfileName,
		DefaultFormat:   "auto",
		Timeout:         20.0,
		Retries:         2,
		AutoUpdateCheck: true,
		Profiles: map[string]ProfileConfig{
			DefaultProfileName: DefaultProfileConfig(),
		},
	}
}

func (c *AppConfig) EnsureDefaults() {
	if c.Profiles == nil {
		c.Profiles = map[string]ProfileConfig{}
	}
	if _, ok := c.Profiles[DefaultProfileName]; !ok {
		c.Profiles[DefaultProfileName] = DefaultProfileConfig()
	}
	if c.CurrentProfile == "" {
		c.CurrentProfile = DefaultProfileName
	}
}

func tomlQuote(val string) string {
	r := strings.NewReplacer(
		`\`, `\\`,
		`"`, `\"`,
		"\n", `\n`,
		"\r", `\r`,
		"\t", `\t`,
	)
	return `"` + r.Replace(val) + `"`
}

func formatFloatTOML(v float64) string {
	s := strconv.FormatFloat(v, 'f', -1, 64)
	if !strings.Contains(s, ".") {
		s += ".0"
	}
	return s
}

func SerializeConfigTOML(cfg *AppConfig) string {
	initCfgRegexes()
	cfg.EnsureDefaults()
	lines := []string{
		fmt.Sprintf("current_profile = %s", tomlQuote(cfg.CurrentProfile)),
		fmt.Sprintf("default_format = %s", tomlQuote(cfg.DefaultFormat)),
		fmt.Sprintf("timeout = %s", formatFloatTOML(cfg.Timeout)),
		fmt.Sprintf("retries = %d", cfg.Retries),
		fmt.Sprintf("auto_update_check = %t", cfg.AutoUpdateCheck),
	}

	var others []string
	for k := range cfg.Profiles {
		if k != DefaultProfileName {
			others = append(others, k)
		}
	}
	sort.Strings(others)
	ordered := append([]string{DefaultProfileName}, others...)

	for _, name := range ordered {
		prof := cfg.Profiles[name]
		keyExpr := name
		if !bareTOMLKeyRE.MatchString(name) {
			keyExpr = tomlQuote(name)
		}
		lines = append(lines,
			"",
			fmt.Sprintf("[profiles.%s]", keyExpr),
			fmt.Sprintf("account_url = %s", tomlQuote(prof.AccountURL)),
			fmt.Sprintf("wiki_url = %s", tomlQuote(prof.WikiURL)),
			fmt.Sprintf("bbs_url = %s", tomlQuote(prof.BBSURL)),
		)
	}
	lines = append(lines, "")
	return strings.Join(lines, "\n")
}

func LoadConfig(configDir string) (*AppConfig, error) {
	path := GetConfigPath(configDir)
	rawBytes, err := os.ReadFile(path)
	if err != nil {
		if os.IsNotExist(err) {
			return DefaultAppConfig(), nil
		}
		return nil, clierr.New(fmt.Sprintf("Failed to parse configuration file '%s': %v", path, err), clierr.Error)
	}

	var parsed map[string]any
	if _, err := toml.Decode(string(rawBytes), &parsed); err != nil {
		return nil, clierr.New(fmt.Sprintf("Failed to parse configuration file '%s': %v", path, err), clierr.Error)
	}

	cfg := DefaultAppConfig()
	if rawCP, ok := parsed["current_profile"]; ok && rawCP != nil {
		if s := fmt.Sprint(rawCP); strings.TrimSpace(s) != "" {
			validCP, err := ValidateProfileName(s)
			if err != nil {
				return nil, err
			}
			cfg.CurrentProfile = validCP
		}
	}
	if rawDF, ok := parsed["default_format"]; ok && rawDF != nil {
		df := strings.ToLower(strings.TrimSpace(fmt.Sprint(rawDF)))
		if IsValidFormat(df) {
			cfg.DefaultFormat = df
		}
	}
	if rawT, ok := parsed["timeout"]; ok && rawT != nil {
		if tv, ok2 := asFloat64(rawT); ok2 && tv > 0 {
			cfg.Timeout = tv
		}
	}
	if rawR, ok := parsed["retries"]; ok && rawR != nil {
		if rv, ok2 := asInt(rawR); ok2 {
			if rv < 0 {
				rv = 0
			}
			cfg.Retries = rv
		}
	}
	if rawAUC, ok := parsed["auto_update_check"]; ok && rawAUC != nil {
		switch v := rawAUC.(type) {
		case bool:
			cfg.AutoUpdateCheck = v
		case string:
			low := strings.ToLower(strings.TrimSpace(v))
			cfg.AutoUpdateCheck = low != "false" && low != "0" && low != "no" && low != "off"
		default:
			cfg.AutoUpdateCheck = true
		}
	}

	if rawProfs, ok := parsed["profiles"].(map[string]any); ok {
		for name, v := range rawProfs {
			tbl, ok := v.(map[string]any)
			if !ok {
				continue
			}
			validName, err := ValidateProfileName(name)
			if err != nil {
				return nil, err
			}
			accRaw := DefaultAccountURL
			if s, ok := tbl["account_url"].(string); ok && strings.TrimSpace(s) != "" {
				accRaw = s
			}
			wikiRaw := DefaultWikiURL
			if s, ok := tbl["wiki_url"].(string); ok && strings.TrimSpace(s) != "" {
				wikiRaw = s
			}
			bbsRaw := DefaultBBSURL
			if s, ok := tbl["bbs_url"].(string); ok && strings.TrimSpace(s) != "" {
				bbsRaw = s
			}
			accURL, err := NormalizeBaseURL(accRaw, fmt.Sprintf("profiles.%s.account_url", validName))
			if err != nil {
				return nil, err
			}
			wikiURL, err := NormalizeBaseURL(wikiRaw, fmt.Sprintf("profiles.%s.wiki_url", validName))
			if err != nil {
				return nil, err
			}
			bbsURL, err := NormalizeBaseURL(bbsRaw, fmt.Sprintf("profiles.%s.bbs_url", validName))
			if err != nil {
				return nil, err
			}
			cfg.Profiles[validName] = ProfileConfig{
				AccountURL: accURL,
				WikiURL:    wikiURL,
				BBSURL:     bbsURL,
			}
		}
	}

	cfg.EnsureDefaults()
	return cfg, nil
}

func SaveConfig(cfg *AppConfig, configDir string) (string, error) {
	base, err := EnsureConfigDir(configDir)
	if err != nil {
		return "", err
	}
	target := filepath.Join(base, "config.toml")
	tmpPath := filepath.Join(base, fmt.Sprintf(".config.toml.tmp.%d", os.Getpid()))
	content := []byte(SerializeConfigTOML(cfg))

	f, err := os.OpenFile(tmpPath, os.O_WRONLY|os.O_CREATE|os.O_TRUNC, 0o600)
	if err != nil {
		return "", clierr.New(fmt.Sprintf("Failed to write config file: %v", err), clierr.Error)
	}
	_, wErr := f.Write(content)
	cErr := f.Close()
	if wErr != nil || cErr != nil {
		_ = os.Remove(tmpPath)
		return "", clierr.New(fmt.Sprintf("Failed to write config file: %v", firstErr(wErr, cErr)), clierr.Error)
	}
	_ = os.Chmod(tmpPath, 0o600)
	if err := os.Rename(tmpPath, target); err != nil {
		_ = os.Remove(tmpPath)
		return "", clierr.New(fmt.Sprintf("Failed to save config file: %v", err), clierr.Error)
	}
	_ = os.Chmod(target, 0o600)
	return target, nil
}

func ResolveEffectiveProfile(
	cfg *AppConfig,
	profileOverride, accountURLOverride, wikiURLOverride, bbsURLOverride string,
) (string, ProfileConfig, error) {
	envProfile := strings.TrimSpace(os.Getenv("FUCKUESTC_PROFILE"))
	rawChosen := firstNonEmpty(profileOverride, envProfile, cfg.CurrentProfile, DefaultProfileName)
	chosenName, err := ValidateProfileName(rawChosen)
	if err != nil {
		return "", ProfileConfig{}, err
	}

	envAccount := strings.TrimSpace(os.Getenv("FUCKUESTC_ACCOUNT_URL"))
	envWiki := strings.TrimSpace(os.Getenv("FUCKUESTC_WIKI_URL"))
	envBBS := strings.TrimSpace(os.Getenv("FUCKUESTC_BBS_URL"))
	hasAnyOverride := accountURLOverride != "" || wikiURLOverride != "" || bbsURLOverride != "" ||
		envAccount != "" || envWiki != "" || envBBS != ""

	var baseProf ProfileConfig
	if existing, ok := cfg.Profiles[chosenName]; ok {
		baseProf = existing
	} else if hasAnyOverride {
		baseProf = DefaultProfileConfig()
	} else {
		return "", ProfileConfig{}, clierr.WithHint(
			fmt.Sprintf("Profile '%s' is not configured.", chosenName),
			clierr.NotFound,
			fmt.Sprintf("Run 'fu config profile list' or 'fu config profile add %s --account-url ...'.", chosenName),
		)
	}

	accURL, err := NormalizeBaseURL(firstNonEmpty(accountURLOverride, envAccount, baseProf.AccountURL), "account_url")
	if err != nil {
		return "", ProfileConfig{}, err
	}
	wikiURL, err := NormalizeBaseURL(firstNonEmpty(wikiURLOverride, envWiki, baseProf.WikiURL), "wiki_url")
	if err != nil {
		return "", ProfileConfig{}, err
	}
	bbsURL, err := NormalizeBaseURL(firstNonEmpty(bbsURLOverride, envBBS, baseProf.BBSURL), "bbs_url")
	if err != nil {
		return "", ProfileConfig{}, err
	}

	return chosenName, ProfileConfig{
		AccountURL: accURL,
		WikiURL:    wikiURL,
		BBSURL:     bbsURL,
	}, nil
}

func ApplyConfigSetting(cfg *AppConfig, key, value, activeProfile string) (map[string]any, error) {
	cleanedKey := strings.TrimSpace(key)
	rawVal := strings.TrimSpace(value)

	switch cleanedKey {
	case "default_format":
		f := strings.ToLower(rawVal)
		if !IsValidFormat(f) {
			return nil, clierr.New(
				fmt.Sprintf("Invalid default_format '%s'. Expected one of: %s.", value, strings.Join(ValidFormats, ", ")),
				clierr.Usage,
			)
		}
		cfg.DefaultFormat = f
		return map[string]any{"key": "default_format", "value": f}, nil

	case "timeout":
		tVal, err := strconv.ParseFloat(rawVal, 64)
		if err != nil {
			return nil, clierr.New(fmt.Sprintf("Invalid timeout '%s': must be a positive number.", value), clierr.Usage)
		}
		if tVal <= 0 {
			return nil, clierr.New("timeout must be greater than 0.", clierr.Usage)
		}
		cfg.Timeout = tVal
		return map[string]any{"key": "timeout", "value": tVal}, nil

	case "retries":
		rVal, err := strconv.Atoi(rawVal)
		if err != nil {
			return nil, clierr.New(fmt.Sprintf("Invalid retries '%s': must be a non-negative integer.", value), clierr.Usage)
		}
		if rVal < 0 || rVal > 10 {
			return nil, clierr.New("retries must be between 0 and 10.", clierr.Usage)
		}
		cfg.Retries = rVal
		return map[string]any{"key": "retries", "value": rVal}, nil

	case "auto_update_check":
		switch strings.ToLower(rawVal) {
		case "true", "1", "yes", "on":
			cfg.AutoUpdateCheck = true
			return map[string]any{"key": "auto_update_check", "value": true}, nil
		case "false", "0", "no", "off":
			cfg.AutoUpdateCheck = false
			return map[string]any{"key": "auto_update_check", "value": false}, nil
		default:
			return nil, clierr.New(fmt.Sprintf("Invalid auto_update_check '%s': expected true or false.", value), clierr.Usage)
		}

	case "current_profile":
		pName, err := ValidateProfileName(rawVal)
		if err != nil {
			return nil, err
		}
		if _, ok := cfg.Profiles[pName]; !ok {
			return nil, clierr.New(fmt.Sprintf("Profile '%s' does not exist.", pName), clierr.NotFound)
		}
		cfg.CurrentProfile = pName
		return map[string]any{"key": "current_profile", "value": pName}, nil

	case "account_url", "wiki_url", "bbs_url":
		profName := firstNonEmpty(activeProfile, cfg.CurrentProfile, DefaultProfileName)
		prof, ok := cfg.Profiles[profName]
		if !ok {
			prof = DefaultProfileConfig()
		}
		norm, err := NormalizeBaseURL(rawVal, cleanedKey)
		if err != nil {
			return nil, err
		}
		setProfileField(&prof, cleanedKey, norm)
		cfg.Profiles[profName] = prof
		return map[string]any{"key": fmt.Sprintf("profiles.%s.%s", profName, cleanedKey), "value": norm}, nil
	}

	initCfgRegexes()
	if m := profileURLSetting.FindStringSubmatch(cleanedKey); m != nil {
		profName, err := ValidateProfileName(m[1])
		if err != nil {
			return nil, err
		}
		urlField := m[2]
		prof, ok := cfg.Profiles[profName]
		if !ok {
			prof = DefaultProfileConfig()
		}
		norm, err := NormalizeBaseURL(rawVal, cleanedKey)
		if err != nil {
			return nil, err
		}
		setProfileField(&prof, urlField, norm)
		cfg.Profiles[profName] = prof
		return map[string]any{"key": fmt.Sprintf("profiles.%s.%s", profName, urlField), "value": norm}, nil
	}

	return nil, clierr.New(
		fmt.Sprintf("Unknown config key '%s'. Supported keys: default_format, timeout, retries, auto_update_check, current_profile, account_url, wiki_url, bbs_url, profiles.<name>.<account_url|wiki_url|bbs_url>.", key),
		clierr.Usage,
	)
}

func setProfileField(prof *ProfileConfig, field, value string) {
	switch field {
	case "account_url":
		prof.AccountURL = value
	case "wiki_url":
		prof.WikiURL = value
	case "bbs_url":
		prof.BBSURL = value
	}
}

func firstNonEmpty(vals ...string) string {
	for _, v := range vals {
		if strings.TrimSpace(v) != "" {
			return strings.TrimSpace(v)
		}
	}
	return ""
}

func firstErr(a, b error) error {
	if a != nil {
		return a
	}
	return b
}

func asFloat64(v any) (float64, bool) {
	switch x := v.(type) {
	case float64:
		return x, true
	case int64:
		return float64(x), true
	case int:
		return float64(x), true
	case string:
		f, err := strconv.ParseFloat(strings.TrimSpace(x), 64)
		return f, err == nil
	default:
		return 0, false
	}
}

func asInt(v any) (int, bool) {
	switch x := v.(type) {
	case int64:
		return int(x), true
	case int:
		return x, true
	case float64:
		return int(x), true
	case string:
		i, err := strconv.Atoi(strings.TrimSpace(x))
		return i, err == nil
	default:
		return 0, false
	}
}
