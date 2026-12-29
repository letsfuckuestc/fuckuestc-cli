package cli

import (
	"fmt"
	"net/url"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"sync"
	"unicode"

	"github.com/spf13/cobra"

	"github.com/letsfuckuestc/fuckuestc-cli/go/internal/bbcode"
	clierr "github.com/letsfuckuestc/fuckuestc-cli/go/internal/errors"
	"github.com/letsfuckuestc/fuckuestc-cli/go/internal/httpclient"
	"github.com/letsfuckuestc/fuckuestc-cli/go/internal/output"
)

const searchGroupMaxPages = 5

var (
	validSearchScopes  = map[string]bool{"all": true, "title": true, "body": true, "author": true, "forum": true}
	validSearchSorts   = map[string]bool{"newest": true, "oldest": true, "relevance": true, "hot": true}
	validSearchGroupBy = map[string]bool{"none": true, "thread": true}
	inlineScopeOnce    sync.Once
	inlineScopeRE      *regexp.Regexp
	searchOpPrefixes   = []string{
		"author:", "in:", "forum:", "board:", "topic:", "tid:", "after:", "before:", "has:", "with:",
	}
)

func extractPositiveSearchTerms(rawQuery string) []string {
	text := strings.TrimSpace(rawQuery)
	if text == "" {
		return nil
	}
	runes := []rune(text)
	n := len(runes)
	type tok struct {
		val    string
		quoted bool
	}
	var tokens []tok
	pos := 0
	for pos < n {
		for pos < n && unicode.IsSpace(runes[pos]) {
			pos++
		}
		if pos >= n {
			break
		}
		if runes[pos] == '"' {
			pos++
			var sb strings.Builder
			for pos < n {
				if runes[pos] == '"' {
					if pos+1 < n && runes[pos+1] == '"' {
						sb.WriteRune('"')
						pos += 2
					} else {
						pos++
						break
					}
				} else {
					sb.WriteRune(runes[pos])
					pos++
				}
			}
			if phrase := strings.TrimSpace(sb.String()); phrase != "" {
				tokens = append(tokens, tok{val: phrase, quoted: true})
			}
			continue
		}
		start := pos
		for pos < n && !unicode.IsSpace(runes[pos]) {
			if runes[pos] == '"' {
				prefix := string(runes[start:pos])
				if prefix == "-" || prefix == "@" || strings.HasSuffix(prefix, ":") {
					pos++
					for pos < n {
						if runes[pos] == '"' {
							if pos+1 < n && runes[pos+1] == '"' {
								pos += 2
							} else {
								pos++
								break
							}
						} else {
							pos++
						}
					}
					break
				}
			}
			pos++
		}
		if w := strings.TrimSpace(string(runes[start:pos])); w != "" {
			tokens = append(tokens, tok{val: w, quoted: false})
		}
	}

	var terms []string
	seen := map[string]bool{}
	for idx := 0; idx < len(tokens); {
		t := tokens[idx]
		if t.quoted {
			low := strings.ToLower(t.val)
			if !seen[low] {
				seen[low] = true
				terms = append(terms, low)
			}
			idx++
			continue
		}
		if t.val == "NOT" {
			idx += 2
			continue
		}
		if t.val == "OR" {
			idx++
			continue
		}
		low := strings.ToLower(t.val)
		isOp := strings.HasPrefix(t.val, "-") || strings.HasPrefix(t.val, "@")
		if !isOp {
			for _, p := range searchOpPrefixes {
				if strings.HasPrefix(low, p) {
					isOp = true
					break
				}
			}
		}
		if isOp {
			idx++
			continue
		}
		if !seen[low] {
			seen[low] = true
			terms = append(terms, low)
		}
		idx++
	}
	return terms
}

func searchItemBodyMatches(item map[string]any, positiveTerms []string) bool {
	if len(positiveTerms) == 0 {
		return false
	}
	excerpt := strAny(item["excerpt"])
	if excerpt == "" {
		return false
	}
	plainLower := strings.ToLower(bbcode.ToPlain(excerpt, nil))
	rawLower := strings.ToLower(excerpt)
	for _, t := range positiveTerms {
		if strings.Contains(plainLower, t) || strings.Contains(rawLower, t) {
			return true
		}
	}
	return false
}

func selectGroupedThreadHits(
	threadOrder []int,
	groups map[int][]map[string]any,
	perThread int,
	positiveTerms []string,
	limit int, // <=0 means no limit
) ([]map[string]any, int, bool) {
	selectedTIDs := threadOrder
	truncated := false
	if limit > 0 && len(threadOrder) > limit {
		selectedTIDs = threadOrder[:limit]
		truncated = true
	}
	var out []map[string]any
	for _, tid := range selectedTIDs {
		items := groups[tid]
		hitCount := len(items)
		for _, it := range items {
			if mc, ok := intVal(it["match_count"]); ok && mc > hitCount {
				hitCount = mc
			}
		}
		if hitCount < 1 {
			hitCount = 1
		}
		type indexed struct {
			origIdx int
			item    map[string]any
			k0      int
			k1      int
			k2      int
		}
		ranked := make([]indexed, len(items))
		for idx, it := range items {
			k0 := 1
			if searchItemBodyMatches(it, positiveTerms) {
				k0 = 0
			}
			seq, hasSeq := intVal(it["sequence_no"])
			k1 := 1
			if boolVal(it["title_matched"]) && hasSeq && seq == 1 {
				k1 = 0
			}
			k2 := 1
			if hasSeq && seq == 1 {
				k2 = 0
			}
			ranked[idx] = indexed{origIdx: idx, item: it, k0: k0, k1: k1, k2: k2}
		}
		sort.SliceStable(ranked, func(i, j int) bool {
			if ranked[i].k0 != ranked[j].k0 {
				return ranked[i].k0 < ranked[j].k0
			}
			if ranked[i].k1 != ranked[j].k1 {
				return ranked[i].k1 < ranked[j].k1
			}
			if ranked[i].k2 != ranked[j].k2 {
				return ranked[i].k2 < ranked[j].k2
			}
			return ranked[i].origIdx < ranked[j].origIdx
		})
		take := perThread
		if take > len(ranked) {
			take = len(ranked)
		}
		for i := 0; i < take; i++ {
			cp := shallowCopyMap(ranked[i].item)
			cp["thread_hit_count"] = hitCount
			out = append(out, cp)
		}
	}
	return out, len(selectedTIDs), truncated
}

func enrichSearchResultItem(item map[string]any, clean bool) map[string]any {
	out := bbcode.EnrichTimestampISO(item, "posted_at")
	if clean {
		if rawEx, ok := out["excerpt"]; ok && rawEx != nil {
			out["excerpt"] = bbcode.ToPlain(strAny(rawEx), nil)
		}
	}
	return out
}

func renderSearchMarkdown(
	results []map[string]any,
	query string,
	raw bool,
	grouped bool,
	totalEstimate *int,
	totalRelation string,
	totalUnit string,
) string {
	heading := "# BBS Search Results"
	if query != "" {
		heading = "# BBS Search Results: " + query
	}
	countLabel := strconv.Itoa(len(results))
	if totalEstimate != nil && *totalEstimate >= 0 {
		unitSuffix := ""
		if totalUnit != "" {
			unitSuffix = " " + totalUnit
		}
		switch totalRelation {
		case "eq":
			countLabel = fmt.Sprintf("%d / %d%s", len(results), *totalEstimate, unitSuffix)
		case "gte":
			countLabel = fmt.Sprintf("%d / ≥%d%s", len(results), *totalEstimate, unitSuffix)
		case "approx":
			countLabel = fmt.Sprintf("%d / ~%d%s", len(results), *totalEstimate, unitSuffix)
		}
	}
	lines := []string{fmt.Sprintf("%s (%s)", heading, countLabel), ""}
	if len(results) == 0 {
		lines = append(lines, "_No matching posts or threads._")
		return strings.Join(lines, "\n") + "\n"
	}
	for idx, item := range results {
		tidStr := strAny(item["thread_id"])
		seqVal, hasSeq := intVal(item["sequence_no"])
		subject := strings.TrimSpace(strAny(item["subject"]))
		if subject == "" {
			subject = "Thread #" + tidStr
		}
		loc := "tid=" + tidStr
		if hasSeq {
			loc = fmt.Sprintf("tid=%s, #%d", tidStr, seqVal)
		}
		lines = append(lines, fmt.Sprintf("## %d. %s (`%s`)", idx+1, subject, loc))
		var meta []string
		if fn := strAny(item["forum_name"]); fn != "" {
			meta = append(meta, "Forum: "+fn)
		}
		if au := strAny(item["author"]); au != "" {
			meta = append(meta, "Author: "+au)
		}
		if ts := bbcode.FormatBBSTimestamp(item["posted_at"]); ts != "" {
			meta = append(meta, ts)
		}
		var hitCnt int
		if grouped {
			hitCnt, _ = intVal(item["thread_hit_count"])
		} else {
			hitCnt, _ = intVal(item["match_count"])
		}
		if hitCnt > 1 {
			meta = append(meta, fmt.Sprintf("Hits: %d", hitCnt))
		}
		if len(meta) > 0 {
			lines = append(lines, strings.Join(meta, " · "))
		}
		excerptRaw := strAny(item["excerpt"])
		excerptText := excerptRaw
		if !raw {
			excerptText = bbcode.ToMarkdown(excerptRaw, nil)
		}
		if strings.TrimSpace(excerptText) != "" {
			lines = append(lines, "", strings.TrimSpace(excerptText))
		}
		lines = append(lines, "")
	}
	return strings.TrimRight(strings.Join(lines, "\n"), "\n") + "\n"
}

func shallowCopyMap(m map[string]any) map[string]any {
	out := make(map[string]any, len(m))
	for k, v := range m {
		out[k] = v
	}
	return out
}

func newBBSSearchCmd(rt *AppRuntime) *cobra.Command {
	var scope, author, after, before, sortOrder, groupBy string
	var authorID, forumID, threadID, perThread, limit, offset int
	var excludeForumIDs []string
	var hasImages, hasAttachments, clean, raw, allPages bool

	cmd := &cobra.Command{
		Use:   "search [query]",
		Short: "Search archived posts/threads via GET /api/search.",
		Long: `Search archived posts/threads via GET /api/search.

Query syntax (parsed server-side):
  A B              AND (both terms must match)
  A OR B           OR (uppercase OR between positive terms)
  "exact phrase"   Exact phrase match
  -word / NOT word Exclude term (also supports -"phrase")
  Inline filters:  @author, author:name, in:title|body|forum|seen|bookmarks,
                   forum:<fid>, topic:<tid>, after:YYYY-MM-DD|7d,
                   before:YYYY-MM-DD|30d, has:images, has:attachments

Tip: --group-by thread (with --per-thread 1) and --exclude-forum-id run natively on the server (with automatic client fallback for older servers). Use --sort relevance for relevance-ranked thread deduplication.`,
		Args: cobra.MaximumNArgs(1),
		RunE: func(cmd *cobra.Command, args []string) error {
			ctx := rt.Ctx
			query := ""
			if len(args) > 0 {
				query = args[0]
			}
			normScope := strings.ToLower(strings.TrimSpace(scope))
			if !validSearchScopes[normScope] {
				return clierr.New(fmt.Sprintf("Invalid --scope '%s'. Must be one of: all, title, body, author, forum.", scope), clierr.Usage)
			}
			normSort := strings.ToLower(strings.TrimSpace(sortOrder))
			if !validSearchSorts[normSort] {
				return clierr.New(fmt.Sprintf("Invalid --sort '%s'. Must be one of: newest, oldest, relevance, hot.", sortOrder), clierr.Usage)
			}
			normGroupBy := strings.ToLower(strings.TrimSpace(groupBy))
			if !validSearchGroupBy[normGroupBy] {
				return clierr.New(fmt.Sprintf("Invalid --group-by '%s'. Must be one of: none, thread.", groupBy), clierr.Usage)
			}
			if perThread < 1 || perThread > 5 {
				return clierr.New("--per-thread must be between 1 and 5.", clierr.Usage)
			}
			if perThread > 1 && normGroupBy != "thread" {
				return clierr.New("--per-thread requires --group-by thread.", clierr.Usage)
			}
			if clean && raw {
				return clierr.New("Cannot specify both --clean and --raw.", clierr.Usage)
			}
			if limit < 1 || limit > 100 {
				return clierr.New("--limit must be between 1 and 100.", clierr.Usage)
			}
			if offset < 0 {
				return clierr.New("--offset must be >= 0.", clierr.Usage)
			}

			excludedList, err := parsePositiveIntList(excludeForumIDs, "--exclude-forum-id")
			if err != nil {
				return err
			}
			excludedSet := map[int]bool{}
			for _, f := range excludedList {
				excludedSet[f] = true
			}
			hasForumID := cmd.Flags().Changed("forum-id")
			if hasForumID {
				if forumID < 1 {
					return clierr.New("--forum-id must be >= 1.", clierr.Usage)
				}
				if excludedSet[forumID] {
					return clierr.New(
						fmt.Sprintf("Forum ID %d cannot be both included (--forum-id) and excluded (--exclude-forum-id).", forumID),
						clierr.Usage,
					)
				}
			}
			hasAuthorID := cmd.Flags().Changed("author-id")
			hasThreadID := cmd.Flags().Changed("thread-id")
			cleanQuery := strings.TrimSpace(query)
			hasFilter := cleanQuery != "" || strings.TrimSpace(author) != "" || hasAuthorID || hasForumID ||
				hasThreadID || strings.TrimSpace(after) != "" || strings.TrimSpace(before) != "" || hasImages || hasAttachments
			if !hasFilter {
				return clierr.New(
					"Provide a non-empty search query or at least one filter (--author, --author-id, --forum-id, --thread-id, --after, --before, --has-images, --has-attachments).",
					clierr.Usage,
				)
			}

			grouped := normGroupBy == "thread"
			sendServerGroupBy := grouped && perThread == 1

			buildParams := func(curOffset, reqLimit int) url.Values {
				p := url.Values{
					"scope":  {normScope},
					"sort":   {normSort},
					"limit":  {strconv.Itoa(reqLimit)},
					"offset": {strconv.Itoa(curOffset)},
				}
				if cleanQuery != "" {
					p.Set("q", cleanQuery)
				}
				if strings.TrimSpace(author) != "" {
					p.Set("author", strings.TrimSpace(author))
				}
				if hasAuthorID {
					p.Set("author_id", strconv.Itoa(authorID))
				}
				if hasForumID {
					p.Set("forum_id", strconv.Itoa(forumID))
				}
				if len(excludedList) > 0 {
					parts := make([]string, len(excludedList))
					for i, f := range excludedList {
						parts[i] = strconv.Itoa(f)
					}
					p.Set("exclude_forum_ids", strings.Join(parts, ","))
				}
				if sendServerGroupBy {
					p.Set("group_by", "thread")
				}
				if hasThreadID {
					p.Set("thread_id", strconv.Itoa(threadID))
				}
				if strings.TrimSpace(after) != "" {
					p.Set("after", strings.TrimSpace(after))
				}
				if strings.TrimSpace(before) != "" {
					p.Set("before", strings.TrimSpace(before))
				}
				if hasImages {
					p.Set("has_images", "1")
				}
				if hasAttachments {
					p.Set("has_attachments", "1")
				}
				return p
			}

			var columns []output.Column
			if grouped {
				columns = []output.Column{
					{Key: "thread_id", Label: "Thread ID"},
					{Key: "sequence_no", Label: "Floor"},
					{Key: "thread_hit_count", Label: "Hits"},
					{Key: "subject", Label: "Subject"},
					{Key: "author", Label: "Author"},
					{Key: "forum_name", Label: "Forum"},
					{Key: "posted_at", Label: "Posted At"},
				}
			} else {
				columns = []output.Column{
					{Key: "thread_id", Label: "Thread ID"},
					{Key: "sequence_no", Label: "Floor"},
					{Key: "subject", Label: "Subject"},
					{Key: "author", Label: "Author"},
					{Key: "forum_name", Label: "Forum"},
					{Key: "posted_at", Label: "Posted At"},
				}
			}

			emitSearch := func(payloadObj any, rawRows []map[string]any) {
				enriched := make([]map[string]any, len(rawRows))
				for i, r := range rawRows {
					enriched[i] = enrichSearchResultItem(r, clean)
				}
				var totalEst *int
				var totalRel, totalUnit string
				var finalPayload any = payloadObj
				if pm, ok := payloadObj.(map[string]any); ok {
					cp := shallowCopyMap(pm)
					cp["results"] = enriched
					cp["returned_count"] = len(enriched)
					finalPayload = cp
					if te, ok := intVal(pm["total_estimate"]); ok {
						totalEst = &te
						totalRel = strAny(pm["total_relation"])
						totalUnit = strAny(pm["total_unit"])
					} else if tot, ok := intVal(pm["total"]); ok {
						totalEst = &tot
						totalRel = "eq"
						if (grouped && perThread == 1) || (normScope == "title" && !grouped) {
							totalUnit = "threads"
						} else if grouped && perThread > 1 {
							totalUnit = "posts"
						}
					}
				}
				mdText := renderSearchMarkdown(rawRows, cleanQuery, raw, grouped, totalEst, totalRel, totalUnit)
				emitRows := enriched
				eff := ctx.EffectiveFormat
				if eff != "json" && eff != "jsonl" && eff != "plain" {
					tableRows := make([]map[string]any, len(enriched))
					for i, row := range enriched {
						tr := shallowCopyMap(row)
						tr["posted_at"] = bbcode.FormatBBSTimestamp(row["posted_at"])
						tableRows[i] = tr
					}
					emitRows = tableRows
				}
				ctx.EmitCollection(finalPayload, emitRows, output.EmitOptions{
					Columns:      columns,
					Title:        "BBS Search Results",
					PlainField:   "thread_id",
					MarkdownText: mdText,
					HasMarkdown:  true,
				})
			}

			attachNativeTotal := func(payload map[string]any, results []map[string]any) {
				minObs := 0
				if len(results) > 0 {
					minObs = offset + len(results)
				}
				if strAny(payload["total_relation"]) == "gte" {
					if te, ok := intVal(payload["total_estimate"]); ok {
						if minObs > te {
							payload["total_estimate"] = minObs
						}
					}
				}
				if boolVal(payload["total_is_exact"]) {
					if te, ok := intVal(payload["total_estimate"]); ok {
						payload["total"] = te
						return
					}
				}
				rel := strAny(payload["total_relation"])
				if !boolVal(payload["has_more"]) && (len(results) > 0 || offset == 0) && rel != "gte" && rel != "approx" && rel != "unknown" {
					payload["total"] = offset + len(results)
				}
			}

			canTryNative := !grouped || sendServerGroupBy
			firstReqLimit := limit
			if !canTryNative {
				firstReqLimit = limit * 4
				if firstReqLimit < 50 {
					firstReqLimit = 50
				}
				if firstReqLimit > 100 {
					firstReqLimit = 100
				}
			}

			firstPage, err := ctx.RequestJSON("bbs", "GET", "/api/search", httpclient.RequestOptions{
				Params:      buildParams(offset, firstReqLimit),
				RequireAuth: true,
			})
			if err != nil {
				return err
			}
			if err := checkNotIncomplete(firstPage, "Search"); err != nil {
				return err
			}
			firstMap, ok := firstPage.(map[string]any)
			if !ok {
				emitSearch(firstPage, nil)
				return nil
			}

			srvExclSet := map[int]bool{}
			if sf, ok := firstMap["filters"].(map[string]any); ok {
				if rawExcl, ok := sf["exclude_forum_ids"].([]any); ok {
					for _, x := range rawExcl {
						if v, ok2 := intVal(x); ok2 {
							srvExclSet[v] = true
						}
					}
				}
			}
			serverHandledExclude := true
			for fid := range excludedSet {
				if !srvExclSet[fid] {
					serverHandledExclude = false
					break
				}
			}

			firstResults := mapRowsFromKey(firstMap, "results")
			seenTID := map[int]bool{}
			hasDupTID := false
			for _, r := range firstResults {
				if tid, ok := intVal(r["thread_id"]); ok {
					if seenTID[tid] {
						hasDupTID = true
						break
					}
					seenTID[tid] = true
				}
			}
			var serverHandledGroup bool
			if !grouped {
				serverHandledGroup = true
			} else if !sendServerGroupBy {
				serverHandledGroup = false
			} else if _, hasGB := firstMap["group_by"]; hasGB {
				serverHandledGroup = strAny(firstMap["group_by"]) == "thread" && !hasDupTID
			} else {
				inlineScopeOnce.Do(func() { inlineScopeRE = regexp.MustCompile(`(?i)(?:^|\s)in:\S+`) })
				hasInlineScope := inlineScopeRE.MatchString(cleanQuery)
				hasPosTerms := len(extractPositiveSearchTerms(cleanQuery)) > 0
				serverHandledGroup = !hasDupTID && !hasInlineScope && ((normSort == "relevance" && hasPosTerms) || normScope == "title")
			}

			if serverHandledExclude && serverHandledGroup {
				if !allPages {
					rows := make([]map[string]any, len(firstResults))
					for i, item := range firstResults {
						cp := shallowCopyMap(item)
						if grouped {
							mc, _ := intVal(item["match_count"])
							if mc < 1 {
								mc = 1
							}
							cp["thread_hit_count"] = mc
						}
						rows[i] = cp
					}
					payload := shallowCopyMap(firstMap)
					if grouped {
						payload["grouped_by"] = "thread"
						payload["per_thread"] = 1
						payload["unique_threads"] = len(rows)
					}
					if len(excludedList) > 0 {
						payload["excluded_forum_ids"] = excludedList
					}
					attachNativeTotal(payload, rows)
					emitSearch(payload, rows)
					return nil
				}

				allResults := append([]map[string]any(nil), firstResults...)
				lastPage := firstMap
				curOff := offset + len(allResults)
				for boolVal(lastPage["has_more"]) && len(mapRowsFromKey(lastPage, "results")) > 0 {
					nxt, err := ctx.RequestJSON("bbs", "GET", "/api/search", httpclient.RequestOptions{
						Params:      buildParams(curOff, limit),
						RequireAuth: true,
					})
					if err != nil {
						return err
					}
					if err := checkNotIncomplete(nxt, "Search"); err != nil {
						return err
					}
					nxtMap, ok := nxt.(map[string]any)
					if !ok {
						break
					}
					batch := mapRowsFromKey(nxtMap, "results")
					if len(batch) == 0 {
						if hm, exists := nxtMap["has_more"]; exists && !boolVal(hm) {
							lastPage = nxtMap
						}
						break
					}
					allResults = append(allResults, batch...)
					curOff += len(batch)
					lastPage = nxtMap
				}

				if grouped {
					for i, item := range allResults {
						cp := shallowCopyMap(item)
						mc, _ := intVal(item["match_count"])
						if mc < 1 {
							mc = 1
						}
						cp["thread_hit_count"] = mc
						allResults[i] = cp
					}
				}
				merged := shallowCopyMap(lastPage)
				merged["offset"] = offset
				merged["limit"] = limit
				merged["has_more"] = false
				merged["results"] = allResults
				if !isStrictInt(merged["total_estimate"]) && isStrictInt(firstMap["total_estimate"]) {
					for _, kStat := range []string{"total_estimate", "total_is_exact", "total_relation", "total_unit"} {
						if v, ok := firstMap[kStat]; ok {
							merged[kStat] = v
						}
					}
				}
				if grouped {
					merged["grouped_by"] = "thread"
					merged["per_thread"] = 1
					merged["unique_threads"] = len(allResults)
				}
				if len(excludedList) > 0 {
					merged["excluded_forum_ids"] = excludedList
				}
				attachNativeTotal(merged, allResults)
				emitSearch(merged, allResults)
				return nil
			}

			// Fallback client-side grouping / filtering
			batchLimit := limit * 4
			if batchLimit < 50 {
				batchLimit = 50
			}
			if batchLimit > 100 {
				batchLimit = 100
			}
			positiveTerms := extractPositiveSearchTerms(cleanQuery)
			curOff := offset
			pagesFetched := 0
			totalScanned := 0
			filteredOut := 0
			backendHasMore := false
			lastPageObj := firstMap

			var threadOrder []int
			threadGroups := map[int][]map[string]any{}
			var keptFlat []map[string]any
			pendingPage := firstMap

			for {
				var pageData map[string]any
				if pendingPage != nil {
					pageData = pendingPage
					pendingPage = nil
				} else {
					rawP, err := ctx.RequestJSON("bbs", "GET", "/api/search", httpclient.RequestOptions{
						Params:      buildParams(curOff, batchLimit),
						RequireAuth: true,
					})
					if err != nil {
						return err
					}
					if err := checkNotIncomplete(rawP, "Search"); err != nil {
						return err
					}
					pm, ok := rawP.(map[string]any)
					if !ok {
						break
					}
					pageData = pm
				}
				lastPageObj = pageData
				batch := mapRowsFromKey(pageData, "results")
				pagesFetched++
				totalScanned += len(batch)
				curOff += len(batch)
				backendHasMore = boolVal(pageData["has_more"]) && len(batch) > 0

				for _, item := range batch {
					if !serverHandledExclude && len(excludedSet) > 0 {
						if itemFID, ok := intVal(item["forum_id"]); ok && excludedSet[itemFID] {
							filteredOut++
							continue
						}
					}
					if grouped {
						tidKey := -totalScanned
						if rawTID, ok := intVal(item["thread_id"]); ok {
							tidKey = rawTID
						}
						if _, exists := threadGroups[tidKey]; !exists {
							threadOrder = append(threadOrder, tidKey)
							threadGroups[tidKey] = []map[string]any{item}
						} else {
							threadGroups[tidKey] = append(threadGroups[tidKey], item)
						}
					} else {
						keptFlat = append(keptFlat, item)
					}
				}

				if !backendHasMore {
					break
				}
				if !allPages {
					if grouped && len(threadOrder) >= limit {
						break
					}
					if !grouped && len(keptFlat) >= limit {
						break
					}
					if pagesFetched >= searchGroupMaxPages {
						break
					}
				}
			}

			scanCapped := backendHasMore && !allPages && pagesFetched >= searchGroupMaxPages &&
				((grouped && len(threadOrder) < limit) || (!grouped && len(keptFlat) < limit))

			var finalRows []map[string]any
			var uniqueThreads int
			var truncatedLocal bool
			if grouped {
				lim := limit
				if allPages {
					lim = 0
				}
				finalRows, uniqueThreads, truncatedLocal = selectGroupedThreadHits(threadOrder, threadGroups, perThread, positiveTerms, lim)
			} else {
				truncatedLocal = !allPages && len(keptFlat) > limit
				if allPages || len(keptFlat) <= limit {
					finalRows = keptFlat
				} else {
					finalRows = keptFlat[:limit]
				}
				uniq := map[int]bool{}
				for _, r := range finalRows {
					if tid, ok := intVal(r["thread_id"]); ok {
						uniq[tid] = true
					}
				}
				uniqueThreads = len(uniq)
			}
			effectiveHasMore := backendHasMore || truncatedLocal

			stripKeys := map[string]bool{
				"total": true, "total_estimate": true, "total_is_exact": true,
				"total_relation": true, "total_unit": true, "group_by": true,
			}
			mergedPayload := map[string]any{}
			for k, v := range lastPageObj {
				if !stripKeys[k] {
					mergedPayload[k] = v
				}
			}
			mergedPayload["offset"] = offset
			mergedPayload["limit"] = limit
			mergedPayload["has_more"] = !allPages && effectiveHasMore
			mergedPayload["scanned_hits"] = totalScanned
			mergedPayload["results"] = finalRows
			if grouped {
				mergedPayload["group_by"] = "thread"
				mergedPayload["grouped_by"] = "thread"
				mergedPayload["per_thread"] = perThread
				mergedPayload["unique_threads"] = uniqueThreads
				mergedPayload["group_scan_capped"] = scanCapped
			}
			if len(excludedList) > 0 {
				mergedPayload["excluded_forum_ids"] = excludedList
				if !serverHandledExclude {
					mergedPayload["filtered_out_count"] = filteredOut
				}
			}
			rel := strAny(lastPageObj["total_relation"])
			if !backendHasMore && !truncatedLocal && offset == 0 && rel != "gte" && rel != "approx" {
				mergedPayload["total"] = len(finalRows)
			}

			emitSearch(mergedPayload, finalRows)
			if scanCapped && !ctx.IsJSON && !ctx.Quiet {
				fmt.Fprintf(
					ctx.errWriter(),
					"[fu] 已扫描 %d 条候选命中并聚合出 %d 个主题；如需全量扫描请加 --all，或改用 --sort relevance 在服务端按主题去重。\n",
					totalScanned, uniqueThreads,
				)
			}
			return nil
		},
	}

	cmd.Flags().StringVar(&scope, "scope", "all", "Text scope: all, title, body, author, or forum.")
	cmd.Flags().StringVar(&author, "author", "", "Exact author username filter.")
	cmd.Flags().IntVar(&authorID, "author-id", 0, "Exact author UID filter.")
	cmd.Flags().IntVar(&forumID, "forum-id", 0, "Exact forum ID filter.")
	cmd.Flags().StringArrayVar(&excludeForumIDs, "exclude-forum-id", nil, "Exclude forum ID(s), comma-separated or repeatable.")
	cmd.Flags().IntVar(&threadID, "thread-id", 0, "Exact thread ID filter.")
	cmd.Flags().StringVar(&after, "after", "", "Start date inclusive (YYYY-MM-DD or relative days like 7d).")
	cmd.Flags().StringVar(&before, "before", "", "End date inclusive (YYYY-MM-DD or relative days like 30d).")
	cmd.Flags().BoolVar(&hasImages, "has-images", false, "Only return posts/threads with images.")
	cmd.Flags().BoolVar(&hasAttachments, "has-attachments", false, "Only return posts/threads with attachments.")
	cmd.Flags().StringVar(&sortOrder, "sort", "newest", "Sort order: newest, oldest, relevance, or hot.")
	cmd.Flags().StringVar(&groupBy, "group-by", "none", "Result grouping: none or thread.")
	cmd.Flags().IntVar(&perThread, "per-thread", 1, "Max representative hits per thread when --group-by thread is set.")
	cmd.Flags().BoolVar(&clean, "clean", false, "Clean Discuz BBCode in JSON/JSONL excerpt output.")
	cmd.Flags().BoolVar(&raw, "raw", false, "Keep raw uncleaned BBCode in markdown/table output.")
	cmd.Flags().IntVar(&limit, "limit", 20, "Results (or unique threads when grouped) per page.")
	cmd.Flags().IntVar(&offset, "offset", 0, "Initial result offset.")
	cmd.Flags().BoolVar(&allPages, "all", false, "Fetch all matching pages via offset pagination.")
	return cmd
}
