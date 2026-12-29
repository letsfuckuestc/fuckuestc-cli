package httpclient

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"mime/multipart"
	"net/http"
	"net/textproto"
	"net/url"
	"os"
	"strings"
	"sync"
	"time"

	"github.com/letsfuckuestc/fuckuestc-cli/go/internal/config"
	"github.com/letsfuckuestc/fuckuestc-cli/go/internal/credentials"
	clierr "github.com/letsfuckuestc/fuckuestc-cli/go/internal/errors"
	"github.com/letsfuckuestc/fuckuestc-cli/go/internal/version"
)

const MaxRedirectHops = 5

type MultipartField struct {
	FieldName   string
	FileName    string // empty for plain text form field
	ContentType string
	Content     []byte
}

type RequestOptions struct {
	Params          url.Values
	JSONBody        any
	RawBody         []byte
	FormBody        url.Values
	MultipartFields []MultipartField
	Headers         map[string]string
	RequireAuth     bool
	TokenOverride   string
	FollowRedirects bool
}

type Response struct {
	StatusCode int
	Status     string
	Headers    http.Header
	Body       []byte
	RequestURL string
}

func (r *Response) JSON() (any, error) {
	dec := json.NewDecoder(bytes.NewReader(r.Body))
	dec.UseNumber()
	var out any
	if err := dec.Decode(&out); err != nil {
		return nil, err
	}
	return out, nil
}

type ParsedErrorEnvelope struct {
	Code          string
	Message       string
	RequiredScope string
	RequiredRole  string
	Payload       any
}

func ParseErrorEnvelope(resp *Response) ParsedErrorEnvelope {
	var payload any
	if len(resp.Body) > 0 {
		dec := json.NewDecoder(bytes.NewReader(resp.Body))
		dec.UseNumber()
		_ = dec.Decode(&payload)
	}

	var code, message, reqScope, reqRole string
	if m, ok := payload.(map[string]any); ok {
		switch rawErr := m["error"].(type) {
		case map[string]any:
			code = strings.TrimSpace(strOf(rawErr["code"]))
			message = strings.TrimSpace(strOf(rawErr["message"]))
			details, _ := rawErr["details"].(map[string]any)
			reqScope = firstTrimmed(
				strOf(rawErr["required_scope"]),
				strOf(rawErr["requiredScope"]),
				strOfMap(details, "required_scope"),
				strOfMap(details, "requiredScope"),
			)
			reqRole = firstTrimmed(
				strOf(rawErr["required_role"]),
				strOf(rawErr["requiredRole"]),
				strOfMap(details, "required_role"),
				strOfMap(details, "requiredRole"),
			)
		case string:
			code = strings.TrimSpace(rawErr)
		}

		if code == "" {
			code = strings.TrimSpace(strOf(m["code"]))
		}
		if message == "" {
			message = firstTrimmed(strOf(m["message"]), strOf(m["error_description"]), strOf(m["detail"]))
		}
		if reqScope == "" {
			reqScope = firstTrimmed(strOf(m["required_scope"]), strOf(m["requiredScope"]))
		}
		if reqRole == "" {
			reqRole = firstTrimmed(strOf(m["required_role"]), strOf(m["requiredRole"]))
		}
		if message == "" && code != "" {
			message = code
		}
	}

	if message == "" {
		snippet := strings.TrimSpace(string(resp.Body))
		if snippet != "" && !strings.HasPrefix(strings.TrimLeft(snippet, " \t\r\n"), "<!") {
			if len(snippet) > 300 {
				snippet = snippet[:300]
			}
			message = snippet
		} else {
			reason := http.StatusText(resp.StatusCode)
			if reason == "" {
				reason = "HTTP Error"
			}
			message = fmt.Sprintf("HTTP %d %s", resp.StatusCode, reason)
		}
	}

	return ParsedErrorEnvelope{
		Code:          code,
		Message:       message,
		RequiredScope: reqScope,
		RequiredRole:  reqRole,
		Payload:       payload,
	}
}

func scopeReloginSuggestion(requiredScope string) string {
	switch requiredScope {
	case "write":
		return "fu auth login --scope 'read write'"
	case "admin":
		return "fu auth login --scope 'read write admin'"
	case "account":
		return "fu auth login --scope 'read write account'"
	case "":
		return "fu auth login --scope 'read write'"
	default:
		return fmt.Sprintf("fu auth login --scope '%s'", requiredScope)
	}
}

func BuildErrorForResponse(resp *Response, refreshFailed bool) *clierr.CliError {
	status := resp.StatusCode
	env := ParseErrorEnvelope(resp)
	upperCode := strings.ToUpper(env.Code)
	lowerMsg := strings.ToLower(env.Message)

	switch {
	case status == 400 || status == 422:
		return clierr.WithPayload(env.Message, clierr.Usage, "", env.Payload)
	case status == 401:
		hint := "Authenticate with 'fu auth login' or check FUCKUESTC_TOKEN."
		if refreshFailed {
			hint = "Session expired and automatic token refresh failed. Run 'fu auth login' to re-authenticate."
		}
		return clierr.WithPayload(env.Message, clierr.Auth, hint, env.Payload)
	case status == 403:
		var hint string
		if upperCode == "INSUFFICIENT_SCOPE" || env.RequiredScope != "" {
			cmdHint := scopeReloginSuggestion(env.RequiredScope)
			if env.RequiredScope == "account" {
				hint = fmt.Sprintf(
					`Insufficient token scope (requires "account"; static fuk_/bbs_ API keys cannot carry "account" scope). Authenticate interactively via: %s`,
					cmdHint,
				)
			} else if env.RequiredScope != "" {
				hint = fmt.Sprintf(`Insufficient token scope (requires "%s"). Re-authenticate via: %s`, env.RequiredScope, cmdHint)
			} else {
				hint = fmt.Sprintf("Insufficient token scope. Re-authenticate via: %s", cmdHint)
			}
		} else if upperCode == "ROLE_REQUIRED" || env.RequiredRole != "" {
			if env.RequiredRole != "" {
				hint = fmt.Sprintf(
					`Missing required role "%s". Ask an account administrator to grant "%s" at https://account.fuckuestc.com/admin (or run: fu admin users update <uid> --add-role %s).`,
					env.RequiredRole, env.RequiredRole, env.RequiredRole,
				)
			} else {
				hint = "Missing required role. Ask an account administrator to grant the required role at https://account.fuckuestc.com/admin."
			}
		} else if upperCode == "BREAK_GLASS_DISABLED" {
			hint = "Local break-glass password login is disabled. Use 'fu auth login' via Account OAuth."
		}
		return clierr.WithPayload(env.Message, clierr.Permission, hint, env.Payload)
	case status == 404 || status == 410:
		return clierr.WithPayload(env.Message, clierr.NotFound, "", env.Payload)
	case status == 409:
		var hint string
		if upperCode == "VERSION_CONFLICT" {
			hint = "Optimistic lock conflict: fetch the latest version (or pass --auto-version) and retry."
		} else if upperCode == "LAST_ADMIN_PROTECTED" {
			hint = "Anti-lockout guard: cannot deactivate yourself or remove the last active account_admin."
		}
		return clierr.WithPayload(env.Message, clierr.Conflict, hint, env.Payload)
	case status == 429:
		retryAfter := resp.Headers.Get("Retry-After")
		hint := "Rate limit exceeded. Wait before retrying."
		if retryAfter != "" {
			hint = fmt.Sprintf("Rate limit exceeded (Retry-After: %ss).", retryAfter)
		}
		return clierr.WithPayload(env.Message, clierr.RateLimited, hint, env.Payload)
	case status == 503 || upperCode == "DATABASE_BUSY" || upperCode == "AUTH_UPSTREAM_UNAVAILABLE" ||
		strings.Contains(lowerMsg, "database busy") || strings.Contains(lowerMsg, "database_busy"):
		return clierr.WithPayload(env.Message, clierr.Incomplete, "Service or database is temporarily busy/unavailable. Retry shortly.", env.Payload)
	default:
		return clierr.WithPayload(env.Message, clierr.Error, "", env.Payload)
	}
}

func IsLoopbackURL(raw string) bool {
	if raw == "" {
		return false
	}
	u, err := url.Parse(raw)
	if err != nil {
		return false
	}
	host := strings.Trim(strings.ToLower(u.Hostname()), "[]")
	if host == "" {
		return false
	}
	return host == "127.0.0.1" || host == "localhost" || host == "::1" || strings.HasSuffix(host, ".localhost")
}

func normalizeProxyFunc(noProxy bool) func(*http.Request) (*url.URL, error) {
	if noProxy || config.IsNoProxyEnv() {
		return nil
	}
	return func(req *http.Request) (*url.URL, error) {
		if req != nil && req.URL != nil && IsLoopbackURL(req.URL.String()) {
			return nil, nil
		}
		proxyURL, err := http.ProxyFromEnvironment(req)
		if err != nil {
			// Handle GNOME bare socks:// scheme cleanly
			for _, key := range []string{"ALL_PROXY", "all_proxy", "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"} {
				raw := strings.TrimSpace(os.Getenv(key))
				if strings.HasPrefix(strings.ToLower(raw), "socks://") {
					return url.Parse("socks5://" + raw[len("socks://"):])
				}
			}
			return nil, err
		}
		if proxyURL != nil && strings.EqualFold(proxyURL.Scheme, "socks") {
			cp := *proxyURL
			cp.Scheme = "socks5"
			return &cp, nil
		}
		return proxyURL, nil
	}
}

type RestClient struct {
	ProfileName string
	Profile     config.ProfileConfig
	Timeout     float64
	Retries     int
	Verbose     bool
	CLIToken    string
	NoProxy     bool
	ConfigDir   string
	SleepFn     func(time.Duration)
	Transport   http.RoundTripper

	poolMu    sync.Mutex
	refreshMu sync.Mutex
	pooled    map[bool]*http.Client
}

func New(profileName string, profile config.ProfileConfig, timeout float64, retries int, verbose bool, cliToken string, noProxy bool, configDir string) *RestClient {
	if retries < 0 {
		retries = 0
	}
	return &RestClient{
		ProfileName: profileName,
		Profile:     profile,
		Timeout:     timeout,
		Retries:     retries,
		Verbose:     verbose,
		CLIToken:    cliToken,
		NoProxy:     noProxy,
		ConfigDir:   configDir,
		pooled:      make(map[bool]*http.Client),
	}
}

func (c *RestClient) Close() {
	c.poolMu.Lock()
	defer c.poolMu.Unlock()
	for k, cl := range c.pooled {
		cl.CloseIdleConnections()
		delete(c.pooled, k)
	}
}

func (c *RestClient) sleep(d time.Duration) {
	if c.SleepFn != nil {
		c.SleepFn(d)
		return
	}
	time.Sleep(d)
}

func (c *RestClient) logVerbose(line string) {
	if c.Verbose {
		fmt.Fprintf(os.Stderr, "[fu] %s\n", credentials.RedactText(line))
	}
}

func (c *RestClient) NewExternalHTTPClient(targetURL string, timeoutSec float64) *http.Client {
	if timeoutSec <= 0 {
		timeoutSec = c.Timeout
	}
	var tr http.RoundTripper
	if c.Transport != nil {
		tr = c.Transport
	} else {
		disableProxy := c.NoProxy || config.IsNoProxyEnv() || IsLoopbackURL(targetURL)
		base := &http.Transport{
			Proxy:               normalizeProxyFunc(disableProxy),
			MaxIdleConns:        16,
			MaxIdleConnsPerHost: 12,
			IdleConnTimeout:     90 * time.Second,
			ForceAttemptHTTP2:   true,
		}
		tr = base
	}
	return &http.Client{
		Transport: tr,
		Timeout:   time.Duration(timeoutSec * float64(time.Second)),
		CheckRedirect: func(_ *http.Request, _ []*http.Request) error {
			return http.ErrUseLastResponse
		},
	}
}

func (c *RestClient) getPooledClient(targetURL string) *http.Client {
	loopback := IsLoopbackURL(targetURL)
	c.poolMu.Lock()
	defer c.poolMu.Unlock()
	if c.pooled == nil {
		c.pooled = make(map[bool]*http.Client)
	}
	if cl, ok := c.pooled[loopback]; ok {
		return cl
	}
	cl := c.NewExternalHTTPClient(targetURL, c.Timeout)
	c.pooled[loopback] = cl
	return cl
}

func (c *RestClient) buildURL(service, path string) (string, error) {
	if strings.HasPrefix(path, "http://") || strings.HasPrefix(path, "https://") {
		return path, nil
	}
	base, err := c.Profile.ServiceURL(service)
	if err != nil {
		return "", err
	}
	base = strings.TrimRight(base, "/")
	if !strings.HasPrefix(path, "/") {
		path = "/" + path
	}
	return base + path, nil
}

func isIdempotentMethod(method string) bool {
	switch strings.ToUpper(method) {
	case http.MethodGet, http.MethodHead, http.MethodOptions:
		return true
	default:
		return false
	}
}

func isRetryableRequest(method, rawPath string) bool {
	if !isIdempotentMethod(method) {
		return false
	}
	p := rawPath
	if u, err := url.Parse(rawPath); err == nil {
		p = u.Path
	}
	low := strings.ToLower(p)
	if strings.HasPrefix(low, "/oauth/") || low == "/login" || low == "/api/admin/login" {
		return false
	}
	return true
}

func originTuple(raw string) (string, string, string) {
	u, err := url.Parse(raw)
	if err != nil {
		return "", "", ""
	}
	scheme := strings.ToLower(u.Scheme)
	if scheme == "" {
		scheme = "https"
	}
	host := strings.ToLower(u.Hostname())
	port := u.Port()
	if port == "" {
		if scheme == "https" {
			port = "443"
		} else {
			port = "80"
		}
	}
	return scheme, host, port
}

func sameOrigin(a, b string) bool {
	s1, h1, p1 := originTuple(a)
	s2, h2, p2 := originTuple(b)
	return s1 == s2 && h1 == h2 && p1 == p2
}

func encodeRequestBody(opts RequestOptions) ([]byte, string, error) {
	if len(opts.MultipartFields) > 0 {
		var buf bytes.Buffer
		w := multipart.NewWriter(&buf)
		for _, f := range opts.MultipartFields {
			if f.FileName != "" {
				h := make(textproto.MIMEHeader)
				escField := strings.ReplaceAll(strings.ReplaceAll(f.FieldName, `\`, `\\`), `"`, `\"`)
				escFile := strings.ReplaceAll(strings.ReplaceAll(f.FileName, `\`, `\\`), `"`, `\"`)
				h.Set("Content-Disposition", fmt.Sprintf(`form-data; name="%s"; filename="%s"`, escField, escFile))
				ct := f.ContentType
				if ct == "" {
					ct = "application/octet-stream"
				}
				h.Set("Content-Type", ct)
				part, err := w.CreatePart(h)
				if err != nil {
					return nil, "", err
				}
				if _, err := part.Write(f.Content); err != nil {
					return nil, "", err
				}
			} else {
				fw, err := w.CreateFormField(f.FieldName)
				if err != nil {
					return nil, "", err
				}
				if _, err := fw.Write(f.Content); err != nil {
					return nil, "", err
				}
			}
		}
		if err := w.Close(); err != nil {
			return nil, "", err
		}
		return buf.Bytes(), w.FormDataContentType(), nil
	}
	if opts.JSONBody != nil {
		var buf bytes.Buffer
		enc := json.NewEncoder(&buf)
		enc.SetEscapeHTML(false)
		if err := enc.Encode(opts.JSONBody); err != nil {
			return nil, "", err
		}
		return bytes.TrimRight(buf.Bytes(), "\n"), "application/json", nil
	}
	if opts.FormBody != nil {
		return []byte(opts.FormBody.Encode()), "application/x-www-form-urlencoded", nil
	}
	if opts.RawBody != nil {
		return opts.RawBody, "", nil
	}
	return nil, "", nil
}

func (c *RestClient) sendWithRetries(
	client *http.Client,
	method string,
	fullURL string,
	bodyBytes []byte,
	headers map[string]string,
	allowRetry bool,
) (*Response, error) {
	maxAttempts := 1
	if allowRetry {
		maxAttempts = 1 + c.Retries
	}

	var lastErr error
	for attempt := 0; attempt < maxAttempts; attempt++ {
		if attempt > 0 {
			backoff := time.Duration(150*(1<<(attempt-1))) * time.Millisecond
			c.logVerbose(fmt.Sprintf("retrying %s %s (attempt %d/%d)", method, fullURL, attempt+1, maxAttempts))
			c.sleep(backoff)
		}

		safeHdrs := credentials.RedactHeaders(headers)
		if hdrJSON, err := json.Marshal(safeHdrs); err == nil {
			c.logVerbose(fmt.Sprintf("-> %s %s headers=%s", method, fullURL, string(hdrJSON)))
		}

		var bodyReader io.Reader
		if bodyBytes != nil {
			bodyReader = bytes.NewReader(bodyBytes)
		}
		req, err := http.NewRequest(method, fullURL, bodyReader)
		if err != nil {
			return nil, clierr.New(fmt.Sprintf("HTTP request error (%s %s): %v", method, fullURL, err), clierr.Error)
		}
		for k, v := range headers {
			req.Header.Set(k, v)
		}

		start := time.Now()
		httpResp, err := client.Do(req)
		if err != nil {
			lastErr = err
			c.logVerbose(fmt.Sprintf("<- transport error on %s %s: %v", method, fullURL, err))
			if attempt+1 < maxAttempts {
				continue
			}
			return nil, clierr.WithHint(
				fmt.Sprintf("Network request failed (%s %s): %v", method, fullURL, err),
				clierr.Error,
				"Check network connectivity and configured service URLs (`fu config show`).",
			)
		}

		respBody, readErr := io.ReadAll(httpResp.Body)
		_ = httpResp.Body.Close()
		elapsedMs := float64(time.Since(start).Microseconds()) / 1000.0
		c.logVerbose(fmt.Sprintf("<- %d %s (%.1fms)", httpResp.StatusCode, fullURL, elapsedMs))

		if readErr != nil {
			lastErr = readErr
			if attempt+1 < maxAttempts {
				continue
			}
			return nil, clierr.New(fmt.Sprintf("Failed to read response from %s %s: %v", method, fullURL, readErr), clierr.Error)
		}

		if allowRetry && (httpResp.StatusCode == 502 || httpResp.StatusCode == 503) && attempt+1 < maxAttempts {
			continue
		}

		return &Response{
			StatusCode: httpResp.StatusCode,
			Status:     httpResp.Status,
			Headers:    httpResp.Header,
			Body:       respBody,
			RequestURL: req.URL.String(),
		}, nil
	}

	return nil, clierr.New(fmt.Sprintf("Network request failed after %d attempts: %v", maxAttempts, lastErr), clierr.Error)
}

func (c *RestClient) tryRefreshToken(client *http.Client, stored *credentials.StoredCredentials) *credentials.StoredCredentials {
	if stored == nil || stored.RefreshTokenStr() == "" {
		return nil
	}
	tokenURL := stored.TokenEndpointStr()
	if tokenURL == "" {
		tokenURL = strings.TrimRight(c.Profile.AccountURL, "/") + "/oauth/token"
	}
	form := url.Values{
		"grant_type":    {"refresh_token"},
		"refresh_token": {stored.RefreshTokenStr()},
		"client_id":     {stored.ClientIDStr()},
	}
	headers := map[string]string{
		"User-Agent":   "fuckuestc-cli/" + version.Version,
		"Accept":       "application/json",
		"Content-Type": "application/x-www-form-urlencoded",
	}
	c.logVerbose(fmt.Sprintf("-> POST %s (oauth refresh_token rotation)", tokenURL))
	resp, err := c.sendWithRetries(client, http.MethodPost, tokenURL, []byte(form.Encode()), headers, false)
	if err != nil || resp.StatusCode != 200 {
		return nil
	}
	raw, err := resp.JSON()
	if err != nil {
		return nil
	}
	payload, ok := raw.(map[string]any)
	if !ok || strings.TrimSpace(strOf(payload["access_token"])) == "" {
		return nil
	}
	issuer := stored.IssuerStr()
	if issuer == "" {
		issuer = c.Profile.AccountURL
	}
	updated, err := credentials.FromOAuthResponse(payload, stored, stored.ClientIDStr(), tokenURL, issuer, "")
	if err != nil {
		return nil
	}
	if _, err := credentials.SaveCredentials(c.ProfileName, updated, c.ConfigDir); err != nil {
		return nil
	}
	return updated
}

func (c *RestClient) Request(service, method, path string, opts RequestOptions) (*Response, error) {
	upperMethod := strings.ToUpper(strings.TrimSpace(method))
	baseURL, err := c.buildURL(service, path)
	if err != nil {
		return nil, err
	}

	fullURL := baseURL
	if len(opts.Params) > 0 {
		u, err := url.Parse(fullURL)
		if err != nil {
			return nil, clierr.New(fmt.Sprintf("Invalid URL '%s': %v", fullURL, err), clierr.Usage)
		}
		q := u.Query()
		for k, vals := range opts.Params {
			for _, v := range vals {
				q.Add(k, v)
			}
		}
		u.RawQuery = q.Encode()
		fullURL = u.String()
	}

	bodyBytes, defaultCT, err := encodeRequestBody(opts)
	if err != nil {
		return nil, clierr.New(fmt.Sprintf("Failed to encode request body: %v", err), clierr.Usage)
	}

	reqHeaders := map[string]string{
		"User-Agent": "fuckuestc-cli/" + version.Version,
		"Accept":     "application/json, */*;q=0.8",
	}
	if defaultCT != "" {
		reqHeaders["Content-Type"] = defaultCT
	}
	for k, v := range opts.Headers {
		reqHeaders[k] = v
	}

	hasExplicitAuth := false
	for k := range reqHeaders {
		if strings.EqualFold(k, "authorization") {
			hasExplicitAuth = true
			break
		}
	}

	resolved, err := credentials.ResolveActiveToken(c.ProfileName, opts.TokenOverride, c.CLIToken, c.ConfigDir)
	if err != nil {
		return nil, err
	}
	if !hasExplicitAuth && resolved.Token != "" && (opts.RequireAuth || opts.TokenOverride != "") {
		reqHeaders["Authorization"] = "Bearer " + resolved.Token
	}

	allowRetry := isRetryableRequest(upperMethod, path)
	normPath := path
	if u, err := url.Parse(path); err == nil {
		normPath = strings.ToLower(u.Path)
	}
	refreshFailed := false

	client := c.getPooledClient(fullURL)
	resp, err := c.sendWithRetries(client, upperMethod, fullURL, bodyBytes, reqHeaders, allowRetry)
	if err != nil {
		return nil, err
	}

	// Single thread-safe automatic OAuth refresh_token rotation on 401
	if resp.StatusCode == 401 && !hasExplicitAuth && resolved.CanRefresh() && normPath != "/oauth/token" {
		var newAccessToken string
		c.refreshMu.Lock()
		latest, _ := credentials.ResolveActiveToken(c.ProfileName, opts.TokenOverride, c.CLIToken, c.ConfigDir)
		if latest.Token != "" && latest.Token != resolved.Token {
			newAccessToken = latest.Token
		} else {
			toRefresh := latest.Stored
			if toRefresh == nil {
				toRefresh = resolved.Stored
			}
			tokenURL := toRefresh.TokenEndpointStr()
			if tokenURL == "" {
				tokenURL = strings.TrimRight(c.Profile.AccountURL, "/") + "/oauth/token"
			}
			refreshClient := c.getPooledClient(tokenURL)
			if refreshed := c.tryRefreshToken(refreshClient, toRefresh); refreshed != nil {
				newAccessToken = refreshed.AccessToken
			}
		}
		c.refreshMu.Unlock()

		if newAccessToken != "" {
			reqHeaders["Authorization"] = "Bearer " + newAccessToken
			resp, err = c.sendWithRetries(client, upperMethod, fullURL, bodyBytes, reqHeaders, allowRetry)
			if err != nil {
				return nil, err
			}
		} else {
			refreshFailed = true
		}
	}

	// Controlled redirect loop stripping Authorization & Cookie across distinct origins
	if opts.FollowRedirects {
		curMethod := upperMethod
		curURL := resp.RequestURL
		curHeaders := make(map[string]string, len(reqHeaders))
		for k, v := range reqHeaders {
			curHeaders[k] = v
		}
		curBody := bodyBytes
		for hops := 0; isRedirectStatus(resp.StatusCode) && hops < MaxRedirectHops; hops++ {
			loc := resp.Headers.Get("Location")
			if loc == "" {
				break
			}
			baseU, err1 := url.Parse(curURL)
			relU, err2 := url.Parse(loc)
			if err1 != nil || err2 != nil {
				break
			}
			nextURL := baseU.ResolveReference(relU).String()
			if !sameOrigin(nextURL, curURL) {
				for k := range curHeaders {
					if strings.EqualFold(k, "authorization") || strings.EqualFold(k, "cookie") {
						delete(curHeaders, k)
					}
				}
			}
			if (resp.StatusCode == 301 || resp.StatusCode == 302 || resp.StatusCode == 303) && curMethod != http.MethodHead {
				curMethod = http.MethodGet
				curBody = nil
				for k := range curHeaders {
					if strings.EqualFold(k, "content-type") || strings.EqualFold(k, "content-length") {
						delete(curHeaders, k)
					}
				}
			}

			var hopClient *http.Client
			if !sameOrigin(nextURL, baseURL) || IsLoopbackURL(nextURL) != IsLoopbackURL(baseURL) {
				hopClient = c.NewExternalHTTPClient(nextURL, c.Timeout)
			} else {
				hopClient = client
			}
			resp, err = c.sendWithRetries(hopClient, curMethod, nextURL, curBody, curHeaders, isIdempotentMethod(curMethod))
			if hopClient != client {
				hopClient.CloseIdleConnections()
			}
			if err != nil {
				return nil, err
			}
			curURL = nextURL
		}
	}

	if resp.StatusCode >= 400 {
		return nil, BuildErrorForResponse(resp, refreshFailed)
	}
	return resp, nil
}

func (c *RestClient) RequestJSON(service, method, path string, opts RequestOptions) (any, error) {
	resp, err := c.Request(service, method, path, opts)
	if err != nil {
		return nil, err
	}
	if resp.StatusCode == 204 || len(resp.Body) == 0 {
		return map[string]any{}, nil
	}
	parsed, err := resp.JSON()
	if err != nil {
		return nil, clierr.New(
			fmt.Sprintf("Expected JSON response from %s %s, but received non-JSON payload.", strings.ToUpper(method), path),
			clierr.Error,
		)
	}
	return parsed, nil
}

func isRedirectStatus(code int) bool {
	return code == 301 || code == 302 || code == 303 || code == 307 || code == 308
}

func strOf(v any) string {
	if s, ok := v.(string); ok {
		return s
	}
	return ""
}

func strOfMap(m map[string]any, key string) string {
	if m == nil {
		return ""
	}
	return strOf(m[key])
}

func firstTrimmed(vals ...string) string {
	for _, v := range vals {
		if s := strings.TrimSpace(v); s != "" {
			return s
		}
	}
	return ""
}
