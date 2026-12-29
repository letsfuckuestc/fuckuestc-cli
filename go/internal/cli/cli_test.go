package cli

import (
	"bytes"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/letsfuckuestc/fuckuestc-cli/go/internal/config"
	"github.com/letsfuckuestc/fuckuestc-cli/go/internal/credentials"
	clierr "github.com/letsfuckuestc/fuckuestc-cli/go/internal/errors"
	"github.com/letsfuckuestc/fuckuestc-cli/go/internal/httpclient"
	"github.com/letsfuckuestc/fuckuestc-cli/go/internal/oauth"
	"github.com/letsfuckuestc/fuckuestc-cli/go/internal/output"
	"github.com/letsfuckuestc/fuckuestc-cli/go/internal/updater"
)

type runResult struct {
	code   int
	stdout string
	stderr string
}

func runCLI(t *testing.T, cfgDir string, args []string, configure func(*AppRuntime)) runResult {
	t.Helper()
	var outBuf, errBuf bytes.Buffer
	rt := NewApp()
	rt.ConfigDir = cfgDir
	rt.Out = &outBuf
	rt.ErrOut = &errBuf
	rt.SleepFn = func(time.Duration) {}
	nonTTY := false
	rt.StdoutTTY = &nonTTY
	rt.StdinTTY = &nonTTY
	if configure != nil {
		configure(rt)
	}
	code := rt.RunArgs(args)
	return runResult{code: code, stdout: outBuf.String(), stderr: errBuf.String()}
}

func mustJSONMap(t *testing.T, raw string) map[string]any {
	t.Helper()
	dec := json.NewDecoder(strings.NewReader(raw))
	dec.UseNumber()
	var m map[string]any
	if err := dec.Decode(&m); err != nil {
		t.Fatalf("failed to decode JSON map: %v\nraw:\n%s", err, raw)
	}
	return m
}

func clearEnvForTest(t *testing.T) {
	t.Helper()
	for _, k := range []string{
		"FUCKUESTC_TOKEN", "FUCKUESTC_PROFILE",
		"FUCKUESTC_ACCOUNT_URL", "FUCKUESTC_WIKI_URL", "FUCKUESTC_BBS_URL",
		"FUCKUESTC_NO_PROXY", "FUCKUESTC_NO_UPDATE_CHECK", "CI",
	} {
		t.Setenv(k, "")
		_ = os.Unsetenv(k)
	}
}

func TestConfigProfilesAndPermissions(t *testing.T) {
	clearEnvForTest(t)
	cfgDir := filepath.Join(t.TempDir(), "cfg")

	r := runCLI(t, cfgDir, []string{"config", "show"}, nil)
	if r.code != 0 {
		t.Fatalf("config show rc=%d err=%s", r.code, r.stderr)
	}
	shown := mustJSONMap(t, r.stdout)
	if shown["current_profile"] != "prod" {
		t.Fatalf("unexpected current_profile: %v", shown["current_profile"])
	}

	rAdd := runCLI(t, cfgDir, []string{
		"config", "profile", "add", "local",
		"--account-url", "http://account.localhost:8765/",
		"--wiki-url", "http://localhost:3001/",
		"--bbs-url", "http://bbs.localhost:8765/",
	}, nil)
	if rAdd.code != 0 {
		t.Fatalf("profile add rc=%d err=%s", rAdd.code, rAdd.stderr)
	}
	info, err := os.Stat(cfgDir)
	if err != nil || info.Mode().Perm() != 0o700 {
		t.Fatalf("expected 0700 config dir, got %v err=%v", info.Mode().Perm(), err)
	}

	rUse := runCLI(t, cfgDir, []string{"config", "profile", "use", "local"}, nil)
	if rUse.code != 0 || mustJSONMap(t, rUse.stdout)["current_profile"] != "local" {
		t.Fatalf("profile use failed: %+v", rUse)
	}

	rSet := runCLI(t, cfgDir, []string{"config", "set", "timeout", "35.5"}, nil)
	if rSet.code != 0 {
		t.Fatalf("config set failed: %+v", rSet)
	}

	if rRmProd := runCLI(t, cfgDir, []string{"config", "profile", "rm", "prod"}, nil); rRmProd.code != int(clierr.Usage) {
		t.Fatalf("expected Usage(2) removing prod, got %d", rRmProd.code)
	}
	if rRmLocal := runCLI(t, cfgDir, []string{"config", "profile", "rm", "local"}, nil); rRmLocal.code != 0 {
		t.Fatalf("rm local failed: %+v", rRmLocal)
	}
	if rGhost := runCLI(t, cfgDir, []string{"config", "profile", "use", "ghost"}, nil); rGhost.code != int(clierr.NotFound) {
		t.Fatalf("expected NotFound(5) for ghost profile, got %d", rGhost.code)
	}
}

func TestAuthTokenStdinPKCEDeviceAndConcurrent401Refresh(t *testing.T) {
	clearEnvForTest(t)
	cfgDir := filepath.Join(t.TempDir(), "cfg")

	// 1) Token stdin + status + redaction + 0600 permissions
	rawKey := "fuk_StdinKeySecret1234567890"
	rIn := runCLI(t, cfgDir, []string{"auth", "login", "--token-stdin"}, func(rt *AppRuntime) {
		rt.In = strings.NewReader(rawKey + "\n")
	})
	if rIn.code != 0 {
		t.Fatalf("token-stdin rc=%d err=%s", rIn.code, rIn.stderr)
	}
	credInfo, err := os.Stat(filepath.Join(cfgDir, "credentials.prod.json"))
	if err != nil || credInfo.Mode().Perm() != 0o600 {
		t.Fatalf("expected 0600 credentials file, got %v err=%v", credInfo.Mode().Perm(), err)
	}
	rSt := runCLI(t, cfgDir, []string{"auth", "status"}, nil)
	if rSt.code != 0 || strings.Contains(rSt.stdout, rawKey) {
		t.Fatalf("status leaked raw key or failed: %+v", rSt)
	}

	// 2) PKCE loopback login
	var capturedQ url.Values
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		if r.URL.Path == "/oauth/token" {
			body, _ := io.ReadAll(r.Body)
			form, _ := url.ParseQuery(string(body))
			if form.Get("grant_type") == "authorization_code" {
				verifier := form.Get("code_verifier")
				sum := sha256.Sum256([]byte(verifier))
				expected := base64.RawURLEncoding.EncodeToString(sum[:])
				if expected != capturedQ.Get("code_challenge") {
					w.WriteHeader(400)
					_, _ = io.WriteString(w, `{"error":"invalid_grant"}`)
					return
				}
				_, _ = io.WriteString(w, `{"access_token":"mcp_oauth_pkce_1","refresh_token":"mcp_refresh_pkce_1","token_type":"Bearer","expires_in":3600,"scope":"read write account"}`)
				return
			}
		}
		w.WriteHeader(404)
	}))
	defer srv.Close()

	rPKCE := runCLI(t, cfgDir, []string{"--account-url", srv.URL, "auth", "login", "--browser", "--scope", "read write account", "--json"}, func(rt *AppRuntime) {
		rt.OpenBrowser = func(authURL string) error {
			u, _ := url.Parse(authURL)
			capturedQ = u.Query()
			cbURL := fmt.Sprintf("%s?code=pkce_code_xyz&state=%s", capturedQ.Get("redirect_uri"), url.QueryEscape(capturedQ.Get("state")))
			go func() {
				resp, err := http.Get(cbURL)
				if err == nil {
					_ = resp.Body.Close()
				}
			}()
			return nil
		}
	})
	if rPKCE.code != 0 {
		t.Fatalf("PKCE rc=%d err=%s", rPKCE.code, rPKCE.stderr)
	}
	saved, _ := credentials.LoadCredentials("prod", cfgDir)
	if saved == nil || saved.AccessToken != "mcp_oauth_pkce_1" {
		t.Fatalf("unexpected saved PKCE creds: %+v", saved)
	}

	// 3) Device code login with slow_down backoff
	var pollIdx int32
	devSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		if r.URL.Path == "/oauth/device_authorization" {
			_, _ = io.WriteString(w, `{"device_code":"mcp_dev_001","user_code":"ABCD-EFGH","verification_uri":"https://account.fuckuestc.com/device","verification_uri_complete":"https://account.fuckuestc.com/device?code=ABCD-EFGH","expires_in":600,"interval":5}`)
			return
		}
		if r.URL.Path == "/oauth/token" {
			n := atomic.AddInt32(&pollIdx, 1)
			switch n {
			case 1:
				w.WriteHeader(400)
				_, _ = io.WriteString(w, `{"error":"authorization_pending"}`)
			case 2:
				w.WriteHeader(400)
				_, _ = io.WriteString(w, `{"error":"slow_down"}`)
			default:
				_, _ = io.WriteString(w, `{"access_token":"mcp_oauth_dev_ok","refresh_token":"mcp_refresh_dev_ok","expires_in":3600}`)
			}
			return
		}
		w.WriteHeader(404)
	}))
	defer devSrv.Close()

	var sleeps []time.Duration
	rDev := runCLI(t, cfgDir, []string{"--account-url", devSrv.URL, "auth", "login", "--device", "--json"}, func(rt *AppRuntime) {
		rt.SleepFn = func(d time.Duration) { sleeps = append(sleeps, d) }
	})
	if rDev.code != 0 {
		t.Fatalf("device login rc=%d err=%s", rDev.code, rDev.stderr)
	}
	if len(sleeps) != 3 || sleeps[0] != 5*time.Second || sleeps[1] != 5*time.Second || sleeps[2] != 10*time.Second {
		t.Fatalf("unexpected device backoff sleeps: %v", sleeps)
	}

	// 4) Auto-selection heuristic
	ttyTrue, ttyFalse := true, false
	if !oauth.ShouldUseBrowserPKCE(map[string]string{"DISPLAY": ":0"}, &ttyTrue) {
		t.Fatalf("expected PKCE for local DISPLAY + TTY")
	}
	if oauth.ShouldUseBrowserPKCE(map[string]string{"DISPLAY": ":0", "SSH_CONNECTION": "1.2.3.4"}, &ttyTrue) {
		t.Fatalf("SSH should disable PKCE")
	}
	if oauth.ShouldUseBrowserPKCE(map[string]string{"DISPLAY": ":0"}, &ttyFalse) {
		t.Fatalf("non-TTY should disable PKCE")
	}

	// 5) Concurrent 401 refresh rotation triggers exactly ONE refresh call
	refreshCfg := filepath.Join(t.TempDir(), "refresh-cfg")
	var refreshCalls int32
	rotSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		if r.URL.Path == "/oauth/token" {
			time.Sleep(25 * time.Millisecond)
			atomic.AddInt32(&refreshCalls, 1)
			_, _ = io.WriteString(w, `{"access_token":"fresh_tok_002","refresh_token":"refresh_tok_002","expires_in":3600}`)
			return
		}
		if r.Header.Get("Authorization") != "Bearer fresh_tok_002" {
			w.WriteHeader(401)
			_, _ = io.WriteString(w, `{"error":"invalid_token"}`)
			return
		}
		_, _ = io.WriteString(w, `{"ok":true}`)
	}))
	defer rotSrv.Close()

	_, _ = credentials.SaveCredentials("prod", &credentials.StoredCredentials{
		AccessToken:   "expired_tok_001",
		RefreshToken:  credentials.StrPtr("refresh_tok_001"),
		TokenEndpoint: credentials.StrPtr(rotSrv.URL + "/oauth/token"),
	}, refreshCfg)

	rc := httpclient.New("prod", config.ProfileConfig{AccountURL: rotSrv.URL, BBSURL: rotSrv.URL, WikiURL: rotSrv.URL}, 10, 0, false, "", true, refreshCfg)
	defer rc.Close()

	var wg sync.WaitGroup
	errs := make([]error, 4)
	for i := 0; i < 4; i++ {
		wg.Add(1)
		go func(idx int) {
			defer wg.Done()
			_, errs[idx] = rc.RequestJSON("bbs", "GET", fmt.Sprintf("/api/threads/%d", 100+idx), httpclient.RequestOptions{RequireAuth: true})
		}(i)
	}
	wg.Wait()
	for i, e := range errs {
		if e != nil {
			t.Fatalf("goroutine %d failed: %v", i, e)
		}
	}
	if got := atomic.LoadInt32(&refreshCalls); got != 1 {
		t.Fatalf("expected exactly 1 concurrent refresh call, got %d", got)
	}
}

func TestExitCodeMatrixAndRetries(t *testing.T) {
	clearEnvForTest(t)
	cfgDir := filepath.Join(t.TempDir(), "cfg")

	cases := []struct {
		status   int
		body     string
		wantCode clierr.ExitCode
		wantHint string
	}{
		{200, `{"ok":true}`, clierr.OK, ""},
		{500, `{"error":"INTERNAL","message":"Boom"}`, clierr.Error, ""},
		{400, `{"error":{"code":"VALIDATION_FAILED","message":"Bad input"}}`, clierr.Usage, ""},
		{401, `{"error":"UNAUTHENTICATED","message":"Bad token"}`, clierr.Auth, "fu auth login"},
		{403, `{"error":"INSUFFICIENT_SCOPE","required_scope":"write","message":"Write needed"}`, clierr.Permission, "fu auth login --scope 'read write'"},
		{403, `{"error":{"code":"ROLE_REQUIRED","requiredRole":"wiki_admin","message":"Admin needed"}}`, clierr.Permission, "account.fuckuestc.com/admin"},
		{404, `{"error":"NOT_FOUND","message":"Missing"}`, clierr.NotFound, ""},
		{410, `{"error":{"code":"IMPORT_EXPIRED","message":"Gone"}}`, clierr.NotFound, ""},
		{409, `{"error":{"code":"VERSION_CONFLICT","message":"Mismatch"}}`, clierr.Conflict, "--auto-version"},
		{429, `{"error":"RATE_LIMITED","message":"Slow down"}`, clierr.RateLimited, "Rate limit"},
		{503, `{"error":"database_busy","message":"SQLite busy"}`, clierr.Incomplete, "temporarily busy"},
	}

	for _, tc := range cases {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(tc.status)
			_, _ = io.WriteString(w, tc.body)
		}))
		r := runCLI(t, cfgDir, []string{"--wiki-url", srv.URL, "--retries", "0", "api", "wiki", "GET", "/api/test"}, nil)
		srv.Close()
		if r.code != int(tc.wantCode) {
			t.Fatalf("status=%d got code=%d want=%d stderr=%s", tc.status, r.code, tc.wantCode, r.stderr)
		}
		if tc.wantHint != "" && !strings.Contains(r.stderr, tc.wantHint) {
			t.Fatalf("status=%d stderr missing hint %q: %s", tc.status, tc.wantHint, r.stderr)
		}
	}

	// GET retries on 503; POST does NOT retry
	var getCalls, postCalls int32
	retrySrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		if r.Method == http.MethodGet {
			n := atomic.AddInt32(&getCalls, 1)
			if n < 3 {
				w.WriteHeader(503)
				_, _ = io.WriteString(w, `{"error":"database_busy"}`)
				return
			}
			_, _ = io.WriteString(w, `{"ok":true,"attempts":3}`)
			return
		}
		atomic.AddInt32(&postCalls, 1)
		w.WriteHeader(503)
		_, _ = io.WriteString(w, `{"error":"database_busy"}`)
	}))
	defer retrySrv.Close()

	rGet := runCLI(t, cfgDir, []string{"--bbs-url", retrySrv.URL, "--retries", "2", "api", "bbs", "GET", "/api/forums"}, nil)
	if rGet.code != 0 || atomic.LoadInt32(&getCalls) != 3 {
		t.Fatalf("GET retry failed: code=%d calls=%d", rGet.code, getCalls)
	}
	rPost := runCLI(t, cfgDir, []string{"--bbs-url", retrySrv.URL, "--retries", "2", "api", "bbs", "POST", "/api/bookmarks/toggle", "-d", `{"thread_id":1}`}, nil)
	if rPost.code != int(clierr.Incomplete) || atomic.LoadInt32(&postCalls) != 1 {
		t.Fatalf("POST should not retry: code=%d calls=%d", rPost.code, postCalls)
	}
}

func TestGlobalFlagHoistingAndCollisionSafety(t *testing.T) {
	clearEnvForTest(t)
	cfgDir := filepath.Join(t.TempDir(), "cfg")
	tmpDir := t.TempDir()

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/api/search":
			_, _ = io.WriteString(w, `{"query":"李乐民","has_more":false,"results":[{"thread_id":1906725,"sequence_no":1,"subject":"李乐民院士","author":"alice","forum_name":"水手之家","posted_at":1608607942,"excerpt":"[b]致敬[/b]"}]}`)
		case "/api/threads/12":
			_, _ = io.WriteString(w, `{"thread":{"thread_id":12,"subject":"测试帖","author":"op"},"complete":true,"has_more":false,"posts":[{"sequence_no":1,"author":"op","posted_at":1608607942,"content":"含 -f 关键词"},{"sequence_no":2,"author":"u2","posted_at":1608607950,"content":"无关回复"}]}`)
		case "/api/artifacts":
			if r.URL.Query().Get("format") != "long" {
				w.WriteHeader(400)
				return
			}
			_, _ = io.WriteString(w, `{"items":[{"id":"a1","title":"条目一"}],"total":1}`)
		case "/api/admin/artifacts":
			w.WriteHeader(201)
			_, _ = io.WriteString(w, `{"id":"new-1","title":"测试条目"}`)
		case "/bookmarks/export":
			if r.URL.Query().Get("format") != "markdown" {
				w.WriteHeader(400)
				return
			}
			w.Header().Set("Content-Type", "text/markdown")
			_, _ = io.WriteString(w, "# 收藏导出\n")
		default:
			w.WriteHeader(404)
		}
	}))
	defer srv.Close()
	t.Setenv("FUCKUESTC_TOKEN", "fuk_hoist_tok")
	t.Setenv("FUCKUESTC_BBS_URL", srv.URL)
	t.Setenv("FUCKUESTC_WIKI_URL", srv.URL)

	if r1 := runCLI(t, cfgDir, []string{"bbs", "search", "李乐民", "--limit", "1", "-f", "plain"}, nil); r1.code != 0 || strings.TrimSpace(r1.stdout) != "1906725" {
		t.Fatalf("hoist -f plain failed: %+v", r1)
	}
	if r2 := runCLI(t, cfgDir, []string{"bbs", "search", "李乐民", "--limit", "1", "--format=markdown"}, nil); r2.code != 0 || !strings.Contains(r2.stdout, "**致敬**") {
		t.Fatalf("hoist --format=markdown failed: %+v", r2)
	}
	if r3 := runCLI(t, cfgDir, []string{"wiki", "artifact", "list", "--format", "long", "-f", "json"}, nil); r3.code != 0 || !strings.Contains(r3.stdout, `"a1"`) {
		t.Fatalf("wiki artifact list collision failed: %+v", r3)
	}
	if r4 := runCLI(t, cfgDir, []string{"bbs", "bookmark", "export", "--format", "markdown", "-f", "json"}, nil); r4.code != 0 || mustJSONMap(t, r4.stdout)["format"] != "markdown" {
		t.Fatalf("bookmark export collision failed: %+v", r4)
	}
	specPath := filepath.Join(tmpDir, "spec.json")
	_ = os.WriteFile(specPath, []byte(`{"title":"测试条目","content":"正文"}`), 0o600)
	if r5 := runCLI(t, cfgDir, []string{"-f", "json", "wiki", "artifact", "create", "-f", specPath}, nil); r5.code != 0 || mustJSONMap(t, r5.stdout)["title"] != "测试条目" {
		t.Fatalf("wiki artifact create -f collision failed: %+v", r5)
	}
	r6 := runCLI(t, cfgDir, []string{"bbs", "thread", "read", "12", "--match", "-f", "--json"}, nil)
	if r6.code != 0 {
		t.Fatalf("--match -f failed: %+v", r6)
	}
	posts6 := mustJSONMap(t, r6.stdout)["posts"].([]any)
	if len(posts6) != 1 {
		t.Fatalf("expected 1 matched post for --match -f, got %d", len(posts6))
	}
	r7 := runCLI(t, cfgDir, []string{"--format", "plain", "bbs", "bookmark", "export", "--format", "markdown", "-f", "json"}, nil)
	if r7.code != 0 || mustJSONMap(t, r7.stdout)["format"] != "markdown" {
		t.Fatalf("trailing hoisted -f precedence failed: %+v", r7)
	}
}

func TestUpgradeSHA256VerificationFailClosed(t *testing.T) {
	clearEnvForTest(t)
	cfgDir := filepath.Join(t.TempDir(), "cfg")
	payloadBytes := []byte("PK\x03\x04verified-wheel-0.2.0")
	sum := sha256.Sum256(payloadBytes)
	validSHA := hex.EncodeToString(sum[:])

	manifestSHA := validSHA
	var downloads int32

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/cli/version.json" {
			w.Header().Set("Content-Type", "application/json")
			resp := map[string]any{
				"version":            "0.2.0",
				"wheel_url":          "http://" + r.Host + "/cli/fuckuestc_cli-0.2.0-py3-none-any.whl",
				"install_script_url": "http://" + r.Host + "/cli/install.sh",
			}
			if manifestSHA != "" {
				resp["sha256"] = manifestSHA
			}
			_ = json.NewEncoder(w).Encode(resp)
			return
		}
		if strings.HasSuffix(r.URL.Path, ".whl") {
			atomic.AddInt32(&downloads, 1)
			_, _ = w.Write(payloadBytes)
			return
		}
		w.WriteHeader(404)
	}))
	defer srv.Close()

	// 1) --check reports update_available=true and sha256
	rChk := runCLI(t, cfgDir, []string{"--wiki-url", srv.URL, "upgrade", "--check", "--json"}, nil)
	if rChk.code != 0 || !boolVal(mustJSONMap(t, rChk.stdout)["update_available"]) {
		t.Fatalf("upgrade --check failed: %+v", rChk)
	}

	// 2) Valid DownloadAndVerifyFile succeeds
	rc := httpclient.New("prod", config.ProfileConfig{AccountURL: srv.URL, BBSURL: srv.URL, WikiURL: srv.URL}, 10, 0, false, "", true, cfgDir)
	defer rc.Close()
	dlDir := t.TempDir()
	verifiedPath, err := updater.DownloadAndVerifyFile(rc, srv.URL+"/cli/fuckuestc_cli-0.2.0-py3-none-any.whl", validSHA, dlDir, "fuckuestc_cli-0.2.0-py3-none-any.whl", 10)
	if err != nil {
		t.Fatalf("expected valid SHA-256 download to succeed: %v", err)
	}
	gotBytes, _ := os.ReadFile(verifiedPath)
	if !bytes.Equal(gotBytes, payloadBytes) {
		t.Fatalf("downloaded bytes mismatch")
	}

	// 3) Tampered SHA-256 MUST fail and delete temp file
	badSHA := strings.Repeat("0", 64)
	_, err = updater.DownloadAndVerifyFile(rc, srv.URL+"/cli/fuckuestc_cli-0.2.0-py3-none-any.whl", badSHA, dlDir, "tampered.whl", 10)
	if err == nil || !strings.Contains(err.Error(), "SHA-256 checksum mismatch") {
		t.Fatalf("expected SHA-256 mismatch error, got: %v", err)
	}
	if _, statErr := os.Stat(filepath.Join(dlDir, "tampered.whl")); !os.IsNotExist(statErr) {
		t.Fatalf("tampered file was NOT deleted!")
	}

	// 4) Missing SHA-256 in manifest fails closed without downloading!
	manifestSHA = ""
	dlBefore := atomic.LoadInt32(&downloads)
	rMissing := runCLI(t, cfgDir, []string{"--wiki-url", srv.URL, "upgrade", "--json"}, nil)
	if rMissing.code != int(clierr.Error) || !strings.Contains(rMissing.stderr, "SHA-256") {
		t.Fatalf("expected fail-closed missing SHA-256 error: %+v", rMissing)
	}
	if atomic.LoadInt32(&downloads) != dlBefore {
		t.Fatalf("must not download wheel when manifest SHA-256 is missing")
	}
}

func Test80ColCJKTableNoEllipsis(t *testing.T) {
	t.Setenv("COLUMNS", "80")
	longCJK := "清水河畔档案馆终端表格渲染回归测试开头片段：" +
		"这是一段完全没有空格分隔的一百二十字以上连续中文长句用于验证窄终端下自动折行与完整显示能力，" +
		"中间包含选课保研就业宿舍食堂图书馆银杏大道主楼沙河校区等常见河畔关键词且绝对不能被省略号截断，" +
		"结尾锚点完整保留无任何字符缺失！"
	ts := int64(1797021531)
	sample := map[string]any{
		"posts": []map[string]any{
			{"position": 1, "author": "河畔老友", "posted_at": ts, "content": longCJK},
			{"position": 2, "author": "二楼同学", "posted_at": ts + 120, "content": "第二层回复用于校验长文本模式自动开启行间分隔线。"},
		},
	}
	cols := []output.Column{
		{Key: "position", Label: "#"},
		{Key: "author", Label: "Author"},
		{Key: "posted_at", Label: "Posted At"},
		{Key: "content", Label: "Content"},
	}
	var buf bytes.Buffer
	output.Emit(sample, output.EmitOptions{EffectiveFormat: "table", Columns: cols, Title: "Thread #2780109", Out: &buf})
	tableOut := buf.String()
	if strings.Contains(tableOut, "…") {
		t.Fatalf("table must never truncate with ellipsis:\n%s", tableOut)
	}
	if !strings.Contains(tableOut, "├") || !strings.Contains(tableOut, "┼") {
		t.Fatalf("expected row separator lines:\n%s", tableOut)
	}
	var compact strings.Builder
	for _, r := range tableOut {
		if !strings.ContainsRune("│┃┌┐└┘├┤┬┴┼─━╭╮╰╯ \n\r\t", r) {
			compact.WriteRune(r)
		}
	}
	if !strings.Contains(compact.String(), "结尾锚点完整保留无任何字符缺失！") {
		t.Fatalf("CJK content lost during wrap:\n%s", tableOut)
	}
	if strings.Contains(tableOut, "1797021531") {
		t.Fatalf("raw epoch should be formatted in table:\n%s", tableOut)
	}
}
