package bbcode

import (
	"encoding/json"
	"fmt"
	"html"
	"net/url"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"time"
)

var (
	BBSTimezone = time.FixedZone("Asia/Shanghai", 8*3600)

	epochMinSeconds int64 = 946684800  // 2000-01-01T00:00:00Z
	epochMaxSeconds int64 = 4102444800 // 2100-01-01T00:00:00Z

	bbRegexOnce         sync.Once
	fencedCodeRE        *regexp.Regexp
	postbgRE            *regexp.Regexp
	editNoteRE          *regexp.Regexp
	trRE                *regexp.Regexp
	tdRE                *regexp.Regexp
	trTdTagRE           *regexp.Regexp
	attachTagRE         *regexp.Regexp
	attachMDRE          *regexp.Regexp
	attachAnyRE         *regexp.Regexp
	emailAddrRE         *regexp.Regexp
	unmatchedBlockClose *regexp.Regexp
	unmatchedBBTagRE    *regexp.Regexp
	excessBlankLinesRE  *regexp.Regexp
	fenceBackticksRE    *regexp.Regexp
	codeLangCleanRE     *regexp.Regexp
	tokenRE             *regexp.Regexp
)

func initBBRegexes() {
	bbRegexOnce.Do(func() {
		fencedCodeRE = regexp.MustCompile("(?ms)^```([^\\n]*)\\n(.*?)^```[ \\t]*$")
		postbgRE = regexp.MustCompile(`(?is)\[postbg\].*?\[/postbg\]`)
		editNoteRE = regexp.MustCompile(`(?is)\[i=s\](.*?)\[/i\]`)
		trRE = regexp.MustCompile(`(?is)\[tr(?:=[^\]]*)?\](.*?)\[/tr\]`)
		tdRE = regexp.MustCompile(`(?is)\[td(?:=[^\]]*)?\](.*?)\[/td\]`)
		trTdTagRE = regexp.MustCompile(`(?i)\[/?(?:tr|td)(?:=[^\]]*)?\]`)
		attachTagRE = regexp.MustCompile(`(?i)\[attach\]\s*(\d+)\s*\[/attach\]`)
		attachMDRE = regexp.MustCompile(`!\[([^\]]*)\]\(i:(\d+)\)`)
		attachAnyRE = regexp.MustCompile(`(?i)\[attach\]\s*(\d+)\s*\[/attach\]|!\[([^\]]*)\]\(i:(\d+)\)`)
		emailAddrRE = regexp.MustCompile(`^[^\s<>@"']+@[^\s<>@"']+$`)
		unmatchedBlockClose = regexp.MustCompile(`(?i)\[/(?:align|p|indent|quote|table|list)\]`)
		unmatchedBBTagRE = regexp.MustCompile(`(?i)\[/?(?:align|p|indent|quote|table|list|size|color|font|backcolor|free|hide|fly|page|float|tr|td|b|i|u|s|strike|sup|sub|url|email|img|code|media|audio|flash|qq|\*)(?:=[^\]]*)?\]`)
		excessBlankLinesRE = regexp.MustCompile(`\n{3,}`)
		fenceBackticksRE = regexp.MustCompile("`{3,}")
		codeLangCleanRE = regexp.MustCompile(`[^A-Za-z0-9_+#.-]`)
		tokenRE = regexp.MustCompile(`\x00BB(?:BLK|INL)(\d+)\x00`)
	})
}

const markerPrefix = "\x00BB"

type AttachmentRef struct {
	AttachmentID int    `json:"attachment_id"`
	Source       string `json:"source"`
}

type AttachmentResolver func(aid int, raw string) string

func ParseEpochSeconds(value any) (int64, bool) {
	if value == nil {
		return 0, false
	}
	var ts int64
	switch v := value.(type) {
	case bool:
		return 0, false
	case int:
		ts = int64(v)
	case int64:
		ts = v
	case float64:
		ts = int64(v)
	case json.Number:
		if i, err := v.Int64(); err == nil {
			ts = i
		} else if f, err := v.Float64(); err == nil {
			ts = int64(f)
		} else {
			return 0, false
		}
	case string:
		raw := strings.TrimSpace(v)
		if raw == "" {
			return 0, false
		}
		for _, ch := range raw {
			if ch < '0' || ch > '9' {
				return 0, false
			}
		}
		i, err := strconv.ParseInt(raw, 10, 64)
		if err != nil {
			return 0, false
		}
		ts = i
	default:
		return 0, false
	}
	if ts > 10_000_000_000 {
		ts /= 1000
	}
	if ts >= epochMinSeconds && ts <= epochMaxSeconds {
		return ts, true
	}
	return 0, false
}

func FormatBBSTimestamp(value any) string {
	if value == nil || value == "" {
		return ""
	}
	ts, ok := ParseEpochSeconds(value)
	if !ok {
		return fmt.Sprint(value)
	}
	return time.Unix(ts, 0).In(BBSTimezone).Format("2006-01-02 15:04")
}

func FormatBBSISO(value any) (string, bool) {
	ts, ok := ParseEpochSeconds(value)
	if !ok {
		return "", false
	}
	return time.Unix(ts, 0).In(BBSTimezone).Format(time.RFC3339), true
}

func EnrichTimestampISO(item map[string]any, fields ...string) map[string]any {
	if len(fields) == 0 {
		fields = []string{"posted_at", "created_at", "latest_post_at"}
	}
	out := make(map[string]any, len(item)+len(fields))
	for k, v := range item {
		out[k] = v
	}
	for _, f := range fields {
		isoKey := f + "_iso"
		if _, exists := out[isoKey]; exists {
			continue
		}
		if rawVal, exists := out[f]; exists {
			if iso, ok := FormatBBSISO(rawVal); ok {
				out[isoKey] = iso
			}
		}
	}
	return out
}

func isMarkdownLinkFollow(s string, afterBracket int) bool {
	if afterBracket >= len(s) || s[afterBracket] != '(' {
		return false
	}
	rest := s[afterBracket+1:]
	low := strings.ToLower(rest)
	return strings.HasPrefix(low, "http://") || strings.HasPrefix(low, "https://") || strings.HasPrefix(rest, "/")
}

type bbMatch struct {
	start     int
	end       int
	attr      string
	hasAttr   bool
	inner     string
	openTag   string
	closeTag  string
}

// findInnermostBBTag finds all non-nested (innermost) occurrences of [tag]..[/tag] in O(N),
// rejecting markdown links like [tag](https://...) or [tag](/path).
func replaceInnermostBBTag(text string, tagNames []string, allowAttr bool, requireAttr bool, fn func(m bbMatch) string) (string, int) {
	lower := strings.ToLower(text)
	n := len(text)
	var out strings.Builder
	out.Grow(n)
	lastPos := 0
	count := 0

	matchesTagName := func(name string) bool {
		for _, tn := range tagNames {
			if name == tn {
				return true
			}
		}
		return false
	}

	type openTok struct {
		start   int
		bodyStart int
		name    string
		attr    string
		hasAttr bool
	}

	parseOpen := func(pos int) (openTok, bool) {
		if pos >= n || text[pos] != '[' {
			return openTok{}, false
		}
		closeBr := strings.IndexByte(text[pos+1:], ']')
		if closeBr < 0 {
			return openTok{}, false
		}
		closeIdx := pos + 1 + closeBr
		if isMarkdownLinkFollow(text, closeIdx+1) {
			return openTok{}, false
		}
		inside := text[pos+1 : closeIdx]
		if inside == "" || strings.HasPrefix(inside, "/") {
			return openTok{}, false
		}
		eq := strings.IndexByte(inside, '=')
		var name, attr string
		hasAttr := false
		if eq >= 0 {
			if !allowAttr {
				return openTok{}, false
			}
			name = strings.ToLower(inside[:eq])
			attr = inside[eq+1:]
			hasAttr = true
		} else {
			if requireAttr {
				return openTok{}, false
			}
			name = strings.ToLower(inside)
		}
		if !matchesTagName(name) {
			return openTok{}, false
		}
		return openTok{start: pos, bodyStart: closeIdx + 1, name: name, attr: attr, hasAttr: hasAttr}, true
	}

	parseClose := func(pos int) (int, string, bool) {
		if pos+2 >= n || text[pos] != '[' || text[pos+1] != '/' {
			return 0, "", false
		}
		closeBr := strings.IndexByte(text[pos+2:], ']')
		if closeBr < 0 {
			return 0, "", false
		}
		name := strings.ToLower(text[pos+2 : pos+2+closeBr])
		if !matchesTagName(name) {
			return 0, "", false
		}
		return pos + 2 + closeBr + 1, name, true
	}

	i := 0
	for i < n {
		idx := strings.IndexByte(lower[i:], '[')
		if idx < 0 {
			break
		}
		pos := i + idx
		ot, ok := parseOpen(pos)
		if !ok {
			i = pos + 1
			continue
		}
		// Scan forward for either a closer or a nested opener of the same tag group
		cur := ot
		j := cur.bodyStart
		matched := false
		for j < n {
			nextBr := strings.IndexByte(lower[j:], '[')
			if nextBr < 0 {
				break
			}
			p := j + nextBr
			if endPos, closeName, okC := parseClose(p); okC {
				// Innermost match from cur to endPos!
				out.WriteString(text[lastPos:cur.start])
				rep := fn(bbMatch{
					start:    cur.start,
					end:      endPos,
					attr:     cur.attr,
					hasAttr:  cur.hasAttr,
					inner:    text[cur.bodyStart:p],
					openTag:  cur.name,
					closeTag: closeName,
				})
				out.WriteString(rep)
				lastPos = endPos
				i = endPos
				count++
				matched = true
				break
			}
			if nested, okO := parseOpen(p); okO {
				// Innermost semantics: advance cur to inner opener
				cur = nested
				j = cur.bodyStart
				continue
			}
			j = p + 1
		}
		if !matched {
			break
		}
	}

	if count == 0 {
		return text, 0
	}
	out.WriteString(text[lastPos:])
	return out.String(), count
}

func replaceCodeBlocks(text string, fn func(lang, code string) string) string {
	// 1) Fenced ```lang\n...\n```
	text = fencedCodeRE.ReplaceAllStringFunc(text, func(m string) string {
		sub := fencedCodeRE.FindStringSubmatch(m)
		if len(sub) < 3 {
			return m
		}
		return fn(sub[1], strings.Trim(sub[2], "\n"))
	})
	// 2) [code(=lang)]...[/code] (non-greedy, rejecting markdown links)
	if strings.Contains(strings.ToLower(text), "[code") {
		text, _ = replaceInnermostBBTag(text, []string{"code"}, true, false, func(m bbMatch) string {
			return fn(m.attr, strings.Trim(m.inner, "\n"))
		})
	}
	return text
}

func replaceInlineCode(text string, fn func(code string) string) string {
	if !strings.Contains(text, "`") {
		return text
	}
	var out strings.Builder
	n := len(text)
	i := 0
	for i < n {
		if text[i] == '`' {
			// Skip multi-backtick runs like `` or ```
			if (i > 0 && text[i-1] == '`') || (i+1 < n && text[i+1] == '`') {
				j := i
				for j < n && text[j] == '`' {
					j++
				}
				out.WriteString(text[i:j])
				i = j
				continue
			}
			end := strings.IndexAny(text[i+1:], "`\n")
			if end >= 0 && text[i+1+end] == '`' && end > 0 {
				closePos := i + 1 + end
				if closePos+1 < n && text[closePos+1] == '`' {
					out.WriteByte('`')
					i++
					continue
				}
				out.WriteString(fn(text[i+1 : closePos]))
				i = closePos + 1
				continue
			}
		}
		out.WriteByte(text[i])
		i++
	}
	return out.String()
}

func ExtractAttachmentRefs(content string) []AttachmentRef {
	if !strings.Contains(strings.ToLower(content), "[attach]") && !strings.Contains(content, "(i:") {
		return nil
	}
	initBBRegexes()
	withoutCode := replaceCodeBlocks(content, func(_, _ string) string { return "" })
	withoutCode = replaceInlineCode(withoutCode, func(_ string) string { return "" })
	matches := attachAnyRE.FindAllStringSubmatch(withoutCode, -1)
	if len(matches) == 0 {
		return nil
	}
	refs := make([]AttachmentRef, 0, len(matches))
	seen := make(map[int]struct{}, len(matches))
	for _, m := range matches {
		var aid int
		var source string
		if m[1] != "" {
			aid, _ = strconv.Atoi(m[1])
			source = "attach"
		} else {
			aid, _ = strconv.Atoi(m[3])
			source = "inline_image"
		}
		if aid <= 0 {
			continue
		}
		if _, dup := seen[aid]; dup {
			continue
		}
		seen[aid] = struct{}{}
		refs = append(refs, AttachmentRef{AttachmentID: aid, Source: source})
	}
	return refs
}

func ExtractAttachmentIDs(content string) []int {
	refs := ExtractAttachmentRefs(content)
	if len(refs) == 0 {
		return nil
	}
	ids := make([]int, len(refs))
	for i, r := range refs {
		ids[i] = r.AttachmentID
	}
	return ids
}

func escapeMDLabel(text string) string {
	r := strings.NewReplacer(`\`, `\\`, `[`, `\[`, `]`, `\]`, "\n", " ")
	return strings.TrimSpace(r.Replace(text))
}

func formatFencedCode(code, lang string) string {
	cleanLang := codeLangCleanRE.ReplaceAllString(strings.TrimSpace(lang), "")
	maxRun := 2
	for _, m := range fenceBackticksRE.FindAllString(code, -1) {
		if len(m) > maxRun {
			maxRun = len(m)
		}
	}
	fence := strings.Repeat("`", maxRun+1)
	return fmt.Sprintf("%s%s\n%s\n%s", fence, cleanLang, code, fence)
}

func formatBlockquote(text string) string {
	stripped := strings.Trim(text, "\n")
	if stripped == "" {
		return ""
	}
	lines := strings.Split(stripped, "\n")
	for i, line := range lines {
		if strings.TrimSpace(line) != "" {
			lines[i] = "> " + line
		} else {
			lines[i] = ">"
		}
	}
	return strings.Join(lines, "\n")
}

func formatTableCell(text string) string {
	cleaned := strings.ReplaceAll(strings.ReplaceAll(strings.TrimSpace(text), "\r\n", "\n"), "\r", "\n")
	cleaned = strings.ReplaceAll(cleaned, "|", `\|`)
	var parts []string
	for _, p := range strings.Split(cleaned, "\n") {
		if tp := strings.TrimSpace(p); tp != "" {
			parts = append(parts, tp)
		}
	}
	return strings.Join(parts, "<br>")
}

func unescapeProse(text string) string {
	if strings.Contains(text, "&") {
		text = html.UnescapeString(text)
	}
	return strings.ReplaceAll(text, "\u00a0", " ")
}

func resolveExternalHTTPURL(raw string) string {
	clean := strings.Trim(strings.ReplaceAll(html.UnescapeString(strings.TrimSpace(raw)), "\x00", ""), `"'`)
	u, err := url.Parse(clean)
	if err != nil {
		return ""
	}
	sch := strings.ToLower(u.Scheme)
	if (sch == "http" || sch == "https") && u.Host != "" {
		return clean
	}
	return ""
}

func convertBBCode(content string, plain bool, resolver AttachmentResolver) string {
	initBBRegexes()
	rootText := strings.ReplaceAll(strings.ReplaceAll(strings.ReplaceAll(content, "\r\n", "\n"), "\r", "\n"), "\x00", "")
	if strings.TrimSpace(rootText) == "" {
		return ""
	}

	var tokens []string
	store := func(value string, block bool) string {
		kind := "INL"
		if block {
			kind = "BLK"
		}
		marker := fmt.Sprintf("%s%s%d\x00", markerPrefix, kind, len(tokens))
		tokens = append(tokens, value)
		return marker
	}

	var expand func(value string, limit int) string
	expand = func(value string, limit int) string {
		if limit <= 0 || !strings.Contains(value, markerPrefix) {
			return value
		}
		return tokenRE.ReplaceAllStringFunc(value, func(m string) string {
			sub := tokenRE.FindStringSubmatch(m)
			if len(sub) < 2 {
				return m
			}
			idx, err := strconv.Atoi(sub[1])
			if err != nil || idx < 0 || idx >= limit {
				return m
			}
			return expand(tokens[idx], idx)
		})
	}

	var convertFragment func(text string) string
	convertFragment = func(text string) string {
		text = strings.ReplaceAll(strings.ReplaceAll(text, "\r\n", "\n"), "\r", "\n")

		if strings.Contains(text, "```") || strings.Contains(strings.ToLower(text), "[code") {
			text = replaceCodeBlocks(text, func(lang, code string) string {
				rendered := code
				if !plain {
					rendered = formatFencedCode(code, lang)
				}
				return store("\n\n"+rendered+"\n\n", true)
			})
		}

		if strings.Contains(text, "`") {
			text = replaceInlineCode(text, func(code string) string {
				if plain {
					return store(code, false)
				}
				return store("`"+code+"`", false)
			})
		}

		if strings.Contains(text, "[") || strings.Contains(text, "(i:") {
			if strings.Contains(strings.ToLower(text), "[postbg]") && strings.Contains(strings.ToLower(text), "[/postbg]") {
				text = postbgRE.ReplaceAllString(text, "")
			}

			if strings.Contains(strings.ToLower(text), "[i=s]") && strings.Contains(strings.ToLower(text), "[/i]") {
				text = editNoteRE.ReplaceAllStringFunc(text, func(m string) string {
					sub := editNoteRE.FindStringSubmatch(m)
					if len(sub) < 2 {
						return m
					}
					inner := strings.TrimSpace(expand(convertFragment(strings.TrimSpace(sub[1])), len(tokens)))
					if inner == "" {
						return ""
					}
					rendered := inner
					if !plain {
						rendered = "*" + inner + "*"
					}
					return store("\n\n"+rendered+"\n\n", true)
				})
			}

			for iter := 0; iter < 8; iter++ {
				var count int
				text, count = replaceInnermostBBTag(text, []string{"quote"}, true, false, func(m bbMatch) string {
					inner := strings.Trim(expand(convertFragment(strings.Trim(m.inner, "\n")), len(tokens)), "\n")
					if inner == "" {
						return ""
					}
					return store("\n\n"+formatBlockquote(inner)+"\n\n", true)
				})
				if count == 0 {
					break
				}
			}

			for iter := 0; iter < 4; iter++ {
				var count int
				text, count = replaceInnermostBBTag(text, []string{"table"}, true, false, func(m bbMatch) string {
					rowMatches := trRE.FindAllStringSubmatch(m.inner, -1)
					var parsedRows [][]string
					for _, rm := range rowMatches {
						tdMatches := tdRE.FindAllStringSubmatch(rm[1], -1)
						if len(tdMatches) > 0 {
							row := make([]string, len(tdMatches))
							for i, tm := range tdMatches {
								row[i] = tm[1]
							}
							parsedRows = append(parsedRows, row)
						}
					}
					if len(parsedRows) == 0 {
						cleaned := strings.Trim(trTdTagRE.ReplaceAllString(m.inner, " "), "\n")
						if strings.TrimSpace(cleaned) == "" {
							return ""
						}
						return store("\n\n"+strings.TrimSpace(convertFragment(cleaned))+"\n\n", true)
					}
					if len(parsedRows) == 1 && len(parsedRows[0]) == 1 {
						cellText := strings.Trim(parsedRows[0][0], "\n")
						if strings.TrimSpace(cellText) == "" {
							return ""
						}
						return store("\n\n"+strings.TrimSpace(convertFragment(cellText))+"\n\n", true)
					}
					colCount := 0
					for _, r := range parsedRows {
						if len(r) > colCount {
							colCount = len(r)
						}
					}
					var renderedRows []string
					for rIdx, rowCells := range parsedRows {
						padded := make([]string, colCount)
						copy(padded, rowCells)
						if plain {
							formatted := make([]string, colCount)
							for i, c := range padded {
								formatted[i] = strings.Join(strings.Fields(expand(convertFragment(c), len(tokens))), " ")
							}
							renderedRows = append(renderedRows, strings.Join(formatted, " | "))
						} else {
							formatted := make([]string, colCount)
							for i, c := range padded {
								formatted[i] = formatTableCell(expand(convertFragment(c), len(tokens)))
							}
							renderedRows = append(renderedRows, "| "+strings.Join(formatted, " | ")+" |")
							if rIdx == 0 {
								seps := make([]string, colCount)
								for i := range seps {
									seps[i] = "---"
								}
								renderedRows = append(renderedRows, "| "+strings.Join(seps, " | ")+" |")
							}
						}
					}
					return store("\n\n"+strings.Join(renderedRows, "\n")+"\n\n", true)
				})
				if count == 0 {
					break
				}
			}

			for iter := 0; iter < 4; iter++ {
				var count int
				text, count = replaceInnermostBBTag(text, []string{"list"}, true, false, func(m bbMatch) string {
					style := strings.TrimSpace(m.attr)
					ordered := style == "1" || style == "a" || style == "A" || style == "i" || style == "I"
					var prefix string
					var rawItems []string
					if strings.Contains(m.inner, "[*]") {
						parts := strings.Split(m.inner, "[*]")
						prefix = strings.TrimSpace(parts[0])
						for _, p := range parts[1:] {
							rawItems = append(rawItems, strings.TrimSpace(strings.ReplaceAll(p, "[/*]", "")))
						}
					} else {
						for _, line := range strings.Split(m.inner, "\n") {
							if s := strings.TrimSpace(line); s != "" {
								rawItems = append(rawItems, s)
							}
						}
					}
					var lines []string
					idx := 1
					for _, item := range rawItems {
						if item == "" {
							continue
						}
						renderedItem := strings.TrimSpace(expand(convertFragment(item), len(tokens)))
						if renderedItem == "" {
							continue
						}
						itemLines := strings.Split(renderedItem, "\n")
						bullet := "-"
						if ordered {
							bullet = fmt.Sprintf("%d.", idx)
						}
						indent := strings.Repeat(" ", len(bullet)+1)
						lines = append(lines, bullet+" "+itemLines[0])
						for _, cont := range itemLines[1:] {
							if strings.TrimSpace(cont) != "" {
								lines = append(lines, indent+cont)
							} else {
								lines = append(lines, "")
							}
						}
						idx++
					}
					if len(lines) == 0 {
						if prefix != "" {
							return convertFragment(prefix)
						}
						return ""
					}
					blockText := strings.Join(lines, "\n")
					if prefix != "" {
						blockText = strings.TrimSpace(expand(convertFragment(prefix), len(tokens))) + "\n\n" + blockText
					}
					return store("\n\n"+blockText+"\n\n", true)
				})
				if count == 0 {
					break
				}
			}

			for _, tagSpec := range []struct {
				name        string
				allowAttr   bool
				requireAttr bool
			}{
				{"align", true, true},
				{"p", true, false},
				{"indent", false, false},
			} {
				for iter := 0; iter < 6; iter++ {
					var count int
					text, count = replaceInnermostBBTag(text, []string{tagSpec.name}, tagSpec.allowAttr, tagSpec.requireAttr, func(m bbMatch) string {
						inner := strings.Trim(m.inner, "\n")
						if strings.TrimSpace(inner) == "" {
							return ""
						}
						return store("\n\n"+strings.Trim(convertFragment(inner), "\n")+"\n\n", true)
					})
					if count == 0 {
						break
					}
				}
			}

			// [hr] (not followed by markdown link)
			if strings.Contains(strings.ToLower(text), "[hr]") {
				var sb strings.Builder
				low := strings.ToLower(text)
				pos := 0
				for {
					idx := strings.Index(low[pos:], "[hr]")
					if idx < 0 {
						sb.WriteString(text[pos:])
						break
					}
					abs := pos + idx
					sb.WriteString(text[pos:abs])
					if isMarkdownLinkFollow(text, abs+4) {
						sb.WriteString(text[abs : abs+4])
					} else {
						sb.WriteString(store("\n\n---\n\n", true))
					}
					pos = abs + 4
				}
				text = sb.String()
			}

			text = attachTagRE.ReplaceAllStringFunc(text, func(m string) string {
				sub := attachTagRE.FindStringSubmatch(m)
				aid, _ := strconv.Atoi(sub[1])
				if resolver != nil {
					return store(strings.ReplaceAll(resolver(aid, m), "\x00", ""), false)
				}
				return store(fmt.Sprintf("[附件 #%d]", aid), false)
			})
			text = attachMDRE.ReplaceAllStringFunc(text, func(m string) string {
				sub := attachMDRE.FindStringSubmatch(m)
				aid, _ := strconv.Atoi(sub[2])
				if resolver != nil {
					return store(strings.ReplaceAll(resolver(aid, m), "\x00", ""), false)
				}
				return store(fmt.Sprintf("[附件 #%d]", aid), false)
			})

			// [url=...]...[/url] and [url]...[/url]
			text, _ = replaceInnermostBBTag(text, []string{"url"}, true, true, func(m bbMatch) string {
				href := resolveExternalHTTPURL(m.attr)
				label := strings.TrimSpace(expand(convertFragment(m.inner), len(tokens)))
				if href == "" {
					if label != "" {
						return store(label, false)
					}
					return ""
				}
				if plain {
					if label == "" || label == href {
						return store(href, false)
					}
					return store(fmt.Sprintf("%s (%s)", label, href), false)
				}
				effLabel := label
				if effLabel == "" {
					effLabel = href
				}
				return store(fmt.Sprintf("[%s](%s)", escapeMDLabel(effLabel), href), false)
			})
			text, _ = replaceInnermostBBTag(text, []string{"url"}, false, false, func(m bbMatch) string {
				href := resolveExternalHTTPURL(m.inner)
				if href == "" {
					return store(unescapeProse(strings.TrimSpace(m.inner)), false)
				}
				if plain {
					return store(href, false)
				}
				return store("<"+href+">", false)
			})

			// [email=...] and [email]
			handleEmail := func(rawAddr, rawLabel, full string) string {
				addr := strings.Trim(strings.ReplaceAll(html.UnescapeString(strings.TrimSpace(rawAddr)), "\x00", ""), `"'`)
				cleanAddr := addr
				if strings.HasPrefix(strings.ToLower(addr), "mailto:") {
					cleanAddr = addr[7:]
				}
				if !emailAddrRE.MatchString(cleanAddr) {
					return full
				}
				label := strings.TrimSpace(expand(convertFragment(rawLabel), len(tokens)))
				if label == "" {
					label = cleanAddr
				}
				if plain {
					if label == cleanAddr {
						return store(cleanAddr, false)
					}
					return store(fmt.Sprintf("%s (%s)", label, cleanAddr), false)
				}
				return store(fmt.Sprintf("[%s](mailto:%s)", escapeMDLabel(label), cleanAddr), false)
			}
			text, _ = replaceInnermostBBTag(text, []string{"email"}, true, true, func(m bbMatch) string {
				return handleEmail(m.attr, m.inner, text[m.start:m.end])
			})
			text, _ = replaceInnermostBBTag(text, []string{"email"}, false, false, func(m bbMatch) string {
				return handleEmail(m.inner, m.inner, text[m.start:m.end])
			})

			// Inline formatting tags
			inlineSpecs := []struct {
				tags      []string
				allowAttr bool
				openMD    string
				closeMD   string
			}{
				{[]string{"b"}, false, "**", "**"},
				{[]string{"i"}, true, "*", "*"},
				{[]string{"s", "strike"}, false, "~~", "~~"},
				{[]string{"u"}, false, "<u>", "</u>"},
				{[]string{"sup"}, false, "<sup>", "</sup>"},
				{[]string{"sub"}, false, "<sub>", "</sub>"},
			}
			for _, spec := range inlineSpecs {
				for iter := 0; iter < 6; iter++ {
					var count int
					text, count = replaceInnermostBBTag(text, spec.tags, spec.allowAttr, false, func(m bbMatch) string {
						inner := strings.TrimSpace(convertFragment(m.inner))
						if inner == "" {
							return ""
						}
						if plain {
							return store(inner, false)
						}
						return store(spec.openMD+inner+spec.closeMD, false)
					})
					if count == 0 {
						break
					}
				}
			}

			// [img(=...)]...[/img]
			text, _ = replaceInnermostBBTag(text, []string{"img"}, true, false, func(m bbMatch) string {
				src := resolveExternalHTTPURL(m.inner)
				if src == "" {
					return ""
				}
				if plain {
					return store(fmt.Sprintf("[图片: %s]", src), false)
				}
				return store(fmt.Sprintf("[外部图片](%s)", src), false)
			})

			text = unmatchedBlockClose.ReplaceAllString(text, "\n")
			text = unmatchedBBTagRE.ReplaceAllString(text, "")
		}

		return unescapeProse(text)
	}

	converted := expand(convertFragment(rootText), len(tokens))
	lines := strings.Split(converted, "\n")
	for i, line := range lines {
		lines[i] = strings.TrimRight(line, " \t")
	}
	normalized := excessBlankLinesRE.ReplaceAllString(strings.Join(lines, "\n"), "\n\n")
	return strings.TrimSpace(normalized)
}

func ToMarkdown(content string, resolver AttachmentResolver) string {
	return convertBBCode(content, false, resolver)
}

func ToPlain(content string, resolver AttachmentResolver) string {
	return convertBBCode(content, true, resolver)
}
