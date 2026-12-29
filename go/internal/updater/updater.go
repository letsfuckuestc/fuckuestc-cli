package updater

import (
	"crypto/sha256"
	"crypto/subtle"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"os/exec"
	"path"
	"path/filepath"
	"regexp"
	"runtime"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/letsfuckuestc/fuckuestc-cli/go/internal/config"
	clierr "github.com/letsfuckuestc/fuckuestc-cli/go/internal/errors"
	"github.com/letsfuckuestc/fuckuestc-cli/go/internal/httpclient"
	"github.com/letsfuckuestc/fuckuestc-cli/go/internal/output"
	"github.com/letsfuckuestc/fuckuestc-cli/go/internal/version"
)

const (
	UpdateCacheTTLSeconds   = 21600.0 // 6 hours
	AutoCheckTimeoutSeconds = 1.5
)

var (
	updRegexOnce sync.Once
	sha256HexRE  *regexp.Regexp
	safeVerRE    *regexp.Regexp
)

func initUpdRegexes() {
	updRegexOnce.Do(func() {
		sha256HexRE = regexp.MustCompile(`^[0-9a-f]{64}$`)
		safeVerRE = regexp.MustCompile(`[^A-Za-z0-9._+-]`)
	})
}

func ParseVersion(raw string) []int {
	cleaned := strings.TrimLeft(strings.TrimSpace(raw), "vV")
	if idx := strings.IndexAny(cleaned, "-+"); idx >= 0 {
		cleaned = cleaned[:idx]
	}
	var nums []int
	for _, part := range strings.Split(cleaned, ".") {
		seg := strings.TrimSpace(part)
		if seg == "" {
			continue
		}
		digits := ""
		for _, ch := range seg {
			if ch >= '0' && ch <= '9' {
				digits += string(ch)
			} else {
				break
			}
		}
		if digits != "" {
			n, _ := strconv.Atoi(digits)
			nums = append(nums, n)
		} else {
			nums = append(nums, 0)
		}
	}
	for len(nums) > 1 && nums[len(nums)-1] == 0 {
		nums = nums[:len(nums)-1]
	}
	if len(nums) == 0 {
		return []int{0}
	}
	return nums
}

func CompareVersions(a, b string) int {
	va, vb := ParseVersion(a), ParseVersion(b)
	maxLen := len(va)
	if len(vb) > maxLen {
		maxLen = len(vb)
	}
	for i := 0; i < maxLen; i++ {
		xa, xb := 0, 0
		if i < len(va) {
			xa = va[i]
		}
		if i < len(vb) {
			xb = vb[i]
		}
		if xa < xb {
			return -1
		}
		if xa > xb {
			return 1
		}
	}
	return 0
}

func ValidateSHA256Hex(raw string) (string, error) {
	initUpdRegexes()
	cleaned := strings.ToLower(strings.TrimSpace(raw))
	if !sha256HexRE.MatchString(cleaned) {
		return "", clierr.WithHint(
			"CLI version manifest is missing a valid 64-character SHA-256 checksum; refusing unverified upgrade.",
			clierr.Error,
			"Verify /cli/version.json contains a valid 64-hex 'sha256' digest before retrying.",
		)
	}
	return cleaned, nil
}

func SafeArtifactFilename(rawURL, ver, defaultExt string) (string, error) {
	initUpdRegexes()
	u, err := url.Parse(rawURL)
	if err != nil || (strings.ToLower(u.Scheme) != "http" && strings.ToLower(u.Scheme) != "https") || u.Host == "" {
		return "", clierr.New(fmt.Sprintf("Invalid download URL '%s': must be an http:// or https:// URL.", rawURL), clierr.Error)
	}
	base := path.Base(u.Path)
	if base != "" && base != "." && base != ".." && !strings.ContainsAny(base, `/\`) {
		if defaultExt == "" || strings.HasSuffix(base, defaultExt) {
			return base, nil
		}
	}
	safeVer := safeVerRE.ReplaceAllString(ver, "_")
	if safeVer == "" {
		safeVer = "latest"
	}
	if defaultExt == ".whl" {
		return fmt.Sprintf("fuckuestc_cli-%s-py3-none-any.whl", safeVer), nil
	}
	return fmt.Sprintf("fu-%s-%s-%s", safeVer, runtime.GOOS, runtime.GOARCH), nil
}

type Manifest struct {
	CheckedAt        float64
	LatestVersion    string
	WheelURL         string
	InstallScriptURL string
	SHA256           string
	BinaryURL        string
	BinarySHA256     string
}

func (m *Manifest) ToCacheMap() map[string]any {
	var sha any
	if m.SHA256 != "" {
		sha = m.SHA256
	}
	out := map[string]any{
		"checked_at":         m.CheckedAt,
		"latest_version":     m.LatestVersion,
		"wheel_url":          m.WheelURL,
		"install_script_url": m.InstallScriptURL,
		"sha256":             sha,
	}
	if m.BinaryURL != "" {
		out["binary_url"] = m.BinaryURL
	}
	if m.BinarySHA256 != "" {
		out["binary_sha256"] = m.BinarySHA256
	}
	return out
}

func GetUpdateCachePath(configDir string) string {
	base := configDir
	if base == "" {
		base = config.GetConfigDir()
	}
	return filepath.Join(base, "update_check.json")
}

func LoadUpdateCache(configDir string) map[string]any {
	raw, err := os.ReadFile(GetUpdateCachePath(configDir))
	if err != nil {
		return nil
	}
	var parsed map[string]any
	if err := json.Unmarshal(raw, &parsed); err != nil {
		return nil
	}
	return parsed
}

func SaveUpdateCache(payload map[string]any, configDir string) (string, error) {
	base, err := config.EnsureConfigDir(configDir)
	if err != nil {
		return "", err
	}
	target := filepath.Join(base, "update_check.json")
	tmpPath := filepath.Join(base, fmt.Sprintf(".update_check.json.tmp.%d", os.Getpid()))
	serialized, err := output.MarshalJSONNoEscape(payload, true)
	if err != nil {
		return "", err
	}
	f, err := os.OpenFile(tmpPath, os.O_WRONLY|os.O_CREATE|os.O_TRUNC, 0o600)
	if err != nil {
		return "", err
	}
	_, wErr := f.WriteString(serialized)
	cErr := f.Close()
	if wErr != nil || cErr != nil {
		_ = os.Remove(tmpPath)
		return "", wErr
	}
	_ = os.Chmod(tmpPath, 0o600)
	if err := os.Rename(tmpPath, target); err != nil {
		_ = os.Remove(tmpPath)
		return "", err
	}
	_ = os.Chmod(target, 0o600)
	return target, nil
}

func FetchAndCacheManifest(client *httpclient.RestClient, wikiURL, configDir string, timeoutSec float64) (*Manifest, error) {
	baseWiki := strings.TrimRight(wikiURL, "/")
	manifestURL := baseWiki + "/cli/version.json"

	httpCl := client.NewExternalHTTPClient(manifestURL, timeoutSec)
	defer httpCl.CloseIdleConnections()

	req, err := http.NewRequest(http.MethodGet, manifestURL, nil)
	if err != nil {
		return nil, clierr.New(fmt.Sprintf("Failed to check CLI updates from '%s': %v", manifestURL, err), clierr.Error)
	}
	req.Header.Set("User-Agent", "fuckuestc-cli/"+version.Version)
	req.Header.Set("Accept", "application/json")

	hresp, err := httpCl.Do(req)
	if err != nil {
		return nil, clierr.New(fmt.Sprintf("Failed to check CLI updates from '%s': %v", manifestURL, err), clierr.Error)
	}
	bodyBytes, _ := io.ReadAll(hresp.Body)
	_ = hresp.Body.Close()

	resp := &httpclient.Response{StatusCode: hresp.StatusCode, Headers: hresp.Header, Body: bodyBytes}
	if resp.StatusCode >= 400 {
		return nil, httpclient.BuildErrorForResponse(resp, false)
	}
	raw, err := resp.JSON()
	if err != nil {
		return nil, clierr.New(fmt.Sprintf("Invalid JSON in CLI version manifest from '%s'.", manifestURL), clierr.Error)
	}
	body, ok := raw.(map[string]any)
	if !ok {
		return nil, clierr.New("CLI version manifest must be a JSON object.", clierr.Error)
	}
	latestVer := strings.TrimLeft(strings.TrimSpace(strOf(body["version"])), "vV")
	if latestVer == "" {
		return nil, clierr.New("CLI version manifest missing 'version' field.", clierr.Error)
	}

	wheelURL := strings.TrimSpace(strOf(body["wheel_url"]))
	if wheelURL == "" {
		wheelURL = fmt.Sprintf("%s/cli/fuckuestc_cli-%s-py3-none-any.whl", baseWiki, latestVer)
	}
	installScriptURL := strings.TrimSpace(strOf(body["install_script_url"]))
	if installScriptURL == "" {
		installScriptURL = baseWiki + "/cli/install.sh"
	}
	sha256Val := strings.TrimSpace(strOf(body["sha256"]))

	var binURL, binSHA string
	platformKey := runtime.GOOS + "-" + runtime.GOARCH
	if bins, ok := body["binaries"].(map[string]any); ok {
		if entry, ok := bins[platformKey].(map[string]any); ok {
			binURL = strings.TrimSpace(strOf(entry["url"]))
			binSHA = strings.TrimSpace(strOf(entry["sha256"]))
		}
	}

	m := &Manifest{
		CheckedAt:        float64(time.Now().UnixNano()) / 1e9,
		LatestVersion:    latestVer,
		WheelURL:         wheelURL,
		InstallScriptURL: installScriptURL,
		SHA256:           sha256Val,
		BinaryURL:        binURL,
		BinarySHA256:     binSHA,
	}
	_, _ = SaveUpdateCache(m.ToCacheMap(), configDir)
	return m, nil
}

func DownloadAndVerifyFile(client *httpclient.RestClient, downloadURL, expectedSHA256, destDir, filename string, timeoutSec float64) (string, error) {
	normExpected, err := ValidateSHA256Hex(expectedSHA256)
	if err != nil {
		return "", err
	}
	dlTimeout := timeoutSec
	if dlTimeout < 60.0 {
		dlTimeout = 60.0
	}
	httpCl := client.NewExternalHTTPClient(downloadURL, dlTimeout)
	defer httpCl.CloseIdleConnections()

	// Follow redirects safely without leaking auth headers (external client has none)
	httpCl.CheckRedirect = func(req *http.Request, via []*http.Request) error {
		if len(via) >= httpclient.MaxRedirectHops {
			return fmt.Errorf("stopped after %d redirects", httpclient.MaxRedirectHops)
		}
		return nil
	}

	req, err := http.NewRequest(http.MethodGet, downloadURL, nil)
	if err != nil {
		return "", clierr.New(fmt.Sprintf("Failed to download CLI artifact from '%s': %v", downloadURL, err), clierr.Error)
	}
	req.Header.Set("User-Agent", "fuckuestc-cli/"+version.Version)
	req.Header.Set("Accept", "application/octet-stream, */*;q=0.8")

	hresp, err := httpCl.Do(req)
	if err != nil {
		return "", clierr.New(fmt.Sprintf("Failed to download CLI artifact from '%s': %v", downloadURL, err), clierr.Error)
	}
	defer func() { _ = hresp.Body.Close() }()

	if hresp.StatusCode >= 400 {
		errBody, _ := io.ReadAll(io.LimitReader(hresp.Body, 64*1024))
		return "", httpclient.BuildErrorForResponse(&httpclient.Response{
			StatusCode: hresp.StatusCode,
			Headers:    hresp.Header,
			Body:       errBody,
		}, false)
	}

	destPath := filepath.Join(destDir, filename)
	f, err := os.OpenFile(destPath, os.O_WRONLY|os.O_CREATE|os.O_TRUNC, 0o600)
	if err != nil {
		return "", clierr.New(fmt.Sprintf("Failed to create temp artifact file '%s': %v", destPath, err), clierr.Error)
	}

	hasher := sha256.New()
	_, copyErr := io.Copy(io.MultiWriter(f, hasher), hresp.Body)
	closeErr := f.Close()
	if copyErr != nil || closeErr != nil {
		_ = os.Remove(destPath)
		errMsg := copyErr
		if errMsg == nil {
			errMsg = closeErr
		}
		return "", clierr.New(fmt.Sprintf("Failed to download CLI artifact from '%s': %v", downloadURL, errMsg), clierr.Error)
	}

	actual := strings.ToLower(hex.EncodeToString(hasher.Sum(nil)))
	if subtle.ConstantTimeCompare([]byte(actual), []byte(normExpected)) != 1 {
		_ = os.Remove(destPath)
		return "", clierr.WithHint(
			fmt.Sprintf("SHA-256 checksum mismatch for %s (expected %s, got %s); refusing to install.", filename, normExpected, actual),
			clierr.Error,
			"The downloaded file did not match the manifest digest. Retry later or check /cli/SHA256SUMS.",
		)
	}
	return destPath, nil
}

func isTruthyEnv(name string) bool {
	val := strings.ToLower(strings.TrimSpace(os.Getenv(name)))
	return val != "" && val != "0" && val != "false" && val != "no" && val != "off"
}

func MaybeNotifyUpdate(
	client *httpclient.RestClient,
	wikiURL string,
	configDir string,
	autoCheckEnabled bool,
	quiet bool,
	isJSON bool,
	effectiveFormat string,
	invokedSubcommand string,
	forceCheck bool,
) {
	if quiet || isJSON || effectiveFormat == "json" || effectiveFormat == "jsonl" || effectiveFormat == "plain" {
		return
	}
	if !autoCheckEnabled || isTruthyEnv("FUCKUESTC_NO_UPDATE_CHECK") || isTruthyEnv("CI") {
		return
	}
	if invokedSubcommand == "upgrade" || invokedSubcommand == "completion" {
		return
	}
	if !forceCheck && !output.IsStderrTTY() {
		return
	}

	now := float64(time.Now().UnixNano()) / 1e9
	var latestVer string

	if cached := LoadUpdateCache(configDir); cached != nil {
		checkedAt, ok1 := cached["checked_at"].(float64)
		rawVer, ok2 := cached["latest_version"].(string)
		if ok1 && ok2 && (now-checkedAt) < UpdateCacheTTLSeconds && strings.TrimSpace(rawVer) != "" {
			latestVer = strings.TrimLeft(strings.TrimSpace(rawVer), "vV")
		}
	}

	if latestVer == "" {
		m, err := FetchAndCacheManifest(client, wikiURL, configDir, AutoCheckTimeoutSeconds)
		if err != nil {
			return
		}
		latestVer = m.LatestVersion
	}

	if latestVer != "" && CompareVersions(latestVer, version.Version) > 0 {
		fmt.Fprintf(os.Stderr, "\n[fu] 发现新版本 v%s（当前 v%s），运行 'fu upgrade' 一键更新。\n", latestVer, version.Version)
	}
}

func FindUVBinary() string {
	if p, err := exec.LookPath("uv"); err == nil {
		return p
	}
	home, _ := os.UserHomeDir()
	var candidates []string
	if home != "" {
		candidates = append(candidates, filepath.Join(home, ".local", "bin", "uv"))
	}
	if ch := strings.TrimSpace(os.Getenv("CARGO_HOME")); ch != "" {
		candidates = append(candidates, filepath.Join(ch, "bin", "uv"))
	}
	if home != "" {
		candidates = append(candidates, filepath.Join(home, ".cargo", "bin", "uv"))
	}
	for _, cand := range candidates {
		if info, err := os.Stat(cand); err == nil && !info.IsDir() && info.Mode()&0o111 != 0 {
			return cand
		}
	}
	return ""
}

func BuildUVSubprocessEnv(noProxy bool) []string {
	proxyKeys := map[string]bool{
		"ALL_PROXY": true, "all_proxy": true,
		"HTTPS_PROXY": true, "https_proxy": true,
		"HTTP_PROXY": true, "http_proxy": true,
	}
	var out []string
	for _, entry := range os.Environ() {
		k, v, ok := strings.Cut(entry, "=")
		if !ok {
			continue
		}
		if proxyKeys[k] {
			if noProxy {
				continue
			}
			trimmed := strings.TrimSpace(v)
			if strings.HasPrefix(strings.ToLower(trimmed), "socks://") {
				out = append(out, k+"=socks5://"+trimmed[len("socks://"):])
				continue
			}
		}
		out = append(out, entry)
	}
	if noProxy {
		out = append(out, "NO_PROXY=*", "no_proxy=*")
	}
	return out
}

func strOf(v any) string {
	if s, ok := v.(string); ok {
		return s
	}
	return ""
}
