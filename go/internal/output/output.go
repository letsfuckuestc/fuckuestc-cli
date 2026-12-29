package output

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"sort"
	"strconv"
	"strings"
	"time"
	"unicode"

	"golang.org/x/term"

	clierr "github.com/letsfuckuestc/fuckuestc-cli/go/internal/errors"
)

const (
	epochMinSeconds = 946684800  // 2000-01-01T00:00:00Z
	epochMaxSeconds = 4102444800 // 2100-01-01T00:00:00Z
)

var collectionCandidateKeys = []string{
	"items",
	"results",
	"threads",
	"posts",
	"forums",
	"users",
	"keys",
	"invites",
	"codes",
	"artifacts",
	"revisions",
	"media",
	"bookmarks",
	"feeds",
	"categories",
	"tags",
}

type Column struct {
	Key   string
	Label string
}

type EmitOptions struct {
	EffectiveFormat string
	Quiet           bool
	Columns         []Column
	Title           string
	PlainField      string
	MarkdownText    string
	HasMarkdown     bool
	PlainText       string
	HasPlain        bool
	Out             io.Writer
}

func IsStdoutTTY() bool {
	return term.IsTerminal(int(os.Stdout.Fd()))
}

func IsStderrTTY() bool {
	return term.IsTerminal(int(os.Stderr.Fd()))
}

func IsStdinTTY() bool {
	return term.IsTerminal(int(os.Stdin.Fd()))
}

func ResolveOutputFormat(requestedFormat string, jsonFlag bool, defaultFormat string, stdoutTTY *bool) (string, bool) {
	if jsonFlag {
		return "json", true
	}
	fmtName := strings.ToLower(strings.TrimSpace(requestedFormat))
	if fmtName == "" {
		fmtName = "auto"
	}
	if fmtName == "auto" {
		cfgFmt := strings.ToLower(strings.TrimSpace(defaultFormat))
		if cfgFmt != "" && cfgFmt != "auto" {
			fmtName = cfgFmt
		}
	}
	if fmtName == "auto" {
		isTTY := IsStdoutTTY()
		if stdoutTTY != nil {
			isTTY = *stdoutTTY
		}
		if !isTTY {
			return "json", true
		}
		return "table", false
	}
	return fmtName, fmtName == "json" || fmtName == "jsonl"
}

func MarshalJSONNoEscape(v any, indent bool) (string, error) {
	var buf bytes.Buffer
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	if indent {
		enc.SetIndent("", "  ")
	}
	if err := enc.Encode(v); err != nil {
		return "", err
	}
	return buf.String(), nil
}

func lookupPath(row any, key string) (any, bool) {
	m, ok := toStringMap(row)
	if !ok {
		return nil, false
	}
	if val, exists := m[key]; exists {
		return val, true
	}
	if strings.Contains(key, ".") {
		var cur any = m
		for _, part := range strings.Split(key, ".") {
			cm, ok := toStringMap(cur)
			if !ok {
				return nil, false
			}
			val, exists := cm[part]
			if !exists {
				return nil, false
			}
			cur = val
		}
		return cur, true
	}
	return nil, false
}

func resolveColumnPair(col Column, sampleRows []any) Column {
	for _, row := range sampleRows {
		if m, ok := toStringMap(row); ok {
			if v, ex := lookupPath(m, col.Key); ex || v != nil {
				return col
			}
			if v, ex := lookupPath(m, col.Label); ex || v != nil {
				return Column{Key: col.Label, Label: col.Key}
			}
			break
		}
	}
	return col
}

func formatCell(val any) string {
	if val == nil {
		return ""
	}
	switch x := val.(type) {
	case bool:
		if x {
			return "true"
		}
		return "false"
	case string:
		return x
	case json.Number:
		return x.String()
	case int:
		return strconv.Itoa(x)
	case int64:
		return strconv.FormatInt(x, 10)
	case float64:
		if x == float64(int64(x)) {
			return strconv.FormatInt(int64(x), 10)
		}
		return strconv.FormatFloat(x, 'f', -1, 64)
	case []string:
		return strings.Join(x, ", ")
	case []int:
		parts := make([]string, len(x))
		for i, n := range x {
			parts[i] = strconv.Itoa(n)
		}
		return strings.Join(parts, ", ")
	case []any:
		allScalar := true
		parts := make([]string, len(x))
		for i, item := range x {
			switch item.(type) {
			case map[string]any, []any:
				allScalar = false
			default:
				parts[i] = formatCell(item)
			}
		}
		if allScalar {
			return strings.Join(parts, ", ")
		}
		s, err := MarshalJSONNoEscape(x, false)
		if err == nil {
			return strings.TrimRight(s, "\n")
		}
		return fmt.Sprint(x)
	case map[string]any:
		s, err := MarshalJSONNoEscape(x, false)
		if err == nil {
			return strings.TrimRight(s, "\n")
		}
		return fmt.Sprint(x)
	default:
		if s, err := MarshalJSONNoEscape(x, false); err == nil {
			trimmed := strings.TrimRight(s, "\n")
			if strings.HasPrefix(trimmed, `"`) && strings.HasSuffix(trimmed, `"`) {
				if uq, err2 := strconv.Unquote(trimmed); err2 == nil {
					return uq
				}
			}
			return trimmed
		}
		return fmt.Sprint(x)
	}
}

func toStrictEpochInt(val any) (int64, bool) {
	switch x := val.(type) {
	case int:
		return int64(x), true
	case int64:
		return x, true
	case json.Number:
		if strings.ContainsAny(x.String(), ".eE") {
			return 0, false
		}
		i, err := x.Int64()
		return i, err == nil
	case float64:
		if x == float64(int64(x)) {
			return int64(x), true
		}
		return 0, false
	default:
		return 0, false
	}
}

func formatTableCell(val any, fieldKey string) string {
	if fieldKey != "" {
		parts := strings.Split(strings.ToLower(fieldKey), ".")
		last := parts[len(parts)-1]
		if strings.HasSuffix(last, "_at") {
			if ts, ok := toStrictEpochInt(val); ok && ts >= epochMinSeconds && ts <= epochMaxSeconds {
				return time.Unix(ts, 0).Local().Format("2006-01-02 15:04")
			}
		}
	}
	return formatCell(val)
}

func toStringMap(v any) (map[string]any, bool) {
	if v == nil {
		return nil, false
	}
	switch m := v.(type) {
	case map[string]any:
		return m, true
	case map[string]string:
		out := make(map[string]any, len(m))
		for k, val := range m {
			out[k] = val
		}
		return out, true
	default:
		return nil, false
	}
}

func toAnySlice(v any) ([]any, bool) {
	if v == nil {
		return nil, false
	}
	switch s := v.(type) {
	case []any:
		return s, true
	case []map[string]any:
		out := make([]any, len(s))
		for i, item := range s {
			out[i] = item
		}
		return out, true
	case []string:
		out := make([]any, len(s))
		for i, item := range s {
			out[i] = item
		}
		return out, true
	case []int:
		out := make([]any, len(s))
		for i, item := range s {
			out[i] = item
		}
		return out, true
	default:
		return nil, false
	}
}

func extractRows(data any, hasColumns bool) ([]any, bool) {
	if rows, ok := toAnySlice(data); ok {
		return rows, true
	}
	if m, ok := toStringMap(data); ok {
		for _, key := range collectionCandidateKeys {
			if cand, exists := m[key]; exists {
				if rows, ok := toAnySlice(cand); ok {
					return rows, true
				}
			}
		}
		if hasColumns {
			var found []any
			count := 0
			for _, v := range m {
				if rows, ok := toAnySlice(v); ok {
					found = rows
					count++
				}
			}
			if count == 1 {
				return found, true
			}
		}
	}
	return nil, false
}

func sortedMapKeys(m map[string]any) []string {
	keys := make([]string, 0, len(m))
	for k := range m {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	return keys
}

func Emit(data any, opts EmitOptions) {
	out := opts.Out
	if out == nil {
		out = os.Stdout
	}
	fmtName := strings.ToLower(strings.TrimSpace(opts.EffectiveFormat))
	if fmtName == "" {
		fmtName = "table"
	}

	if fmtName == "json" {
		s, err := MarshalJSONNoEscape(data, true)
		if err == nil {
			_, _ = io.WriteString(out, s)
		}
		return
	}

	if fmtName == "jsonl" {
		if rows, ok := extractRows(data, len(opts.Columns) > 0); ok {
			for _, item := range rows {
				if s, err := MarshalJSONNoEscape(item, false); err == nil {
					_, _ = io.WriteString(out, s)
				}
			}
		} else {
			if s, err := MarshalJSONNoEscape(data, false); err == nil {
				_, _ = io.WriteString(out, s)
			}
		}
		return
	}

	if opts.Quiet && opts.PlainField != "" {
		fmtName = "plain"
	}

	if fmtName == "markdown" {
		if opts.HasMarkdown {
			text := opts.MarkdownText
			if !strings.HasSuffix(text, "\n") {
				text += "\n"
			}
			_, _ = io.WriteString(out, text)
			return
		}
		if s, ok := data.(string); ok {
			if !strings.HasSuffix(s, "\n") {
				s += "\n"
			}
			_, _ = io.WriteString(out, s)
			return
		}
		if rows, ok := extractRows(data, len(opts.Columns) > 0); ok {
			var cols []Column
			if len(opts.Columns) > 0 {
				cols = make([]Column, len(opts.Columns))
				for i, c := range opts.Columns {
					cols[i] = resolveColumnPair(c, rows)
				}
			} else if len(rows) > 0 {
				if m, ok := toStringMap(rows[0]); ok {
					for _, k := range sortedMapKeys(m) {
						cols = append(cols, Column{Key: k, Label: k})
					}
				} else {
					cols = []Column{{Key: "value", Label: "Value"}}
				}
			} else {
				cols = []Column{{Key: "value", Label: "Value"}}
			}

			var lines []string
			if opts.Title != "" {
				lines = append(lines, "## "+opts.Title+"\n")
			}
			headers := make([]string, len(cols))
			seps := make([]string, len(cols))
			for i, c := range cols {
				headers[i] = c.Label
				seps[i] = "---"
			}
			lines = append(lines, "| "+strings.Join(headers, " | ")+" |")
			lines = append(lines, "| "+strings.Join(seps, " | ")+" |")
			for _, row := range rows {
				if m, ok := toStringMap(row); ok {
					cells := make([]string, len(cols))
					for i, c := range cols {
						val, _ := lookupPath(m, c.Key)
						cell := formatTableCell(val, c.Key)
						cell = strings.ReplaceAll(cell, "|", `\|`)
						cell = strings.ReplaceAll(cell, "\n", " ")
						cells[i] = cell
					}
					lines = append(lines, "| "+strings.Join(cells, " | ")+" |")
				} else {
					cell := formatCell(row)
					cell = strings.ReplaceAll(cell, "|", `\|`)
					cell = strings.ReplaceAll(cell, "\n", " ")
					lines = append(lines, "| "+cell+" |")
				}
			}
			_, _ = io.WriteString(out, strings.Join(lines, "\n")+"\n")
			return
		}
		if m, ok := toStringMap(data); ok {
			var lines []string
			if opts.Title != "" {
				lines = append(lines, "## "+opts.Title+"\n")
			}
			for _, k := range sortedMapKeys(m) {
				lines = append(lines, fmt.Sprintf("- **%s**: %s", k, formatTableCell(m[k], k)))
			}
			_, _ = io.WriteString(out, strings.Join(lines, "\n")+"\n")
			return
		}
		_, _ = io.WriteString(out, formatCell(data)+"\n")
		return
	}

	if fmtName == "plain" {
		if opts.HasPlain && !opts.Quiet {
			text := opts.PlainText
			if !strings.HasSuffix(text, "\n") {
				text += "\n"
			}
			_, _ = io.WriteString(out, text)
			return
		}
		if s, ok := data.(string); ok {
			if !strings.HasSuffix(s, "\n") {
				s += "\n"
			}
			_, _ = io.WriteString(out, s)
			return
		}
		if opts.PlainField != "" {
			if m, ok := toStringMap(data); ok {
				if val, exists := m[opts.PlainField]; exists {
					if slice, ok := toAnySlice(val); ok {
						for _, item := range slice {
							_, _ = io.WriteString(out, formatCell(item)+"\n")
						}
					} else {
						_, _ = io.WriteString(out, formatCell(val)+"\n")
					}
					return
				}
			}
			if rows, ok := extractRows(data, len(opts.Columns) > 0); ok {
				for _, row := range rows {
					if m, ok := toStringMap(row); ok {
						if val, exists := lookupPath(m, opts.PlainField); exists && val != nil {
							_, _ = io.WriteString(out, formatCell(val)+"\n")
						}
					} else {
						_, _ = io.WriteString(out, formatCell(row)+"\n")
					}
				}
				return
			}
		}
		if rows, ok := extractRows(data, len(opts.Columns) > 0); ok {
			if len(opts.Columns) > 0 {
				cols := make([]Column, len(opts.Columns))
				for i, c := range opts.Columns {
					cols[i] = resolveColumnPair(c, rows)
				}
				for _, row := range rows {
					if m, ok := toStringMap(row); ok {
						vals := make([]string, len(cols))
						for i, c := range cols {
							v, _ := lookupPath(m, c.Key)
							vals[i] = formatCell(v)
						}
						_, _ = io.WriteString(out, strings.Join(vals, "\t")+"\n")
					} else {
						_, _ = io.WriteString(out, formatCell(row)+"\n")
					}
				}
			} else {
				for _, row := range rows {
					if m, ok := toStringMap(row); ok {
						keys := sortedMapKeys(m)
						vals := make([]string, len(keys))
						for i, k := range keys {
							vals[i] = formatCell(m[k])
						}
						_, _ = io.WriteString(out, strings.Join(vals, "\t")+"\n")
					} else {
						_, _ = io.WriteString(out, formatCell(row)+"\n")
					}
				}
			}
			return
		}
		if m, ok := toStringMap(data); ok {
			for _, k := range sortedMapKeys(m) {
				_, _ = io.WriteString(out, fmt.Sprintf("%s\t%s\n", k, formatCell(m[k])))
			}
			return
		}
		_, _ = io.WriteString(out, formatCell(data)+"\n")
		return
	}

	// Default: human-friendly Unicode box table (CJK-width-aware wrapping, no ellipsis)
	if opts.HasMarkdown && len(opts.Columns) == 0 {
		text := opts.MarkdownText
		if !strings.HasSuffix(text, "\n") {
			text += "\n"
		}
		_, _ = io.WriteString(out, text)
		return
	}
	if s, ok := data.(string); ok {
		if !strings.HasSuffix(s, "\n") {
			s += "\n"
		}
		_, _ = io.WriteString(out, s)
		return
	}

	rows, hasRows := extractRows(data, len(opts.Columns) > 0)
	if len(opts.Columns) > 0 {
		var targetRows []any
		if hasRows {
			targetRows = rows
		} else if _, ok := toStringMap(data); ok {
			targetRows = []any{data}
		}
		cols := make([]Column, len(opts.Columns))
		for i, c := range opts.Columns {
			cols[i] = resolveColumnPair(c, targetRows)
		}
		rendered := make([][]string, 0, len(targetRows))
		for _, row := range targetRows {
			if m, ok := toStringMap(row); ok {
				cells := make([]string, len(cols))
				for i, c := range cols {
					v, _ := lookupPath(m, c.Key)
					cells[i] = formatTableCell(v, c.Key)
				}
				rendered = append(rendered, cells)
			} else {
				cells := make([]string, len(cols))
				cells[0] = formatTableCell(row, "")
				rendered = append(rendered, cells)
			}
		}
		headers := make([]string, len(cols))
		for i, c := range cols {
			headers[i] = c.Label
		}
		renderBoxTable(out, opts.Title, headers, rendered)
		return
	}

	if hasRows {
		if len(rows) == 0 {
			if !opts.Quiet {
				if opts.Title != "" {
					_, _ = io.WriteString(out, opts.Title+": (no items)\n")
				} else {
					_, _ = io.WriteString(out, "(no items)\n")
				}
			}
			return
		}
		if m0, ok := toStringMap(rows[0]); ok {
			keys := sortedMapKeys(m0)
			rendered := make([][]string, 0, len(rows))
			for _, row := range rows {
				if m, ok := toStringMap(row); ok {
					cells := make([]string, len(keys))
					for i, k := range keys {
						cells[i] = formatTableCell(m[k], k)
					}
					rendered = append(rendered, cells)
				} else {
					rendered = append(rendered, []string{formatTableCell(row, "")})
				}
			}
			renderBoxTable(out, opts.Title, keys, rendered)
			return
		}
		for _, item := range rows {
			_, _ = io.WriteString(out, formatCell(item)+"\n")
		}
		return
	}

	if m, ok := toStringMap(data); ok {
		if opts.Title != "" {
			_, _ = io.WriteString(out, opts.Title+"\n")
		}
		keys := sortedMapKeys(m)
		maxKeyW := 0
		for _, k := range keys {
			if w := displayWidth(k); w > maxKeyW {
				maxKeyW = w
			}
		}
		for _, k := range keys {
			pad := strings.Repeat(" ", maxKeyW-displayWidth(k))
			_, _ = io.WriteString(out, fmt.Sprintf("%s%s  %s\n", k, pad, formatTableCell(m[k], k)))
		}
		return
	}

	_, _ = io.WriteString(out, formatCell(data)+"\n")
}

func EmitError(err *clierr.CliError, isJSON bool) {
	EmitErrorTo(os.Stderr, err, isJSON)
}

func EmitErrorTo(w io.Writer, err *clierr.CliError, isJSON bool) {
	if isJSON {
		payload := map[string]any{
			"ok":        false,
			"error":     err.Message,
			"exit_code": int(err.ExitCode),
		}
		if err.Hint != "" {
			payload["hint"] = err.Hint
		}
		if err.Payload != nil {
			payload["details"] = err.Payload
		}
		if s, merr := MarshalJSONNoEscape(payload, false); merr == nil {
			_, _ = io.WriteString(w, s)
			return
		}
	}
	_, _ = io.WriteString(w, "Error: "+err.Message+"\n")
	if err.Hint != "" {
		_, _ = io.WriteString(w, "Hint: "+err.Hint+"\n")
	}
}

func terminalWidth() int {
	if raw := strings.TrimSpace(os.Getenv("COLUMNS")); raw != "" {
		if w, err := strconv.Atoi(raw); err == nil && w >= 20 {
			return w
		}
	}
	if w, _, err := term.GetSize(int(os.Stdout.Fd())); err == nil && w >= 20 {
		return w
	}
	return 80
}

func runeDisplayWidth(r rune) int {
	if r == 0 || unicode.Is(unicode.Mn, r) || unicode.Is(unicode.Me, r) || unicode.Is(unicode.Cf, r) {
		return 0
	}
	// East Asian Wide / Fullwidth ranges
	if (r >= 0x1100 && r <= 0x115F) ||
		r == 0x2329 || r == 0x232A ||
		(r >= 0x2E80 && r <= 0x303E) ||
		(r >= 0x3040 && r <= 0xA4CF) ||
		(r >= 0xAC00 && r <= 0xD7A3) ||
		(r >= 0xF900 && r <= 0xFAFF) ||
		(r >= 0xFE10 && r <= 0xFE19) ||
		(r >= 0xFE30 && r <= 0xFE6F) ||
		(r >= 0xFF00 && r <= 0xFF60) ||
		(r >= 0xFFE0 && r <= 0xFFE6) ||
		(r >= 0x1F300 && r <= 0x1FAFF) ||
		(r >= 0x20000 && r <= 0x3FFFD) {
		return 2
	}
	return 1
}

func displayWidth(s string) int {
	w := 0
	for _, r := range s {
		w += runeDisplayWidth(r)
	}
	return w
}

func wrapCell(text string, maxW int) []string {
	if maxW < 2 {
		maxW = 2
	}
	rawLines := strings.Split(strings.ReplaceAll(text, "\r\n", "\n"), "\n")
	var out []string
	for _, line := range rawLines {
		if line == "" {
			out = append(out, "")
			continue
		}
		var cur strings.Builder
		curW := 0
		for _, r := range line {
			rw := runeDisplayWidth(r)
			if curW > 0 && curW+rw > maxW {
				out = append(out, cur.String())
				cur.Reset()
				curW = 0
			}
			cur.WriteRune(r)
			curW += rw
		}
		out = append(out, cur.String())
	}
	if len(out) == 0 {
		return []string{""}
	}
	return out
}

func padRight(s string, targetW int) string {
	w := displayWidth(s)
	if w >= targetW {
		return s
	}
	return s + strings.Repeat(" ", targetW-w)
}

func shouldShowTableLines(rows [][]string) bool {
	for _, row := range rows {
		for _, cell := range row {
			if strings.Contains(cell, "\n") || len([]rune(cell)) > 60 {
				return true
			}
		}
	}
	return false
}

func renderBoxTable(out io.Writer, title string, headers []string, rows [][]string) {
	numCols := len(headers)
	if numCols == 0 {
		return
	}
	maxTermW := terminalWidth()

	natural := make([]int, numCols)
	for i, h := range headers {
		natural[i] = maxInt(displayWidth(h), 2)
	}
	for _, row := range rows {
		for i := 0; i < numCols && i < len(row); i++ {
			for _, line := range strings.Split(row[i], "\n") {
				if w := displayWidth(line); w > natural[i] {
					natural[i] = w
				}
			}
		}
	}

	// Border overhead: 3*numCols + 1 ("│ " + " │ " + " │")
	avail := maxTermW - (3*numCols + 1)
	if avail < numCols*4 {
		avail = numCols * 4
	}
	colWidths := make([]int, numCols)
	copy(colWidths, natural)

	sumW := 0
	for _, w := range colWidths {
		sumW += w
	}
	if sumW > avail {
		// Shrink widest columns iteratively down to reasonable minimums while preserving CJK wrap
		for sumW > avail {
			widestIdx := -1
			widestVal := 0
			for i, w := range colWidths {
				minCol := 4
				if displayWidth(headers[i]) < minCol {
					minCol = maxInt(displayWidth(headers[i]), 2)
				}
				if w > minCol && w > widestVal {
					widestVal = w
					widestIdx = i
				}
			}
			if widestIdx < 0 {
				break
			}
			colWidths[widestIdx]--
			sumW--
		}
	}

	drawSep := func(left, mid, right, fill string) string {
		parts := make([]string, numCols)
		for i, w := range colWidths {
			parts[i] = strings.Repeat(fill, w+2)
		}
		return left + strings.Join(parts, mid) + right + "\n"
	}

	drawRow := func(cells []string) string {
		wrapped := make([][]string, numCols)
		maxLines := 1
		for i := 0; i < numCols; i++ {
			val := ""
			if i < len(cells) {
				val = cells[i]
			}
			wrapped[i] = wrapCell(val, colWidths[i])
			if len(wrapped[i]) > maxLines {
				maxLines = len(wrapped[i])
			}
		}
		var sb strings.Builder
		for lineIdx := 0; lineIdx < maxLines; lineIdx++ {
			sb.WriteString("│")
			for i := 0; i < numCols; i++ {
				part := ""
				if lineIdx < len(wrapped[i]) {
					part = wrapped[i][lineIdx]
				}
				sb.WriteString(" ")
				sb.WriteString(padRight(part, colWidths[i]))
				sb.WriteString(" │")
			}
			sb.WriteString("\n")
		}
		return sb.String()
	}

	if title != "" {
		_, _ = io.WriteString(out, title+"\n")
	}
	_, _ = io.WriteString(out, drawSep("┌", "┬", "┐", "─"))
	_, _ = io.WriteString(out, drawRow(headers))
	_, _ = io.WriteString(out, drawSep("├", "┼", "┤", "─"))

	showLines := shouldShowTableLines(rows)
	for idx, row := range rows {
		_, _ = io.WriteString(out, drawRow(row))
		if showLines && idx+1 < len(rows) {
			_, _ = io.WriteString(out, drawSep("├", "┼", "┤", "─"))
		}
	}
	_, _ = io.WriteString(out, drawSep("└", "┴", "┘", "─"))
}

func maxInt(a, b int) int {
	if a > b {
		return a
	}
	return b
}
