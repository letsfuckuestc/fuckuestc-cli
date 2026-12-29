package cli

import (
	"bufio"
	"fmt"
	"os"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"time"
	"unicode"

	"github.com/spf13/cobra"

	"github.com/letsfuckuestc/fuckuestc-cli/go/internal/credentials"
	clierr "github.com/letsfuckuestc/fuckuestc-cli/go/internal/errors"
	"github.com/letsfuckuestc/fuckuestc-cli/go/internal/httpclient"
	"github.com/letsfuckuestc/fuckuestc-cli/go/internal/oauth"
	"github.com/letsfuckuestc/fuckuestc-cli/go/internal/output"
)

var (
	validScopes = map[string]bool{
		"profile": true,
		"read":    true,
		"write":   true,
		"admin":   true,
		"account": true,
		"mcp":     true,
	}
	authRegexOnce sync.Once
	scopeSplitRE  *regexp.Regexp
	expiresDaysRE *regexp.Regexp
)

func getScopeSplitRE() *regexp.Regexp {
	authRegexOnce.Do(func() {
		scopeSplitRE = regexp.MustCompile(`[\s,]+`)
		expiresDaysRE = regexp.MustCompile(`^(\d+)\s*(?:d|day|days)?$`)
	})
	return scopeSplitRE
}

func getExpiresDaysRE() *regexp.Regexp {
	getScopeSplitRE()
	return expiresDaysRE
}

func normalizeScopeList(raw string) ([]string, error) {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return nil, clierr.New("At least one scope must be specified.", clierr.Usage)
	}
	parts := getScopeSplitRE().Split(trimmed, -1)
	var out []string
	seen := map[string]bool{}
	for _, p := range parts {
		if p == "" {
			continue
		}
		if !validScopes[p] {
			return nil, clierr.New(
				fmt.Sprintf("Unsupported scope '%s'. Allowed scopes: read, write, admin, account.", p),
				clierr.Usage,
			)
		}
		if !seen[p] {
			seen[p] = true
			out = append(out, p)
		}
	}
	if len(out) == 0 {
		return nil, clierr.New("At least one scope must be specified.", clierr.Usage)
	}
	return out, nil
}

func parseExpiresDays(raw string) (*int, error) {
	cleaned := strings.ToLower(strings.TrimSpace(raw))
	if cleaned == "" || cleaned == "never" || cleaned == "none" || cleaned == "null" || cleaned == "0" {
		return nil, nil
	}
	m := getExpiresDaysRE().FindStringSubmatch(cleaned)
	if m == nil {
		return nil, clierr.New(
			fmt.Sprintf("Invalid --expires value '%s'. Use days like '90d', '30', or 'never'.", raw),
			clierr.Usage,
		)
	}
	days, err := strconv.Atoi(m[1])
	if err != nil || days <= 0 {
		return nil, nil
	}
	return &days, nil
}

func newAuthCmd(rt *AppRuntime) *cobra.Command {
	authCmd := &cobra.Command{
		Use:   "auth",
		Short: "Authenticate with account.fuckuestc.com and manage personal fuk_ API keys.",
	}

	// auth login
	var loginScope string
	var loginBrowser, loginDevice, loginTokenStdin bool
	loginCmd := &cobra.Command{
		Use:   "login",
		Short: "Authenticate and store per-profile credentials in credentials.<profile>.json (0600).",
		Args:  cobra.NoArgs,
		RunE: func(_ *cobra.Command, _ []string) error {
			ctx := rt.Ctx
			modes := 0
			if loginBrowser {
				modes++
			}
			if loginDevice {
				modes++
			}
			if loginTokenStdin {
				modes++
			}
			if modes > 1 {
				return clierr.New("Options --browser, --device, and --token-stdin are mutually exclusive.", clierr.Usage)
			}

			if loginTokenStdin {
				line, _ := bufio.NewReader(ctx.inReader()).ReadString('\n')
				rawTok := strings.TrimSpace(line)
				if rawTok == "" {
					return clierr.WithHint(
						"No token received on stdin.",
						clierr.Usage,
						"Pipe a token via stdin, e.g. `printf '%s\\n' \"$TOKEN\" | fu auth login --token-stdin`.",
					)
				}
				for _, r := range rawTok {
					if unicode.IsSpace(r) {
						return clierr.New("Token read from stdin must not contain whitespace.", clierr.Usage)
					}
				}
				now := float64(time.Now().UnixNano()) / 1e9
				creds := &credentials.StoredCredentials{
					AccessToken: rawTok,
					TokenType:   "Bearer",
					AuthKind:    credentials.InferAuthKind(rawTok, false),
					Issuer:      credentials.StrPtr(ctx.Profile.AccountURL),
					UpdatedAt:   &now,
				}
				credPath, err := credentials.SaveCredentials(ctx.ProfileName, creds, ctx.ConfigDir)
				if err != nil {
					return err
				}
				ctx.Emit(
					map[string]any{
						"ok":               true,
						"mode":             "token_stdin",
						"profile":          ctx.ProfileName,
						"auth_kind":        creds.AuthKind,
						"token_prefix":     credentials.MaskTokenPreview(creds.AccessToken),
						"credentials_path": credPath,
					},
					output.EmitOptions{Title: "Authenticated via stdin token"},
				)
				return nil
			}

			scopes, err := normalizeScopeList(loginScope)
			if err != nil {
				return err
			}
			scopeStr := strings.Join(scopes, " ")

			usePKCE := loginBrowser || (!loginDevice && oauth.ShouldUseBrowserPKCE(nil, rt.StdinTTY))
			flowOpts := oauth.FlowOptions{
				Client:      ctx.Client(),
				AccountURL:  ctx.Profile.AccountURL,
				ProfileName: ctx.ProfileName,
				ConfigDir:   ctx.ConfigDir,
				Scope:       scopeStr,
				Quiet:       ctx.Quiet,
				Verbose:     ctx.Verbose,
				IsJSON:      ctx.IsJSON,
				OpenBrowser: rt.OpenBrowser,
				SleepFn:     ctx.SleepFn,
				Out:         ctx.outWriter(),
				ErrOut:      ctx.errWriter(),
			}

			if usePKCE {
				creds, err := oauth.RunPKCELogin(flowOpts)
				if err != nil {
					return err
				}
				var sc any
				if creds.Scope != nil {
					sc = *creds.Scope
				}
				var exp any
				if creds.ExpiresAt != nil {
					exp = *creds.ExpiresAt
				}
				ctx.Emit(
					map[string]any{
						"ok":                true,
						"mode":              "browser",
						"profile":           ctx.ProfileName,
						"auth_kind":         creds.AuthKind,
						"scope":             sc,
						"token_prefix":      credentials.MaskTokenPreview(creds.AccessToken),
						"has_refresh_token": creds.RefreshTokenStr() != "",
						"expires_at":        exp,
					},
					output.EmitOptions{Title: "Authenticated via OAuth PKCE"},
				)
				return nil
			}

			_, _, err = oauth.RunDeviceCodeLogin(flowOpts)
			return err
		},
	}
	loginCmd.Flags().StringVarP(&loginScope, "scope", "s", "read write", "OAuth scopes to request.")
	loginCmd.Flags().BoolVar(&loginBrowser, "browser", false, "Force RFC 8252 loopback browser PKCE login.")
	loginCmd.Flags().BoolVar(&loginDevice, "device", false, "Force RFC 8628 Device Code login.")
	loginCmd.Flags().BoolVar(&loginTokenStdin, "token-stdin", false, "Read a static API key / Bearer token from stdin.")

	// auth logout
	logoutCmd := &cobra.Command{
		Use:   "logout",
		Short: "Clear stored local credentials for the active profile.",
		Args:  cobra.NoArgs,
		RunE: func(_ *cobra.Command, _ []string) error {
			ctx := rt.Ctx
			removed, err := credentials.DeleteCredentials(ctx.ProfileName, ctx.ConfigDir)
			if err != nil {
				return err
			}
			envActive := strings.TrimSpace(os.Getenv("FUCKUESTC_TOKEN")) != ""
			if envActive && !ctx.Quiet {
				fmt.Fprintln(ctx.errWriter(), "Note: FUCKUESTC_TOKEN is still set in your shell environment and overrides stored credentials.")
			}
			ctx.Emit(
				map[string]any{
					"ok":                true,
					"profile":           ctx.ProfileName,
					"logged_out":        removed,
					"env_token_present": envActive,
				},
				output.EmitOptions{Title: "Logout"},
			)
			return nil
		},
	}

	// auth status
	statusCmd := &cobra.Command{
		Use:   "status",
		Short: "Show current profile credential status (redacted; never exposes full tokens).",
		Args:  cobra.NoArgs,
		RunE: func(_ *cobra.Command, _ []string) error {
			ctx := rt.Ctx
			resolved, err := credentials.ResolveActiveToken(ctx.ProfileName, "", ctx.CLIToken, ctx.ConfigDir)
			if err != nil {
				return err
			}
			credPath, err := credentials.GetCredentialsPath(ctx.ProfileName, ctx.ConfigDir)
			if err != nil {
				return err
			}
			authenticated := resolved.Token != ""
			expired := false
			var authKind any
			var scope any
			hasRefresh := false
			var expiresAt any

			if resolved.Source == "file" && resolved.Stored != nil {
				expired = resolved.Stored.IsExpired(0)
				authKind = resolved.Stored.AuthKind
				if resolved.Stored.Scope != nil {
					scope = *resolved.Stored.Scope
				}
				hasRefresh = resolved.Stored.RefreshTokenStr() != ""
				if resolved.Stored.ExpiresAt != nil {
					expiresAt = *resolved.Stored.ExpiresAt
				}
			} else if authenticated {
				authKind = credentials.InferAuthKind(resolved.Token, false)
			}

			ctx.Emit(
				map[string]any{
					"profile":           ctx.ProfileName,
					"authenticated":     authenticated,
					"source":            resolved.Source,
					"auth_kind":         authKind,
					"token_prefix":      credentials.MaskTokenPreview(resolved.Token),
					"scope":             scope,
					"has_refresh_token": hasRefresh,
					"expires_at":        expiresAt,
					"expired":           expired,
					"account_url":       ctx.Profile.AccountURL,
					"wiki_url":          ctx.Profile.WikiURL,
					"bbs_url":           ctx.Profile.BBSURL,
					"credentials_path":  credPath,
				},
				output.EmitOptions{Title: fmt.Sprintf("Auth Status (%s)", ctx.ProfileName)},
			)
			return nil
		},
	}

	// auth whoami
	whoamiCmd := &cobra.Command{
		Use:   "whoami",
		Short: "Query GET /oauth/userinfo on account.fuckuestc.com for the active token.",
		Args:  cobra.NoArgs,
		RunE: func(_ *cobra.Command, _ []string) error {
			ctx := rt.Ctx
			resolved, err := credentials.ResolveActiveToken(ctx.ProfileName, "", ctx.CLIToken, ctx.ConfigDir)
			if err != nil {
				return err
			}
			if resolved.Token == "" {
				return clierr.WithHint("Not authenticated.", clierr.Auth, "Run 'fu auth login' or set FUCKUESTC_TOKEN.")
			}
			data, err := ctx.RequestJSON("account", "GET", "/oauth/userinfo", httpclient.RequestOptions{RequireAuth: true})
			if err != nil {
				return err
			}
			ctx.Emit(data, output.EmitOptions{Title: "Current Identity", PlainField: "username"})
			return nil
		},
	}

	// auth key subgroup
	keyCmd := &cobra.Command{
		Use:   "key",
		Short: "List, create, or revoke named fuk_ API keys.",
	}

	keyListCmd := &cobra.Command{
		Use:   "list",
		Short: "List personal API keys (GET /api/account/keys).",
		Args:  cobra.NoArgs,
		RunE: func(_ *cobra.Command, _ []string) error {
			ctx := rt.Ctx
			data, err := ctx.RequestJSON("account", "GET", "/api/account/keys", httpclient.RequestOptions{RequireAuth: true})
			if err != nil {
				return err
			}
			ctx.Emit(data, output.EmitOptions{
				Columns: []output.Column{
					{Key: "id", Label: "ID"},
					{Key: "name", Label: "Name"},
					{Key: "prefix", Label: "Prefix"},
					{Key: "token_kind", Label: "Kind"},
					{Key: "scopes", Label: "Scopes"},
					{Key: "expires_at", Label: "Expires"},
					{Key: "last_used_at", Label: "Last Used"},
				},
				Title:      "API Keys",
				PlainField: "prefix",
			})
			return nil
		},
	}

	var keyName, keyScope, keyExpires string
	keyCreateCmd := &cobra.Command{
		Use:   "create [name]",
		Short: "Create a named fuk_ API key (POST /api/account/keys).",
		Args:  cobra.MaximumNArgs(1),
		RunE: func(_ *cobra.Command, args []string) error {
			ctx := rt.Ctx
			nameArg := ""
			if len(args) > 0 {
				nameArg = args[0]
			}
			resolvedName := strings.TrimSpace(keyName)
			if resolvedName == "" {
				resolvedName = strings.TrimSpace(nameArg)
			}
			if resolvedName == "" {
				return clierr.WithHint(
					"API key name is required.",
					clierr.Usage,
					`Pass --name <name> (e.g. `+"`fu auth key create --name ci --scope \"read write\"`"+`).`,
				)
			}
			scopesList, err := normalizeScopeList(keyScope)
			if err != nil {
				return err
			}
			expiresDays, err := parseExpiresDays(keyExpires)
			if err != nil {
				return err
			}
			var expVal any
			if expiresDays != nil {
				expVal = *expiresDays
			}
			body := map[string]any{
				"name":            resolvedName,
				"scopes":          scopesList,
				"expires_in_days": expVal,
			}
			if ctx.DryRun {
				ctx.Emit(map[string]any{"dry_run": true, "endpoint": "POST /api/account/keys", "body": body}, output.EmitOptions{})
				return nil
			}
			data, err := ctx.RequestJSON("account", "POST", "/api/account/keys", httpclient.RequestOptions{
				JSONBody:    body,
				RequireAuth: true,
			})
			if err != nil {
				return err
			}
			ctx.Emit(data, output.EmitOptions{Title: "Created API Key (save secret now — shown once)", PlainField: "key"})
			return nil
		},
	}
	keyCreateCmd.Flags().StringVarP(&keyName, "name", "n", "", "Descriptive name for the new fuk_ API key.")
	keyCreateCmd.Flags().StringVarP(&keyScope, "scope", "s", "read write", "Scopes for the API key (subset of read, write, admin).")
	keyCreateCmd.Flags().StringVarP(&keyExpires, "expires", "e", "", "Expiration window such as '90d', '30', or 'never'.")

	keyRevokeCmd := &cobra.Command{
		Use:   "revoke <key_id>",
		Short: "Revoke a personal API key by ID (POST /api/account/keys/revoke).",
		Args:  cobra.ExactArgs(1),
		RunE: func(_ *cobra.Command, args []string) error {
			ctx := rt.Ctx
			keyID, err := strconv.Atoi(args[0])
			if err != nil {
				return clierr.New(fmt.Sprintf("Invalid key ID '%s': expected integer.", args[0]), clierr.Usage)
			}
			body := map[string]any{"id": keyID}
			if ctx.DryRun {
				ctx.Emit(map[string]any{"dry_run": true, "endpoint": "POST /api/account/keys/revoke", "body": body}, output.EmitOptions{})
				return nil
			}
			data, err := ctx.RequestJSON("account", "POST", "/api/account/keys/revoke", httpclient.RequestOptions{
				JSONBody:    body,
				RequireAuth: true,
			})
			if err != nil {
				return err
			}
			ctx.Emit(data, output.EmitOptions{Title: "API Key Revoked", PlainField: "revoked_id"})
			return nil
		},
	}

	keyCmd.AddCommand(keyListCmd, keyCreateCmd, keyRevokeCmd)
	authCmd.AddCommand(loginCmd, logoutCmd, statusCmd, whoamiCmd, keyCmd)
	return authCmd
}
