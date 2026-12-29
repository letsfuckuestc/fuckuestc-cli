package bbcode

import (
	"strings"
	"testing"
	"time"
)

func TestBBCodeCleaningMarkdownPlainCodeAndAttachments(t *testing.T) {
	sample := "[quote][size=2][url=forum.php?mod=redirect&goto=findpost&pid=29584321&ptid=1832721]" +
		"[color=#999999]helaso 发表于 2020-12-22 11:32[/color][/url][/size]\r\n" +
		"引用&nbsp;第一行\r\n引用第二行[/quote]\r\n" +
		"[i=s] 本帖最后由 helaso 于 2020-12-22 12:00 编辑 [/i]\r\n" +
		"正文[b]加粗[/b]与[url=https://example.com/a]链接[/url] " +
		"[attach]2379966[/attach] ![](i:2677669)\r\n" +
		"[code=python]\r\nprint('[attach]999999[/attach]')\r\n[/code]\r\n" +
		"[list][*]第一项[*]第二项[/list]"

	md := ToMarkdown(sample, nil)
	for _, forbidden := range []string{"[quote]", "[size=2]", "[color=", "forum.php?", "&nbsp;", "\r"} {
		if strings.Contains(md, forbidden) {
			t.Fatalf("markdown still contains %q:\n%s", forbidden, md)
		}
	}
	for _, want := range []string{
		"> helaso 发表于 2020-12-22 11:32",
		"> 引用 第一行",
		"*本帖最后由 helaso 于 2020-12-22 12:00 编辑*",
		"**加粗**",
		"[链接](https://example.com/a)",
		"[附件 #2379966]",
		"[附件 #2677669]",
		"```python\nprint('[attach]999999[/attach]')\n```",
		"- 第一项",
		"- 第二项",
	} {
		if !strings.Contains(md, want) {
			t.Fatalf("markdown missing %q:\n%s", want, md)
		}
	}

	plain := ToPlain(sample, nil)
	for _, forbidden := range []string{"[quote]", "**", "forum.php?", "&nbsp;"} {
		if strings.Contains(plain, forbidden) {
			t.Fatalf("plain still contains %q:\n%s", forbidden, plain)
		}
	}
	for _, want := range []string{
		"> helaso 发表于 2020-12-22 11:32",
		"正文加粗与链接 (https://example.com/a)",
		"[附件 #2379966]",
	} {
		if !strings.Contains(plain, want) {
			t.Fatalf("plain missing %q:\n%s", want, plain)
		}
	}

	ids := ExtractAttachmentIDs(sample)
	if len(ids) != 2 || ids[0] != 2379966 || ids[1] != 2677669 {
		t.Fatalf("unexpected attachment IDs: %v", ids)
	}
	refs := ExtractAttachmentRefs(sample)
	if len(refs) != 2 || refs[0].Source != "attach" || refs[1].Source != "inline_image" {
		t.Fatalf("unexpected attachment refs: %+v", refs)
	}

	truncated := "[quote][size=2][url=forum.php?mod=redirect&goto=findpost]未闭合摘要"
	if got := ToPlain(truncated, nil); got != "未闭合摘要" {
		t.Fatalf("truncated plain = %q, want 未闭合摘要", got)
	}

	// ReDoS linear-time guard
	t0 := time.Now()
	if got := ToMarkdown("[i=s]"+strings.Repeat(" ", 5000)+"x", nil); got != "x" {
		t.Fatalf("unclosed [i=s] got %q", got)
	}
	postbgIn := "[postbg]" + strings.Repeat(" ", 5000) + "x"
	if got := ToMarkdown(postbgIn, nil); got != postbgIn {
		t.Fatalf("unclosed [postbg] mismatch (len=%d)", len(got))
	}
	if time.Since(t0) > 250*time.Millisecond {
		t.Fatalf("ReDoS guard exceeded 250ms: %v", time.Since(t0))
	}
}

func TestBBSTimestamps(t *testing.T) {
	ts := int64(1608607942)
	if got := FormatBBSTimestamp(ts); got != "2020-12-22 11:32" {
		t.Fatalf("FormatBBSTimestamp = %q", got)
	}
	if got, ok := FormatBBSISO(ts); !ok || got != "2020-12-22T11:32:22+08:00" {
		t.Fatalf("FormatBBSISO = %q, %v", got, ok)
	}
	if got := FormatBBSTimestamp(ts * 1000); got != "2020-12-22 11:32" {
		t.Fatalf("ms timestamp = %q", got)
	}
	if _, ok := FormatBBSISO(nil); ok {
		t.Fatalf("nil should not parse as ISO")
	}
	enriched := EnrichTimestampISO(map[string]any{"posted_at": ts, "author": "helaso"})
	if enriched["posted_at_iso"] != "2020-12-22T11:32:22+08:00" {
		t.Fatalf("enriched posted_at_iso = %v", enriched["posted_at_iso"])
	}
}
