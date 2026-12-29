package cli

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"mime"
	"net/url"
	"os"
	"path/filepath"
	"strings"

	"github.com/spf13/cobra"

	"github.com/letsfuckuestc/fuckuestc-cli/go/internal/credentials"
	clierr "github.com/letsfuckuestc/fuckuestc-cli/go/internal/errors"
	"github.com/letsfuckuestc/fuckuestc-cli/go/internal/httpclient"
	"github.com/letsfuckuestc/fuckuestc-cli/go/internal/output"
)

var validHTTPMethods = map[string]bool{
	"GET": true, "POST": true, "PUT": true, "PATCH": true, "DELETE": true, "HEAD": true, "OPTIONS": true,
}

func guessMimeType(path string) string {
	ext := strings.ToLower(filepath.Ext(path))
	switch ext {
	case ".md", ".markdown", ".mdown":
		return "text/markdown"
	case ".json":
		return "application/json"
	case ".csv":
		return "text/csv"
	case ".webp":
		return "image/webp"
	case ".png":
		return "image/png"
	case ".jpg", ".jpeg":
		return "image/jpeg"
	case ".gif":
		return "image/gif"
	case ".pdf":
		return "application/pdf"
	}
	if ct := mime.TypeByExtension(ext); ct != "" {
		return ct
	}
	return "application/octet-stream"
}

func expandUserPath(p string) string {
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

func newRawAPICmd(rt *AppRuntime) *cobra.Command {
	var queries []string
	var dataSpec string
	var fields []string
	var headers []string
	var tokenEnv string
	var noAuth bool
	var followRedirects bool
	var outPath string

	cmd := &cobra.Command{
		Use:   "api <account|wiki|bbs> <METHOD> <PATH>",
		Short: "Send an authenticated raw HTTP request to account, wiki, or bbs.",
		Args:  cobra.ExactArgs(3),
		RunE: func(cmd *cobra.Command, args []string) error {
			ctx := rt.Ctx
			svc := strings.ToLower(strings.TrimSpace(args[0]))
			if svc != "account" && svc != "wiki" && svc != "bbs" {
				return clierr.New(fmt.Sprintf("Unknown service '%s'. Expected one of: account, wiki, bbs.", args[0]), clierr.Usage)
			}
			upperMethod := strings.ToUpper(strings.TrimSpace(args[1]))
			if !validHTTPMethods[upperMethod] {
				return clierr.New(
					fmt.Sprintf("Unsupported HTTP method '%s'. Expected one of: DELETE, GET, HEAD, OPTIONS, PATCH, POST, PUT.", args[1]),
					clierr.Usage,
				)
			}
			reqPath := args[2]

			hasData := cmd.Flags().Changed("data")
			if hasData && len(fields) > 0 {
				return clierr.New("Cannot combine -d/--data with -F/--field.", clierr.Usage)
			}

			var params url.Values
			if len(queries) > 0 {
				params = url.Values{}
				for _, item := range queries {
					k, v, ok := strings.Cut(item, "=")
					if !ok {
						return clierr.New(fmt.Sprintf("Invalid query parameter '%s': expected key=value.", item), clierr.Usage)
					}
					k = strings.TrimSpace(k)
					if k == "" {
						return clierr.New(fmt.Sprintf("Invalid query parameter '%s': empty key.", item), clierr.Usage)
					}
					params.Add(k, v)
				}
			}

			hdrMap := map[string]string{}
			for _, item := range headers {
				k, v, ok := strings.Cut(item, ":")
				if !ok {
					return clierr.New(fmt.Sprintf("Invalid header '%s': expected 'Header: Value'.", item), clierr.Usage)
				}
				k = strings.TrimSpace(k)
				if k == "" {
					return clierr.New(fmt.Sprintf("Invalid header '%s': empty header name.", item), clierr.Usage)
				}
				hdrMap[k] = strings.TrimSpace(v)
			}

			var tokenOverride string
			if cmd.Flags().Changed("token-env") {
				envName := strings.TrimSpace(tokenEnv)
				if envName == "" {
					return clierr.New("--token-env requires a non-empty variable name.", clierr.Usage)
				}
				envVal := strings.TrimSpace(os.Getenv(envName))
				if envVal == "" {
					return clierr.WithHint(
						fmt.Sprintf("Environment variable '%s' is unset or empty.", envName),
						clierr.Auth,
						fmt.Sprintf("Export %s=<token> before running with --token-env %s.", envName, envName),
					)
				}
				tokenOverride = envVal
			}

			var jsonBody any
			var rawData []byte
			var mpFields []httpclient.MultipartField

			if hasData {
				var loaded string
				if dataSpec == "@-" {
					b, err := io.ReadAll(ctx.inReader())
					if err != nil {
						return clierr.New(fmt.Sprintf("Failed to read stdin: %v", err), clierr.Error)
					}
					loaded = string(b)
				} else if strings.HasPrefix(dataSpec, "@") {
					fp := expandUserPath(dataSpec[1:])
					info, err := os.Stat(fp)
					if err != nil || info.IsDir() {
						return clierr.New(fmt.Sprintf("Request body file not found: '%s'.", fp), clierr.Usage)
					}
					b, err := os.ReadFile(fp)
					if err != nil {
						return clierr.New(fmt.Sprintf("Failed to read '%s': %v", fp, err), clierr.Error)
					}
					loaded = string(b)
				} else {
					loaded = dataSpec
				}

				explicitCT := ""
				for k, v := range hdrMap {
					if strings.EqualFold(k, "content-type") {
						explicitCT = v
						break
					}
				}
				if explicitCT == "" || strings.Contains(strings.ToLower(explicitCT), "json") {
					dec := json.NewDecoder(strings.NewReader(loaded))
					dec.UseNumber()
					var parsed any
					if err := dec.Decode(&parsed); err == nil {
						jsonBody = parsed
					} else {
						if explicitCT != "" && strings.Contains(strings.ToLower(explicitCT), "json") {
							return clierr.New(fmt.Sprintf("Invalid JSON payload in -d/--data: %v", err), clierr.Usage)
						}
						rawData = []byte(loaded)
					}
				} else {
					rawData = []byte(loaded)
				}
			}

			if len(fields) > 0 {
				for _, entry := range fields {
					fk, fv, ok := strings.Cut(entry, "=")
					if !ok {
						return clierr.New(fmt.Sprintf("Invalid form field '%s': expected k=@file or k=value.", entry), clierr.Usage)
					}
					fk = strings.TrimSpace(fk)
					if fk == "" {
						return clierr.New(fmt.Sprintf("Invalid form field '%s': empty field name.", entry), clierr.Usage)
					}
					if strings.HasPrefix(fv, "@") {
						fp := expandUserPath(fv[1:])
						info, err := os.Stat(fp)
						if err != nil || info.IsDir() {
							return clierr.New(fmt.Sprintf("Multipart upload file not found: '%s'.", fp), clierr.Usage)
						}
						fb, err := os.ReadFile(fp)
						if err != nil {
							return clierr.New(fmt.Sprintf("Failed to read '%s': %v", fp, err), clierr.Error)
						}
						mpFields = append(mpFields, httpclient.MultipartField{
							FieldName:   fk,
							FileName:    filepath.Base(fp),
							ContentType: guessMimeType(fp),
							Content:     fb,
						})
					} else {
						mpFields = append(mpFields, httpclient.MultipartField{
							FieldName: fk,
							Content:   []byte(fv),
						})
					}
				}
			}

			if ctx.DryRun {
				baseURL, _ := ctx.Profile.ServiceURL(svc)
				fullPath := reqPath
				if !strings.HasPrefix(fullPath, "/") {
					fullPath = "/" + fullPath
				}
				mpNames := make([]string, 0, len(mpFields))
				for _, mf := range mpFields {
					mpNames = append(mpNames, mf.FieldName)
				}
				var tokEnvVal any
				if tokenEnv != "" {
					tokEnvVal = tokenEnv
				}
				var paramOut any
				if len(params) > 0 {
					pm := map[string]any{}
					for k, vals := range params {
						if len(vals) == 1 {
							pm[k] = vals[0]
						} else {
							pm[k] = vals
						}
					}
					paramOut = pm
				}
				ctx.Emit(map[string]any{
					"dry_run":          true,
					"service":          svc,
					"method":           upperMethod,
					"url":              baseURL + fullPath,
					"params":           paramOut,
					"headers":          credentials.RedactHeaders(hdrMap),
					"has_json_body":    jsonBody != nil,
					"has_raw_data":     rawData != nil,
					"multipart_fields": mpNames,
					"token_env":        tokEnvVal,
				}, output.EmitOptions{})
				return nil
			}

			resp, err := ctx.Request(svc, upperMethod, reqPath, httpclient.RequestOptions{
				Params:          params,
				JSONBody:        jsonBody,
				RawBody:         rawData,
				MultipartFields: mpFields,
				Headers:         hdrMap,
				RequireAuth:     !noAuth,
				TokenOverride:   tokenOverride,
				FollowRedirects: followRedirects,
			})
			if err != nil {
				return err
			}

			if cmd.Flags().Changed("output") && outPath != "" {
				dest := expandUserPath(outPath)
				if err := os.MkdirAll(filepath.Dir(dest), 0o755); err != nil {
					return clierr.New(fmt.Sprintf("Failed to write output file '%s': %v", dest, err), clierr.Error)
				}
				if err := os.WriteFile(dest, resp.Body, 0o644); err != nil {
					return clierr.New(fmt.Sprintf("Failed to write output file '%s': %v", dest, err), clierr.Error)
				}
				ctx.Emit(
					map[string]any{
						"ok":          true,
						"status_code": resp.StatusCode,
						"bytes":       len(resp.Body),
						"output":      dest,
					},
					output.EmitOptions{PlainField: "output"},
				)
				return nil
			}

			if len(resp.Body) == 0 {
				if ctx.IsJSON {
					ctx.Emit(map[string]any{"ok": true, "status_code": resp.StatusCode}, output.EmitOptions{})
				}
				return nil
			}

			dec := json.NewDecoder(bytes.NewReader(resp.Body))
			dec.UseNumber()
			var parsed any
			if err := dec.Decode(&parsed); err == nil {
				ctx.Emit(parsed, output.EmitOptions{})
				return nil
			}

			text := string(resp.Body)
			if !strings.HasSuffix(text, "\n") {
				text += "\n"
			}
			_, _ = io.WriteString(ctx.outWriter(), text)
			return nil
		},
	}

	cmd.Flags().StringArrayVarP(&queries, "query", "q", nil, "Query parameter k=v (repeatable).")
	cmd.Flags().StringVarP(&dataSpec, "data", "d", "", "Request body as JSON/text, @file, or @- for stdin.")
	cmd.Flags().StringArrayVarP(&fields, "field", "F", nil, "Multipart form field k=@file or k=value (repeatable).")
	cmd.Flags().StringArrayVarP(&headers, "header", "H", nil, "Custom HTTP header 'K: V' (repeatable).")
	cmd.Flags().StringVar(&tokenEnv, "token-env", "", "Read Bearer token from this environment variable.")
	cmd.Flags().BoolVar(&noAuth, "no-auth", false, "Do not attach stored Bearer credentials.")
	cmd.Flags().BoolVarP(&followRedirects, "follow-redirects", "L", false, "Follow HTTP 3xx redirects.")
	cmd.Flags().StringVarP(&outPath, "output", "o", "", "Write raw response bytes directly to a file.")
	return cmd
}
