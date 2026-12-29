package cli

import (
	"bytes"
	"encoding/json"
	"fmt"
	"net/url"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"

	"github.com/spf13/cobra"

	clierr "github.com/letsfuckuestc/fuckuestc-cli/go/internal/errors"
	"github.com/letsfuckuestc/fuckuestc-cli/go/internal/httpclient"
	"github.com/letsfuckuestc/fuckuestc-cli/go/internal/output"
)

var (
	threadListColumns = []output.Column{
		{Key: "thread_id", Label: "Thread ID"},
		{Key: "forum_name", Label: "Forum"},
		{Key: "subject", Label: "Subject"},
		{Key: "author", Label: "Author"},
		{Key: "reply_count", Label: "Replies"},
		{Key: "latest_post_at", Label: "Latest Post"},
	}
	validDiscoverySorts   = map[string]bool{"latest": true, "created": true, "hot": true}
	validLatestSorts      = map[string]bool{"latest": true, "created": true}
	validHotWindows       = map[string]bool{"now": true, "7d": true, "30d": true, "all": true}
	validMediaURLKinds    = map[string]bool{"emoji": true, "avatar": true, "default_avatar": true}
	validMediaDLKinds     = map[string]bool{"emoji": true, "avatar": true}
	validBookmarkTypes    = map[string]bool{"all": true, "thread": true, "floor": true}
	validBulkActions      = map[string]bool{"delete": true, "pin": true, "unpin": true, "add_tags": true, "remove_tags": true}
	validThreadMediaOrder = map[string]bool{"asc": true, "desc": true, "hot": true}
)

func checkNotIncomplete(data any, label string) error {
	m, ok := data.(map[string]any)
	if !ok {
		return nil
	}
	if boolVal(m["timed_out"]) || boolVal(m["partial"]) {
		warning := strings.TrimSpace(strAny(m["warning"]))
		if warning == "" {
			warning = fmt.Sprintf("%s timed out or returned partial results; narrow your query or retry.", label)
		}
		return clierr.WithPayload(
			warning,
			clierr.Incomplete,
			"Narrow filters/keywords or retry when database load is lower.",
			data,
		)
	}
	return nil
}

func splitCSV(raw string) []string {
	var out []string
	for _, p := range strings.Split(raw, ",") {
		if s := strings.TrimSpace(p); s != "" {
			out = append(out, s)
		}
	}
	return out
}

func parsePositiveIntList(rawValues []string, optionName string) ([]int, error) {
	var out []int
	seen := map[int]bool{}
	for _, raw := range rawValues {
		for _, tok := range splitCSV(raw) {
			v, err := strconv.Atoi(tok)
			if err != nil {
				return nil, clierr.New(fmt.Sprintf("Invalid integer '%s' in %s.", tok, optionName), clierr.Usage)
			}
			if v <= 0 {
				return nil, clierr.New(fmt.Sprintf("%s values must be positive integers (got '%s').", optionName, tok), clierr.Usage)
			}
			if !seen[v] {
				seen[v] = true
				out = append(out, v)
			}
		}
	}
	return out, nil
}

func toMapSlice(v any) []map[string]any {
	switch s := v.(type) {
	case []map[string]any:
		return s
	case []any:
		out := make([]map[string]any, 0, len(s))
		for _, item := range s {
			if m, ok := item.(map[string]any); ok {
				out = append(out, m)
			}
		}
		return out
	default:
		return nil
	}
}

func mapRowsFromKey(data any, keys ...string) []map[string]any {
	if rows := toMapSlice(data); rows != nil {
		return rows
	}
	if m, ok := data.(map[string]any); ok {
		for _, k := range keys {
			if rows := toMapSlice(m[k]); rows != nil {
				return rows
			}
		}
	}
	return []map[string]any{}
}

func boolVal(v any) bool {
	b, ok := v.(bool)
	return ok && b
}

func strAny(v any) string {
	if v == nil {
		return ""
	}
	switch x := v.(type) {
	case string:
		return x
	case json.Number:
		return x.String()
	default:
		return fmt.Sprint(v)
	}
}

func intVal(v any) (int, bool) {
	switch x := v.(type) {
	case int:
		return x, true
	case int64:
		return int(x), true
	case json.Number:
		if strings.ContainsAny(x.String(), ".eE") {
			return 0, false
		}
		i, err := x.Int64()
		return int(i), err == nil
	case float64:
		if x == float64(int(x)) {
			return int(x), true
		}
		return 0, false
	default:
		return 0, false
	}
}

func isStrictInt(v any) bool {
	_, ok := intVal(v)
	return ok
}

func downloadBBSAsset(ctx *CliContext, path, outputPath string, params url.Values) (map[string]any, error) {
	resp, err := ctx.Request("bbs", "GET", path, httpclient.RequestOptions{
		Params:          params,
		RequireAuth:     true,
		FollowRedirects: true,
	})
	if err != nil {
		return nil, err
	}
	dest := expandUserPath(outputPath)
	if err := os.MkdirAll(filepath.Dir(dest), 0o755); err != nil {
		return nil, clierr.New(fmt.Sprintf("Failed to create parent directory for '%s': %v", dest, err), clierr.Error)
	}
	if err := os.WriteFile(dest, resp.Body, 0o644); err != nil {
		return nil, clierr.New(fmt.Sprintf("Failed to write '%s': %v", dest, err), clierr.Error)
	}
	return map[string]any{
		"ok":           true,
		"path":         dest,
		"bytes":        len(resp.Body),
		"content_type": resp.Headers.Get("Content-Type"),
	}, nil
}

func newBBSCmd(rt *AppRuntime) *cobra.Command {
	bbsCmd := &cobra.Command{
		Use:   "bbs",
		Short: "Browse, search, download attachments, and manage bookmarks/progress on bbs.fuckuestc.com.",
	}

	// bbs health
	healthCmd := &cobra.Command{
		Use:   "health",
		Short: "Check BBS archive health via GET /mcp/health.",
		Args:  cobra.NoArgs,
		RunE: func(_ *cobra.Command, _ []string) error {
			ctx := rt.Ctx
			data, err := ctx.RequestJSON("bbs", "GET", "/mcp/health", httpclient.RequestOptions{RequireAuth: false})
			if err != nil {
				return err
			}
			ctx.Emit(data, output.EmitOptions{Title: "BBS Health", PlainField: "status"})
			return nil
		},
	}

	// bbs latest
	var latestPage, latestLimit, latestForumID int
	var latestSort string
	var latestFilterAds, latestCards bool
	latestCmd := &cobra.Command{
		Use:   "latest",
		Short: "List latest threads via GET /api/latest.",
		Args:  cobra.NoArgs,
		RunE: func(cmd *cobra.Command, _ []string) error {
			ctx := rt.Ctx
			if latestPage < 1 {
				return clierr.New("--page must be >= 1.", clierr.Usage)
			}
			if latestLimit < 1 || latestLimit > 100 {
				return clierr.New("--limit must be between 1 and 100.", clierr.Usage)
			}
			normSort := strings.ToLower(strings.TrimSpace(latestSort))
			if !validLatestSorts[normSort] {
				return clierr.New(fmt.Sprintf("Invalid --sort '%s'. Must be one of: latest, created.", latestSort), clierr.Usage)
			}
			params := url.Values{
				"page":  {strconv.Itoa(latestPage)},
				"limit": {strconv.Itoa(latestLimit)},
				"sort":  {normSort},
			}
			if cmd.Flags().Changed("forum-id") {
				if latestForumID < 1 {
					return clierr.New("--forum-id must be >= 1.", clierr.Usage)
				}
				params.Set("forum_id", strconv.Itoa(latestForumID))
			}
			if latestFilterAds {
				params.Set("filter_ads", "1")
			}
			if latestCards {
				params.Set("cards", "1")
			}
			data, err := ctx.RequestJSON("bbs", "GET", "/api/latest", httpclient.RequestOptions{
				Params:      params,
				RequireAuth: true,
			})
			if err != nil {
				return err
			}
			rows := mapRowsFromKey(data, "items")
			ctx.EmitCollection(data, rows, output.EmitOptions{
				Columns:    threadListColumns,
				Title:      "Latest Threads",
				PlainField: "thread_id",
			})
			return nil
		},
	}
	latestCmd.Flags().IntVar(&latestPage, "page", 1, "Page number (1-indexed).")
	latestCmd.Flags().IntVar(&latestLimit, "limit", 20, "Items per page.")
	latestCmd.Flags().IntVar(&latestForumID, "forum-id", 0, "Filter by forum ID.")
	latestCmd.Flags().StringVar(&latestSort, "sort", "latest", "Sort order: latest or created.")
	latestCmd.Flags().BoolVar(&latestFilterAds, "filter-ads", false, "Filter ad/trade threads.")
	latestCmd.Flags().BoolVar(&latestCards, "cards", false, "Include hydrated card previews.")

	// bbs hot
	var hotWindow string
	hotCmd := &cobra.Command{
		Use:   "hot",
		Short: "List hot threads via GET /api/hot.",
		Args:  cobra.NoArgs,
		RunE: func(_ *cobra.Command, _ []string) error {
			ctx := rt.Ctx
			normWin := strings.ToLower(strings.TrimSpace(hotWindow))
			if !validHotWindows[normWin] {
				return clierr.New(fmt.Sprintf("Invalid --window '%s'. Must be one of: now, 7d, 30d, all.", hotWindow), clierr.Usage)
			}
			data, err := ctx.RequestJSON("bbs", "GET", "/api/hot", httpclient.RequestOptions{
				Params:      url.Values{"window": {normWin}},
				RequireAuth: true,
			})
			if err != nil {
				return err
			}
			rows := mapRowsFromKey(data, "items", "threads")
			ctx.EmitCollection(data, rows, output.EmitOptions{
				Columns:    threadListColumns,
				Title:      fmt.Sprintf("Hot Threads (%s)", normWin),
				PlainField: "thread_id",
			})
			return nil
		},
	}
	hotCmd.Flags().StringVar(&hotWindow, "window", "now", "Time window: now, 7d, 30d, or all.")

	// bbs forums
	var forumsLimit, forumsOffset int
	forumsCmd := &cobra.Command{
		Use:   "forums",
		Short: "List public archived forum boards via GET /api/forums.",
		Args:  cobra.NoArgs,
		RunE: func(_ *cobra.Command, _ []string) error {
			ctx := rt.Ctx
			if forumsLimit < 1 || forumsLimit > 100 {
				return clierr.New("--limit must be between 1 and 100.", clierr.Usage)
			}
			if forumsOffset < 0 {
				return clierr.New("--offset must be >= 0.", clierr.Usage)
			}
			data, err := ctx.RequestJSON("bbs", "GET", "/api/forums", httpclient.RequestOptions{
				Params:      url.Values{"limit": {strconv.Itoa(forumsLimit)}, "offset": {strconv.Itoa(forumsOffset)}},
				RequireAuth: true,
			})
			if err != nil {
				return err
			}
			if err := checkNotIncomplete(data, "Forum discovery"); err != nil {
				return err
			}
			rows := mapRowsFromKey(data, "forums")
			ctx.EmitCollection(data, rows, output.EmitOptions{
				Columns: []output.Column{
					{Key: "forum_id", Label: "Forum ID"},
					{Key: "forum_name", Label: "Name"},
					{Key: "thread_count", Label: "Threads"},
					{Key: "reply_count", Label: "Replies"},
					{Key: "latest_post_at", Label: "Latest Post"},
				},
				Title:      "BBS Forums",
				PlainField: "forum_id",
			})
			return nil
		},
	}
	forumsCmd.Flags().IntVar(&forumsLimit, "limit", 100, "Maximum forums to return.")
	forumsCmd.Flags().IntVar(&forumsOffset, "offset", 0, "Pagination offset.")

	// bbs forum threads
	forumCmd := &cobra.Command{
		Use:   "forum",
		Short: "Inspect threads within a specific BBS forum board.",
	}
	var ftSort string
	var ftLimit, ftOffset int
	forumThreadsCmd := &cobra.Command{
		Use:   "threads <fid>",
		Short: "List threads in a specific forum board via GET /api/forums/<fid>/threads.",
		Args:  cobra.ExactArgs(1),
		RunE: func(_ *cobra.Command, args []string) error {
			ctx := rt.Ctx
			fid, err := strconv.Atoi(args[0])
			if err != nil || fid < 1 {
				return clierr.New(fmt.Sprintf("Invalid forum ID '%s': must be positive integer.", args[0]), clierr.Usage)
			}
			normSort := strings.ToLower(strings.TrimSpace(ftSort))
			if !validDiscoverySorts[normSort] {
				return clierr.New(fmt.Sprintf("Invalid --sort '%s'. Must be one of: latest, created, hot.", ftSort), clierr.Usage)
			}
			if ftLimit < 1 || ftLimit > 100 {
				return clierr.New("--limit must be between 1 and 100.", clierr.Usage)
			}
			if ftOffset < 0 {
				return clierr.New("--offset must be >= 0.", clierr.Usage)
			}
			data, err := ctx.RequestJSON("bbs", "GET", fmt.Sprintf("/api/forums/%d/threads", fid), httpclient.RequestOptions{
				Params: url.Values{
					"sort":   {normSort},
					"limit":  {strconv.Itoa(ftLimit)},
					"offset": {strconv.Itoa(ftOffset)},
				},
				RequireAuth: true,
			})
			if err != nil {
				return err
			}
			if err := checkNotIncomplete(data, "Forum thread listing"); err != nil {
				return err
			}
			rows := mapRowsFromKey(data, "threads")
			ctx.EmitCollection(data, rows, output.EmitOptions{
				Columns:    threadListColumns,
				Title:      fmt.Sprintf("Forum #%d Threads", fid),
				PlainField: "thread_id",
			})
			return nil
		},
	}
	forumThreadsCmd.Flags().StringVar(&ftSort, "sort", "latest", "Sort order: latest, created, or hot.")
	forumThreadsCmd.Flags().IntVar(&ftLimit, "limit", 20, "Maximum threads to return.")
	forumThreadsCmd.Flags().IntVar(&ftOffset, "offset", 0, "Pagination offset.")
	forumCmd.AddCommand(forumThreadsCmd)

	// bbs thread subgroup (read + media)
	threadCmd := &cobra.Command{
		Use:   "thread",
		Short: "Read archived BBS threads (paginated excerpts or full stitched posts).",
	}
	threadCmd.AddCommand(newBBSThreadReadCmd(rt), newBBSThreadMediaCmd(rt))

	// bbs attachment subgroup
	attachmentCmd := &cobra.Command{
		Use:   "attachment",
		Short: "Inspect or download archived BBS attachments.",
	}
	var attInfoVerify bool
	attInfoCmd := &cobra.Command{
		Use:   "info <aid>",
		Short: "Resolve attachment metadata and viewer URL via GET /api/attachment/<aid>.",
		Args:  cobra.ExactArgs(1),
		RunE: func(_ *cobra.Command, args []string) error {
			ctx := rt.Ctx
			aid, err := strconv.Atoi(args[0])
			if err != nil || aid < 1 {
				return clierr.New(fmt.Sprintf("Invalid attachment ID '%s': must be >= 1.", args[0]), clierr.Usage)
			}
			var params url.Values
			if attInfoVerify {
				params = url.Values{"verify": {"1"}}
			}
			data, err := ctx.RequestJSON("bbs", "GET", fmt.Sprintf("/api/attachment/%d", aid), httpclient.RequestOptions{
				Params:      params,
				RequireAuth: true,
			})
			if err != nil {
				return err
			}
			ctx.Emit(data, output.EmitOptions{Title: fmt.Sprintf("Attachment #%d", aid), PlainField: "url"})
			return nil
		},
	}
	attInfoCmd.Flags().BoolVar(&attInfoVerify, "verify", false, "Verify remote storage availability.")

	var attDLOut string
	var attDLPreview, attDLVerify bool
	attDLCmd := &cobra.Command{
		Use:   "download <aid>",
		Short: "Download an attachment following presigned 302 redirects safely.",
		Args:  cobra.ExactArgs(1),
		RunE: func(_ *cobra.Command, args []string) error {
			ctx := rt.Ctx
			aid, err := strconv.Atoi(args[0])
			if err != nil || aid < 1 {
				return clierr.New(fmt.Sprintf("Invalid attachment ID '%s': must be >= 1.", args[0]), clierr.Usage)
			}
			if strings.TrimSpace(attDLOut) == "" {
				return clierr.New("Missing required option -o/--output.", clierr.Usage)
			}
			endpoint := fmt.Sprintf("/attachment/%d", aid)
			if attDLPreview {
				endpoint = fmt.Sprintf("/attachment-preview/%d", aid)
			}
			var params url.Values
			if attDLVerify {
				params = url.Values{"verify": {"1"}}
			}
			res, err := downloadBBSAsset(ctx, endpoint, attDLOut, params)
			if err != nil {
				return err
			}
			res["attachment_id"] = aid
			res["preview"] = attDLPreview
			ctx.Emit(res, output.EmitOptions{Title: fmt.Sprintf("Downloaded Attachment #%d", aid), PlainField: "path"})
			return nil
		},
	}
	attDLCmd.Flags().StringVarP(&attDLOut, "output", "o", "", "Destination file path.")
	attDLCmd.Flags().BoolVar(&attDLPreview, "preview", false, "Download preview variant (/attachment-preview/<aid>).")
	attDLCmd.Flags().BoolVar(&attDLVerify, "verify", false, "Verify remote storage availability.")
	_ = attDLCmd.MarkFlagRequired("output")
	attachmentCmd.AddCommand(attInfoCmd, attDLCmd)

	// bbs media subgroup
	mediaCmd := &cobra.Command{
		Use:   "media",
		Short: "Resolve or download archived emoji and avatar media.",
	}
	var mediaURLVerify bool
	mediaURLCmd := &cobra.Command{
		Use:   "url <kind> <key>",
		Short: "Resolve remote media URL via GET /api/media/<kind>/<key>.",
		Args:  cobra.ExactArgs(2),
		RunE: func(_ *cobra.Command, args []string) error {
			ctx := rt.Ctx
			normKind := strings.ToLower(strings.TrimSpace(args[0]))
			if !validMediaURLKinds[normKind] {
				return clierr.New(fmt.Sprintf("Invalid media kind '%s'. Must be one of: emoji, avatar, default_avatar.", args[0]), clierr.Usage)
			}
			key := args[1]
			var params url.Values
			if mediaURLVerify {
				params = url.Values{"verify": {"1"}}
			}
			data, err := ctx.RequestJSON("bbs", "GET", fmt.Sprintf("/api/media/%s/%s", normKind, key), httpclient.RequestOptions{
				Params:      params,
				RequireAuth: true,
			})
			if err != nil {
				return err
			}
			ctx.Emit(data, output.EmitOptions{Title: fmt.Sprintf("Media URL (%s/%s)", normKind, key), PlainField: "url"})
			return nil
		},
	}
	mediaURLCmd.Flags().BoolVar(&mediaURLVerify, "verify", false, "Verify remote storage availability.")

	var mediaDLOut string
	var mediaDLVerify bool
	mediaDLCmd := &cobra.Command{
		Use:   "download <kind> <key>",
		Short: "Download an emoji or avatar asset to disk.",
		Args:  cobra.ExactArgs(2),
		RunE: func(_ *cobra.Command, args []string) error {
			ctx := rt.Ctx
			normKind := strings.ToLower(strings.TrimSpace(args[0]))
			if !validMediaDLKinds[normKind] {
				return clierr.New(fmt.Sprintf("Invalid media kind '%s'. Must be 'emoji' or 'avatar'.", args[0]), clierr.Usage)
			}
			key := args[1]
			endpoint := "/avatar/" + key
			if normKind == "emoji" {
				endpoint = "/emoji/" + key
			}
			var params url.Values
			if mediaDLVerify {
				params = url.Values{"verify": {"1"}}
			}
			res, err := downloadBBSAsset(ctx, endpoint, mediaDLOut, params)
			if err != nil {
				return err
			}
			res["kind"] = normKind
			res["key"] = key
			ctx.Emit(res, output.EmitOptions{Title: fmt.Sprintf("Downloaded %s %s", normKind, key), PlainField: "path"})
			return nil
		},
	}
	mediaDLCmd.Flags().StringVarP(&mediaDLOut, "output", "o", "", "Destination file path.")
	mediaDLCmd.Flags().BoolVar(&mediaDLVerify, "verify", false, "Verify remote storage availability.")
	_ = mediaDLCmd.MarkFlagRequired("output")
	mediaCmd.AddCommand(mediaURLCmd, mediaDLCmd)

	// bbs bookmark subgroup
	bookmarkCmd := newBBSBookmarkCmd(rt)
	// bbs progress subgroup
	progressCmd := newBBSProgressCmd(rt)

	bbsCmd.AddCommand(
		healthCmd,
		latestCmd,
		hotCmd,
		forumsCmd,
		forumCmd,
		newBBSSearchCmd(rt),
		threadCmd,
		attachmentCmd,
		mediaCmd,
		bookmarkCmd,
		progressCmd,
	)
	return bbsCmd
}

func newBBSThreadMediaCmd(rt *AppRuntime) *cobra.Command {
	var onlyOP, allPages bool
	var author, order, cursor string
	var authorID, limit int

	cmd := &cobra.Command{
		Use:   "media <tid>",
		Short: "List image attachments in a thread via GET /api/thread/<tid>/media.",
		Args:  cobra.ExactArgs(1),
		RunE: func(cmd *cobra.Command, args []string) error {
			ctx := rt.Ctx
			tid, err := strconv.Atoi(args[0])
			if err != nil || tid < 1 {
				return clierr.New(fmt.Sprintf("Invalid thread ID '%s': must be >= 1.", args[0]), clierr.Usage)
			}
			normOrder := strings.ToLower(strings.TrimSpace(order))
			if !validThreadMediaOrder[normOrder] {
				return clierr.New(fmt.Sprintf("Invalid --order '%s'. Must be one of: asc, desc, hot.", order), clierr.Usage)
			}
			if limit < 1 || limit > 120 {
				return clierr.New("--limit must be between 1 and 120.", clierr.Usage)
			}
			buildParams := func(cur string) url.Values {
				p := url.Values{"order": {normOrder}, "limit": {strconv.Itoa(limit)}}
				if onlyOP {
					p.Set("only_op", "1")
				}
				if strings.TrimSpace(author) != "" {
					p.Set("author", strings.TrimSpace(author))
				}
				if cmd.Flags().Changed("author-id") && authorID > 0 {
					p.Set("author_id", strconv.Itoa(authorID))
				}
				if cur != "" {
					p.Set("cursor", cur)
				}
				return p
			}
			cols := []output.Column{
				{Key: "sequence_no", Label: "Floor"},
				{Key: "attachment_id", Label: "Attachment ID"},
				{Key: "alt", Label: "Filename"},
				{Key: "orig_label", Label: "Size"},
				{Key: "author", Label: "Author"},
				{Key: "orig_url", Label: "URL"},
			}
			first, err := ctx.RequestJSON("bbs", "GET", fmt.Sprintf("/api/thread/%d/media", tid), httpclient.RequestOptions{
				Params:      buildParams(cursor),
				RequireAuth: true,
			})
			if err != nil {
				return err
			}
			firstMap, isMap := first.(map[string]any)
			if !allPages || !isMap {
				items := mapRowsFromKey(first, "items")
				ctx.EmitCollection(first, items, output.EmitOptions{
					Columns:    cols,
					Title:      fmt.Sprintf("Thread #%d Media", tid),
					PlainField: "attachment_id",
				})
				return nil
			}
			allItems := mapRowsFromKey(firstMap, "items")
			last := firstMap
			seen := map[string]bool{}
			for boolVal(last["has_more"]) {
				nxt := strings.TrimSpace(strAny(last["next_cursor"]))
				if nxt == "" || seen[nxt] {
					break
				}
				seen[nxt] = true
				pd, err := ctx.RequestJSON("bbs", "GET", fmt.Sprintf("/api/thread/%d/media", tid), httpclient.RequestOptions{
					Params:      buildParams(nxt),
					RequireAuth: true,
				})
				if err != nil {
					return err
				}
				pm, ok := pd.(map[string]any)
				if !ok {
					break
				}
				allItems = append(allItems, mapRowsFromKey(pm, "items")...)
				last = pm
			}
			merged := map[string]any{}
			for k, v := range last {
				merged[k] = v
			}
			merged["has_more"] = false
			merged["next_cursor"] = nil
			merged["items"] = allItems
			ctx.EmitCollection(merged, allItems, output.EmitOptions{
				Columns:    cols,
				Title:      fmt.Sprintf("Thread #%d Media", tid),
				PlainField: "attachment_id",
			})
			return nil
		},
	}
	cmd.Flags().BoolVar(&onlyOP, "only-op", false, "Only include image attachments posted by OP.")
	cmd.Flags().StringVar(&author, "author", "", "Filter by author username.")
	cmd.Flags().IntVar(&authorID, "author-id", 0, "Filter by author UID.")
	cmd.Flags().StringVar(&order, "order", "asc", "Floor order: asc, desc, or hot.")
	cmd.Flags().IntVar(&limit, "limit", 60, "Images per page (1-120).")
	cmd.Flags().StringVar(&cursor, "cursor", "", "Pagination cursor from previous response.")
	cmd.Flags().BoolVar(&allPages, "all", false, "Fetch all cursor pages for this thread.")
	return cmd
}

func newBBSBookmarkCmd(rt *AppRuntime) *cobra.Command {
	bmCmd := &cobra.Command{
		Use:   "bookmark",
		Short: "Manage personal BBS bookmarks, notes, pins, and tags.",
	}

	// bookmark list
	var bmType, bmQ, bmSort, bmTag string
	var bmPinned bool
	listCmd := &cobra.Command{
		Use:   "list",
		Short: "List structured BBS bookmarks via GET /bookmarks/export?format=json.",
		Args:  cobra.NoArgs,
		RunE: func(_ *cobra.Command, _ []string) error {
			ctx := rt.Ctx
			normType := strings.ToLower(strings.TrimSpace(bmType))
			if !validBookmarkTypes[normType] {
				return clierr.New(fmt.Sprintf("Invalid --type '%s'. Must be one of: all, thread, floor.", bmType), clierr.Usage)
			}
			params := url.Values{"format": {"json"}, "type": {normType}, "sort": {bmSort}}
			if strings.TrimSpace(bmQ) != "" {
				params.Set("q", strings.TrimSpace(bmQ))
			}
			if bmPinned {
				params.Set("pinned", "1")
			}
			if strings.TrimSpace(bmTag) != "" {
				params.Set("tag", strings.TrimSpace(bmTag))
			}
			data, err := ctx.RequestJSON("bbs", "GET", "/bookmarks/export", httpclient.RequestOptions{
				Params:      params,
				RequireAuth: true,
			})
			if err != nil {
				return err
			}
			rows := mapRowsFromKey(data, "bookmarks")
			ctx.EmitCollection(data, rows, output.EmitOptions{
				Columns: []output.Column{
					{Key: "thread_id", Label: "Thread ID"},
					{Key: "source_post_id", Label: "Post ID"},
					{Key: "type", Label: "Type"},
					{Key: "pinned", Label: "Pinned"},
					{Key: "title", Label: "Title"},
					{Key: "author", Label: "Author"},
					{Key: "tags", Label: "Tags"},
					{Key: "note", Label: "Note"},
				},
				Title:      "BBS Bookmarks",
				PlainField: "thread_id",
			})
			return nil
		},
	}
	listCmd.Flags().StringVar(&bmType, "type", "all", "Filter type: all, thread, or floor.")
	listCmd.Flags().StringVar(&bmQ, "q", "", "Filter bookmarks by keyword.")
	listCmd.Flags().StringVar(&bmSort, "sort", "pinned_newest", "Bookmark sort order.")
	listCmd.Flags().BoolVar(&bmPinned, "pinned", false, "Only list pinned bookmarks.")
	listCmd.Flags().StringVar(&bmTag, "tag", "", "Filter by tag name.")

	// bookmark export (NOTE: owns local --format, does NOT own -f!)
	var expFormat, expType, expQ, expSort, expTag, expOut string
	var expPinned bool
	exportCmd := &cobra.Command{
		Use:   "export",
		Short: "Export BBS bookmarks in JSON or Markdown via GET /bookmarks/export.",
		Args:  cobra.NoArgs,
		RunE: func(cmd *cobra.Command, _ []string) error {
			ctx := rt.Ctx
			normFmt := strings.ToLower(strings.TrimSpace(expFormat))
			if normFmt == "md" {
				normFmt = "markdown"
			}
			if normFmt != "json" && normFmt != "markdown" {
				return clierr.New(fmt.Sprintf("Invalid --format '%s'. Must be 'json' or 'markdown'.", expFormat), clierr.Usage)
			}
			normType := strings.ToLower(strings.TrimSpace(expType))
			if !validBookmarkTypes[normType] {
				return clierr.New(fmt.Sprintf("Invalid --type '%s'. Must be one of: all, thread, floor.", expType), clierr.Usage)
			}
			params := url.Values{"format": {normFmt}, "type": {normType}, "sort": {expSort}}
			if strings.TrimSpace(expQ) != "" {
				params.Set("q", strings.TrimSpace(expQ))
			}
			if expPinned {
				params.Set("pinned", "1")
			}
			if strings.TrimSpace(expTag) != "" {
				params.Set("tag", strings.TrimSpace(expTag))
			}
			resp, err := ctx.Request("bbs", "GET", "/bookmarks/export", httpclient.RequestOptions{
				Params:      params,
				RequireAuth: true,
			})
			if err != nil {
				return err
			}
			if cmd.Flags().Changed("output") && expOut != "" {
				dest := expandUserPath(expOut)
				if err := os.MkdirAll(filepath.Dir(dest), 0o755); err != nil {
					return clierr.New(fmt.Sprintf("Failed to create parent directory: %v", err), clierr.Error)
				}
				if err := os.WriteFile(dest, resp.Body, 0o644); err != nil {
					return clierr.New(fmt.Sprintf("Failed to write export file: %v", err), clierr.Error)
				}
				ctx.Emit(
					map[string]any{"ok": true, "format": normFmt, "path": dest, "bytes": len(resp.Body)},
					output.EmitOptions{Title: "Exported BBS Bookmarks", PlainField: "path"},
				)
				return nil
			}
			if normFmt == "json" {
				parsed, err := resp.JSON()
				if err != nil {
					return clierr.New("Invalid JSON response from bookmark export.", clierr.Error)
				}
				ctx.Emit(parsed, output.EmitOptions{Title: "BBS Bookmarks Export"})
				return nil
			}
			text := string(resp.Body)
			if ctx.IsJSON {
				ctx.Emit(map[string]any{"format": "markdown", "content": text}, output.EmitOptions{})
			} else {
				ctx.Emit(map[string]any{"content": text}, output.EmitOptions{PlainField: "content", MarkdownText: text, HasMarkdown: true})
			}
			return nil
		},
	}
	exportCmd.Flags().StringVar(&expFormat, "format", "json", "Export format: json or markdown.")
	exportCmd.Flags().StringVar(&expType, "type", "all", "Filter type: all, thread, or floor.")
	exportCmd.Flags().StringVar(&expQ, "q", "", "Filter bookmarks by keyword.")
	exportCmd.Flags().StringVar(&expSort, "sort", "pinned_newest", "Bookmark sort order.")
	exportCmd.Flags().BoolVar(&expPinned, "pinned", false, "Only export pinned bookmarks.")
	exportCmd.Flags().StringVar(&expTag, "tag", "", "Filter by tag name.")
	exportCmd.Flags().StringVarP(&expOut, "output", "o", "", "Output file path.")

	// bookmark state
	var stateTIDs string
	stateCmd := &cobra.Command{
		Use:   "state",
		Short: "Query bookmark state keys via GET /api/bookmarks/state.",
		Args:  cobra.NoArgs,
		RunE: func(_ *cobra.Command, _ []string) error {
			ctx := rt.Ctx
			var params url.Values
			if strings.TrimSpace(stateTIDs) != "" {
				params = url.Values{"thread_ids": {strings.TrimSpace(stateTIDs)}}
			}
			data, err := ctx.RequestJSON("bbs", "GET", "/api/bookmarks/state", httpclient.RequestOptions{
				Params:      params,
				RequireAuth: true,
			})
			if err != nil {
				return err
			}
			ctx.Emit(data, output.EmitOptions{Title: "BBS Bookmark State"})
			return nil
		},
	}
	stateCmd.Flags().StringVar(&stateTIDs, "thread-ids", "", "Comma-separated thread IDs.")

	// bookmark toggle
	var togglePostID string
	toggleCmd := &cobra.Command{
		Use:   "toggle <thread_id>",
		Short: "Toggle a thread or floor bookmark via POST /api/bookmarks/toggle.",
		Args:  cobra.ExactArgs(1),
		RunE: func(_ *cobra.Command, args []string) error {
			ctx := rt.Ctx
			tid, err := strconv.Atoi(args[0])
			if err != nil || tid < 1 {
				return clierr.New(fmt.Sprintf("Invalid thread ID '%s': must be >= 1.", args[0]), clierr.Usage)
			}
			data, err := ctx.RequestJSON("bbs", "POST", "/api/bookmarks/toggle", httpclient.RequestOptions{
				JSONBody:    map[string]any{"thread_id": tid, "source_post_id": strings.TrimSpace(togglePostID)},
				RequireAuth: true,
			})
			if err != nil {
				return err
			}
			ctx.Emit(data, output.EmitOptions{Title: "Bookmark Toggled"})
			return nil
		},
	}
	toggleCmd.Flags().StringVar(&togglePostID, "post-id", "", "Optional source_post_id for floor bookmark.")

	// bookmark meta
	var metaPostID, metaNote, metaTags string
	var metaPin, metaUnpin bool
	metaCmd := &cobra.Command{
		Use:   "meta <thread_id>",
		Short: "Update bookmark note, pin status, or tags via POST /api/bookmarks/meta.",
		Args:  cobra.ExactArgs(1),
		RunE: func(cmd *cobra.Command, args []string) error {
			ctx := rt.Ctx
			tid, err := strconv.Atoi(args[0])
			if err != nil || tid < 1 {
				return clierr.New(fmt.Sprintf("Invalid thread ID '%s': must be >= 1.", args[0]), clierr.Usage)
			}
			hasNote := cmd.Flags().Changed("note")
			hasPin := cmd.Flags().Changed("pin")
			hasUnpin := cmd.Flags().Changed("unpin")
			hasTags := cmd.Flags().Changed("tags")
			if hasPin && hasUnpin {
				return clierr.New("Cannot specify both --pin and --unpin.", clierr.Usage)
			}
			if !hasNote && !hasPin && !hasUnpin && !hasTags {
				return clierr.New("Provide at least one metadata update option: --note, --pin/--unpin, or --tags.", clierr.Usage)
			}
			body := map[string]any{
				"thread_id":      tid,
				"source_post_id": strings.TrimSpace(metaPostID),
			}
			if hasNote {
				body["note"] = metaNote
			}
			if hasPin {
				body["pinned"] = metaPin
			} else if hasUnpin {
				body["pinned"] = !metaUnpin
			}
			if hasTags {
				tags := splitCSV(metaTags)
				if tags == nil {
					tags = []string{}
				}
				body["tags"] = tags
			}
			data, err := ctx.RequestJSON("bbs", "POST", "/api/bookmarks/meta", httpclient.RequestOptions{
				JSONBody:    body,
				RequireAuth: true,
			})
			if err != nil {
				return err
			}
			ctx.Emit(data, output.EmitOptions{Title: "Bookmark Metadata Updated"})
			return nil
		},
	}
	metaCmd.Flags().StringVar(&metaPostID, "post-id", "", "Optional source_post_id for floor bookmark.")
	metaCmd.Flags().StringVar(&metaNote, "note", "", "Bookmark note text.")
	metaCmd.Flags().BoolVar(&metaPin, "pin", false, "Pin the bookmark.")
	metaCmd.Flags().BoolVar(&metaUnpin, "unpin", false, "Unpin the bookmark.")
	metaCmd.Flags().StringVar(&metaTags, "tags", "", "Comma-separated tag list (pass '' to clear).")

	// bookmark rm
	var rmPostID string
	rmCmd := &cobra.Command{
		Use:   "rm <thread_id>",
		Short: "Remove a bookmark and emit its undo snapshot via POST /api/bookmarks/remove.",
		Args:  cobra.ExactArgs(1),
		RunE: func(_ *cobra.Command, args []string) error {
			ctx := rt.Ctx
			tid, err := strconv.Atoi(args[0])
			if err != nil || tid < 1 {
				return clierr.New(fmt.Sprintf("Invalid thread ID '%s': must be >= 1.", args[0]), clierr.Usage)
			}
			data, err := ctx.RequestJSON("bbs", "POST", "/api/bookmarks/remove", httpclient.RequestOptions{
				JSONBody:    map[string]any{"thread_id": tid, "source_post_id": strings.TrimSpace(rmPostID)},
				RequireAuth: true,
			})
			if err != nil {
				return err
			}
			ctx.Emit(data, output.EmitOptions{Title: "Bookmark Removed"})
			return nil
		},
	}
	rmCmd.Flags().StringVar(&rmPostID, "post-id", "", "Optional source_post_id for floor bookmark.")

	// bookmark restore (owns local -f/--file)
	var restFile, restPostID, restNote, restTags string
	var restTID int
	var restPinned bool
	restoreCmd := &cobra.Command{
		Use:   "restore",
		Short: "Restore a deleted bookmark from snapshot via POST /api/bookmarks/restore.",
		Args:  cobra.NoArgs,
		RunE: func(cmd *cobra.Command, _ []string) error {
			ctx := rt.Ctx
			var body map[string]any
			if cmd.Flags().Changed("file") && restFile != "" {
				fp := expandUserPath(restFile)
				rawBytes, err := os.ReadFile(fp)
				if err != nil {
					return clierr.New(fmt.Sprintf("Snapshot file not found: %s", restFile), clierr.Usage)
				}
				dec := json.NewDecoder(bytes.NewReader(rawBytes))
				dec.UseNumber()
				var rawObj map[string]any
				if err := dec.Decode(&rawObj); err != nil || rawObj == nil {
					return clierr.New(fmt.Sprintf("Invalid snapshot JSON in %s.", restFile), clierr.Usage)
				}
				snap := rawObj
				if inner, ok := rawObj["bookmark"].(map[string]any); ok {
					snap = inner
				}
				tid, ok := intVal(snap["thread_id"])
				if !ok {
					return clierr.New("Bookmark snapshot is missing 'thread_id'.", clierr.Usage)
				}
				body = map[string]any{
					"thread_id":      tid,
					"source_post_id": strAny(snap["source_post_id"]),
					"note":           strAny(snap["note"]),
					"pinned":         boolVal(snap["pinned"]),
				}
				if snap["tags"] != nil {
					body["tags"] = snap["tags"]
				}
				if snap["created_at"] != nil {
					body["created_at"] = snap["created_at"]
				}
				if snap["updated_at"] != nil {
					body["updated_at"] = snap["updated_at"]
				}
			} else if cmd.Flags().Changed("thread-id") {
				if restTID < 1 {
					return clierr.New("--thread-id must be >= 1.", clierr.Usage)
				}
				body = map[string]any{
					"thread_id":      restTID,
					"source_post_id": strings.TrimSpace(restPostID),
					"note":           restNote,
					"pinned":         restPinned,
				}
				if cmd.Flags().Changed("tags") {
					tags := splitCSV(restTags)
					if tags == nil {
						tags = []string{}
					}
					body["tags"] = tags
				}
			} else {
				return clierr.New("Provide --file <snapshot.json> or --thread-id <tid>.", clierr.Usage)
			}

			data, err := ctx.RequestJSON("bbs", "POST", "/api/bookmarks/restore", httpclient.RequestOptions{
				JSONBody:    body,
				RequireAuth: true,
			})
			if err != nil {
				return err
			}
			ctx.Emit(data, output.EmitOptions{Title: "Bookmark Restored"})
			return nil
		},
	}
	restoreCmd.Flags().StringVarP(&restFile, "file", "f", "", "Snapshot JSON file from `bookmark rm`.")
	restoreCmd.Flags().IntVar(&restTID, "thread-id", 0, "Thread ID (if not using --file).")
	restoreCmd.Flags().StringVar(&restPostID, "post-id", "", "Optional source_post_id.")
	restoreCmd.Flags().StringVar(&restNote, "note", "", "Bookmark note.")
	restoreCmd.Flags().BoolVar(&restPinned, "pinned", false, "Pinned flag.")
	restoreCmd.Flags().StringVar(&restTags, "tags", "", "Comma-separated tags.")

	// bookmark bulk
	var bulkItems, bulkTags string
	bulkCmd := &cobra.Command{
		Use:   "bulk <action>",
		Short: "Perform a bulk bookmark action via POST /api/bookmarks/bulk.",
		Args:  cobra.ExactArgs(1),
		RunE: func(_ *cobra.Command, args []string) error {
			ctx := rt.Ctx
			normAction := strings.ToLower(strings.TrimSpace(args[0]))
			if !validBulkActions[normAction] {
				return clierr.New(
					fmt.Sprintf("Invalid bulk action '%s'. Must be one of: delete, pin, unpin, add_tags, remove_tags.", args[0]),
					clierr.Usage,
				)
			}
			var parsedItems []map[string]any
			for _, rawEntry := range splitCSV(bulkItems) {
				tidPart, spidPart, _ := strings.Cut(rawEntry, ":")
				tidVal, err := strconv.Atoi(strings.TrimSpace(tidPart))
				if err != nil {
					return clierr.New(fmt.Sprintf("Invalid thread ID in --items: '%s'", rawEntry), clierr.Usage)
				}
				if tidVal <= 0 {
					return clierr.New(fmt.Sprintf("Thread ID must be positive in --items: '%s'", rawEntry), clierr.Usage)
				}
				parsedItems = append(parsedItems, map[string]any{
					"thread_id":      tidVal,
					"source_post_id": strings.TrimSpace(spidPart),
				})
			}
			if len(parsedItems) == 0 {
				return clierr.New("--items must specify at least one bookmark target.", clierr.Usage)
			}
			tagList := splitCSV(bulkTags)
			if (normAction == "add_tags" || normAction == "remove_tags") && len(tagList) == 0 {
				return clierr.New(fmt.Sprintf("Bulk action '%s' requires non-empty --tags.", normAction), clierr.Usage)
			}
			body := map[string]any{"action": normAction, "items": parsedItems}
			if len(tagList) > 0 {
				body["tags"] = tagList
			}
			data, err := ctx.RequestJSON("bbs", "POST", "/api/bookmarks/bulk", httpclient.RequestOptions{
				JSONBody:    body,
				RequireAuth: true,
			})
			if err != nil {
				return err
			}
			ctx.Emit(data, output.EmitOptions{Title: fmt.Sprintf("Bulk Bookmark (%s)", normAction)})
			return nil
		},
	}
	bulkCmd.Flags().StringVar(&bulkItems, "items", "", "Comma-separated items as tid or tid:spid.")
	bulkCmd.Flags().StringVar(&bulkTags, "tags", "", "Comma-separated tags (for add_tags/remove_tags).")
	_ = bulkCmd.MarkFlagRequired("items")

	// bookmark tag rename|rm
	bmTagCmd := &cobra.Command{
		Use:   "tag",
		Short: "Rename or delete personal BBS bookmark tags.",
	}
	tagRenameCmd := &cobra.Command{
		Use:   "rename <old_name> <new_name>",
		Short: "Rename a bookmark tag across all bookmarks via POST /api/bookmarks/tags.",
		Args:  cobra.ExactArgs(2),
		RunE: func(_ *cobra.Command, args []string) error {
			ctx := rt.Ctx
			data, err := ctx.RequestJSON("bbs", "POST", "/api/bookmarks/tags", httpclient.RequestOptions{
				JSONBody:    map[string]any{"action": "rename", "name": args[0], "new_name": args[1]},
				RequireAuth: true,
			})
			if err != nil {
				return err
			}
			ctx.Emit(data, output.EmitOptions{Title: "Bookmark Tag Renamed"})
			return nil
		},
	}
	tagRmCmd := &cobra.Command{
		Use:   "rm <name>",
		Short: "Delete a bookmark tag from all bookmarks via POST /api/bookmarks/tags.",
		Args:  cobra.ExactArgs(1),
		RunE: func(_ *cobra.Command, args []string) error {
			ctx := rt.Ctx
			data, err := ctx.RequestJSON("bbs", "POST", "/api/bookmarks/tags", httpclient.RequestOptions{
				JSONBody:    map[string]any{"action": "delete", "name": args[0]},
				RequireAuth: true,
			})
			if err != nil {
				return err
			}
			ctx.Emit(data, output.EmitOptions{Title: "Bookmark Tag Deleted"})
			return nil
		},
	}
	bmTagCmd.AddCommand(tagRenameCmd, tagRmCmd)

	bmCmd.AddCommand(listCmd, exportCmd, stateCmd, toggleCmd, metaCmd, rmCmd, restoreCmd, bulkCmd, bmTagCmd)
	return bmCmd
}

func newBBSProgressCmd(rt *AppRuntime) *cobra.Command {
	progCmd := &cobra.Command{
		Use:   "progress",
		Short: "Inspect, sync, or dismiss BBS thread read progress.",
	}

	// progress state
	var stScope, stTIDs string
	stateCmd := &cobra.Command{
		Use:   "state",
		Short: "Get read progress and dismissed watermark via GET /api/read-progress/state.",
		Args:  cobra.NoArgs,
		RunE: func(_ *cobra.Command, _ []string) error {
			ctx := rt.Ctx
			params := url.Values{"scope": {strings.TrimSpace(stScope)}}
			if strings.TrimSpace(stTIDs) != "" {
				params.Set("thread_ids", strings.TrimSpace(stTIDs))
			}
			data, err := ctx.RequestJSON("bbs", "GET", "/api/read-progress/state", httpclient.RequestOptions{
				Params:      params,
				RequireAuth: true,
			})
			if err != nil {
				return err
			}
			ctx.Emit(data, output.EmitOptions{Title: "BBS Read Progress State"})
			return nil
		},
	}
	stateCmd.Flags().StringVar(&stScope, "scope", "all", "Read watermark scope: all or forum:<id>.")
	stateCmd.Flags().StringVar(&stTIDs, "thread-ids", "", "Comma-separated thread IDs to query.")

	// progress sync (owns local -f/--file)
	var syncTID, syncLastFloor, syncLastPage, syncTotalPosts int
	var syncLastReadTS int64
	var syncFile string
	syncCmd := &cobra.Command{
		Use:   "sync",
		Short: "Sync thread read progress via POST /api/read-progress/sync.",
		Args:  cobra.NoArgs,
		RunE: func(cmd *cobra.Command, _ []string) error {
			ctx := rt.Ctx
			var entries any
			if cmd.Flags().Changed("file") && syncFile != "" {
				fp := expandUserPath(syncFile)
				rawBytes, err := os.ReadFile(fp)
				if err != nil {
					return clierr.New(fmt.Sprintf("Batch file not found: %s", syncFile), clierr.Usage)
				}
				dec := json.NewDecoder(bytes.NewReader(rawBytes))
				dec.UseNumber()
				var parsed any
				if err := dec.Decode(&parsed); err != nil {
					return clierr.New(fmt.Sprintf("Invalid JSON in %s: %v", syncFile, err), clierr.Usage)
				}
				switch v := parsed.(type) {
				case []any:
					entries = v
				case map[string]any:
					if e, ok := v["entries"].([]any); ok {
						entries = e
					} else {
						return clierr.New("Batch file must be a JSON list of entries or {'entries': [...]}.", clierr.Usage)
					}
				default:
					return clierr.New("Batch file must be a JSON list of entries or {'entries': [...]}.", clierr.Usage)
				}
			} else if cmd.Flags().Changed("thread-id") {
				if syncTID < 1 {
					return clierr.New("--thread-id must be >= 1.", clierr.Usage)
				}
				ts := time.Now().Unix()
				if cmd.Flags().Changed("last-read-ts") {
					ts = syncLastReadTS
				}
				entries = []map[string]any{
					{
						"thread_id":    syncTID,
						"last_read_ts": ts,
						"last_floor":   syncLastFloor,
						"last_page":    syncLastPage,
						"total_posts":  syncTotalPosts,
						"updated_at":   ts,
					},
				}
			} else {
				return clierr.New("Provide --thread-id <tid> or --file <batch.json>.", clierr.Usage)
			}
			data, err := ctx.RequestJSON("bbs", "POST", "/api/read-progress/sync", httpclient.RequestOptions{
				JSONBody:    map[string]any{"entries": entries},
				RequireAuth: true,
			})
			if err != nil {
				return err
			}
			ctx.Emit(data, output.EmitOptions{Title: "Read Progress Synced"})
			return nil
		},
	}
	syncCmd.Flags().IntVar(&syncTID, "thread-id", 0, "Thread ID to sync.")
	syncCmd.Flags().IntVar(&syncLastFloor, "last-floor", 0, "Highest read floor number.")
	syncCmd.Flags().IntVar(&syncLastPage, "last-page", 1, "Last read page number.")
	syncCmd.Flags().IntVar(&syncTotalPosts, "total-posts", 0, "Known total posts in thread.")
	syncCmd.Flags().Int64Var(&syncLastReadTS, "last-read-ts", 0, "Read Unix timestamp (defaults to now).")
	syncCmd.Flags().StringVarP(&syncFile, "file", "f", "", "Batch JSON file containing entries list.")

	// progress dismiss
	var disScope string
	var disBeforeTS int64
	var disUndo bool
	dismissCmd := &cobra.Command{
		Use:   "dismiss",
		Short: "Update read watermark dismissal via POST /api/read-progress/dismiss.",
		Args:  cobra.NoArgs,
		RunE: func(cmd *cobra.Command, _ []string) error {
			ctx := rt.Ctx
			body := map[string]any{
				"scope": strings.TrimSpace(disScope),
				"undo":  disUndo,
			}
			if cmd.Flags().Changed("before-ts") {
				body["before_ts"] = disBeforeTS
			}
			data, err := ctx.RequestJSON("bbs", "POST", "/api/read-progress/dismiss", httpclient.RequestOptions{
				JSONBody:    body,
				RequireAuth: true,
			})
			if err != nil {
				return err
			}
			ctx.Emit(data, output.EmitOptions{Title: "Read Progress Dismissed"})
			return nil
		},
	}
	dismissCmd.Flags().StringVar(&disScope, "scope", "all", "Scope to dismiss: all or forum:<id>.")
	dismissCmd.Flags().Int64Var(&disBeforeTS, "before-ts", 0, "Watermark Unix timestamp (defaults to server now).")
	dismissCmd.Flags().BoolVar(&disUndo, "undo", false, "Allow lowering existing watermark.")

	progCmd.AddCommand(stateCmd, syncCmd, dismissCmd)
	return progCmd
}
