package oauth

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"os/exec"
	"runtime"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/letsfuckuestc/fuckuestc-cli/go/internal/credentials"
	clierr "github.com/letsfuckuestc/fuckuestc-cli/go/internal/errors"
	"github.com/letsfuckuestc/fuckuestc-cli/go/internal/httpclient"
	"github.com/letsfuckuestc/fuckuestc-cli/go/internal/output"
	"github.com/letsfuckuestc/fuckuestc-cli/go/internal/version"
)

const (
	DefaultClientID = "fuckuestc-cli"
	DeviceGrantType = "urn:ietf:params:oauth:grant-type:device_code"
)

func ShouldUseBrowserPKCE(env map[string]string, stdinTTY *bool) bool {
	getenv := os.Getenv
	if env != nil {
		getenv = func(k string) string { return env[k] }
	}
	hasDisplay := strings.TrimSpace(getenv("DISPLAY")) != "" || strings.TrimSpace(getenv("WAYLAND_DISPLAY")) != ""
	hasSSH := strings.TrimSpace(getenv("SSH_CONNECTION")) != "" ||
		strings.TrimSpace(getenv("SSH_CLIENT")) != "" ||
		strings.TrimSpace(getenv("SSH_TTY")) != ""
	isTTY := output.IsStdinTTY()
	if stdinTTY != nil {
		isTTY = *stdinTTY
	}
	return hasDisplay && !hasSSH && isTTY
}

func GeneratePKCEPair() (string, string, error) {
	buf := make([]byte, 48)
	if _, err := rand.Read(buf); err != nil {
		return "", "", err
	}
	verifier := base64.RawURLEncoding.EncodeToString(buf)
	sum := sha256.Sum256([]byte(verifier))
	challenge := base64.RawURLEncoding.EncodeToString(sum[:])
	return verifier, challenge, nil
}

func randomURLSafe(n int) (string, error) {
	buf := make([]byte, n)
	if _, err := rand.Read(buf); err != nil {
		return "", err
	}
	return base64.RawURLEncoding.EncodeToString(buf), nil
}

func openBrowserDefault(targetURL string) error {
	var cmd *exec.Cmd
	switch runtime.GOOS {
	case "darwin":
		cmd = exec.Command("open", targetURL)
	case "windows":
		cmd = exec.Command("rundll32", "url.dll,FileProtocolHandler", targetURL)
	default:
		cmd = exec.Command("xdg-open", targetURL)
	}
	return cmd.Start()
}

type FlowOptions struct {
	Client          *httpclient.RestClient
	AccountURL      string
	ProfileName     string
	ConfigDir       string
	Scope           string
	ClientID        string
	Quiet           bool
	Verbose         bool
	IsJSON          bool
	OpenBrowser     func(string) error
	CallbackTimeout time.Duration
	SleepFn         func(time.Duration)
	Out             io.Writer
	ErrOut          io.Writer
}

func RunPKCELogin(opts FlowOptions) (*credentials.StoredCredentials, error) {
	if opts.ClientID == "" {
		opts.ClientID = DefaultClientID
	}
	if opts.Scope == "" {
		opts.Scope = "read write"
	}
	if opts.CallbackTimeout <= 0 {
		opts.CallbackTimeout = 180 * time.Second
	}
	errOut := opts.ErrOut
	if errOut == nil {
		errOut = os.Stderr
	}

	accountURL := strings.TrimRight(opts.AccountURL, "/")
	tokenEndpoint := accountURL + "/oauth/token"
	authorizeEndpoint := accountURL + "/oauth/authorize"

	verifier, challenge, err := GeneratePKCEPair()
	if err != nil {
		return nil, clierr.New(fmt.Sprintf("Failed to generate PKCE pair: %v", err), clierr.Error)
	}
	state, err := randomURLSafe(24)
	if err != nil {
		return nil, clierr.New(fmt.Sprintf("Failed to generate OAuth state: %v", err), clierr.Error)
	}

	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		return nil, clierr.New(fmt.Sprintf("Failed to bind loopback callback server: %v", err), clierr.Error)
	}
	port := ln.Addr().(*net.TCPAddr).Port
	redirectURI := fmt.Sprintf("http://127.0.0.1:%d/callback", port)

	cbCh := make(chan url.Values, 1)
	var once sync.Once
	mux := http.NewServeMux()
	mux.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/callback" {
			w.WriteHeader(http.StatusNoContent)
			return
		}
		q := r.URL.Query()
		hasErr := q.Has("error")
		status := http.StatusOK
		title := "Authorization Complete"
		bodyMsg := "You are now signed in to fu (fuckuestc CLI). You may close this browser tab."
		if hasErr {
			status = http.StatusBadRequest
			title = "Authorization Failed"
			bodyMsg = "Authorization was not completed. Return to your terminal for details."
		}
		body := fmt.Sprintf(
			"<!doctype html><html><head><meta charset='utf-8'><title>%s</title></head><body style='font-family:system-ui,sans-serif;padding:2rem;'><h2>%s</h2><p>%s</p></body></html>",
			title, title, bodyMsg,
		)
		w.Header().Set("Content-Type", "text/html; charset=utf-8")
		w.Header().Set("Cache-Control", "no-store")
		w.WriteHeader(status)
		_, _ = io.WriteString(w, body)
		once.Do(func() { cbCh <- q })
	})
	srv := &http.Server{Handler: mux}
	go func() { _ = srv.Serve(ln) }()
	defer func() {
		ctx, cancel := context.WithTimeout(context.Background(), time.Second)
		defer cancel()
		_ = srv.Shutdown(ctx)
	}()

	q := url.Values{
		"response_type":         {"code"},
		"client_id":             {opts.ClientID},
		"redirect_uri":          {redirectURI},
		"scope":                 {opts.Scope},
		"state":                 {state},
		"code_challenge":        {challenge},
		"code_challenge_method": {"S256"},
	}
	authURL := authorizeEndpoint + "?" + q.Encode()

	if !opts.Quiet {
		fmt.Fprintf(errOut, "Opening browser for authorization:\n  %s\n", authURL)
	}
	opener := opts.OpenBrowser
	if opener == nil {
		opener = openBrowserDefault
	}
	if err := opener(authURL); err != nil && !opts.Quiet {
		fmt.Fprintf(errOut, "Could not launch browser automatically (%v). Open the URL above manually.\n", err)
	}

	var params url.Values
	select {
	case params = <-cbCh:
	case <-time.After(opts.CallbackTimeout):
		return nil, clierr.WithHint(
			"Timed out waiting for OAuth callback on loopback server.",
			clierr.Auth,
			"Retry with 'fu auth login --device' if browser redirect cannot reach 127.0.0.1.",
		)
	}

	returnedState := params.Get("state")
	if returnedState == "" || subtle.ConstantTimeCompare([]byte(returnedState), []byte(state)) != 1 {
		return nil, clierr.New("OAuth callback state mismatch.", clierr.Auth)
	}
	if params.Has("error") {
		errCode := params.Get("error")
		if errCode == "" {
			errCode = "authorization_error"
		}
		errDesc := params.Get("error_description")
		if errDesc == "" {
			errDesc = errCode
		}
		code := clierr.Auth
		if errCode == "access_denied" {
			code = clierr.Permission
		}
		return nil, clierr.New("OAuth authorization failed: "+errDesc, code)
	}
	authCode := strings.TrimSpace(params.Get("code"))
	if authCode == "" {
		return nil, clierr.New("OAuth callback did not include an authorization code.", clierr.Auth)
	}

	form := url.Values{
		"grant_type":    {"authorization_code"},
		"client_id":     {opts.ClientID},
		"code":          {authCode},
		"redirect_uri":  {redirectURI},
		"code_verifier": {verifier},
	}
	if opts.Verbose {
		fmt.Fprintf(errOut, "[fu] -> POST %s (authorization_code exchange)\n", tokenEndpoint)
	}
	httpClient := opts.Client.NewExternalHTTPClient(tokenEndpoint, opts.Client.Timeout)
	defer httpClient.CloseIdleConnections()

	req, err := http.NewRequest(http.MethodPost, tokenEndpoint, strings.NewReader(form.Encode()))
	if err != nil {
		return nil, clierr.New(fmt.Sprintf("Token exchange failed: %v", err), clierr.Error)
	}
	req.Header.Set("User-Agent", "fuckuestc-cli/"+version.Version)
	req.Header.Set("Accept", "application/json")
	req.Header.Set("Content-Type", "application/x-www-form-urlencoded")

	httpResp, err := httpClient.Do(req)
	if err != nil {
		return nil, clierr.New(fmt.Sprintf("Token exchange failed: %v", err), clierr.Error)
	}
	body, _ := io.ReadAll(httpResp.Body)
	_ = httpResp.Body.Close()
	resp := &httpclient.Response{StatusCode: httpResp.StatusCode, Headers: httpResp.Header, Body: body}

	if resp.StatusCode >= 400 {
		if resp.StatusCode == 400 {
			raw, _ := resp.JSON()
			m, _ := raw.(map[string]any)
			msg := firstNonEmptyStr(m, "error_description", "message", "error")
			if msg == "" {
				msg = "OAuth token exchange rejected"
			}
			return nil, clierr.WithPayload(msg, clierr.Auth, "", m)
		}
		return nil, httpclient.BuildErrorForResponse(resp, false)
	}

	raw, err := resp.JSON()
	if err != nil {
		return nil, clierr.New("Invalid JSON from OAuth token endpoint.", clierr.Error)
	}
	tokenPayload, ok := raw.(map[string]any)
	if !ok {
		return nil, clierr.New("Invalid JSON from OAuth token endpoint.", clierr.Error)
	}
	creds, err := credentials.FromOAuthResponse(tokenPayload, nil, opts.ClientID, tokenEndpoint, accountURL, opts.Scope)
	if err != nil {
		return nil, err
	}
	if _, err := credentials.SaveCredentials(opts.ProfileName, creds, opts.ConfigDir); err != nil {
		return nil, err
	}
	return creds, nil
}

func RunDeviceCodeLogin(opts FlowOptions) (*credentials.StoredCredentials, map[string]any, error) {
	if opts.ClientID == "" {
		opts.ClientID = DefaultClientID
	}
	if opts.Scope == "" {
		opts.Scope = "read write"
	}
	out := opts.Out
	if out == nil {
		out = os.Stdout
	}
	errOut := opts.ErrOut
	if errOut == nil {
		errOut = os.Stderr
	}
	sleepFn := opts.SleepFn
	if sleepFn == nil {
		sleepFn = time.Sleep
	}

	accountURL := strings.TrimRight(opts.AccountURL, "/")
	deviceEndpoint := accountURL + "/oauth/device_authorization"
	tokenEndpoint := accountURL + "/oauth/token"

	httpClient := opts.Client.NewExternalHTTPClient(deviceEndpoint, opts.Client.Timeout)
	defer httpClient.CloseIdleConnections()

	doPost := func(endpoint string, form url.Values) (*httpclient.Response, error) {
		req, err := http.NewRequest(http.MethodPost, endpoint, strings.NewReader(form.Encode()))
		if err != nil {
			return nil, err
		}
		req.Header.Set("User-Agent", "fuckuestc-cli/"+version.Version)
		req.Header.Set("Accept", "application/json")
		req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
		hresp, err := httpClient.Do(req)
		if err != nil {
			return nil, err
		}
		b, _ := io.ReadAll(hresp.Body)
		_ = hresp.Body.Close()
		return &httpclient.Response{StatusCode: hresp.StatusCode, Headers: hresp.Header, Body: b}, nil
	}

	if opts.Verbose {
		fmt.Fprintf(errOut, "[fu] -> POST %s scope=%s\n", deviceEndpoint, credentials.RedactText(opts.Scope))
	}
	devResp, err := doPost(deviceEndpoint, url.Values{"client_id": {opts.ClientID}, "scope": {opts.Scope}})
	if err != nil {
		return nil, nil, clierr.New(fmt.Sprintf("Device authorization request failed: %v", err), clierr.Error)
	}
	if devResp.StatusCode >= 400 {
		return nil, nil, httpclient.BuildErrorForResponse(devResp, false)
	}
	rawDev, err := devResp.JSON()
	if err != nil {
		return nil, nil, clierr.New("Invalid JSON from device authorization endpoint.", clierr.Error)
	}
	devPayload, ok := rawDev.(map[string]any)
	if !ok {
		return nil, nil, clierr.New("Invalid JSON from device authorization endpoint.", clierr.Error)
	}

	deviceCode := strings.TrimSpace(strOf(devPayload["device_code"]))
	userCode := strings.TrimSpace(strOf(devPayload["user_code"]))
	verificationURI := strings.TrimSpace(strOf(devPayload["verification_uri"]))
	if verificationURI == "" {
		verificationURI = accountURL + "/device"
	}
	verificationURIComplete := strings.TrimSpace(strOf(devPayload["verification_uri_complete"]))
	if verificationURIComplete == "" {
		verificationURIComplete = verificationURI + "?code=" + userCode
	}
	if deviceCode == "" || userCode == "" {
		return nil, nil, clierr.New("Device authorization response missing device_code or user_code.", clierr.Error)
	}

	expiresIn := parseIntDefault(devPayload["expires_in"], 600)
	intervalSec := parseFloatDefault(devPayload["interval"], 5.0)
	if intervalSec < 0 {
		intervalSec = 5.0
	}

	challengeInfo := map[string]any{
		"verification_uri":          verificationURI,
		"verification_uri_complete": verificationURIComplete,
		"user_code":                 userCode,
		"expires_in":                expiresIn,
	}

	if opts.IsJSON {
		if s, merr := output.MarshalJSONNoEscape(challengeInfo, false); merr == nil {
			_, _ = io.WriteString(out, s)
		}
	} else {
		fmt.Fprintf(
			out,
			"To sign in, open the following URL in your browser and enter the code:\n"+
				"  Verification URL: %s\n"+
				"  Direct URL:       %s\n"+
				"  User Code:        %s\n"+
				"Waiting for approval (expires in %ds)...\n",
			verificationURI, verificationURIComplete, userCode, expiresIn,
		)
	}

	dur := time.Duration(expiresIn) * time.Second
	if dur < 5*time.Second {
		dur = 5 * time.Second
	}
	deadline := time.Now().Add(dur)

	for time.Now().Before(deadline) {
		sleepFn(time.Duration(intervalSec * float64(time.Second)))
		if opts.Verbose {
			fmt.Fprintf(errOut, "[fu] -> POST %s (device_code poll, interval=%.1fs)\n", tokenEndpoint, intervalSec)
		}
		tokResp, err := doPost(tokenEndpoint, url.Values{
			"grant_type":  {DeviceGrantType},
			"device_code": {deviceCode},
			"client_id":   {opts.ClientID},
		})
		if err != nil {
			return nil, nil, clierr.New(fmt.Sprintf("Network error while polling token endpoint: %v", err), clierr.Error)
		}
		if tokResp.StatusCode == 200 {
			rawTok, err := tokResp.JSON()
			if err != nil {
				return nil, nil, clierr.New("Invalid JSON from OAuth token endpoint.", clierr.Error)
			}
			tokPayload, ok := rawTok.(map[string]any)
			if !ok {
				return nil, nil, clierr.New("Invalid JSON from OAuth token endpoint.", clierr.Error)
			}
			creds, err := credentials.FromOAuthResponse(tokPayload, nil, opts.ClientID, tokenEndpoint, accountURL, opts.Scope)
			if err != nil {
				return nil, nil, err
			}
			if _, err := credentials.SaveCredentials(opts.ProfileName, creds, opts.ConfigDir); err != nil {
				return nil, nil, err
			}
			if !opts.IsJSON && !opts.Quiet {
				fmt.Fprintf(out, "Logged in successfully (profile: %s).\n", opts.ProfileName)
			}
			return creds, challengeInfo, nil
		}
		if tokResp.StatusCode == 429 {
			return nil, nil, httpclient.BuildErrorForResponse(tokResp, false)
		}
		if tokResp.StatusCode == 400 {
			rawErr, _ := tokResp.JSON()
			errBody, _ := rawErr.(map[string]any)
			errCode := strings.TrimSpace(strOf(errBody["error"]))
			errDesc := firstNonEmptyStr(errBody, "error_description", "message", "error")
			if errDesc == "" {
				errDesc = "Device authorization error"
			}
			switch errCode {
			case "authorization_pending":
				continue
			case "slow_down":
				intervalSec += 5.0
				continue
			case "access_denied":
				return nil, nil, clierr.WithPayload("Device authorization was denied.", clierr.Permission, "", errBody)
			case "expired_token":
				return nil, nil, clierr.WithPayload(
					"Device code expired before approval.",
					clierr.Auth,
					"Run 'fu auth login --device' to generate a fresh code.",
					errBody,
				)
			default:
				return nil, nil, clierr.WithPayload(errDesc, clierr.Auth, "", errBody)
			}
		}
		return nil, nil, httpclient.BuildErrorForResponse(tokResp, false)
	}

	return nil, nil, clierr.WithHint(
		"Timed out waiting for device authorization.",
		clierr.Auth,
		"Run 'fu auth login --device' and approve the code before it expires.",
	)
}

func strOf(v any) string {
	if s, ok := v.(string); ok {
		return s
	}
	return ""
}

func firstNonEmptyStr(m map[string]any, keys ...string) string {
	if m == nil {
		return ""
	}
	for _, k := range keys {
		if s := strings.TrimSpace(strOf(m[k])); s != "" {
			return s
		}
	}
	return ""
}

func parseIntDefault(v any, def int) int {
	switch x := v.(type) {
	case int:
		return x
	case int64:
		return int(x)
	case float64:
		return int(x)
	case json.Number:
		if i, err := x.Int64(); err == nil {
			return int(i)
		}
	case string:
		if i, err := strconv.Atoi(strings.TrimSpace(x)); err == nil {
			return i
		}
	}
	return def
}

func parseFloatDefault(v any, def float64) float64 {
	switch x := v.(type) {
	case float64:
		return x
	case int:
		return float64(x)
	case int64:
		return float64(x)
	case json.Number:
		if f, err := x.Float64(); err == nil {
			return f
		}
	case string:
		if f, err := strconv.ParseFloat(strings.TrimSpace(x), 64); err == nil {
			return f
		}
	}
	return def
}
