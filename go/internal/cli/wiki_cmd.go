package cli

import (
	"bytes"
	"encoding/json"
	"fmt"
	"net/url"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"

	"github.com/spf13/cobra"

	clierr "github.com/letsfuckuestc/fuckuestc-cli/go/internal/errors"
	"github.com/letsfuckuestc/fuckuestc-cli/go/internal/httpclient"
	"github.com/letsfuckuestc/fuckuestc-cli/go/internal/output"
)

const wikiMaxMultipartBatch = 20

var (
	allowedArtifactInputKeys = map[string]bool{
		"format": true, "feedIds": true, "short": true, "title": true, "slug": true,
		"summary": true, "content": true, "kind": true, "category": true, "tags": true,
		"aliases": true, "author": true, "sourceUrl": true, "sourceTitle": true,
		"sourceThreadId": true, "externalId": true, "coverUrl": true, "coverMediaId": true,
		"coverAlt": true, "coverCredit": true, "eventDate": true, "status": true, "attachmentIds": true,
	}
	validWikiFormats        = map[string]bool{"long": true, "short": true}
	validWikiStatuses       = map[string]bool{"draft": true, "published": true, "archived": true}
	validWikiKinds          = map[string]bool{"article": true, "guide": true, "person": true, "event": true, "glossary": true}
	validWikiMediaUsages    = map[string]bool{"all": true, "used": true, "unused": true}
	validWikiImportPolicies = map[string]bool{"skip": true, "update": true, "error": true}
	validWikiImportStatuses = map[string]bool{"draft": true, "published": true}

	artifactSummaryColumns = []output.Column{
		{Key: "id", Label: "ID"},
		{Key: "slug", Label: "Slug"},
		{Key: "title", Label: "Title"},
		{Key: "format", Label: "Format"},
		{Key: "category", Label: "Category"},
		{Key: "status", Label: "Status"},
		{Key: "version", Label: "Ver"},
		{Key: "updatedAt", Label: "Updated"},
	}
)

func validateWikiEnum(raw string, allowed map[string]bool, flagName string) (string, error) {
	if raw == "" {
		return "", nil
	}
	norm := strings.ToLower(strings.TrimSpace(raw))
	if !allowed[norm] {
		keys := make([]string, 0, len(allowed))
		for k := range allowed {
			keys = append(keys, k)
		}
		sort.Strings(keys)
		return "", clierr.New(
			fmt.Sprintf("Invalid %s '%s'. Must be one of: %s.", flagName, raw, strings.Join(keys, ", ")),
			clierr.Usage,
		)
	}
	return norm, nil
}

func collectWikiTags(repeatable []string, hasRepeatable bool, csvVal string, hasCSV bool) ([]string, bool) {
	if !hasRepeatable && !hasCSV {
		return nil, false
	}
	seen := map[string]bool{}
	out := make([]string, 0)
	if hasRepeatable {
		for _, item := range repeatable {
			for _, sub := range strings.Split(item, ",") {
				if clean := strings.TrimSpace(sub); clean != "" && !seen[clean] {
					seen[clean] = true
					out = append(out, clean)
				}
			}
		}
	}
	if hasCSV {
		for _, sub := range strings.Split(csvVal, ",") {
			if clean := strings.TrimSpace(sub); clean != "" && !seen[clean] {
				seen[clean] = true
				out = append(out, clean)
			}
		}
	}
	return out, true
}

func readJSONFile(path, label string) (any, error) {
	fp := expandUserPath(path)
	info, err := os.Stat(fp)
	if err != nil || info.IsDir() {
		return nil, clierr.New(fmt.Sprintf("%s not found: %s", label, path), clierr.Usage)
	}
	b, err := os.ReadFile(fp)
	if err != nil {
		return nil, clierr.New(fmt.Sprintf("Invalid JSON in %s: %v", path, err), clierr.Usage)
	}
	dec := json.NewDecoder(bytes.NewReader(b))
	dec.UseNumber()
	var parsed any
	if err := dec.Decode(&parsed); err != nil {
		return nil, clierr.New(fmt.Sprintf("Invalid JSON in %s: %v", path, err), clierr.Usage)
	}
	return parsed, nil
}

func readTextFile(path, label string) (string, error) {
	fp := expandUserPath(path)
	info, err := os.Stat(fp)
	if err != nil || info.IsDir() {
		return "", clierr.New(fmt.Sprintf("%s not found: %s", label, path), clierr.Usage)
	}
	b, err := os.ReadFile(fp)
	if err != nil {
		return "", clierr.New(fmt.Sprintf("Unable to read UTF-8 text from %s: %v", path, err), clierr.Usage)
	}
	return string(b), nil
}

func toArtifactInput(raw map[string]any) map[string]any {
	out := map[string]any{}
	for k, v := range raw {
		if allowedArtifactInputKeys[k] {
			out[k] = v
		}
	}
	return out
}

func parseMarkdownDraft(path string) (string, string, error) {
	text, err := readTextFile(path, "Markdown file")
	if err != nil {
		return "", "", err
	}
	title := ""
	for _, line := range strings.Split(text, "\n") {
		s := strings.TrimSpace(line)
		if strings.HasPrefix(s, "# ") {
			title = strings.TrimSpace(s[2:])
			break
		}
	}
	return title, strings.TrimSpace(text), nil
}

func renderArtifactMarkdown(art map[string]any) string {
	title := strAny(art["title"])
	if title == "" {
		title = strAny(art["id"])
	}
	if title == "" {
		title = "Artifact"
	}
	lines := []string{"# " + title, ""}
	var meta []string
	if s := strAny(art["slug"]); s != "" {
		meta = append(meta, fmt.Sprintf("slug: `%s`", s))
	}
	if s := strAny(art["status"]); s != "" {
		meta = append(meta, "status: "+s)
	}
	if s := strAny(art["category"]); s != "" {
		meta = append(meta, "category: "+s)
	}
	if v, ok := intVal(art["version"]); ok {
		meta = append(meta, fmt.Sprintf("v%d", v))
	}
	if len(meta) > 0 {
		lines = append(lines, strings.Join(meta, " · "), "")
	}
	if s := strAny(art["summary"]); s != "" {
		lines = append(lines, "> "+s, "")
	}
	if strAny(art["format"]) == "short" {
		if shortObj, ok := art["short"].(map[string]any); ok {
			if t := strAny(shortObj["text"]); t != "" {
				lines = append(lines, t, "")
			}
			if c := strAny(shortObj["context"]); c != "" {
				lines = append(lines, "_"+c+"_", "")
			}
		}
	} else if c := strAny(art["content"]); c != "" {
		lines = append(lines, c, "")
	}
	return strings.TrimRight(strings.Join(lines, "\n"), "\n") + "\n"
}

func resolveOptimisticVersion(ctx *CliContext, artifactID string, version int, hasVersion bool, autoVersion bool) (string, int, map[string]any, error) {
	if hasVersion && autoVersion {
		return "", 0, nil, clierr.New("Pass either --version <N> or --auto-version, not both.", clierr.Usage)
	}
	if !hasVersion && !autoVersion {
		return "", 0, nil, clierr.New("Optimistic lock version required: pass --version <N> or --auto-version.", clierr.Usage)
	}
	if autoVersion {
		raw, err := ctx.RequestJSON("wiki", "GET", "/api/admin/artifacts/"+artifactID, httpclient.RequestOptions{RequireAuth: true})
		if err != nil {
			return "", 0, nil, err
		}
		existing, ok := raw.(map[string]any)
		if !ok {
			return "", 0, nil, clierr.New("Admin artifact response missing 'version'.", clierr.Error)
		}
		ver, ok := intVal(existing["version"])
		if !ok {
			return "", 0, nil, clierr.New("Admin artifact response missing 'version'.", clierr.Error)
		}
		targetID := strAny(existing["id"])
		if targetID == "" {
			targetID = artifactID
		}
		return targetID, ver, existing, nil
	}
	if version < 1 {
		return "", 0, nil, clierr.New("--version must be >= 1.", clierr.Usage)
	}
	return artifactID, version, nil, nil
}

func newWikiCmd(rt *AppRuntime) *cobra.Command {
	wikiCmd := &cobra.Command{
		Use:   "wiki",
		Short: "Read, curate, upload media, and manage artifacts/imports on fuckuestc.com.",
	}

	// wiki health
	healthCmd := &cobra.Command{
		Use:   "health",
		Short: "Check Wiki backend health via GET /api/health.",
		Args:  cobra.NoArgs,
		RunE: func(_ *cobra.Command, _ []string) error {
			ctx := rt.Ctx
			data, err := ctx.RequestJSON("wiki", "GET", "/api/health", httpclient.RequestOptions{RequireAuth: false})
			if err != nil {
				return err
			}
			ctx.Emit(data, output.EmitOptions{Title: "Wiki Health", PlainField: "status"})
			return nil
		},
	}

	// wiki config
	var runtimeJS bool
	configCmd := &cobra.Command{
		Use:   "config",
		Short: "Fetch public Wiki site configuration via GET /api/config.",
		Args:  cobra.NoArgs,
		RunE: func(_ *cobra.Command, _ []string) error {
			ctx := rt.Ctx
			if runtimeJS {
				resp, err := ctx.Request("wiki", "GET", "/runtime-config.js", httpclient.RequestOptions{RequireAuth: false})
				if err != nil {
					return err
				}
				if ctx.EffectiveFormat == "json" || (ctx.IsJSON && ctx.EffectiveFormat != "jsonl") {
					ctx.Emit(map[string]any{"runtimeJs": string(resp.Body)}, output.EmitOptions{})
				} else {
					ctx.Emit(string(resp.Body), output.EmitOptions{})
				}
				return nil
			}
			data, err := ctx.RequestJSON("wiki", "GET", "/api/config", httpclient.RequestOptions{RequireAuth: false})
			if err != nil {
				return err
			}
			ctx.Emit(data, output.EmitOptions{Title: "Wiki Config", PlainField: "siteName"})
			return nil
		},
	}
	configCmd.Flags().BoolVar(&runtimeJS, "runtime-js", false, "Fetch /runtime-config.js bootstrap script.")

	// wiki taxonomy (owns local --format)
	var taxFeed, taxFormat string
	taxonomyCmd := &cobra.Command{
		Use:   "taxonomy",
		Short: "Fetch published categories and tags via GET /api/taxonomy.",
		Args:  cobra.NoArgs,
		RunE: func(_ *cobra.Command, _ []string) error {
			ctx := rt.Ctx
			normFmt, err := validateWikiEnum(taxFormat, validWikiFormats, "--format")
			if err != nil {
				return err
			}
			params := url.Values{}
			if strings.TrimSpace(taxFeed) != "" {
				params.Set("feed", strings.TrimSpace(taxFeed))
			}
			if normFmt != "" {
				params.Set("format", normFmt)
			}
			data, err := ctx.RequestJSON("wiki", "GET", "/api/taxonomy", httpclient.RequestOptions{
				Params:      params,
				RequireAuth: true,
			})
			if err != nil {
				return err
			}
			ctx.Emit(data, output.EmitOptions{Title: "Wiki Taxonomy"})
			return nil
		},
	}
	taxonomyCmd.Flags().StringVar(&taxFeed, "feed", "", "Filter taxonomy by feed ID.")
	taxonomyCmd.Flags().StringVar(&taxFormat, "format", "", "Filter by content format: long or short.")

	// wiki export
	var exportOut string
	exportCmd := &cobra.Command{
		Use:   "export",
		Short: "Export all Wiki artifacts via GET /api/admin/export.",
		Args:  cobra.NoArgs,
		RunE: func(_ *cobra.Command, _ []string) error {
			ctx := rt.Ctx
			resp, err := ctx.Request("wiki", "GET", "/api/admin/export", httpclient.RequestOptions{RequireAuth: true})
			if err != nil {
				return err
			}
			dest := expandUserPath(exportOut)
			if err := os.MkdirAll(filepath.Dir(dest), 0o755); err != nil {
				return clierr.New(fmt.Sprintf("Failed to create parent directory: %v", err), clierr.Error)
			}
			if err := os.WriteFile(dest, resp.Body, 0o644); err != nil {
				return clierr.New(fmt.Sprintf("Failed to write export file: %v", err), clierr.Error)
			}
			payload := map[string]any{"ok": true, "path": dest, "bytes": len(resp.Body)}
			if parsed, err := resp.JSON(); err == nil {
				if m, ok := parsed.(map[string]any); ok {
					if arts, ok := m["artifacts"].([]any); ok {
						payload["count"] = len(arts)
					}
				}
			}
			ctx.Emit(payload, output.EmitOptions{Title: "Wiki Export Saved", PlainField: "path"})
			return nil
		},
	}
	exportCmd.Flags().StringVarP(&exportOut, "output", "o", "", "Destination backup JSON path.")
	_ = exportCmd.MarkFlagRequired("output")

	// wiki stats
	statsCmd := &cobra.Command{
		Use:   "stats",
		Short: "Fetch Wiki dashboard statistics via GET /api/admin/stats.",
		Args:  cobra.NoArgs,
		RunE: func(_ *cobra.Command, _ []string) error {
			ctx := rt.Ctx
			data, err := ctx.RequestJSON("wiki", "GET", "/api/admin/stats", httpclient.RequestOptions{RequireAuth: true})
			if err != nil {
				return err
			}
			ctx.Emit(data, output.EmitOptions{Title: "Wiki Stats"})
			return nil
		},
	}

	// wiki settings
	settingsCmd := &cobra.Command{
		Use:   "settings",
		Short: "Fetch Wiki admin runtime settings and limits via GET /api/admin/settings.",
		Args:  cobra.NoArgs,
		RunE: func(_ *cobra.Command, _ []string) error {
			ctx := rt.Ctx
			data, err := ctx.RequestJSON("wiki", "GET", "/api/admin/settings", httpclient.RequestOptions{RequireAuth: true})
			if err != nil {
				return err
			}
			ctx.Emit(data, output.EmitOptions{Title: "Wiki Admin Settings"})
			return nil
		},
	}

	// wiki audit
	var auditLimit int
	auditCmd := &cobra.Command{
		Use:   "audit",
		Short: "Fetch Wiki admin audit log via GET /api/admin/audit.",
		Args:  cobra.NoArgs,
		RunE: func(cmd *cobra.Command, _ []string) error {
			ctx := rt.Ctx
			hasLim := cmd.Flags().Changed("limit")
			if hasLim && (auditLimit < 1 || auditLimit > 100) {
				return clierr.New("--limit must be between 1 and 100.", clierr.Usage)
			}
			data, err := ctx.RequestJSON("wiki", "GET", "/api/admin/audit", httpclient.RequestOptions{RequireAuth: true})
			if err != nil {
				return err
			}
			rows := mapRowsFromKey(data)
			var outData any = data
			if hasLim && len(rows) > auditLimit {
				rows = rows[:auditLimit]
				outData = rows
			}
			ctx.EmitCollection(outData, rows, output.EmitOptions{
				Columns: []output.Column{
					{Key: "createdAt", Label: "Created At"},
					{Key: "actor", Label: "Actor"},
					{Key: "action", Label: "Action"},
					{Key: "targetId", Label: "Target ID"},
					{Key: "detail", Label: "Detail"},
				},
				Title:      "Wiki Audit Log",
				PlainField: "targetId",
			})
			return nil
		},
	}
	auditCmd.Flags().IntVar(&auditLimit, "limit", 0, "Limit audit log rows displayed.")

	wikiCmd.AddCommand(
		healthCmd,
		configCmd,
		taxonomyCmd,
		newWikiArtifactCmd(rt),
		newWikiBookmarkCmd(rt),
		newWikiFeedCmd(rt),
		newWikiCategoryCmd(rt),
		newWikiTagCmd(rt),
		newWikiMediaCmd(rt),
		newWikiImportCmd(rt),
		exportCmd,
		statsCmd,
		settingsCmd,
		auditCmd,
	)
	return wikiCmd
}

func newWikiArtifactCmd(rt *AppRuntime) *cobra.Command {
	artCmd := &cobra.Command{
		Use:   "artifact",
		Short: "Read, create, update, patch, archive, and restore Wiki artifacts.",
	}

	// artifact list (owns local --format, does NOT own -f)
	var lFeed, lFormat, lQ, lCategory, lTag, lIDs, lCursor, lStatus string
	var lLimit, lPage int
	var lAll, lAdmin bool
	listCmd := &cobra.Command{
		Use:   "list",
		Short: "List published artifacts (GET /api/artifacts) or admin artifacts (--admin).",
		Args:  cobra.NoArgs,
		RunE: func(cmd *cobra.Command, _ []string) error {
			ctx := rt.Ctx
			normFmt, err := validateWikiEnum(lFormat, validWikiFormats, "--format")
			if err != nil {
				return err
			}
			hasLimit := cmd.Flags().Changed("limit")
			if hasLimit && (lLimit < 1 || lLimit > 100) {
				return clierr.New("--limit must be between 1 and 100.", clierr.Usage)
			}
			if lPage < 1 {
				return clierr.New("--page must be >= 1.", clierr.Usage)
			}

			if lAdmin {
				resolvedLimit := 20
				if hasLimit {
					resolvedLimit = lLimit
				}
				normStatus := ""
				if cmd.Flags().Changed("status") && strings.TrimSpace(lStatus) != "" {
					low := strings.ToLower(strings.TrimSpace(lStatus))
					if low == "all" {
						normStatus = ""
					} else if validWikiStatuses[low] {
						normStatus = low
					} else {
						return clierr.New(fmt.Sprintf("Invalid --status '%s'. Must be one of: draft, published, archived, all.", lStatus), clierr.Usage)
					}
				}
				adminParams := func(pNum int) url.Values {
					p := url.Values{"page": {strconv.Itoa(pNum)}, "limit": {strconv.Itoa(resolvedLimit)}}
					if strings.TrimSpace(lFeed) != "" {
						p.Set("feed", strings.TrimSpace(lFeed))
					}
					if normFmt != "" {
						p.Set("format", normFmt)
					}
					if strings.TrimSpace(lCategory) != "" {
						p.Set("category", strings.TrimSpace(lCategory))
					}
					if strings.TrimSpace(lTag) != "" {
						p.Set("tag", strings.TrimSpace(lTag))
					}
					if strings.TrimSpace(lQ) != "" {
						p.Set("q", strings.TrimSpace(lQ))
					}
					if normStatus != "" {
						p.Set("status", normStatus)
					}
					return p
				}
				first, err := ctx.RequestJSON("wiki", "GET", "/api/admin/artifacts", httpclient.RequestOptions{
					Params:      adminParams(lPage),
					RequireAuth: true,
				})
				if err != nil {
					return err
				}
				firstMap, isMap := first.(map[string]any)
				if !lAll || !isMap {
					ctx.EmitCollection(first, mapRowsFromKey(first, "items"), output.EmitOptions{
						Columns:    artifactSummaryColumns,
						Title:      "Wiki Admin Artifacts",
						PlainField: "id",
					})
					return nil
				}
				allItems := mapRowsFromKey(firstMap, "items")
				totalPages := 1
				if tp, ok := intVal(firstMap["pages"]); ok {
					totalPages = tp
				}
				lastData := firstMap
				for curPage := lPage + 1; curPage <= totalPages; curPage++ {
					nxt, err := ctx.RequestJSON("wiki", "GET", "/api/admin/artifacts", httpclient.RequestOptions{
						Params:      adminParams(curPage),
						RequireAuth: true,
					})
					if err != nil {
						return err
					}
					nm, ok := nxt.(map[string]any)
					if !ok {
						break
					}
					batch := mapRowsFromKey(nm, "items")
					if len(batch) == 0 {
						break
					}
					allItems = append(allItems, batch...)
					lastData = nm
					if tp, ok := intVal(nm["pages"]); ok {
						totalPages = tp
					}
				}
				merged := shallowCopyMap(lastData)
				merged["items"] = allItems
				if _, ok := lastData["total"]; !ok {
					merged["total"] = len(allItems)
				}
				merged["page"] = lPage
				merged["pages"] = totalPages
				ctx.EmitCollection(merged, allItems, output.EmitOptions{
					Columns:    artifactSummaryColumns,
					Title:      "Wiki Admin Artifacts",
					PlainField: "id",
				})
				return nil
			}

			if cmd.Flags().Changed("status") {
				return clierr.New("--status is only supported with --admin.", clierr.Usage)
			}
			resolvedLimit := 12
			if hasLimit {
				resolvedLimit = lLimit
			}
			pubParams := func(cur string) url.Values {
				p := url.Values{"limit": {strconv.Itoa(resolvedLimit)}}
				if strings.TrimSpace(lFeed) != "" {
					p.Set("feed", strings.TrimSpace(lFeed))
				}
				if normFmt != "" {
					p.Set("format", normFmt)
				}
				if strings.TrimSpace(lQ) != "" {
					p.Set("q", strings.TrimSpace(lQ))
				}
				if strings.TrimSpace(lCategory) != "" {
					p.Set("category", strings.TrimSpace(lCategory))
				}
				if strings.TrimSpace(lTag) != "" {
					p.Set("tag", strings.TrimSpace(lTag))
				}
				if strings.TrimSpace(lIDs) != "" {
					p.Set("ids", strings.TrimSpace(lIDs))
				}
				if cur != "" {
					p.Set("cursor", cur)
				}
				return p
			}
			first, err := ctx.RequestJSON("wiki", "GET", "/api/artifacts", httpclient.RequestOptions{
				Params:      pubParams(lCursor),
				RequireAuth: true,
			})
			if err != nil {
				return err
			}
			firstMap, isMap := first.(map[string]any)
			if !lAll || !isMap {
				ctx.EmitCollection(first, mapRowsFromKey(first, "items"), output.EmitOptions{
					Columns:    artifactSummaryColumns,
					Title:      "Wiki Artifacts",
					PlainField: "id",
				})
				return nil
			}
			allItems := mapRowsFromKey(firstMap, "items")
			seen := map[string]bool{}
			if lCursor != "" {
				seen[lCursor] = true
			}
			lastData := firstMap
			nextCursor := strAny(firstMap["nextCursor"])
			for nextCursor != "" && !seen[nextCursor] {
				seen[nextCursor] = true
				nxt, err := ctx.RequestJSON("wiki", "GET", "/api/artifacts", httpclient.RequestOptions{
					Params:      pubParams(nextCursor),
					RequireAuth: true,
				})
				if err != nil {
					return err
				}
				nm, ok := nxt.(map[string]any)
				if !ok {
					break
				}
				batch := mapRowsFromKey(nm, "items")
				if len(batch) == 0 {
					break
				}
				allItems = append(allItems, batch...)
				lastData = nm
				nextCursor = strAny(nm["nextCursor"])
			}
			merged := shallowCopyMap(lastData)
			merged["items"] = allItems
			if _, ok := lastData["total"]; !ok {
				merged["total"] = len(allItems)
			}
			merged["nextCursor"] = nil
			ctx.EmitCollection(merged, allItems, output.EmitOptions{
				Columns:    artifactSummaryColumns,
				Title:      "Wiki Artifacts",
				PlainField: "id",
			})
			return nil
		},
	}
	listCmd.Flags().StringVar(&lFeed, "feed", "", "Filter by feed ID.")
	listCmd.Flags().StringVar(&lFormat, "format", "", "Filter by content format: long or short.")
	listCmd.Flags().StringVar(&lQ, "q", "", "Full-text search query.")
	listCmd.Flags().StringVar(&lCategory, "category", "", "Filter by category.")
	listCmd.Flags().StringVar(&lTag, "tag", "", "Filter by tag.")
	listCmd.Flags().StringVar(&lIDs, "ids", "", "Comma-separated artifact IDs (public mode).")
	listCmd.Flags().IntVar(&lLimit, "limit", 12, "Page size (default 12 public, 20 admin).")
	listCmd.Flags().StringVar(&lCursor, "cursor", "", "Pagination cursor (public mode).")
	listCmd.Flags().BoolVar(&lAll, "all", false, "Follow pagination until all matching items are fetched.")
	listCmd.Flags().BoolVar(&lAdmin, "admin", false, "Query admin endpoint GET /api/admin/artifacts.")
	listCmd.Flags().StringVar(&lStatus, "status", "", "Admin status filter: draft, published, archived, or all.")
	listCmd.Flags().IntVar(&lPage, "page", 1, "Page number (admin mode).")

	// artifact get (owns local --format)
	var gInclude, gFeed, gFormat string
	var gAdmin bool
	getCmd := &cobra.Command{
		Use:   "get <artifact_id>",
		Short: "Get a single artifact by ID or slug.",
		Args:  cobra.ExactArgs(1),
		RunE: func(_ *cobra.Command, args []string) error {
			ctx := rt.Ctx
			aid := args[0]
			normFmt, err := validateWikiEnum(gFormat, validWikiFormats, "--format")
			if err != nil {
				return err
			}
			var data any
			if gAdmin {
				data, err = ctx.RequestJSON("wiki", "GET", "/api/admin/artifacts/"+aid, httpclient.RequestOptions{RequireAuth: true})
			} else {
				params := url.Values{}
				if strings.TrimSpace(gInclude) != "" {
					params.Set("include", strings.TrimSpace(gInclude))
				}
				if strings.TrimSpace(gFeed) != "" {
					params.Set("feed", strings.TrimSpace(gFeed))
				}
				if normFmt != "" {
					params.Set("format", normFmt)
				}
				data, err = ctx.RequestJSON("wiki", "GET", "/api/artifacts/"+aid, httpclient.RequestOptions{
					Params:      params,
					RequireAuth: true,
				})
			}
			if err != nil {
				return err
			}
			md := ""
			hasMD := false
			if m, ok := data.(map[string]any); ok {
				md = renderArtifactMarkdown(m)
				hasMD = true
			}
			ctx.Emit(data, output.EmitOptions{
				Title:        "Artifact: " + aid,
				PlainField:   "id",
				MarkdownText: md,
				HasMarkdown:  hasMD,
			})
			return nil
		},
	}
	getCmd.Flags().StringVar(&gInclude, "include", "", "Include relations: related,backlinks (public mode).")
	getCmd.Flags().StringVar(&gFeed, "feed", "", "Context feed ID for related items.")
	getCmd.Flags().StringVar(&gFormat, "format", "", "Context format: long or short.")
	getCmd.Flags().BoolVar(&gAdmin, "admin", false, "Fetch via GET /api/admin/artifacts/<id>.")

	// artifact random (owns local --format)
	var rFeed, rFormat, rCategory, rTag string
	randomCmd := &cobra.Command{
		Use:   "random",
		Short: "Fetch a random published artifact via GET /api/artifacts/random.",
		Args:  cobra.NoArgs,
		RunE: func(_ *cobra.Command, _ []string) error {
			ctx := rt.Ctx
			normFmt, err := validateWikiEnum(rFormat, validWikiFormats, "--format")
			if err != nil {
				return err
			}
			params := url.Values{}
			if strings.TrimSpace(rFeed) != "" {
				params.Set("feed", strings.TrimSpace(rFeed))
			}
			if normFmt != "" {
				params.Set("format", normFmt)
			}
			if strings.TrimSpace(rCategory) != "" {
				params.Set("category", strings.TrimSpace(rCategory))
			}
			if strings.TrimSpace(rTag) != "" {
				params.Set("tag", strings.TrimSpace(rTag))
			}
			data, err := ctx.RequestJSON("wiki", "GET", "/api/artifacts/random", httpclient.RequestOptions{
				Params:      params,
				RequireAuth: true,
			})
			if err != nil {
				return err
			}
			md := ""
			hasMD := false
			if m, ok := data.(map[string]any); ok {
				md = renderArtifactMarkdown(m)
				hasMD = true
			}
			ctx.Emit(data, output.EmitOptions{
				Title:        "Random Artifact",
				PlainField:   "id",
				MarkdownText: md,
				HasMarkdown:  hasMD,
			})
			return nil
		},
	}
	randomCmd.Flags().StringVar(&rFeed, "feed", "", "Filter by feed ID.")
	randomCmd.Flags().StringVar(&rFormat, "format", "", "Filter by format: long or short.")
	randomCmd.Flags().StringVar(&rCategory, "category", "", "Filter by category.")
	randomCmd.Flags().StringVar(&rTag, "tag", "", "Filter by tag.")

	// artifact create (owns local -f/--file AND --format)
	artCmd.AddCommand(
		listCmd,
		getCmd,
		randomCmd,
		newWikiArtifactCreateCmd(rt),
		newWikiArtifactUpdateCmd(rt),
		newWikiArtifactPatchCmd(rt),
		newWikiArtifactArchiveCmd(rt),
		newWikiArtifactBatchCmd(rt),
		newWikiArtifactRevisionsCmd(rt),
		newWikiArtifactRevisionCmd(rt),
		newWikiArtifactRestoreCmd(rt),
	)
	return artCmd
}

func newWikiArtifactCreateCmd(rt *AppRuntime) *cobra.Command {
	var file, markdown, title, slug, summary, content, contentFile, shortFile, shortText string
	var contentFormat, feed, kind, category, tags, aliases, author string
	var sourceURL, sourceTitle, sourceThreadID, externalID string
	var coverMediaID, coverURL, coverAlt, coverCredit, eventDate, status, attachmentIDs string
	var tag []string

	cmd := &cobra.Command{
		Use:   "create",
		Short: "Create a new Wiki artifact via POST /api/admin/artifacts.",
		Args:  cobra.NoArgs,
		RunE: func(cmd *cobra.Command, _ []string) error {
			ctx := rt.Ctx
			normFmt, err := validateWikiEnum(contentFormat, validWikiFormats, "--format")
			if err != nil {
				return err
			}
			normKind, err := validateWikiEnum(kind, validWikiKinds, "--kind")
			if err != nil {
				return err
			}
			normStatus, err := validateWikiEnum(status, validWikiStatuses, "--status")
			if err != nil {
				return err
			}
			if coverMediaID != "" && coverURL != "" {
				return clierr.New("Cannot set both --cover-media-id and --cover-url.", clierr.Usage)
			}

			payload := map[string]any{}
			if cmd.Flags().Changed("file") {
				rawSpec, err := readJSONFile(file, "Artifact spec file")
				if err != nil {
					return err
				}
				m, ok := rawSpec.(map[string]any)
				if !ok {
					return clierr.New("Artifact spec JSON must be an object.", clierr.Usage)
				}
				for k, v := range toArtifactInput(m) {
					payload[k] = v
				}
			}
			if cmd.Flags().Changed("markdown") {
				mdTitle, mdBody, err := parseMarkdownDraft(markdown)
				if err != nil {
					return err
				}
				if mdTitle != "" && !cmd.Flags().Changed("title") && strAny(payload["title"]) == "" {
					payload["title"] = mdTitle
				}
				payload["content"] = mdBody
			}
			if cmd.Flags().Changed("content-file") {
				txt, err := readTextFile(contentFile, "Content file")
				if err != nil {
					return err
				}
				payload["content"] = txt
			} else if cmd.Flags().Changed("content") {
				payload["content"] = content
			}
			if cmd.Flags().Changed("short-file") {
				rawShort, err := readJSONFile(shortFile, "Short content JSON file")
				if err != nil {
					return err
				}
				sm, ok := rawShort.(map[string]any)
				if !ok {
					return clierr.New("--short-file must contain a JSON object.", clierr.Usage)
				}
				payload["short"] = sm
			} else if cmd.Flags().Changed("short-text") {
				ex, _ := payload["short"].(map[string]any)
				cp := shallowCopyMap(ex)
				cp["text"] = shortText
				payload["short"] = cp
			}

			if cmd.Flags().Changed("title") {
				payload["title"] = title
			}
			if cmd.Flags().Changed("slug") {
				payload["slug"] = slug
			}
			if cmd.Flags().Changed("summary") {
				payload["summary"] = summary
			}
			if normFmt != "" {
				payload["format"] = normFmt
			}
			if cmd.Flags().Changed("feed") {
				payload["feedIds"] = splitCSV(feed)
			}
			if normKind != "" {
				payload["kind"] = normKind
			}
			if cmd.Flags().Changed("category") {
				payload["category"] = category
			}
			if mergedTags, ok := collectWikiTags(tag, cmd.Flags().Changed("tag"), tags, cmd.Flags().Changed("tags")); ok {
				payload["tags"] = mergedTags
			}
			if cmd.Flags().Changed("aliases") {
				payload["aliases"] = splitCSV(aliases)
			}
			if cmd.Flags().Changed("author") {
				payload["author"] = author
			}
			if cmd.Flags().Changed("source-url") {
				payload["sourceUrl"] = sourceURL
			}
			if cmd.Flags().Changed("source-title") {
				payload["sourceTitle"] = sourceTitle
			}
			if cmd.Flags().Changed("source-thread-id") {
				payload["sourceThreadId"] = sourceThreadID
			}
			if cmd.Flags().Changed("external-id") {
				payload["externalId"] = externalID
			}
			if cmd.Flags().Changed("cover-media-id") {
				payload["coverMediaId"] = coverMediaID
				if coverMediaID != "" {
					payload["coverUrl"] = ""
				}
			}
			if cmd.Flags().Changed("cover-url") {
				payload["coverUrl"] = coverURL
				if coverURL != "" {
					payload["coverMediaId"] = ""
				}
			}
			if cmd.Flags().Changed("cover-alt") {
				payload["coverAlt"] = coverAlt
			}
			if cmd.Flags().Changed("cover-credit") {
				payload["coverCredit"] = coverCredit
			}
			if cmd.Flags().Changed("event-date") {
				payload["eventDate"] = eventDate
			}
			if normStatus != "" {
				payload["status"] = normStatus
			}
			if cmd.Flags().Changed("attachment-ids") {
				payload["attachmentIds"] = splitCSV(attachmentIDs)
			}

			effFmt := strAny(payload["format"])
			if effFmt == "" {
				effFmt = "long"
			}
			if strings.TrimSpace(strAny(payload["title"])) == "" {
				return clierr.New("Artifact title is required (pass --title, --file, or --markdown with # Heading).", clierr.Usage)
			}
			if effFmt == "long" && strings.TrimSpace(strAny(payload["content"])) == "" {
				return clierr.New("Long-format artifact requires body content (pass --content-file, --content, --markdown, or --file).", clierr.Usage)
			}
			if effFmt == "long" {
				payload["short"] = nil
			}
			created, err := ctx.RequestJSON("wiki", "POST", "/api/admin/artifacts", httpclient.RequestOptions{
				JSONBody:    payload,
				RequireAuth: true,
			})
			if err != nil {
				return err
			}
			ctx.Emit(created, output.EmitOptions{Title: "Artifact Created", PlainField: "id"})
			return nil
		},
	}
	cmd.Flags().StringVarP(&file, "file", "f", "", "Path to artifact JSON specification.")
	cmd.Flags().StringVar(&markdown, "markdown", "", "Path to Markdown file.")
	cmd.Flags().StringVar(&title, "title", "", "Artifact title.")
	cmd.Flags().StringVar(&slug, "slug", "", "Custom URL slug.")
	cmd.Flags().StringVar(&summary, "summary", "", "Short summary.")
	cmd.Flags().StringVar(&content, "content", "", "Inline Markdown content (long format).")
	cmd.Flags().StringVar(&contentFile, "content-file", "", "Path to Markdown body file.")
	cmd.Flags().StringVar(&shortFile, "short-file", "", "Path to short card JSON spec.")
	cmd.Flags().StringVar(&shortText, "short-text", "", "Quick quote/note text for short format.")
	cmd.Flags().StringVar(&contentFormat, "format", "", "Artifact format: long or short.")
	cmd.Flags().StringVar(&feed, "feed", "", "Comma-separated feed IDs.")
	cmd.Flags().StringVar(&kind, "kind", "", "Kind: article, guide, person, event, or glossary.")
	cmd.Flags().StringVar(&category, "category", "", "Category name.")
	cmd.Flags().StringArrayVar(&tag, "tag", nil, "Tag (repeatable).")
	cmd.Flags().StringVar(&tags, "tags", "", "Comma-separated tags.")
	cmd.Flags().StringVar(&aliases, "aliases", "", "Comma-separated aliases.")
	cmd.Flags().StringVar(&author, "author", "", "Author attribution.")
	cmd.Flags().StringVar(&sourceURL, "source-url", "", "Original source URL.")
	cmd.Flags().StringVar(&sourceTitle, "source-title", "", "Original source title.")
	cmd.Flags().StringVar(&sourceThreadID, "source-thread-id", "", "BBS source thread ID.")
	cmd.Flags().StringVar(&externalID, "external-id", "", "External deduplication ID.")
	cmd.Flags().StringVar(&coverMediaID, "cover-media-id", "", "Uploaded cover media ID.")
	cmd.Flags().StringVar(&coverURL, "cover-url", "", "External cover image URL.")
	cmd.Flags().StringVar(&coverAlt, "cover-alt", "", "Cover alt text.")
	cmd.Flags().StringVar(&coverCredit, "cover-credit", "", "Cover credit.")
	cmd.Flags().StringVar(&eventDate, "event-date", "", "Event date (YYYY-MM-DD).")
	cmd.Flags().StringVar(&status, "status", "", "Status: draft, published, or archived.")
	cmd.Flags().StringVar(&attachmentIDs, "attachment-ids", "", "Comma-separated attachment media IDs.")
	return cmd
}

func newWikiArtifactUpdateCmd(rt *AppRuntime) *cobra.Command {
	var file string
	var ver int
	var autoVer bool
	cmd := &cobra.Command{
		Use:   "update <artifact_id>",
		Short: "Replace an entire artifact via PUT /api/admin/artifacts/<id>.",
		Args:  cobra.ExactArgs(1),
		RunE: func(cmd *cobra.Command, args []string) error {
			ctx := rt.Ctx
			aid := args[0]
			rawSpec, err := readJSONFile(file, "Artifact spec file")
			if err != nil {
				return err
			}
			specMap, ok := rawSpec.(map[string]any)
			if !ok {
				return clierr.New("Artifact spec JSON must be an object.", clierr.Usage)
			}
			hasVer := cmd.Flags().Changed("version")
			effVer := ver
			if !hasVer && !autoVer {
				if fv, ok := intVal(specMap["version"]); ok {
					effVer = fv
					hasVer = true
				}
			}
			targetID, resolvedVer, _, err := resolveOptimisticVersion(ctx, aid, effVer, hasVer, autoVer)
			if err != nil {
				return err
			}
			payload := toArtifactInput(specMap)
			payload["version"] = resolvedVer
			updated, err := ctx.RequestJSON("wiki", "PUT", "/api/admin/artifacts/"+targetID, httpclient.RequestOptions{
				JSONBody:    payload,
				RequireAuth: true,
			})
			if err != nil {
				return err
			}
			ctx.Emit(updated, output.EmitOptions{Title: fmt.Sprintf("Artifact Updated (%s)", targetID), PlainField: "id"})
			return nil
		},
	}
	cmd.Flags().StringVarP(&file, "file", "f", "", "Full artifact JSON specification.")
	cmd.Flags().IntVar(&ver, "version", 0, "Expected optimistic-lock version.")
	cmd.Flags().BoolVar(&autoVer, "auto-version", false, "Fetch latest version before PUT.")
	_ = cmd.MarkFlagRequired("file")
	return cmd
}

func newWikiArtifactPatchCmd(rt *AppRuntime) *cobra.Command {
	var ver int
	var autoVer bool
	var file, title, slug, summary, content, contentFile, status, contentFormat, feed, category, kind string
	var tags, aliases, author, sourceURL, sourceTitle, sourceThreadID, externalID, eventDate, shortFile string
	var coverMediaID, coverURL, coverAlt, coverCredit, attachmentIDs string
	var tag []string

	cmd := &cobra.Command{
		Use:   "patch <artifact_id>",
		Short: "Patch selected fields via optimistic-lock REST GET -> merge -> PUT.",
		Args:  cobra.ExactArgs(1),
		RunE: func(cmd *cobra.Command, args []string) error {
			ctx := rt.Ctx
			aid := args[0]
			hasVer := cmd.Flags().Changed("version")
			if hasVer && autoVer {
				return clierr.New("Pass either --version <N> or --auto-version, not both.", clierr.Usage)
			}
			if !hasVer && !autoVer {
				return clierr.New("Optimistic lock version required: pass --version <N> or --auto-version.", clierr.Usage)
			}
			if hasVer && ver < 1 {
				return clierr.New("--version must be >= 1.", clierr.Usage)
			}
			if cmd.Flags().Changed("cover-media-id") && cmd.Flags().Changed("cover-url") && coverMediaID != "" && coverURL != "" {
				return clierr.New("Cannot set both --cover-media-id and --cover-url.", clierr.Usage)
			}

			normFmt, err := validateWikiEnum(contentFormat, validWikiFormats, "--format")
			if err != nil {
				return err
			}
			normKind, err := validateWikiEnum(kind, validWikiKinds, "--kind")
			if err != nil {
				return err
			}
			normStatus, err := validateWikiEnum(status, validWikiStatuses, "--status")
			if err != nil {
				return err
			}

			patchFields := map[string]any{}
			if cmd.Flags().Changed("file") {
				rawP, err := readJSONFile(file, "Patch file")
				if err != nil {
					return err
				}
				pm, ok := rawP.(map[string]any)
				if !ok {
					return clierr.New("Patch JSON file must contain an object.", clierr.Usage)
				}
				for k, v := range toArtifactInput(pm) {
					patchFields[k] = v
				}
			}
			if cmd.Flags().Changed("title") {
				patchFields["title"] = title
			}
			if cmd.Flags().Changed("slug") {
				patchFields["slug"] = slug
			}
			if cmd.Flags().Changed("summary") {
				patchFields["summary"] = summary
			}
			if cmd.Flags().Changed("content-file") {
				txt, err := readTextFile(contentFile, "Content file")
				if err != nil {
					return err
				}
				patchFields["content"] = txt
			} else if cmd.Flags().Changed("content") {
				patchFields["content"] = content
			}
			if normStatus != "" {
				patchFields["status"] = normStatus
			}
			if normFmt != "" {
				patchFields["format"] = normFmt
			}
			if cmd.Flags().Changed("feed") {
				patchFields["feedIds"] = splitCSV(feed)
			}
			if cmd.Flags().Changed("category") {
				patchFields["category"] = category
			}
			if normKind != "" {
				patchFields["kind"] = normKind
			}
			if mergedTags, ok := collectWikiTags(tag, cmd.Flags().Changed("tag"), tags, cmd.Flags().Changed("tags")); ok {
				patchFields["tags"] = mergedTags
			}
			if cmd.Flags().Changed("aliases") {
				patchFields["aliases"] = splitCSV(aliases)
			}
			if cmd.Flags().Changed("author") {
				patchFields["author"] = author
			}
			if cmd.Flags().Changed("source-url") {
				patchFields["sourceUrl"] = sourceURL
			}
			if cmd.Flags().Changed("source-title") {
				patchFields["sourceTitle"] = sourceTitle
			}
			if cmd.Flags().Changed("source-thread-id") {
				patchFields["sourceThreadId"] = sourceThreadID
			}
			if cmd.Flags().Changed("external-id") {
				patchFields["externalId"] = externalID
			}
			if cmd.Flags().Changed("event-date") {
				patchFields["eventDate"] = eventDate
			}
			if cmd.Flags().Changed("short-file") {
				rawS, err := readJSONFile(shortFile, "Short content JSON file")
				if err != nil {
					return err
				}
				sm, ok := rawS.(map[string]any)
				if !ok {
					return clierr.New("--short-file must contain a JSON object.", clierr.Usage)
				}
				patchFields["short"] = sm
			}
			if cmd.Flags().Changed("cover-media-id") {
				patchFields["coverMediaId"] = coverMediaID
				if coverMediaID != "" {
					patchFields["coverUrl"] = ""
				}
			}
			if cmd.Flags().Changed("cover-url") {
				patchFields["coverUrl"] = coverURL
				if coverURL != "" {
					patchFields["coverMediaId"] = ""
				}
			}
			if cmd.Flags().Changed("cover-alt") {
				patchFields["coverAlt"] = coverAlt
			}
			if cmd.Flags().Changed("cover-credit") {
				patchFields["coverCredit"] = coverCredit
			}
			if cmd.Flags().Changed("attachment-ids") {
				patchFields["attachmentIds"] = splitCSV(attachmentIDs)
			}

			if len(patchFields) == 0 {
				return clierr.New("Provide at least one field option (or --file) to patch.", clierr.Usage)
			}

			rawExisting, err := ctx.RequestJSON("wiki", "GET", "/api/admin/artifacts/"+aid, httpclient.RequestOptions{RequireAuth: true})
			if err != nil {
				return err
			}
			existing, ok := rawExisting.(map[string]any)
			if !ok {
				return clierr.New("Unexpected response from GET /api/admin/artifacts.", clierr.Error)
			}
			targetID := strAny(existing["id"])
			if targetID == "" {
				targetID = aid
			}
			resolvedVer := ver
			if autoVer {
				v, ok := intVal(existing["version"])
				if !ok {
					return clierr.New("Admin artifact response missing 'version'.", clierr.Error)
				}
				resolvedVer = v
			}

			merged := toArtifactInput(existing)
			for k, v := range patchFields {
				merged[k] = v
			}
			if strAny(merged["format"]) == "long" {
				merged["short"] = nil
			}
			merged["version"] = resolvedVer

			updated, err := ctx.RequestJSON("wiki", "PUT", "/api/admin/artifacts/"+targetID, httpclient.RequestOptions{
				JSONBody:    merged,
				RequireAuth: true,
			})
			if err != nil {
				return err
			}
			ctx.Emit(updated, output.EmitOptions{Title: fmt.Sprintf("Artifact Patched (%s)", targetID), PlainField: "id"})
			return nil
		},
	}

	cmd.Flags().IntVar(&ver, "version", 0, "Expected optimistic-lock version.")
	cmd.Flags().BoolVar(&autoVer, "auto-version", false, "Read current version automatically before PUT.")
	cmd.Flags().StringVarP(&file, "file", "f", "", "Partial JSON object of fields to merge.")
	cmd.Flags().StringVar(&title, "title", "", "New title.")
	cmd.Flags().StringVar(&slug, "slug", "", "New slug.")
	cmd.Flags().StringVar(&summary, "summary", "", "New summary.")
	cmd.Flags().StringVar(&content, "content", "", "New inline Markdown content.")
	cmd.Flags().StringVar(&contentFile, "content-file", "", "Path to new Markdown body file.")
	cmd.Flags().StringVar(&status, "status", "", "New status: draft, published, or archived.")
	cmd.Flags().StringVar(&contentFormat, "format", "", "New format: long or short.")
	cmd.Flags().StringVar(&feed, "feed", "", "Comma-separated feed IDs.")
	cmd.Flags().StringVar(&category, "category", "", "New category.")
	cmd.Flags().StringVar(&kind, "kind", "", "New kind: article, guide, person, event, or glossary.")
	cmd.Flags().StringArrayVar(&tag, "tag", nil, "Tag (repeatable; replaces tags).")
	cmd.Flags().StringVar(&tags, "tags", "", "Comma-separated tags (pass '' to clear).")
	cmd.Flags().StringVar(&aliases, "aliases", "", "Comma-separated aliases.")
	cmd.Flags().StringVar(&author, "author", "", "New author.")
	cmd.Flags().StringVar(&sourceURL, "source-url", "", "New source URL.")
	cmd.Flags().StringVar(&sourceTitle, "source-title", "", "New source title.")
	cmd.Flags().StringVar(&sourceThreadID, "source-thread-id", "", "New BBS source thread ID.")
	cmd.Flags().StringVar(&externalID, "external-id", "", "New external ID.")
	cmd.Flags().StringVar(&eventDate, "event-date", "", "New event date (YYYY-MM-DD or '').")
	cmd.Flags().StringVar(&shortFile, "short-file", "", "Path to short card JSON spec.")
	cmd.Flags().StringVar(&coverMediaID, "cover-media-id", "", "Cover media ID (clears coverUrl).")
	cmd.Flags().StringVar(&coverURL, "cover-url", "", "External cover URL (clears coverMediaId).")
	cmd.Flags().StringVar(&coverAlt, "cover-alt", "", "Cover alt text.")
	cmd.Flags().StringVar(&coverCredit, "cover-credit", "", "Cover credit.")
	cmd.Flags().StringVar(&attachmentIDs, "attachment-ids", "", "Comma-separated attachment media IDs.")
	return cmd
}

func newWikiArtifactArchiveCmd(rt *AppRuntime) *cobra.Command {
	var ver int
	var autoVer bool
	cmd := &cobra.Command{
		Use:   "archive <artifact_id>",
		Short: "Archive an artifact via DELETE /api/admin/artifacts/<id>.",
		Args:  cobra.ExactArgs(1),
		RunE: func(cmd *cobra.Command, args []string) error {
			ctx := rt.Ctx
			targetID, resolvedVer, _, err := resolveOptimisticVersion(ctx, args[0], ver, cmd.Flags().Changed("version"), autoVer)
			if err != nil {
				return err
			}
			archived, err := ctx.RequestJSON("wiki", "DELETE", "/api/admin/artifacts/"+targetID, httpclient.RequestOptions{
				JSONBody:    map[string]any{"version": resolvedVer},
				RequireAuth: true,
			})
			if err != nil {
				return err
			}
			ctx.Emit(archived, output.EmitOptions{Title: fmt.Sprintf("Artifact Archived (%s)", targetID), PlainField: "id"})
			return nil
		},
	}
	cmd.Flags().IntVar(&ver, "version", 0, "Expected optimistic-lock version.")
	cmd.Flags().BoolVar(&autoVer, "auto-version", false, "Fetch latest version before archiving.")
	return cmd
}

func newWikiArtifactBatchCmd(rt *AppRuntime) *cobra.Command {
	var ids, status, category, feed string
	var addTags, removeTags []string
	cmd := &cobra.Command{
		Use:   "batch",
		Short: "Batch-update artifact metadata via POST /api/admin/artifacts/batch.",
		Args:  cobra.NoArgs,
		RunE: func(cmd *cobra.Command, _ []string) error {
			ctx := rt.Ctx
			idList := splitCSV(ids)
			if len(idList) == 0 {
				return clierr.New("--ids must include at least one artifact ID.", clierr.Usage)
			}
			normStatus, err := validateWikiEnum(status, validWikiStatuses, "--status")
			if err != nil {
				return err
			}
			body := map[string]any{"ids": idList}
			if normStatus != "" {
				body["status"] = normStatus
			}
			if cmd.Flags().Changed("category") {
				body["category"] = category
			}
			if cmd.Flags().Changed("feed") {
				body["feedIds"] = splitCSV(feed)
			}
			if added, ok := collectWikiTags(addTags, cmd.Flags().Changed("add-tag"), "", false); ok && len(added) > 0 {
				body["addTags"] = added
			}
			if removed, ok := collectWikiTags(removeTags, cmd.Flags().Changed("remove-tag"), "", false); ok && len(removed) > 0 {
				body["removeTags"] = removed
			}
			if len(body) == 1 {
				return clierr.New("Provide at least one batch modification (--status, --category, --feed, --add-tag, or --remove-tag).", clierr.Usage)
			}
			data, err := ctx.RequestJSON("wiki", "POST", "/api/admin/artifacts/batch", httpclient.RequestOptions{
				JSONBody:    body,
				RequireAuth: true,
			})
			if err != nil {
				return err
			}
			ctx.Emit(data, output.EmitOptions{Title: "Batch Update Result"})
			return nil
		},
	}
	cmd.Flags().StringVar(&ids, "ids", "", "Comma-separated artifact IDs or slugs.")
	cmd.Flags().StringVar(&status, "status", "", "New status: draft, published, or archived.")
	cmd.Flags().StringVar(&category, "category", "", "New category.")
	cmd.Flags().StringVar(&feed, "feed", "", "Comma-separated feed IDs.")
	cmd.Flags().StringArrayVar(&addTags, "add-tag", nil, "Tag to add (repeatable or comma-separated).")
	cmd.Flags().StringArrayVar(&removeTags, "remove-tag", nil, "Tag to remove (repeatable or comma-separated).")
	_ = cmd.MarkFlagRequired("ids")
	return cmd
}

func newWikiArtifactRevisionsCmd(rt *AppRuntime) *cobra.Command {
	return &cobra.Command{
		Use:   "revisions <artifact_id>",
		Short: "List revision history via GET /api/admin/artifacts/<id>/revisions.",
		Args:  cobra.ExactArgs(1),
		RunE: func(_ *cobra.Command, args []string) error {
			ctx := rt.Ctx
			aid := args[0]
			data, err := ctx.RequestJSON("wiki", "GET", "/api/admin/artifacts/"+aid+"/revisions", httpclient.RequestOptions{RequireAuth: true})
			if err != nil {
				return err
			}
			ctx.EmitCollection(data, mapRowsFromKey(data), output.EmitOptions{
				Columns: []output.Column{
					{Key: "id", Label: "Revision ID"},
					{Key: "version", Label: "Version"},
					{Key: "action", Label: "Action"},
					{Key: "status", Label: "Status"},
					{Key: "actor", Label: "Actor"},
					{Key: "title", Label: "Title"},
					{Key: "createdAt", Label: "Created At"},
				},
				Title:      fmt.Sprintf("Revisions (%s)", aid),
				PlainField: "id",
			})
			return nil
		},
	}
}

func newWikiArtifactRevisionCmd(rt *AppRuntime) *cobra.Command {
	var byVersion bool
	cmd := &cobra.Command{
		Use:   "revision <artifact_id> <rev>",
		Short: "Inspect a specific revision snapshot via GET /api/admin/artifacts/<id>/revisions/<revId>.",
		Args:  cobra.ExactArgs(2),
		RunE: func(_ *cobra.Command, args []string) error {
			ctx := rt.Ctx
			aid := args[0]
			rev, err := strconv.Atoi(args[1])
			if err != nil || rev < 1 {
				return clierr.New(fmt.Sprintf("Invalid revision '%s': must be >= 1.", args[1]), clierr.Usage)
			}
			targetRevID := rev
			if byVersion {
				summaries, err := ctx.RequestJSON("wiki", "GET", "/api/admin/artifacts/"+aid+"/revisions", httpclient.RequestOptions{RequireAuth: true})
				if err != nil {
					return err
				}
				found := false
				for _, r := range mapRowsFromKey(summaries) {
					if v, ok := intVal(r["version"]); ok && v == rev {
						if idv, ok2 := intVal(r["id"]); ok2 {
							targetRevID = idv
							found = true
							break
						}
					}
				}
				if !found {
					return clierr.New(fmt.Sprintf("Revision with version %d not found for %s.", rev, aid), clierr.NotFound)
				}
			}
			data, err := ctx.RequestJSON("wiki", "GET", fmt.Sprintf("/api/admin/artifacts/%s/revisions/%d", aid, targetRevID), httpclient.RequestOptions{RequireAuth: true})
			if err != nil {
				return err
			}
			ctx.Emit(data, output.EmitOptions{Title: fmt.Sprintf("Revision #%d (%s)", targetRevID, aid)})
			return nil
		},
	}
	cmd.Flags().BoolVar(&byVersion, "by-version", false, "Interpret <rev> as revision version instead of revision primary-key ID.")
	return cmd
}

func newWikiArtifactRestoreCmd(rt *AppRuntime) *cobra.Command {
	var revision, ver int
	var autoVer bool
	cmd := &cobra.Command{
		Use:   "restore <artifact_id>",
		Short: "Restore an artifact to an earlier revision via POST /api/admin/artifacts/<id>/restore.",
		Args:  cobra.ExactArgs(1),
		RunE: func(cmd *cobra.Command, args []string) error {
			ctx := rt.Ctx
			if revision < 1 {
				return clierr.New("--revision must be >= 1.", clierr.Usage)
			}
			targetID, resolvedVer, _, err := resolveOptimisticVersion(ctx, args[0], ver, cmd.Flags().Changed("version"), autoVer)
			if err != nil {
				return err
			}
			restored, err := ctx.RequestJSON("wiki", "POST", "/api/admin/artifacts/"+targetID+"/restore", httpclient.RequestOptions{
				JSONBody:    map[string]any{"version": resolvedVer, "revision": revision},
				RequireAuth: true,
			})
			if err != nil {
				return err
			}
			ctx.Emit(restored, output.EmitOptions{Title: fmt.Sprintf("Artifact Restored (%s)", targetID), PlainField: "id"})
			return nil
		},
	}
	cmd.Flags().IntVarP(&revision, "revision", "r", 0, "Target revision version number to restore.")
	cmd.Flags().IntVar(&ver, "version", 0, "Current artifact optimistic-lock version.")
	cmd.Flags().BoolVar(&autoVer, "auto-version", false, "Fetch current version automatically before restore.")
	_ = cmd.MarkFlagRequired("revision")
	return cmd
}

func newWikiBookmarkCmd(rt *AppRuntime) *cobra.Command {
	bmCmd := &cobra.Command{
		Use:   "bookmark",
		Short: "Manage personal Wiki reader bookmarks.",
	}
	bmCmd.AddCommand(
		&cobra.Command{
			Use:   "list",
			Short: "List personal Wiki reader bookmarks via GET /api/reader/bookmarks.",
			Args:  cobra.NoArgs,
			RunE: func(_ *cobra.Command, _ []string) error {
				ctx := rt.Ctx
				data, err := ctx.RequestJSON("wiki", "GET", "/api/reader/bookmarks", httpclient.RequestOptions{RequireAuth: true})
				if err != nil {
					return err
				}
				var rows []map[string]any
				if m, ok := data.(map[string]any); ok {
					if ids, ok := m["ids"].([]any); ok {
						for _, aid := range ids {
							rows = append(rows, map[string]any{"id": strAny(aid)})
						}
					}
				}
				ctx.EmitCollection(data, rows, output.EmitOptions{
					Columns:    []output.Column{{Key: "id", Label: "Artifact ID"}},
					Title:      "Wiki Bookmarks",
					PlainField: "id",
				})
				return nil
			},
		},
		&cobra.Command{
			Use:   "add <artifact_id>",
			Short: "Add an artifact bookmark via PUT /api/reader/bookmarks/<artifactId>.",
			Args:  cobra.ExactArgs(1),
			RunE: func(_ *cobra.Command, args []string) error {
				ctx := rt.Ctx
				data, err := ctx.RequestJSON("wiki", "PUT", "/api/reader/bookmarks/"+args[0], httpclient.RequestOptions{RequireAuth: true})
				if err != nil {
					return err
				}
				ctx.Emit(data, output.EmitOptions{Title: "Wiki Bookmark Added"})
				return nil
			},
		},
		&cobra.Command{
			Use:   "rm <artifact_id>",
			Short: "Remove an artifact bookmark via DELETE /api/reader/bookmarks/<artifactId>.",
			Args:  cobra.ExactArgs(1),
			RunE: func(_ *cobra.Command, args []string) error {
				ctx := rt.Ctx
				data, err := ctx.RequestJSON("wiki", "DELETE", "/api/reader/bookmarks/"+args[0], httpclient.RequestOptions{RequireAuth: true})
				if err != nil {
					return err
				}
				ctx.Emit(data, output.EmitOptions{Title: "Wiki Bookmark Removed"})
				return nil
			},
		},
		&cobra.Command{
			Use:   "merge <ids...>",
			Short: "Merge multiple artifact IDs into bookmarks via POST /api/reader/bookmarks/merge.",
			Args:  cobra.MinimumNArgs(1),
			RunE: func(_ *cobra.Command, args []string) error {
				ctx := rt.Ctx
				var cleanIDs []string
				for _, raw := range args {
					cleanIDs = append(cleanIDs, splitCSV(raw)...)
				}
				if len(cleanIDs) == 0 {
					return clierr.New("Provide at least one artifact ID to merge.", clierr.Usage)
				}
				data, err := ctx.RequestJSON("wiki", "POST", "/api/reader/bookmarks/merge", httpclient.RequestOptions{
					JSONBody:    map[string]any{"ids": cleanIDs},
					RequireAuth: true,
				})
				if err != nil {
					return err
				}
				ctx.Emit(data, output.EmitOptions{Title: "Wiki Bookmarks Merged"})
				return nil
			},
		},
		&cobra.Command{
			Use:   "batch-rm <ids...>",
			Short: "Batch-remove artifact IDs from bookmarks via POST /api/reader/bookmarks/batch-delete.",
			Args:  cobra.MinimumNArgs(1),
			RunE: func(_ *cobra.Command, args []string) error {
				ctx := rt.Ctx
				var cleanIDs []string
				for _, raw := range args {
					cleanIDs = append(cleanIDs, splitCSV(raw)...)
				}
				if len(cleanIDs) == 0 {
					return clierr.New("Provide at least one artifact ID to remove.", clierr.Usage)
				}
				data, err := ctx.RequestJSON("wiki", "POST", "/api/reader/bookmarks/batch-delete", httpclient.RequestOptions{
					JSONBody:    map[string]any{"ids": cleanIDs},
					RequireAuth: true,
				})
				if err != nil {
					return err
				}
				ctx.Emit(data, output.EmitOptions{Title: "Wiki Bookmarks Batch Removed"})
				return nil
			},
		},
	)
	return bmCmd
}

func newWikiFeedCmd(rt *AppRuntime) *cobra.Command {
	feedCmd := &cobra.Command{
		Use:   "feed",
		Short: "Manage Wiki feed definitions, previews, and cleanup.",
	}

	listCmd := &cobra.Command{
		Use:   "list",
		Short: "List feed settings via GET /api/admin/feeds.",
		Args:  cobra.NoArgs,
		RunE: func(_ *cobra.Command, _ []string) error {
			ctx := rt.Ctx
			data, err := ctx.RequestJSON("wiki", "GET", "/api/admin/feeds", httpclient.RequestOptions{RequireAuth: true})
			if err != nil {
				return err
			}
			ctx.EmitCollection(data, mapRowsFromKey(data, "feeds"), output.EmitOptions{
				Columns: []output.Column{
					{Key: "id", Label: "Feed ID"},
					{Key: "label", Label: "Label"},
					{Key: "formats", Label: "Formats"},
					{Key: "enabled", Label: "Enabled"},
					{Key: "description", Label: "Description"},
				},
				Title:      "Wiki Feeds",
				PlainField: "id",
			})
			return nil
		},
	}

	// feed preview (owns local --format)
	var pFeed, pFormat, pQ, pCategory, pCursor string
	var pLimit int
	previewCmd := &cobra.Command{
		Use:   "preview",
		Short: "Preview feed items via GET /api/artifacts.",
		Args:  cobra.NoArgs,
		RunE: func(_ *cobra.Command, _ []string) error {
			ctx := rt.Ctx
			normFmt, err := validateWikiEnum(pFormat, validWikiFormats, "--format")
			if err != nil {
				return err
			}
			if pLimit < 1 || pLimit > 100 {
				return clierr.New("--limit must be between 1 and 100.", clierr.Usage)
			}
			params := url.Values{"limit": {strconv.Itoa(pLimit)}}
			if strings.TrimSpace(pFeed) != "" {
				params.Set("feed", strings.TrimSpace(pFeed))
			}
			if normFmt != "" {
				params.Set("format", normFmt)
			}
			if strings.TrimSpace(pQ) != "" {
				params.Set("q", strings.TrimSpace(pQ))
			}
			if strings.TrimSpace(pCategory) != "" {
				params.Set("category", strings.TrimSpace(pCategory))
			}
			if strings.TrimSpace(pCursor) != "" {
				params.Set("cursor", strings.TrimSpace(pCursor))
			}
			data, err := ctx.RequestJSON("wiki", "GET", "/api/artifacts", httpclient.RequestOptions{
				Params:      params,
				RequireAuth: true,
			})
			if err != nil {
				return err
			}
			titleFeed := pFeed
			if titleFeed == "" {
				titleFeed = "default"
			}
			ctx.EmitCollection(data, mapRowsFromKey(data, "items"), output.EmitOptions{
				Columns:    artifactSummaryColumns,
				Title:      fmt.Sprintf("Feed Preview (%s)", titleFeed),
				PlainField: "id",
			})
			return nil
		},
	}
	previewCmd.Flags().StringVar(&pFeed, "feed", "", "Feed ID to preview.")
	previewCmd.Flags().StringVar(&pFormat, "format", "", "Filter by format: long or short.")
	previewCmd.Flags().StringVar(&pQ, "q", "", "Search query.")
	previewCmd.Flags().StringVar(&pCategory, "category", "", "Filter by category.")
	previewCmd.Flags().StringVar(&pCursor, "cursor", "", "Pagination cursor.")
	previewCmd.Flags().IntVar(&pLimit, "limit", 12, "Number of items.")

	// feed set (owns local -f/--file)
	var setFile string
	var setVer int
	var setAutoVer bool
	setCmd := &cobra.Command{
		Use:   "set",
		Short: "Update feed configuration via PUT /api/admin/feeds.",
		Args:  cobra.NoArgs,
		RunE: func(cmd *cobra.Command, _ []string) error {
			ctx := rt.Ctx
			hasVer := cmd.Flags().Changed("version")
			if hasVer && setAutoVer {
				return clierr.New("Pass either --version or --auto-version, not both.", clierr.Usage)
			}
			raw, err := readJSONFile(setFile, "Feed settings file")
			if err != nil {
				return err
			}
			m, ok := raw.(map[string]any)
			if !ok {
				return clierr.New("Feed settings JSON must be an object.", clierr.Usage)
			}
			payload := shallowCopyMap(m)
			if setAutoVer {
				cur, err := ctx.RequestJSON("wiki", "GET", "/api/admin/feeds", httpclient.RequestOptions{RequireAuth: true})
				if err != nil {
					return err
				}
				if cm, ok := cur.(map[string]any); ok {
					if v, ok2 := intVal(cm["version"]); ok2 {
						payload["version"] = v
					}
				}
			} else if hasVer {
				payload["version"] = setVer
			} else if _, exists := payload["version"]; !exists {
				return clierr.New("Feed settings JSON missing 'version' (or pass --version / --auto-version).", clierr.Usage)
			}
			data, err := ctx.RequestJSON("wiki", "PUT", "/api/admin/feeds", httpclient.RequestOptions{
				JSONBody:    payload,
				RequireAuth: true,
			})
			if err != nil {
				return err
			}
			ctx.Emit(data, output.EmitOptions{Title: "Wiki Feeds Updated"})
			return nil
		},
	}
	setCmd.Flags().StringVarP(&setFile, "file", "f", "", "Path to feed settings JSON.")
	setCmd.Flags().IntVar(&setVer, "version", 0, "Override optimistic-lock version.")
	setCmd.Flags().BoolVar(&setAutoVer, "auto-version", false, "Fetch latest feed settings version before PUT.")
	_ = setCmd.MarkFlagRequired("file")

	usageCmd := &cobra.Command{
		Use:   "usage",
		Short: "Inspect feed placement counts via GET /api/admin/feeds/usage.",
		Args:  cobra.NoArgs,
		RunE: func(_ *cobra.Command, _ []string) error {
			ctx := rt.Ctx
			data, err := ctx.RequestJSON("wiki", "GET", "/api/admin/feeds/usage", httpclient.RequestOptions{RequireAuth: true})
			if err != nil {
				return err
			}
			ctx.Emit(data, output.EmitOptions{Title: "Wiki Feed Usage"})
			return nil
		},
	}

	var clRemove, clFallback string
	cleanupCmd := &cobra.Command{
		Use:   "cleanup",
		Short: "Clean up retired feed IDs via POST /api/admin/feeds/cleanup.",
		Args:  cobra.NoArgs,
		RunE: func(_ *cobra.Command, _ []string) error {
			ctx := rt.Ctx
			removeIDs := splitCSV(clRemove)
			if len(removeIDs) == 0 {
				return clierr.New("--remove must specify at least one feed ID.", clierr.Usage)
			}
			body := map[string]any{"removeFeedIds": removeIDs}
			if strings.TrimSpace(clFallback) != "" {
				body["fallbackFeedId"] = strings.TrimSpace(clFallback)
			}
			data, err := ctx.RequestJSON("wiki", "POST", "/api/admin/feeds/cleanup", httpclient.RequestOptions{
				JSONBody:    body,
				RequireAuth: true,
			})
			if err != nil {
				return err
			}
			ctx.Emit(data, output.EmitOptions{Title: "Wiki Feed Cleanup"})
			return nil
		},
	}
	cleanupCmd.Flags().StringVar(&clRemove, "remove", "", "Comma-separated feed IDs to remove from artifacts.")
	cleanupCmd.Flags().StringVar(&clFallback, "fallback", "", "Fallback feed ID when an artifact would become unplaced.")
	_ = cleanupCmd.MarkFlagRequired("remove")

	feedCmd.AddCommand(listCmd, previewCmd, setCmd, usageCmd, cleanupCmd)
	return feedCmd
}

func newWikiCategoryCmd(rt *AppRuntime) *cobra.Command {
	catCmd := &cobra.Command{
		Use:   "category",
		Short: "Manage Wiki categories.",
	}

	listCmd := &cobra.Command{
		Use:   "list",
		Short: "List admin category overview via GET /api/admin/categories.",
		Args:  cobra.NoArgs,
		RunE: func(_ *cobra.Command, _ []string) error {
			ctx := rt.Ctx
			data, err := ctx.RequestJSON("wiki", "GET", "/api/admin/categories", httpclient.RequestOptions{RequireAuth: true})
			if err != nil {
				return err
			}
			ctx.EmitCollection(data, mapRowsFromKey(data, "categories"), output.EmitOptions{
				Columns: []output.Column{
					{Key: "name", Label: "Name"},
					{Key: "enabled", Label: "Enabled"},
					{Key: "description", Label: "Description"},
				},
				Title:      "Wiki Categories",
				PlainField: "name",
			})
			return nil
		},
	}

	// category set (owns local -f/--file)
	var setFile string
	var setVer int
	var setAutoVer bool
	setCmd := &cobra.Command{
		Use:   "set",
		Short: "Save category definitions via PUT /api/admin/categories.",
		Args:  cobra.NoArgs,
		RunE: func(cmd *cobra.Command, _ []string) error {
			ctx := rt.Ctx
			hasVer := cmd.Flags().Changed("version")
			if hasVer && setAutoVer {
				return clierr.New("Pass either --version or --auto-version, not both.", clierr.Usage)
			}
			raw, err := readJSONFile(setFile, "Category settings file")
			if err != nil {
				return err
			}
			m, ok := raw.(map[string]any)
			if !ok {
				return clierr.New("Category settings JSON must be an object.", clierr.Usage)
			}
			cats := m["categories"]
			if cats == nil {
				cats = []any{}
			}
			payload := map[string]any{"categories": cats}
			if v, ok := m["version"]; ok {
				payload["version"] = v
			}
			if setAutoVer {
				cur, err := ctx.RequestJSON("wiki", "GET", "/api/admin/categories", httpclient.RequestOptions{RequireAuth: true})
				if err != nil {
					return err
				}
				if cm, ok := cur.(map[string]any); ok {
					if v, ok2 := intVal(cm["version"]); ok2 {
						payload["version"] = v
					}
				}
			} else if hasVer {
				payload["version"] = setVer
			} else if _, exists := payload["version"]; !exists {
				return clierr.New("Category settings JSON missing 'version' (or pass --version / --auto-version).", clierr.Usage)
			}
			data, err := ctx.RequestJSON("wiki", "PUT", "/api/admin/categories", httpclient.RequestOptions{
				JSONBody:    payload,
				RequireAuth: true,
			})
			if err != nil {
				return err
			}
			ctx.Emit(data, output.EmitOptions{Title: "Wiki Categories Updated"})
			return nil
		},
	}
	setCmd.Flags().StringVarP(&setFile, "file", "f", "", "Path to categories settings JSON.")
	setCmd.Flags().IntVar(&setVer, "version", 0, "Override optimistic-lock version.")
	setCmd.Flags().BoolVar(&setAutoVer, "auto-version", false, "Fetch latest category settings version before PUT.")
	_ = setCmd.MarkFlagRequired("file")

	var renFrom, renTo string
	var renUpdateCfg bool
	var renVer int
	renameCmd := &cobra.Command{
		Use:   "rename",
		Short: "Rename a category across artifacts via POST /api/admin/categories/rename.",
		Args:  cobra.NoArgs,
		RunE: func(cmd *cobra.Command, _ []string) error {
			ctx := rt.Ctx
			body := map[string]any{
				"from": strings.TrimSpace(renFrom),
				"to":   strings.TrimSpace(renTo),
			}
			if renUpdateCfg {
				body["updateConfig"] = true
			}
			if cmd.Flags().Changed("version") {
				body["version"] = renVer
			}
			data, err := ctx.RequestJSON("wiki", "POST", "/api/admin/categories/rename", httpclient.RequestOptions{
				JSONBody:    body,
				RequireAuth: true,
			})
			if err != nil {
				return err
			}
			ctx.Emit(data, output.EmitOptions{Title: "Wiki Category Renamed"})
			return nil
		},
	}
	renameCmd.Flags().StringVar(&renFrom, "from", "", "Existing category name.")
	renameCmd.Flags().StringVar(&renTo, "to", "", "Target category name.")
	renameCmd.Flags().BoolVar(&renUpdateCfg, "update-config", false, "Also rename in category settings config.")
	renameCmd.Flags().IntVar(&renVer, "version", 0, "Expected category settings version.")
	_ = renameCmd.MarkFlagRequired("from")
	_ = renameCmd.MarkFlagRequired("to")

	catCmd.AddCommand(listCmd, setCmd, renameCmd)
	return catCmd
}

func newWikiTagCmd(rt *AppRuntime) *cobra.Command {
	tagCmd := &cobra.Command{
		Use:   "tag",
		Short: "Inspect Wiki tags.",
	}
	tagCmd.AddCommand(&cobra.Command{
		Use:   "list",
		Short: "List admin tags and counts via GET /api/admin/tags.",
		Args:  cobra.NoArgs,
		RunE: func(_ *cobra.Command, _ []string) error {
			ctx := rt.Ctx
			data, err := ctx.RequestJSON("wiki", "GET", "/api/admin/tags", httpclient.RequestOptions{RequireAuth: true})
			if err != nil {
				return err
			}
			ctx.EmitCollection(data, mapRowsFromKey(data, "tags"), output.EmitOptions{
				Columns:    []output.Column{{Key: "name", Label: "Tag"}, {Key: "count", Label: "Count"}},
				Title:      "Wiki Tags",
				PlainField: "name",
			})
			return nil
		},
	})
	return tagCmd
}

func newWikiMediaCmd(rt *AppRuntime) *cobra.Command {
	mediaCmd := &cobra.Command{
		Use:   "media",
		Short: "List, download, batch-upload, and delete Wiki media.",
	}

	var mPage int
	var mQ, mUsage string
	listCmd := &cobra.Command{
		Use:   "list",
		Short: "List uploaded Wiki media via GET /api/admin/media.",
		Args:  cobra.NoArgs,
		RunE: func(_ *cobra.Command, _ []string) error {
			ctx := rt.Ctx
			if mPage < 1 {
				return clierr.New("--page must be >= 1.", clierr.Usage)
			}
			normUsage, err := validateWikiEnum(mUsage, validWikiMediaUsages, "--usage")
			if err != nil {
				return err
			}
			params := url.Values{"page": {strconv.Itoa(mPage)}}
			if strings.TrimSpace(mQ) != "" {
				params.Set("q", strings.TrimSpace(mQ))
			}
			if normUsage != "" {
				params.Set("usage", normUsage)
			}
			data, err := ctx.RequestJSON("wiki", "GET", "/api/admin/media", httpclient.RequestOptions{
				Params:      params,
				RequireAuth: true,
			})
			if err != nil {
				return err
			}
			ctx.EmitCollection(data, mapRowsFromKey(data, "items"), output.EmitOptions{
				Columns: []output.Column{
					{Key: "id", Label: "ID"},
					{Key: "originalName", Label: "Filename"},
					{Key: "mimeType", Label: "MIME"},
					{Key: "size", Label: "Bytes"},
					{Key: "usageCount", Label: "Uses"},
					{Key: "createdAt", Label: "Created At"},
				},
				Title:      "Wiki Media",
				PlainField: "id",
			})
			return nil
		},
	}
	listCmd.Flags().IntVar(&mPage, "page", 1, "Page number.")
	listCmd.Flags().StringVar(&mQ, "q", "", "Filter media by filename.")
	listCmd.Flags().StringVar(&mUsage, "usage", "", "Filter by usage: all, used, or unused.")

	var gOut string
	getCmd := &cobra.Command{
		Use:   "get <media_id>",
		Short: "Download a Wiki media file via GET /api/media/<id>.",
		Args:  cobra.ExactArgs(1),
		RunE: func(_ *cobra.Command, args []string) error {
			ctx := rt.Ctx
			mid := args[0]
			resp, err := ctx.Request("wiki", "GET", "/api/media/"+mid, httpclient.RequestOptions{
				RequireAuth:     true,
				FollowRedirects: true,
			})
			if err != nil {
				return err
			}
			dest := expandUserPath(gOut)
			if err := os.MkdirAll(filepath.Dir(dest), 0o755); err != nil {
				return clierr.New(fmt.Sprintf("Failed to create parent directory: %v", err), clierr.Error)
			}
			if err := os.WriteFile(dest, resp.Body, 0o644); err != nil {
				return clierr.New(fmt.Sprintf("Failed to write media file: %v", err), clierr.Error)
			}
			ctx.Emit(
				map[string]any{
					"ok":          true,
					"id":          mid,
					"path":        dest,
					"bytes":       len(resp.Body),
					"contentType": resp.Headers.Get("Content-Type"),
				},
				output.EmitOptions{Title: fmt.Sprintf("Downloaded Media (%s)", mid), PlainField: "path"},
			)
			return nil
		},
	}
	getCmd.Flags().StringVarP(&gOut, "output", "o", "", "Destination file path.")
	_ = getCmd.MarkFlagRequired("output")

	var uArtifact string
	var uVer int
	var uAutoVer, uAttach, uNoAttach, uSetCover bool
	uploadCmd := &cobra.Command{
		Use:   "upload <files...>",
		Short: "Batch-upload media via multipart POST /api/admin/media (20 files/batch) and optionally link to an artifact.",
		Args:  cobra.MinimumNArgs(1),
		RunE: func(cmd *cobra.Command, args []string) error {
			ctx := rt.Ctx
			if uSetCover && uArtifact == "" {
				return clierr.New("--set-cover requires --artifact <id>.", clierr.Usage)
			}
			hasVer := cmd.Flags().Changed("version")
			if hasVer && uAutoVer {
				return clierr.New("Pass either --version or --auto-version, not both.", clierr.Usage)
			}
			effectiveAttach := uAttach && !uNoAttach

			type preparedFile struct {
				name  string
				bytes []byte
				mime  string
			}
			prepared := make([]preparedFile, 0, len(args))
			for _, rawPath := range args {
				fp := expandUserPath(rawPath)
				info, err := os.Stat(fp)
				if err != nil || info.IsDir() {
					return clierr.New(fmt.Sprintf("File not found: %s", rawPath), clierr.Usage)
				}
				b, err := os.ReadFile(fp)
				if err != nil {
					return clierr.New(fmt.Sprintf("Unable to read %s: %v", rawPath, err), clierr.Usage)
				}
				prepared = append(prepared, preparedFile{name: filepath.Base(fp), bytes: b, mime: guessMimeType(fp)})
			}

			var existingArtifact map[string]any
			if uArtifact != "" && (effectiveAttach || uSetCover) {
				rawA, err := ctx.RequestJSON("wiki", "GET", "/api/admin/artifacts/"+uArtifact, httpclient.RequestOptions{RequireAuth: true})
				if err != nil {
					return err
				}
				am, ok := rawA.(map[string]any)
				if !ok {
					return clierr.New("Unexpected response from GET /api/admin/artifacts.", clierr.Error)
				}
				existingArtifact = am
			}

			var uploadedItems []map[string]any
			for start := 0; start < len(prepared); start += wikiMaxMultipartBatch {
				end := start + wikiMaxMultipartBatch
				if end > len(prepared) {
					end = len(prepared)
				}
				chunk := prepared[start:end]
				mp := make([]httpclient.MultipartField, len(chunk))
				for i, pf := range chunk {
					mp[i] = httpclient.MultipartField{
						FieldName:   "files",
						FileName:    pf.name,
						ContentType: pf.mime,
						Content:     pf.bytes,
					}
				}
				batchResp, err := ctx.RequestJSON("wiki", "POST", "/api/admin/media", httpclient.RequestOptions{
					MultipartFields: mp,
					RequireAuth:     true,
				})
				if err != nil {
					return err
				}
				uploadedItems = append(uploadedItems, mapRowsFromKey(batchResp, "items")...)
			}

			var updatedArtifact any
			if existingArtifact != nil && len(uploadedItems) > 0 && (effectiveAttach || uSetCover) {
				targetID := strAny(existingArtifact["id"])
				if targetID == "" {
					targetID = uArtifact
				}
				resolvedVer := uVer
				if !hasVer {
					v, _ := intVal(existingArtifact["version"])
					resolvedVer = v
				}
				merged := toArtifactInput(existingArtifact)
				var uploadedIDs []string
				for _, item := range uploadedItems {
					if id := strAny(item["id"]); id != "" {
						uploadedIDs = append(uploadedIDs, id)
					}
				}
				if effectiveAttach && len(uploadedIDs) > 0 {
					var deduped []string
					seen := map[string]bool{}
					if curRaw, ok := merged["attachmentIds"].([]any); ok {
						for _, x := range curRaw {
							s := strAny(x)
							if s != "" && !seen[s] {
								seen[s] = true
								deduped = append(deduped, s)
							}
						}
					}
					for _, id := range uploadedIDs {
						if !seen[id] {
							seen[id] = true
							deduped = append(deduped, id)
						}
					}
					merged["attachmentIds"] = deduped
				}
				if uSetCover && len(uploadedIDs) > 0 {
					merged["coverMediaId"] = uploadedIDs[0]
					merged["coverUrl"] = ""
				}
				if strAny(merged["format"]) == "long" {
					merged["short"] = nil
				}
				merged["version"] = resolvedVer
				var err error
				updatedArtifact, err = ctx.RequestJSON("wiki", "PUT", "/api/admin/artifacts/"+targetID, httpclient.RequestOptions{
					JSONBody:    merged,
					RequireAuth: true,
				})
				if err != nil {
					return err
				}
			}

			resultPayload := map[string]any{"items": uploadedItems}
			if updatedArtifact != nil {
				resultPayload["artifact"] = updatedArtifact
			}
			ctx.EmitCollection(resultPayload, uploadedItems, output.EmitOptions{
				Columns: []output.Column{
					{Key: "id", Label: "ID"},
					{Key: "originalName", Label: "Filename"},
					{Key: "mimeType", Label: "MIME"},
					{Key: "size", Label: "Bytes"},
					{Key: "url", Label: "URL"},
				},
				Title:      "Uploaded Media",
				PlainField: "id",
			})
			return nil
		},
	}
	uploadCmd.Flags().StringVar(&uArtifact, "artifact", "", "Optional artifact ID/slug to link or set cover on.")
	uploadCmd.Flags().IntVar(&uVer, "version", 0, "Expected artifact version when --artifact is set.")
	uploadCmd.Flags().BoolVar(&uAutoVer, "auto-version", false, "Auto-read artifact version when linking.")
	uploadCmd.Flags().BoolVar(&uAttach, "attach", true, "Append uploaded media IDs to artifact attachmentIds.")
	uploadCmd.Flags().BoolVar(&uNoAttach, "no-attach", false, "Do not append uploaded media IDs to artifact attachmentIds.")
	uploadCmd.Flags().BoolVar(&uSetCover, "set-cover", false, "Set the first uploaded media item as artifact coverMediaId.")

	deleteCmd := &cobra.Command{
		Use:   "delete <media_id>",
		Short: "Delete an unreferenced media file via DELETE /api/admin/media/<id>.",
		Args:  cobra.ExactArgs(1),
		RunE: func(_ *cobra.Command, args []string) error {
			ctx := rt.Ctx
			mid := args[0]
			_, err := ctx.Request("wiki", "DELETE", "/api/admin/media/"+mid, httpclient.RequestOptions{RequireAuth: true})
			if err != nil {
				return err
			}
			ctx.Emit(map[string]any{"ok": true, "deleted": mid}, output.EmitOptions{Title: "Media Deleted", PlainField: "deleted"})
			return nil
		},
	}

	mediaCmd.AddCommand(listCmd, getCmd, uploadCmd, deleteCmd)
	return mediaCmd
}

func runWikiImportPreviewRequest(ctx *CliContext, files []string, policy, defaultStatus string) (map[string]any, error) {
	normPolicy, err := validateWikiEnum(policy, validWikiImportPolicies, "--policy")
	if err != nil {
		return nil, err
	}
	if normPolicy == "" {
		normPolicy = "skip"
	}
	normStatus, err := validateWikiEnum(defaultStatus, validWikiImportStatuses, "--default-status")
	if err != nil {
		return nil, err
	}
	if normStatus == "" {
		normStatus = "draft"
	}
	if len(files) == 0 {
		return nil, clierr.New("Provide at least one import file (.json, .csv, .md, .markdown).", clierr.Usage)
	}
	if len(files) > wikiMaxMultipartBatch {
		return nil, clierr.New(fmt.Sprintf("Import accepts at most %d files per batch.", wikiMaxMultipartBatch), clierr.Usage)
	}
	mp := []httpclient.MultipartField{
		{FieldName: "policy", Content: []byte(normPolicy)},
		{FieldName: "defaultStatus", Content: []byte(normStatus)},
	}
	for _, rawPath := range files {
		fp := expandUserPath(rawPath)
		info, err := os.Stat(fp)
		if err != nil || info.IsDir() {
			return nil, clierr.New(fmt.Sprintf("Import file not found: %s", rawPath), clierr.Usage)
		}
		b, err := os.ReadFile(fp)
		if err != nil {
			return nil, clierr.New(fmt.Sprintf("Unable to read %s: %v", rawPath, err), clierr.Usage)
		}
		mp = append(mp, httpclient.MultipartField{
			FieldName:   "files",
			FileName:    filepath.Base(fp),
			ContentType: guessMimeType(fp),
			Content:     b,
		})
	}
	raw, err := ctx.RequestJSON("wiki", "POST", "/api/admin/imports/preview", httpclient.RequestOptions{
		MultipartFields: mp,
		RequireAuth:     true,
	})
	if err != nil {
		return nil, err
	}
	m, ok := raw.(map[string]any)
	if !ok {
		return nil, clierr.New("Unexpected response from import preview.", clierr.Error)
	}
	return m, nil
}

func newWikiImportCmd(rt *AppRuntime) *cobra.Command {
	impCmd := &cobra.Command{
		Use:   "import",
		Short: "Preview, commit, or run Wiki batch imports.",
	}

	var pPolicy, pDefStatus string
	previewCmd := &cobra.Command{
		Use:   "preview <files...>",
		Short: "Preview an import batch via POST /api/admin/imports/preview.",
		Args:  cobra.MinimumNArgs(1),
		RunE: func(_ *cobra.Command, args []string) error {
			ctx := rt.Ctx
			preview, err := runWikiImportPreviewRequest(ctx, args, pPolicy, pDefStatus)
			if err != nil {
				return err
			}
			ctx.EmitCollection(preview, mapRowsFromKey(preview, "rows"), output.EmitOptions{
				Columns: []output.Column{
					{Key: "row", Label: "Row"},
					{Key: "file", Label: "File"},
					{Key: "action", Label: "Action"},
					{Key: "slug", Label: "Slug"},
					{Key: "title", Label: "Title"},
					{Key: "status", Label: "Status"},
					{Key: "errors", Label: "Errors"},
				},
				Title:      fmt.Sprintf("Import Preview (%s)", strAny(preview["id"])),
				PlainField: "id",
			})
			return nil
		},
	}
	previewCmd.Flags().StringVar(&pPolicy, "policy", "skip", "Duplicate handling policy: skip, update, or error.")
	previewCmd.Flags().StringVar(&pDefStatus, "default-status", "draft", "Default status: draft or published.")

	commitCmd := &cobra.Command{
		Use:   "commit <preview_id>",
		Short: "Commit a previously created import preview via POST /api/admin/imports/<id>/commit.",
		Args:  cobra.ExactArgs(1),
		RunE: func(_ *cobra.Command, args []string) error {
			ctx := rt.Ctx
			pid := args[0]
			counts, err := ctx.RequestJSON("wiki", "POST", "/api/admin/imports/"+pid+"/commit", httpclient.RequestOptions{RequireAuth: true})
			if err != nil {
				return err
			}
			ctx.Emit(counts, output.EmitOptions{Title: fmt.Sprintf("Import Committed (%s)", pid)})
			return nil
		},
	}

	var rPolicy, rDefStatus string
	runCmd := &cobra.Command{
		Use:   "run <files...>",
		Short: "Preview files, display summary/errors, verify canCommit, confirm, and commit.",
		Args:  cobra.MinimumNArgs(1),
		RunE: func(_ *cobra.Command, args []string) error {
			ctx := rt.Ctx
			preview, err := runWikiImportPreviewRequest(ctx, args, rPolicy, rDefStatus)
			if err != nil {
				return err
			}
			counts, _ := preview["counts"].(map[string]any)
			cCreate, _ := intVal(counts["create"])
			cUpdate, _ := intVal(counts["update"])
			cSkip, _ := intVal(counts["skip"])
			cError, _ := intVal(counts["error"])
			if !ctx.Quiet {
				fmt.Fprintf(
					ctx.errWriter(),
					"Import preview %s: create=%d, update=%d, skip=%d, error=%d, canCommit=%t\n",
					strAny(preview["id"]), cCreate, cUpdate, cSkip, cError, boolVal(preview["canCommit"]),
				)
				for _, row := range mapRowsFromKey(preview, "rows") {
					if strAny(row["action"]) == "error" {
						var errStrs []string
						if errs, ok := row["errors"].([]any); ok {
							for _, e := range errs {
								errStrs = append(errStrs, strAny(e))
							}
						}
						fmt.Fprintf(ctx.errWriter(), "  [error] %s row %s: %s\n", strAny(row["file"]), strAny(row["row"]), strings.Join(errStrs, "; "))
					}
				}
			}
			if !boolVal(preview["canCommit"]) {
				if cError > 0 {
					return clierr.WithPayload(
						fmt.Sprintf("Import preview contains %d validation error(s); cannot commit.", cError),
						clierr.Usage, "", preview,
					)
				}
				return clierr.WithPayload(
					"Import preview has no creatable or updatable records (canCommit=false).",
					clierr.Usage, "", preview,
				)
			}
			if ctx.DryRun {
				ctx.Emit(map[string]any{"preview": preview, "committed": false, "dryRun": true}, output.EmitOptions{Title: "Import Dry Run"})
				return nil
			}
			pid := strAny(preview["id"])
			if pid == "" {
				return clierr.WithPayload("Import preview response missing 'id'.", clierr.Error, "", preview)
			}
			if err := ctx.ConfirmOrAbort(fmt.Sprintf("Commit import %s (create=%d, update=%d, skip=%d)?", pid, cCreate, cUpdate, cSkip)); err != nil {
				return err
			}
			commitCounts, err := ctx.RequestJSON("wiki", "POST", "/api/admin/imports/"+pid+"/commit", httpclient.RequestOptions{RequireAuth: true})
			if err != nil {
				return err
			}
			ctx.Emit(
				map[string]any{
					"id":        pid,
					"committed": true,
					"counts":    commitCounts,
					"preview":   preview,
				},
				output.EmitOptions{Title: fmt.Sprintf("Import Completed (%s)", pid), PlainField: "id"},
			)
			return nil
		},
	}
	runCmd.Flags().StringVar(&rPolicy, "policy", "skip", "Duplicate handling policy: skip, update, or error.")
	runCmd.Flags().StringVar(&rDefStatus, "default-status", "draft", "Default status: draft or published.")

	impCmd.AddCommand(previewCmd, commitCmd, runCmd)
	return impCmd
}
