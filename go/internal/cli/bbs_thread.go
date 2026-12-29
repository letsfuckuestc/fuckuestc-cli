package cli

import (
	"errors"
	"fmt"
	"io"
	"net/url"
	"os"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"sync"

	"github.com/spf13/cobra"

	"github.com/letsfuckuestc/fuckuestc-cli/go/internal/bbcode"
	clierr "github.com/letsfuckuestc/fuckuestc-cli/go/internal/errors"
	"github.com/letsfuckuestc/fuckuestc-cli/go/internal/httpclient"
	"github.com/letsfuckuestc/fuckuestc-cli/go/internal/output"
)

const (
	maxFloorSpan                = 10_000
	floorGapCoalesce            = 20
	maxNonImageAttachmentLookup = 50
	maxMediaPages               = 10
)

var (
	threadRegexOnce sync.Once
	floorRangeRE    *regexp.Regexp
	tidsSplitRE     *regexp.Regexp
)

func initThreadRegexes() {
	threadRegexOnce.Do(func() {
		floorRangeRE = regexp.MustCompile(`^(\d+)\s*-\s*(\d+)$`)
		tidsSplitRE = regexp.MustCompile(`[\s,]+`)
	})
}

type floorInterval struct {
	lo int
	hi int
}

func attachmentMDLabel(att map[string]any, plain bool) string {
	aid := strAny(att["attachment_id"])
	filename := strings.TrimSpace(strAny(att["filename"]))
	if filename == "" {
		filename = strings.TrimSpace(strAny(att["alt"]))
	}
	if filename == "" {
		filename = "attachment-" + aid
	}
	attURL := strings.TrimSpace(strAny(att["url"]))
	if attURL == "" {
		attURL = strings.TrimSpace(strAny(att["orig_url"]))
	}
	kind := strings.ToLower(strAny(att["kind"]))
	ctype := strings.ToLower(strAny(att["content_type"]))
	isImg := kind == "image" || strings.HasPrefix(ctype, "image/")
	if plain {
		labelKind := "附件"
		if isImg {
			labelKind = "图片"
		}
		if attURL != "" {
			return fmt.Sprintf("[%s: %s (%s)]", labelKind, filename, attURL)
		}
		return fmt.Sprintf("[%s: %s]", labelKind, filename)
	}
	safeName := strings.ReplaceAll(strings.ReplaceAll(filename, "[", `\[`), "]", `\]`)
	if attURL != "" {
		if isImg {
			return fmt.Sprintf("![%s](%s)", safeName, attURL)
		}
		return fmt.Sprintf("[%s](%s)", safeName, attURL)
	}
	return fmt.Sprintf("[附件 #%s: %s]", aid, safeName)
}

func makeAttachmentResolver(attByID map[int]map[string]any, plain bool) bbcode.AttachmentResolver {
	if len(attByID) == 0 {
		return nil
	}
	return func(aid int, _ string) string {
		att, ok := attByID[aid]
		if !ok {
			return fmt.Sprintf("[附件 #%d]", aid)
		}
		return attachmentMDLabel(att, plain)
	}
}

func renderThreadMarkdown(thread map[string]any, posts []map[string]any, raw bool, attByID map[int]map[string]any) string {
	tidStr := strAny(thread["thread_id"])
	subject := strAny(thread["subject"])
	if subject == "" {
		subject = "Thread #" + tidStr
	}
	forumName := strAny(thread["forum_name"])
	author := strAny(thread["author"])
	createdStr := bbcode.FormatBBSTimestamp(thread["created_at"])

	var headerBits []string
	if tidStr != "" {
		headerBits = append(headerBits, "Thread: #"+tidStr)
	}
	if forumName != "" {
		headerBits = append(headerBits, "Forum: "+forumName)
	}
	if author != "" {
		headerBits = append(headerBits, "Author: "+author)
	}
	if createdStr != "" {
		headerBits = append(headerBits, "Created: "+createdStr)
	}

	resolver := makeAttachmentResolver(attByID, false)
	lines := []string{"# " + subject}
	if len(headerBits) > 0 {
		lines = append(lines, strings.Join(headerBits, " · "))
	}
	lines = append(lines, "")

	for _, post := range posts {
		floorLabel := "Post"
		if seq, ok := intVal(post["sequence_no"]); ok {
			floorLabel = fmt.Sprintf("#%d", seq)
		}
		headParts := []string{floorLabel}
		if pa := strings.TrimSpace(strAny(post["author"])); pa != "" {
			headParts = append(headParts, pa)
		}
		if ps := bbcode.FormatBBSTimestamp(post["posted_at"]); ps != "" {
			headParts = append(headParts, fmt.Sprintf("(%s)", ps))
		}
		lines = append(lines, "## "+strings.Join(headParts, " "), "")
		rawContent := strAny(post["content"])
		body := rawContent
		if !raw {
			body = bbcode.ToMarkdown(rawContent, resolver)
		}
		lines = append(lines, body, "")
	}
	return strings.TrimRight(strings.Join(lines, "\n"), "\n") + "\n"
}

func renderThreadPlain(thread map[string]any, posts []map[string]any, raw bool, attByID map[int]map[string]any) string {
	tidStr := strAny(thread["thread_id"])
	subject := strAny(thread["subject"])
	if subject == "" {
		subject = "Thread #" + tidStr
	}
	forumName := strAny(thread["forum_name"])
	resolver := makeAttachmentResolver(attByID, true)

	titleLine := subject
	if tidStr != "" {
		titleLine = fmt.Sprintf("%s (tid=%s)", subject, tidStr)
	}
	if forumName != "" {
		titleLine = fmt.Sprintf("%s [%s]", titleLine, forumName)
	}
	lines := []string{titleLine, ""}
	for _, post := range posts {
		floorLabel := "Post"
		if seq, ok := intVal(post["sequence_no"]); ok {
			floorLabel = fmt.Sprintf("#%d", seq)
		}
		headParts := []string{floorLabel}
		if pa := strings.TrimSpace(strAny(post["author"])); pa != "" {
			headParts = append(headParts, pa)
		}
		if ps := bbcode.FormatBBSTimestamp(post["posted_at"]); ps != "" {
			headParts = append(headParts, fmt.Sprintf("(%s)", ps))
		}
		lines = append(lines, strings.Join(headParts, " "))
		rawContent := strAny(post["content"])
		body := rawContent
		if !raw {
			body = bbcode.ToPlain(rawContent, resolver)
		}
		if body != "" {
			lines = append(lines, body)
		}
		lines = append(lines, "")
	}
	return strings.TrimRight(strings.Join(lines, "\n"), "\n") + "\n"
}

func parseTIDsSource(ctx *CliContext, args []string, tidsFile string, hasTidsFile bool) ([]int, error) {
	var resolved []int
	seen := map[int]bool{}
	addTID := func(val int, src string) error {
		if val <= 0 {
			return clierr.New(fmt.Sprintf("Thread ID must be a positive integer in %s (got %d).", src, val), clierr.Usage)
		}
		if !seen[val] {
			seen[val] = true
			resolved = append(resolved, val)
		}
		return nil
	}

	for _, a := range args {
		v, err := strconv.Atoi(a)
		if err != nil {
			return nil, clierr.New(fmt.Sprintf("Invalid thread ID '%s' in arguments.", a), clierr.Usage)
		}
		if err := addTID(v, "arguments"); err != nil {
			return nil, err
		}
	}

	if hasTidsFile {
		var rawText string
		var srcLabel string
		if tidsFile == "-" {
			b, err := io.ReadAll(ctx.inReader())
			if err != nil {
				return nil, clierr.New(fmt.Sprintf("Failed to read stdin: %v", err), clierr.Usage)
			}
			rawText = string(b)
			srcLabel = "stdin"
		} else {
			fp := expandUserPath(tidsFile)
			info, err := os.Stat(fp)
			if err != nil || info.IsDir() {
				return nil, clierr.New(fmt.Sprintf("Thread IDs file not found: %s", tidsFile), clierr.Usage)
			}
			b, err := os.ReadFile(fp)
			if err != nil {
				return nil, clierr.New(fmt.Sprintf("Failed to read --tids-file '%s': %v", tidsFile, err), clierr.Usage)
			}
			rawText = string(b)
			srcLabel = fp
		}
		initThreadRegexes()
		for _, line := range strings.Split(rawText, "\n") {
			cleanLine, _, _ := strings.Cut(line, "#")
			cleanLine = strings.TrimSpace(cleanLine)
			if cleanLine == "" {
				continue
			}
			for _, tok := range tidsSplitRE.Split(cleanLine, -1) {
				tok = strings.TrimSpace(tok)
				if tok == "" {
					continue
				}
				v, err := strconv.Atoi(tok)
				if err != nil {
					return nil, clierr.New(fmt.Sprintf("Invalid thread ID '%s' in %s.", tok, srcLabel), clierr.Usage)
				}
				if err := addTID(v, srcLabel); err != nil {
					return nil, err
				}
			}
		}
	}

	if len(resolved) == 0 {
		return nil, clierr.New("Provide at least one positive thread ID or --tids-file <path|->.", clierr.Usage)
	}
	return resolved, nil
}

func parseFloorIntervals(rawFloors string, includeOP bool) ([]floorInterval, error) {
	initThreadRegexes()
	var intervals []floorInterval
	for _, tok := range splitCSV(rawFloors) {
		allDigits := true
		for _, r := range tok {
			if r < '0' || r > '9' {
				allDigits = false
				break
			}
		}
		if allDigits && tok != "" {
			val, _ := strconv.Atoi(tok)
			if val <= 0 {
				return nil, clierr.New(fmt.Sprintf("Floor number must be >= 1 in --floors (got '%s').", tok), clierr.Usage)
			}
			intervals = append(intervals, floorInterval{lo: val, hi: val})
			continue
		}
		m := floorRangeRE.FindStringSubmatch(tok)
		if m == nil {
			return nil, clierr.New(fmt.Sprintf("Invalid floor slice '%s' in --floors. Use e.g. '1,125-135'.", tok), clierr.Usage)
		}
		lo, _ := strconv.Atoi(m[1])
		hi, _ := strconv.Atoi(m[2])
		if lo <= 0 || hi < lo {
			return nil, clierr.New(fmt.Sprintf("Invalid floor range '%s' in --floors (start must be >= 1 and <= end).", tok), clierr.Usage)
		}
		intervals = append(intervals, floorInterval{lo: lo, hi: hi})
	}
	if len(intervals) == 0 {
		return nil, clierr.New("--floors must specify at least one floor or range (e.g. '1,125-135').", clierr.Usage)
	}
	if includeOP {
		intervals = append(intervals, floorInterval{lo: 1, hi: 1})
	}
	sort.Slice(intervals, func(i, j int) bool {
		if intervals[i].lo != intervals[j].lo {
			return intervals[i].lo < intervals[j].lo
		}
		return intervals[i].hi < intervals[j].hi
	})
	var merged []floorInterval
	for _, iv := range intervals {
		if len(merged) > 0 && iv.lo <= merged[len(merged)-1].hi+1 {
			if iv.hi > merged[len(merged)-1].hi {
				merged[len(merged)-1].hi = iv.hi
			}
		} else {
			merged = append(merged, iv)
		}
	}
	totalReq := 0
	for _, iv := range merged {
		totalReq += iv.hi - iv.lo + 1
	}
	if totalReq > maxFloorSpan {
		return nil, clierr.New(
			fmt.Sprintf("--floors requests %d floors (max %d). Narrow your floor ranges.", totalReq, maxFloorSpan),
			clierr.Usage,
		)
	}
	return merged, nil
}

func coalesceFetchSpans(intervals []floorInterval) []floorInterval {
	if len(intervals) == 0 {
		return nil
	}
	spans := []floorInterval{intervals[0]}
	for _, iv := range intervals[1:] {
		last := &spans[len(spans)-1]
		if iv.lo-last.hi <= floorGapCoalesce {
			if iv.hi > last.hi {
				last.hi = iv.hi
			}
		} else {
			spans = append(spans, iv)
		}
	}
	return spans
}

func floorInIntervals(seqVal any, intervals []floorInterval) bool {
	seq, ok := intVal(seqVal)
	if !ok {
		return false
	}
	for _, iv := range intervals {
		if seq >= iv.lo && seq <= iv.hi {
			return true
		}
	}
	return false
}

func isOPPost(post, threadInfo map[string]any) bool {
	if seq, ok := intVal(post["sequence_no"]); ok && seq == 1 {
		return true
	}
	tAID, okT := intVal(threadInfo["author_id"])
	pAID, okP := intVal(post["author_id"])
	if okT && tAID > 0 && okP && pAID > 0 {
		return pAID == tAID
	}
	tAuthor := strings.TrimSpace(strAny(threadInfo["author"]))
	pAuthor := strings.TrimSpace(strAny(post["author"]))
	return tAuthor != "" && pAuthor != "" && pAuthor == tAuthor
}

func postMatchesKeyword(post map[string]any, kwLower string) bool {
	raw := strAny(post["content"])
	if strings.Contains(strings.ToLower(raw), kwLower) {
		return true
	}
	return strings.Contains(strings.ToLower(bbcode.ToPlain(raw, nil)), kwLower)
}

func fetchThreadFloors(ctx *CliContext, tid int, exactIntervals []floorInterval) (map[string]any, []map[string]any, int, error) {
	spans := coalesceFetchSpans(exactIntervals)
	type postKey struct {
		seq  int
		spid string
	}
	byKey := map[postKey]map[string]any{}
	var threadInfo map[string]any
	var lastData map[string]any
	hasTotalPC := false
	totalPC := 0

	recordPosts := func(batch []map[string]any) {
		for idx, p := range batch {
			seqKey := -1
			if s, ok := intVal(p["sequence_no"]); ok {
				seqKey = s
			}
			spid := strAny(p["source_post_id"])
			if spid == "" {
				spid = fmt.Sprintf("idx-%d-%d", idx, seqKey)
			}
			byKey[postKey{seq: seqKey, spid: spid}] = p
		}
	}

	for _, span := range spans {
		spanSize := span.hi - span.lo + 1
		reqLimit := 50
		if span.lo == 1 && span.hi == 1 {
			reqLimit = 1
		} else {
			if spanSize > reqLimit {
				reqLimit = spanSize
			}
			if reqLimit > 500 {
				reqLimit = 500
			}
		}
		probeOffset := span.lo - 1
		if probeOffset < 0 {
			probeOffset = 0
		}
		if hasTotalPC && totalPC > 0 {
			maxOff := totalPC - reqLimit
			if maxOff < 0 {
				maxOff = 0
			}
			if probeOffset > maxOff {
				probeOffset = maxOff
			}
		}

		loBound := 0
		hasHiBound := false
		hiBound := 0
		visited := map[int]bool{}
		spanDone := false
		const maxIter = 40

		for iter := 0; iter < maxIter; iter++ {
			if visited[probeOffset] {
				if hasHiBound && loBound < hiBound {
					cand := (loBound + hiBound) / 2
					if !visited[cand] {
						probeOffset = cand
					} else {
						break
					}
				} else {
					break
				}
			}
			visited[probeOffset] = true

			rawResp, err := ctx.RequestJSON("bbs", "GET", fmt.Sprintf("/api/threads/%d", tid), httpclient.RequestOptions{
				Params: url.Values{
					"full":      {"1"},
					"offset":    {strconv.Itoa(probeOffset)},
					"limit":     {strconv.Itoa(reqLimit)},
					"max_chars": {"1000000"},
				},
				RequireAuth: true,
			})
			if err != nil {
				return nil, nil, 0, err
			}
			if err := checkNotIncomplete(rawResp, "Full thread read"); err != nil {
				return nil, nil, 0, err
			}
			data, _ := rawResp.(map[string]any)
			lastData = data
			if threadInfo == nil {
				if tm, ok := data["thread"].(map[string]any); ok {
					threadInfo = tm
				}
			}
			if pc, ok := intVal(data["post_count"]); ok {
				totalPC = pc
				hasTotalPC = true
			}

			batch := mapRowsFromKey(data, "posts")
			recordPosts(batch)
			hasMore := boolVal(data["has_more"]) || (data["complete"] != nil && !boolVal(data["complete"]))

			if len(batch) == 0 {
				if probeOffset <= loBound {
					spanDone = true
					break
				}
				if !hasHiBound || probeOffset < hiBound {
					hiBound = probeOffset
					hasHiBound = true
				}
				if hasTotalPC {
					if totalPC <= 0 {
						spanDone = true
						break
					}
					if totalPC < hiBound {
						hiBound = totalPC
					}
					fallback := totalPC - reqLimit
					if fallback < loBound {
						fallback = loBound
					}
					if fallback < hiBound && !visited[fallback] {
						probeOffset = fallback
						continue
					}
				}
				if loBound >= hiBound {
					spanDone = true
					break
				}
				probeOffset = (loBound + hiBound) / 2
				continue
			}

			firstSeq, hasFirst := intVal(batch[0]["sequence_no"])
			lastSeq, hasLast := intVal(batch[len(batch)-1]["sequence_no"])
			nextOff := probeOffset + len(batch)
			if no, ok := intVal(data["next_offset"]); ok {
				nextOff = no
			}

			// Case 1: Overshot span.lo
			if hasFirst && firstSeq > span.lo && probeOffset > loBound {
				if !hasHiBound || probeOffset < hiBound {
					hiBound = probeOffset
					hasHiBound = true
				}
				diff := firstSeq - span.lo
				if diff < 1 {
					diff = 1
				}
				est := probeOffset - diff
				if est < loBound {
					est = loBound
				}
				if est >= hiBound || visited[est] {
					est = (loBound + hiBound) / 2
				}
				probeOffset = est
				continue
			}

			// Case 2: Undershot span.lo
			if hasLast && lastSeq < span.lo {
				if !hasMore {
					spanDone = true
					break
				}
				if nextOff <= probeOffset {
					return nil, nil, 0, clierr.WithPayload(
						fmt.Sprintf("Floor seek stalled at offset %d before floor #%d.", probeOffset, span.lo),
						clierr.Incomplete, "", data,
					)
				}
				if nextOff > loBound {
					loBound = nextOff
				}
				if hasHiBound {
					if loBound >= hiBound {
						alreadyMax := -1
						for k := range byKey {
							if k.seq >= span.lo && k.seq > alreadyMax {
								alreadyMax = k.seq
							}
						}
						if alreadyMax >= span.hi {
							spanDone = true
							break
						}
						probeOffset = hiBound
						hasHiBound = false
						continue
					}
					if hiBound-loBound <= reqLimit {
						probeOffset = loBound
					} else {
						probeOffset = (loBound + hiBound) / 2
					}
				} else {
					probeOffset = nextOff
				}
				continue
			}

			// Case 3: Covered span.lo; advance until span.hi
			if hasLast && lastSeq >= span.hi {
				spanDone = true
				break
			}
			if !hasMore {
				spanDone = true
				break
			}
			if nextOff <= probeOffset {
				return nil, nil, 0, clierr.WithPayload(
					fmt.Sprintf("Floor scan stalled at offset %d before floor #%d.", probeOffset, span.hi),
					clierr.Incomplete, "", data,
				)
			}
			if nextOff > loBound {
				loBound = nextOff
			}
			hasHiBound = false
			probeOffset = nextOff
		}

		if !spanDone {
			return nil, nil, 0, clierr.WithPayload(
				fmt.Sprintf("Targeted floor fetch for %d-%d did not complete within 40 requests.", span.lo, span.hi),
				clierr.Incomplete, "", lastData,
			)
		}
	}

	var matched []map[string]any
	for _, p := range byKey {
		if floorInIntervals(p["sequence_no"], exactIntervals) {
			matched = append(matched, p)
		}
	}
	sort.Slice(matched, func(i, j int) bool {
		si, okI := intVal(matched[i]["sequence_no"])
		sj, okJ := intVal(matched[j]["sequence_no"])
		if !okI {
			si = 1_000_000_000
		}
		if !okJ {
			sj = 1_000_000_000
		}
		if si != sj {
			return si < sj
		}
		return strAny(matched[i]["source_post_id"]) < strAny(matched[j]["source_post_id"])
	})
	if threadInfo == nil {
		threadInfo = map[string]any{}
	}
	pc := len(matched)
	if hasTotalPC {
		pc = totalPC
	} else if lpc, ok := intVal(lastData["post_count"]); ok {
		pc = lpc
	}
	return threadInfo, matched, pc, nil
}

func hydrateThreadAttachments(
	ctx *CliContext,
	tid int,
	posts []map[string]any,
) (map[int]map[string]any, []map[string]any, map[string][]map[string]any, map[int][]map[string]any) {
	if len(posts) == 0 {
		return map[int]map[string]any{}, []map[string]any{}, map[string][]map[string]any{}, map[int][]map[string]any{}
	}
	returnedSPIDs := map[string]bool{}
	returnedSeqs := map[int]bool{}
	var inlineAIDs []int
	seenInline := map[int]bool{}

	for _, p := range posts {
		if sp := strAny(p["source_post_id"]); sp != "" {
			returnedSPIDs[sp] = true
		}
		if seq, ok := intVal(p["sequence_no"]); ok {
			returnedSeqs[seq] = true
		}
		if aids, ok := p["attachment_ids"].([]int); ok {
			for _, aid := range aids {
				if !seenInline[aid] {
					seenInline[aid] = true
					inlineAIDs = append(inlineAIDs, aid)
				}
			}
		}
	}

	attByID := map[int]map[string]any{}
	bySPID := map[string][]map[string]any{}
	bySeq := map[int][]map[string]any{}

	cursor := ""
	for page := 0; page < maxMediaPages; page++ {
		params := url.Values{"limit": {"120"}}
		if cursor != "" {
			params.Set("cursor", cursor)
		}
		rawM, err := ctx.RequestJSON("bbs", "GET", fmt.Sprintf("/api/thread/%d/media", tid), httpclient.RequestOptions{
			Params:      params,
			RequireAuth: true,
		})
		if err != nil {
			break
		}
		mediaData, ok := rawM.(map[string]any)
		if !ok {
			break
		}
		for _, it := range mapRowsFromKey(mediaData, "items") {
			aid, ok := intVal(it["attachment_id"])
			if !ok {
				continue
			}
			spid := strAny(it["source_post_id"])
			seq, hasSeq := intVal(it["sequence_no"])
			relevant := seenInline[aid] || (spid != "" && returnedSPIDs[spid]) || (hasSeq && returnedSeqs[seq])
			if !relevant {
				continue
			}
			fname := strAny(it["alt"])
			if fname == "" {
				fname = strconv.Itoa(aid)
			}
			u := strAny(it["orig_url"])
			if u == "" {
				u = strAny(it["preview_url"])
			}
			entry := map[string]any{
				"attachment_id":  aid,
				"filename":       fname,
				"kind":           "image",
				"url":            u,
				"preview_url":    strAny(it["preview_url"]),
				"size_label":     strAny(it["orig_label"]),
				"source_post_id": spid,
				"sequence_no":    it["sequence_no"],
			}
			if _, exists := attByID[aid]; !exists {
				attByID[aid] = entry
				if spid != "" {
					bySPID[spid] = append(bySPID[spid], entry)
				}
				if hasSeq {
					bySeq[seq] = append(bySeq[seq], entry)
				}
			}
		}
		if !boolVal(mediaData["has_more"]) || strings.TrimSpace(strAny(mediaData["next_cursor"])) == "" {
			break
		}
		cursor = strings.TrimSpace(strAny(mediaData["next_cursor"]))
	}

	resolvedMissing := 0
	for _, aid := range inlineAIDs {
		if _, ok := attByID[aid]; ok {
			continue
		}
		if resolvedMissing >= maxNonImageAttachmentLookup {
			break
		}
		resolvedMissing++
		rawInfo, err := ctx.RequestJSON("bbs", "GET", fmt.Sprintf("/api/attachment/%d", aid), httpclient.RequestOptions{
			RequireAuth: true,
		})
		if err != nil {
			code := int(clierr.Error)
			var ce *clierr.CliError
			if errors.As(err, &ce) {
				code = int(ce.ExitCode)
			}
			attByID[aid] = map[string]any{
				"attachment_id": aid,
				"error":         err.Error(),
				"exit_code":     code,
			}
			continue
		}
		if info, ok := rawInfo.(map[string]any); ok {
			ct := strAny(info["content_type"])
			kind := "file"
			if strings.HasPrefix(strings.ToLower(ct), "image/") {
				kind = "image"
			}
			fname := strAny(info["filename"])
			if fname == "" {
				fname = strconv.Itoa(aid)
			}
			bc := info["byte_count"]
			if bc == nil {
				bc = info["downloaded_size"]
			}
			if bc == nil {
				bc = info["source_size"]
			}
			attByID[aid] = map[string]any{
				"attachment_id": aid,
				"filename":      fname,
				"content_type":  ct,
				"kind":          kind,
				"url":           strAny(info["url"]),
				"byte_count":    bc,
			}
		}
	}

	orderedAtts := make([]map[string]any, 0, len(attByID))
	emitted := map[int]bool{}
	for _, p := range posts {
		spid := strAny(p["source_post_id"])
		seq, hasSeq := intVal(p["sequence_no"])
		if aids, ok := p["attachment_ids"].([]int); ok {
			for _, aid := range aids {
				if att, ok := attByID[aid]; ok && !emitted[aid] {
					emitted[aid] = true
					orderedAtts = append(orderedAtts, att)
				}
			}
		}
		for _, entry := range bySPID[spid] {
			aid, _ := intVal(entry["attachment_id"])
			if !emitted[aid] {
				emitted[aid] = true
				orderedAtts = append(orderedAtts, entry)
			}
		}
		if hasSeq {
			for _, entry := range bySeq[seq] {
				aid, _ := intVal(entry["attachment_id"])
				if !emitted[aid] {
					emitted[aid] = true
					orderedAtts = append(orderedAtts, entry)
				}
			}
		}
	}
	return attByID, orderedAtts, bySPID, bySeq
}

func finalizeThreadPayload(
	ctx *CliContext,
	tid int,
	basePayload map[string]any,
	rawPosts []map[string]any,
	clean bool,
	withAttachments bool,
) (map[string]any, []map[string]any, []map[string]any, map[int]map[string]any) {
	rawThread, _ := basePayload["thread"].(map[string]any)
	if rawThread == nil {
		rawThread = map[string]any{}
	}
	threadInfo := bbcode.EnrichTimestampISO(rawThread, "created_at", "latest_post_at")

	prepared := make([]map[string]any, len(rawPosts))
	renderPosts := make([]map[string]any, len(rawPosts))
	rawContents := make([]string, len(rawPosts))
	var allAttIDs []int
	seenAtt := map[int]bool{}

	for i, post := range rawPosts {
		p := bbcode.EnrichTimestampISO(post, "posted_at")
		rawText := strAny(p["content"])
		rawContents[i] = rawText
		refs := bbcode.ExtractAttachmentRefs(rawText)
		if len(refs) > 0 {
			aids := make([]int, len(refs))
			for j, r := range refs {
				aids[j] = r.AttachmentID
				if !seenAtt[r.AttachmentID] {
					seenAtt[r.AttachmentID] = true
					allAttIDs = append(allAttIDs, r.AttachmentID)
				}
			}
			p["attachment_ids"] = aids
		}
		prepared[i] = p
		renderPosts[i] = shallowCopyMap(p)
	}

	attByID := map[int]map[string]any{}
	var threadAtts []map[string]any
	if withAttachments {
		var bySPID map[string][]map[string]any
		var bySeq map[int][]map[string]any
		attByID, threadAtts, bySPID, bySeq = hydrateThreadAttachments(ctx, tid, prepared)
		for i := range prepared {
			p := prepared[i]
			rp := renderPosts[i]
			spid := strAny(p["source_post_id"])
			seq, hasSeq := intVal(p["sequence_no"])
			var pAtts []map[string]any
			seenP := map[int]bool{}
			if aids, ok := p["attachment_ids"].([]int); ok {
				for _, aid := range aids {
					if att, ok := attByID[aid]; ok && !seenP[aid] {
						seenP[aid] = true
						pAtts = append(pAtts, att)
					}
				}
			}
			for _, entry := range bySPID[spid] {
				aid, _ := intVal(entry["attachment_id"])
				if !seenP[aid] {
					seenP[aid] = true
					pAtts = append(pAtts, entry)
				}
			}
			if hasSeq {
				for _, entry := range bySeq[seq] {
					aid, _ := intVal(entry["attachment_id"])
					if !seenP[aid] {
						seenP[aid] = true
						pAtts = append(pAtts, entry)
					}
				}
			}
			if len(pAtts) > 0 {
				p["attachments"] = pAtts
				rp["attachments"] = pAtts
			}
		}
	}

	if clean {
		mdResolver := makeAttachmentResolver(attByID, false)
		for i, rawText := range rawContents {
			prepared[i]["content"] = bbcode.ToMarkdown(rawText, mdResolver)
		}
	}

	outPayload := shallowCopyMap(basePayload)
	outPayload["thread"] = threadInfo
	outPayload["posts"] = prepared
	if len(allAttIDs) > 0 {
		outPayload["attachment_ids"] = allAttIDs
	}
	if withAttachments {
		if threadAtts == nil {
			threadAtts = []map[string]any{}
		}
		outPayload["attachments"] = threadAtts
	}
	return outPayload, prepared, renderPosts, attByID
}

type singleThreadOpts struct {
	useExcerpt       bool
	resolvedPage     int
	resolvedPageSize int
	offset           int
	limit            int
	maxChars         int
	allPages         bool
	floorIntervals   []floorInterval
	onlyOP           bool
	matchKeyword     string
	includeOP        bool
	clean            bool
	withAttachments  bool
}

type singleThreadResult struct {
	payload     map[string]any
	posts       []map[string]any
	renderPosts []map[string]any
	attMap      map[int]map[string]any
	stderrHint  string
}

func readSingleThread(ctx *CliContext, tid int, o singleThreadOpts) (*singleThreadResult, error) {
	if o.useExcerpt {
		if !o.allPages {
			raw, err := ctx.RequestJSON("bbs", "GET", fmt.Sprintf("/api/threads/%d", tid), httpclient.RequestOptions{
				Params: url.Values{
					"page":      {strconv.Itoa(o.resolvedPage)},
					"page_size": {strconv.Itoa(o.resolvedPageSize)},
				},
				RequireAuth: true,
			})
			if err != nil {
				return nil, err
			}
			if err := checkNotIncomplete(raw, "Thread read"); err != nil {
				return nil, err
			}
			data, _ := raw.(map[string]any)
			posts := mapRowsFromKey(data, "posts")
			hint := ""
			if boolVal(data["has_more"]) {
				hint = fmt.Sprintf(
					"[fu] 当前仅显示第 %d 页（%d 层）；加 --all 可拉取整帖全部楼层，或加 --page %d 继续翻页。\n",
					o.resolvedPage, len(posts), o.resolvedPage+1,
				)
			}
			payload, fp, rp, am := finalizeThreadPayload(ctx, tid, data, posts, o.clean, o.withAttachments)
			return &singleThreadResult{payload: payload, posts: fp, renderPosts: rp, attMap: am, stderrHint: hint}, nil
		}

		curPage := o.resolvedPage
		var stitched []map[string]any
		var threadInfo map[string]any
		var lastData map[string]any
		for {
			raw, err := ctx.RequestJSON("bbs", "GET", fmt.Sprintf("/api/threads/%d", tid), httpclient.RequestOptions{
				Params: url.Values{
					"page":      {strconv.Itoa(curPage)},
					"page_size": {strconv.Itoa(o.resolvedPageSize)},
				},
				RequireAuth: true,
			})
			if err != nil {
				return nil, err
			}
			if err := checkNotIncomplete(raw, "Thread read"); err != nil {
				return nil, err
			}
			data, _ := raw.(map[string]any)
			if threadInfo == nil {
				if tm, ok := data["thread"].(map[string]any); ok {
					threadInfo = tm
				}
			}
			batch := mapRowsFromKey(data, "posts")
			stitched = append(stitched, batch...)
			lastData = data
			if !boolVal(data["has_more"]) || len(batch) == 0 {
				break
			}
			curPage++
		}
		merged := shallowCopyMap(lastData)
		merged["thread"] = threadInfo
		merged["page"] = o.resolvedPage
		merged["page_size"] = o.resolvedPageSize
		merged["has_more"] = false
		merged["posts"] = stitched
		payload, fp, rp, am := finalizeThreadPayload(ctx, tid, merged, stitched, o.clean, o.withAttachments)
		return &singleThreadResult{payload: payload, posts: fp, renderPosts: rp, attMap: am}, nil
	}

	prependOP := func(posts []map[string]any, threadInfo *map[string]any, maxChars int) ([]map[string]any, bool, error) {
		for _, p := range posts {
			if seq, ok := intVal(p["sequence_no"]); ok && seq == 1 {
				return posts, false, nil
			}
		}
		rawOP, err := ctx.RequestJSON("bbs", "GET", fmt.Sprintf("/api/threads/%d", tid), httpclient.RequestOptions{
			Params: url.Values{
				"full":      {"1"},
				"offset":    {"0"},
				"limit":     {"1"},
				"max_chars": {strconv.Itoa(maxChars)},
			},
			RequireAuth: true,
		})
		if err != nil {
			return posts, false, err
		}
		if err := checkNotIncomplete(rawOP, "Full thread read"); err != nil {
			return posts, false, err
		}
		opData, _ := rawOP.(map[string]any)
		if *threadInfo == nil || len(*threadInfo) == 0 {
			if tm, ok := opData["thread"].(map[string]any); ok {
				*threadInfo = tm
			}
		}
		opPosts := mapRowsFromKey(opData, "posts")
		if len(opPosts) > 0 {
			if seq, ok := intVal(opPosts[0]["sequence_no"]); ok && seq == 1 {
				opPost := opPosts[0]
				opSPID := strAny(opPost["source_post_id"])
				dup := false
				for _, p := range posts {
					if ps, ok := intVal(p["sequence_no"]); ok && ps == 1 && strAny(p["source_post_id"]) == opSPID {
						dup = true
						break
					}
				}
				if !dup {
					return append([]map[string]any{opPost}, posts...), true, nil
				}
			}
		}
		return posts, false, nil
	}

	// Full-content mode with optional slicing/filtering
	hasSliceOrFilter := len(o.floorIntervals) > 0 || o.onlyOP || o.matchKeyword != ""
	if hasSliceOrFilter {
		var threadInfo map[string]any
		var candidatePosts []map[string]any
		var totalPosts int

		if len(o.floorIntervals) > 0 {
			var err error
			threadInfo, candidatePosts, totalPosts, err = fetchThreadFloors(ctx, tid, o.floorIntervals)
			if err != nil {
				return nil, err
			}
		} else {
			scanLimit := 500
			scanMaxChars := 1_000_000
			curOff := o.offset
			var lastData map[string]any
			for {
				raw, err := ctx.RequestJSON("bbs", "GET", fmt.Sprintf("/api/threads/%d", tid), httpclient.RequestOptions{
					Params: url.Values{
						"full":      {"1"},
						"offset":    {strconv.Itoa(curOff)},
						"limit":     {strconv.Itoa(scanLimit)},
						"max_chars": {strconv.Itoa(scanMaxChars)},
					},
					RequireAuth: true,
				})
				if err != nil {
					return nil, err
				}
				if err := checkNotIncomplete(raw, "Full thread read"); err != nil {
					return nil, err
				}
				data, _ := raw.(map[string]any)
				if threadInfo == nil {
					if tm, ok := data["thread"].(map[string]any); ok {
						threadInfo = tm
					}
				}
				batch := mapRowsFromKey(data, "posts")
				candidatePosts = append(candidatePosts, batch...)
				lastData = data
				hasMore := false
				if _, exists := data["has_more"]; exists {
					hasMore = boolVal(data["has_more"])
				} else if _, exists := data["complete"]; exists {
					hasMore = !boolVal(data["complete"])
				}
				if boolVal(data["complete"]) || !hasMore {
					break
				}
				nextOff, ok := intVal(data["next_offset"])
				if !ok || nextOff <= curOff || len(batch) == 0 {
					return nil, clierr.WithPayload(
						fmt.Sprintf("Full thread pagination stalled at offset %d before complete=True", curOff),
						clierr.Incomplete, "", data,
					)
				}
				curOff = nextOff
			}
			totalPosts = len(candidatePosts)
			if pc, ok := intVal(lastData["post_count"]); ok {
				totalPosts = pc
			}
		}

		kwLower := strings.ToLower(o.matchKeyword)
		filteredPosts := make([]map[string]any, 0, len(candidatePosts))
		for _, post := range candidatePosts {
			seq, hasSeq := intVal(post["sequence_no"])
			if o.includeOP && hasSeq && seq == 1 {
				filteredPosts = append(filteredPosts, post)
				continue
			}
			if o.onlyOP && !isOPPost(post, threadInfo) {
				continue
			}
			if kwLower != "" && !postMatchesKeyword(post, kwLower) {
				continue
			}
			filteredPosts = append(filteredPosts, post)
		}

		if o.includeOP {
			var err error
			filteredPosts, _, err = prependOP(filteredPosts, &threadInfo, 1_000_000)
			if err != nil {
				return nil, err
			}
		}

		totalChars := 0
		for _, p := range filteredPosts {
			totalChars += len([]rune(strAny(p["content"])))
		}
		var floorsDesc any
		if len(o.floorIntervals) > 0 {
			fs := make([]string, len(o.floorIntervals))
			for i, iv := range o.floorIntervals {
				if iv.lo == iv.hi {
					fs[i] = strconv.Itoa(iv.lo)
				} else {
					fs[i] = fmt.Sprintf("%d-%d", iv.lo, iv.hi)
				}
			}
			floorsDesc = fs
		}
		var matchVal any
		if o.matchKeyword != "" {
			matchVal = o.matchKeyword
		}
		filteredPayload := map[string]any{
			"thread":              threadInfo,
			"post_count":          totalPosts,
			"returned_post_count": len(filteredPosts),
			"returned_characters": totalChars,
			"complete":            true,
			"has_more":            false,
			"next_offset":         nil,
			"filtered":            true,
			"filters": map[string]any{
				"floors":     floorsDesc,
				"only_op":    o.onlyOP,
				"match":      matchVal,
				"include_op": o.includeOP,
			},
			"posts": filteredPosts,
		}
		payload, fp, rp, am := finalizeThreadPayload(ctx, tid, filteredPayload, filteredPosts, o.clean, o.withAttachments)
		return &singleThreadResult{payload: payload, posts: fp, renderPosts: rp, attMap: am}, nil
	}

	if !o.allPages {
		raw, err := ctx.RequestJSON("bbs", "GET", fmt.Sprintf("/api/threads/%d", tid), httpclient.RequestOptions{
			Params: url.Values{
				"full":      {"1"},
				"offset":    {strconv.Itoa(o.offset)},
				"limit":     {strconv.Itoa(o.limit)},
				"max_chars": {strconv.Itoa(o.maxChars)},
			},
			RequireAuth: true,
		})
		if err != nil {
			return nil, err
		}
		if err := checkNotIncomplete(raw, "Full thread read"); err != nil {
			return nil, err
		}
		data, _ := raw.(map[string]any)
		apiPosts := mapRowsFromKey(data, "posts")
		posts := append([]map[string]any(nil), apiPosts...)
		threadInfo, _ := data["thread"].(map[string]any)
		prepended := false
		if o.includeOP && o.offset > 0 {
			var pErr error
			posts, prepended, pErr = prependOP(posts, &threadInfo, o.maxChars)
			if pErr != nil {
				return nil, pErr
			}
		}
		outBase := shallowCopyMap(data)
		if prepended {
			outBase["returned_post_count"] = len(posts)
			totalChars := 0
			for _, p := range posts {
				totalChars += len([]rune(strAny(p["content"])))
			}
			outBase["returned_characters"] = totalChars
		}
		hasMore := boolVal(data["has_more"]) || (data["complete"] != nil && !boolVal(data["complete"]))
		hint := ""
		if hasMore {
			nextOff := o.offset + len(apiPosts)
			if no, ok := intVal(data["next_offset"]); ok {
				nextOff = no
			}
			shown := len(posts)
			label := fmt.Sprintf("当前 %d 层（offset=%d）", shown, o.offset)
			if o.offset == 0 {
				shown = len(apiPosts)
				label = fmt.Sprintf("前 %d 层", shown)
			}
			hint = fmt.Sprintf("[fu] 当前仅显示%s；加 --all 可拉取整帖全部楼层，或加 --offset %d 继续翻页。\n", label, nextOff)
		}
		payload, fp, rp, am := finalizeThreadPayload(ctx, tid, outBase, posts, o.clean, o.withAttachments)
		return &singleThreadResult{payload: payload, posts: fp, renderPosts: rp, attMap: am, stderrHint: hint}, nil
	}

	curOff := o.offset
	var stitched []map[string]any
	totalChars := 0
	var threadInfo map[string]any
	var lastData map[string]any
	for {
		raw, err := ctx.RequestJSON("bbs", "GET", fmt.Sprintf("/api/threads/%d", tid), httpclient.RequestOptions{
			Params: url.Values{
				"full":      {"1"},
				"offset":    {strconv.Itoa(curOff)},
				"limit":     {strconv.Itoa(o.limit)},
				"max_chars": {strconv.Itoa(o.maxChars)},
			},
			RequireAuth: true,
		})
		if err != nil {
			return nil, err
		}
		if err := checkNotIncomplete(raw, "Full thread read"); err != nil {
			return nil, err
		}
		data, _ := raw.(map[string]any)
		if threadInfo == nil {
			if tm, ok := data["thread"].(map[string]any); ok {
				threadInfo = tm
			}
		}
		batch := mapRowsFromKey(data, "posts")
		stitched = append(stitched, batch...)
		for _, p := range batch {
			totalChars += len([]rune(strAny(p["content"])))
		}
		lastData = data

		hasMore := false
		if _, exists := data["has_more"]; exists {
			hasMore = boolVal(data["has_more"])
		} else if _, exists := data["complete"]; exists {
			hasMore = !boolVal(data["complete"])
		}
		if boolVal(data["complete"]) || !hasMore {
			break
		}
		nextOff, ok := intVal(data["next_offset"])
		if !ok || nextOff <= curOff || len(batch) == 0 {
			return nil, clierr.WithPayload(
				fmt.Sprintf("Full thread pagination stalled at offset %d before complete=True", curOff),
				clierr.Incomplete, "", data,
			)
		}
		curOff = nextOff
	}

	if o.includeOP && o.offset > 0 {
		var prepended bool
		var err error
		stitched, prepended, err = prependOP(stitched, &threadInfo, o.maxChars)
		if err != nil {
			return nil, err
		}
		if prepended && len(stitched) > 0 {
			totalChars += len([]rune(strAny(stitched[0]["content"])))
		}
	}

	postCount := len(stitched)
	if pc, ok := intVal(lastData["post_count"]); ok {
		postCount = pc
	}
	stitchedPayload := shallowCopyMap(lastData)
	stitchedPayload["thread"] = threadInfo
	stitchedPayload["offset"] = o.offset
	stitchedPayload["limit"] = o.limit
	stitchedPayload["max_characters"] = o.maxChars
	stitchedPayload["post_count"] = postCount
	stitchedPayload["returned_post_count"] = len(stitched)
	stitchedPayload["returned_characters"] = totalChars
	stitchedPayload["complete"] = true
	stitchedPayload["has_more"] = false
	stitchedPayload["next_offset"] = nil
	stitchedPayload["truncated_by"] = []string{}
	stitchedPayload["posts"] = stitched

	payload, fp, rp, am := finalizeThreadPayload(ctx, tid, stitchedPayload, stitched, o.clean, o.withAttachments)
	return &singleThreadResult{payload: payload, posts: fp, renderPosts: rp, attMap: am}, nil
}

func newBBSThreadReadCmd(rt *AppRuntime) *cobra.Command {
	var tidsFile, floors, matchStr string
	var concurrency, page, pageSize, offset, limit, maxChars int
	var excerpt, full, allPages, onlyOP, includeOP, clean, raw, withAttachments bool

	cmd := &cobra.Command{
		Use:   "read [tids...]",
		Short: "Read one or more archived threads via GET /api/threads/<tid> (defaults to full post bodies).",
		RunE: func(cmd *cobra.Command, args []string) error {
			ctx := rt.Ctx
			if excerpt && full {
				return clierr.New("Cannot specify both --excerpt and --full.", clierr.Usage)
			}
			if clean && raw {
				return clierr.New("Cannot specify both --clean and --raw.", clierr.Usage)
			}
			if concurrency < 1 || concurrency > 8 {
				return clierr.New("--concurrency must be between 1 and 8.", clierr.Usage)
			}
			if limit < 1 || limit > 500 {
				return clierr.New("--limit must be between 1 and 500.", clierr.Usage)
			}
			if offset < 0 {
				return clierr.New("--offset must be >= 0.", clierr.Usage)
			}
			if maxChars < 1000 || maxChars > 1_000_000 {
				return clierr.New("--max-chars must be between 1000 and 1000000.", clierr.Usage)
			}

			hasTidsFile := cmd.Flags().Changed("tids-file")
			resolvedTIDs, err := parseTIDsSource(ctx, args, tidsFile, hasTidsFile)
			if err != nil {
				return err
			}
			hasPage := cmd.Flags().Changed("page")
			hasPageSize := cmd.Flags().Changed("page-size")
			if hasPage && page < 1 {
				return clierr.New("--page must be >= 1.", clierr.Usage)
			}
			if hasPageSize && (pageSize < 1 || pageSize > 100) {
				return clierr.New("--page-size must be between 1 and 100.", clierr.Usage)
			}

			matchKW := strings.TrimSpace(matchStr)
			hasFloors := cmd.Flags().Changed("floors")
			useExcerpt := excerpt || (!full && (hasPage || hasPageSize))
			if useExcerpt && (hasFloors || onlyOP || matchKW != "" || includeOP) {
				return clierr.New(
					"--floors, --only-op, --match, and --include-op require full mode (cannot combine with --excerpt/--page).",
					clierr.Usage,
				)
			}

			var floorIvs []floorInterval
			if hasFloors {
				floorIvs, err = parseFloorIntervals(floors, includeOP)
				if err != nil {
					return err
				}
			}

			resolvedPage := 1
			if hasPage {
				resolvedPage = page
			}
			resolvedPageSize := 20
			if hasPageSize {
				resolvedPageSize = pageSize
			}

			opts := singleThreadOpts{
				useExcerpt:       useExcerpt,
				resolvedPage:     resolvedPage,
				resolvedPageSize: resolvedPageSize,
				offset:           offset,
				limit:            limit,
				maxChars:         maxChars,
				allPages:         allPages,
				floorIntervals:   floorIvs,
				onlyOP:           onlyOP,
				matchKeyword:     matchKW,
				includeOP:        includeOP,
				clean:            clean,
				withAttachments:  withAttachments,
			}

			columns := []output.Column{
				{Key: "sequence_no", Label: "Floor"},
				{Key: "author", Label: "Author"},
				{Key: "posted_at", Label: "Posted At"},
				{Key: "content", Label: "Content"},
			}

			isBatch := len(resolvedTIDs) > 1 || hasTidsFile
			if !isBatch {
				tid := resolvedTIDs[0]
				res, err := readSingleThread(ctx, tid, opts)
				if err != nil {
					return err
				}
				threadInfo, _ := res.payload["thread"].(map[string]any)
				if threadInfo == nil {
					threadInfo = map[string]any{}
				}
				md := renderThreadMarkdown(threadInfo, res.renderPosts, raw, res.attMap)
				plainDoc := renderThreadPlain(threadInfo, res.renderPosts, raw, res.attMap)

				emitRows := res.posts
				eff := ctx.EffectiveFormat
				if eff != "json" && eff != "jsonl" {
					plainResolver := makeAttachmentResolver(res.attMap, true)
					emitRows = make([]map[string]any, len(res.renderPosts))
					for i, p := range res.renderPosts {
						cp := shallowCopyMap(p)
						cp["posted_at"] = bbcode.FormatBBSTimestamp(p["posted_at"])
						content := strAny(p["content"])
						if !raw {
							content = bbcode.ToPlain(content, plainResolver)
						}
						cp["content"] = content
						emitRows[i] = cp
					}
				}

				title := strAny(threadInfo["subject"])
				if title == "" {
					title = fmt.Sprintf("Thread #%d", tid)
				}
				ctx.EmitCollection(res.payload, emitRows, output.EmitOptions{
					Columns:      columns,
					Title:        title,
					PlainField:   "content",
					MarkdownText: md,
					HasMarkdown:  true,
					PlainText:    plainDoc,
					HasPlain:     true,
				})
				if res.stderrHint != "" && !ctx.IsJSON && !ctx.Quiet {
					_, _ = io.WriteString(ctx.errWriter(), res.stderrHint)
				}
				return nil
			}

			// Multi-thread concurrent batch mode sharing pooled RestClient
			_ = ctx.Client()
			type workerRes struct {
				tid int
				res *singleThreadResult
				err error
			}
			results := make([]workerRes, len(resolvedTIDs))
			maxWorkers := concurrency
			if maxWorkers > len(resolvedTIDs) {
				maxWorkers = len(resolvedTIDs)
			}
			sem := make(chan struct{}, maxWorkers)
			var wg sync.WaitGroup
			for i, targetTID := range resolvedTIDs {
				wg.Add(1)
				go func(idx, t int) {
					defer wg.Done()
					sem <- struct{}{}
					defer func() { <-sem }()
					r, e := readSingleThread(ctx, t, opts)
					results[idx] = workerRes{tid: t, res: r, err: e}
				}(i, targetTID)
			}
			wg.Wait()

			threadsOut := make([]map[string]any, 0, len(resolvedTIDs))
			renderPostsList := make([][]map[string]any, 0, len(resolvedTIDs))
			attMaps := make([]map[int]map[string]any, 0, len(resolvedTIDs))
			errorsOut := make([]map[string]any, 0)

			for _, wr := range results {
				if wr.err != nil || wr.res == nil {
					code := int(clierr.Error)
					msg := "Unknown error"
					if wr.err != nil {
						msg = wr.err.Error()
						var ce *clierr.CliError
						if errors.As(wr.err, &ce) {
							code = int(ce.ExitCode)
						}
					}
					errorsOut = append(errorsOut, map[string]any{
						"thread_id": wr.tid,
						"error":     msg,
						"exit_code": code,
					})
				} else {
					threadsOut = append(threadsOut, wr.res.payload)
					renderPostsList = append(renderPostsList, wr.res.renderPosts)
					attMaps = append(attMaps, wr.res.attMap)
				}
			}

			batchPayload := map[string]any{
				"count":     len(resolvedTIDs),
				"succeeded": len(threadsOut),
				"failed":    len(errorsOut),
				"threads":   threadsOut,
				"errors":    errorsOut,
			}

			mdDocs := make([]string, len(threadsOut))
			plainDocs := make([]string, len(threadsOut))
			summaryRows := make([]map[string]any, len(threadsOut))
			for i, t := range threadsOut {
				ti, _ := t["thread"].(map[string]any)
				if ti == nil {
					ti = map[string]any{}
				}
				mdDocs[i] = strings.TrimRight(renderThreadMarkdown(ti, renderPostsList[i], raw, attMaps[i]), "\n")
				plainDocs[i] = strings.TrimRight(renderThreadPlain(ti, renderPostsList[i], raw, attMaps[i]), "\n")
				posts := mapRowsFromKey(t, "posts")
				summaryRows[i] = map[string]any{
					"thread_id":           ti["thread_id"],
					"forum_name":          strAny(ti["forum_name"]),
					"subject":             strAny(ti["subject"]),
					"author":              strAny(ti["author"]),
					"returned_post_count": len(posts),
					"latest_post_at":      bbcode.FormatBBSTimestamp(ti["latest_post_at"]),
				}
			}
			batchMD := ""
			if len(mdDocs) > 0 {
				batchMD = strings.Join(mdDocs, "\n---\n\n") + "\n"
			}
			batchPlain := ""
			if len(plainDocs) > 0 {
				batchPlain = strings.Join(plainDocs, "\n========================================\n\n") + "\n"
			}

			batchCols := []output.Column{
				{Key: "thread_id", Label: "Thread ID"},
				{Key: "forum_name", Label: "Forum"},
				{Key: "subject", Label: "Subject"},
				{Key: "author", Label: "Author"},
				{Key: "returned_post_count", Label: "Posts"},
				{Key: "latest_post_at", Label: "Latest Post"},
			}
			emitRows := summaryRows
			if ctx.EffectiveFormat == "jsonl" {
				emitRows = threadsOut
			}
			ctx.EmitCollection(batchPayload, emitRows, output.EmitOptions{
				Columns:      batchCols,
				Title:        fmt.Sprintf("BBS Threads (%d/%d)", len(threadsOut), len(resolvedTIDs)),
				PlainField:   "thread_id",
				MarkdownText: batchMD,
				HasMarkdown:  true,
				PlainText:    batchPlain,
				HasPlain:     true,
			})

			if len(errorsOut) > 0 {
				if !ctx.Quiet {
					maxShow := len(errorsOut)
					suffix := ""
					if maxShow > 10 {
						maxShow = 10
						suffix = "..."
					}
					ids := make([]string, maxShow)
					for i := 0; i < maxShow; i++ {
						ids[i] = strAny(errorsOut[i]["thread_id"])
					}
					fmt.Fprintf(
						ctx.errWriter(),
						"[fu] 批量读取部分失败：成功 %d 帖，失败 %d 帖（tid=%s%s）。\n",
						len(threadsOut), len(errorsOut), strings.Join(ids, ","), suffix,
					)
				}
				return &silentExitError{code: clierr.Incomplete}
			}
			return nil
		},
	}

	cmd.Flags().StringVar(&tidsFile, "tids-file", "", "Read thread IDs from file path or '-' for stdin.")
	cmd.Flags().IntVar(&concurrency, "concurrency", 4, "Max concurrent requests when reading multiple threads.")
	cmd.Flags().IntVar(&page, "page", 1, "Page number (switches to excerpt page mode unless --full is passed).")
	cmd.Flags().IntVar(&pageSize, "page-size", 20, "Posts per page (switches to excerpt page mode unless --full is passed).")
	cmd.Flags().BoolVar(&excerpt, "excerpt", false, "Fetch excerpted page view instead of full post bodies.")
	cmd.Flags().BoolVar(&full, "full", false, "Fetch unexcerpted full post bodies (?full=1).")
	cmd.Flags().IntVar(&offset, "offset", 0, "Starting post offset in full mode.")
	cmd.Flags().IntVar(&limit, "limit", 100, "Max posts per request in full mode (up to 500).")
	cmd.Flags().IntVar(&maxChars, "max-chars", 80000, "Max characters per request in full mode (up to 1,000,000).")
	cmd.Flags().BoolVar(&allPages, "all", false, "Loop pagination until complete thread is stitched.")
	cmd.Flags().StringVar(&floors, "floors", "", "Read specific floor(s)/ranges, e.g. '1,125-135'.")
	cmd.Flags().BoolVar(&onlyOP, "only-op", false, "Keep only posts by the thread author (OP / #1).")
	cmd.Flags().StringVar(&matchStr, "match", "", "Filter posts containing keyword (case-insensitive substring match).")
	cmd.Flags().BoolVar(&includeOP, "include-op", false, "Always include floor #1 (OP) alongside --match, --floors, or --offset.")
	cmd.Flags().BoolVar(&clean, "clean", false, "Clean Discuz BBCode in JSON/JSONL post content output.")
	cmd.Flags().BoolVar(&raw, "raw", false, "Keep raw uncleaned BBCode in markdown/plain/table output.")
	cmd.Flags().BoolVar(&withAttachments, "with-attachments", false, "Hydrate attachment metadata via /api/thread/<tid>/media.")
	return cmd
}

type silentExitError struct {
	code clierr.ExitCode
}

func (e *silentExitError) Error() string { return "" }
