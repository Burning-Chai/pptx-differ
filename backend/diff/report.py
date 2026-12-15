"""構造差分 + ビジュアル差分から HTML レポートを生成."""

from __future__ import annotations

import html

from diff.structural import StructuralDiff, SlideChange
from diff.visual import VisualDiff, SlideVisual

# ---------- HTML テンプレート ----------

_CSS = """\
* { box-sizing: border-box; margin: 0; padding: 0; }
body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: #f5f5f5; color: #333; padding: 20px; }
h1 { text-align: center; margin-bottom: 24px; }
.slide-card { background: #fff; border-radius: 8px; box-shadow: 0 2px 8px rgba(0,0,0,.1); margin-bottom: 24px; padding: 20px; }
.slide-card h2 { margin-bottom: 12px; font-size: 1.1rem; }
.badge { display: inline-block; padding: 2px 8px; border-radius: 4px; font-size: .75rem; font-weight: 600; margin-left: 8px; }
.badge-modified { background: #fff3cd; color: #856404; }
.badge-added { background: #d4edda; color: #155724; }
.badge-deleted { background: #f8d7da; color: #721c24; }
.badge-changed { background: #e2e3f5; color: #383d81; }
.badge-moved { background: #d1ecf1; color: #0c5460; }
.badge-unchanged { background: #eee; color: #666; }
.badge-hidden { background: #555; color: #fff; }
.summary { text-align: center; margin-bottom: 20px; color: #555; }
.shape-change { margin-bottom: 12px; }
.shape-name { font-weight: 600; font-size: .9rem; margin-bottom: 4px; }
.label-tag { font-size: .75rem; background: #e9ecef; padding: 1px 6px; border-radius: 3px; }
.fc-text { color: #999; }
.images { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; margin-bottom: 16px; }
.images figure { text-align: center; }
.images figcaption { font-size: .8rem; color: #666; margin-bottom: 4px; }
.images img { max-width: 100%; display: block; }
.images .old-img, .stage { border: 1px solid #ddd; }
.missing { color: #999; padding: 40px 0; }
.stage { position: relative; display: inline-block; max-width: 100%; }
/* 枠の位置は画像に対する %. 線は outline で外側に描き、小さい変更箇所でも中身を塗りつぶさない */
.stage .box { position: absolute; outline: 2px solid red; outline-offset: 1px; pointer-events: none; }
.stage .old-overlay { position: absolute; top: 0; left: 0; display: none; }
.stage.blinking .old-overlay { display: block; animation: blinker 1.2s step-end infinite; }
.stage.blinking .box { display: none; }
@media (max-width: 700px) { .images { grid-template-columns: 1fr; } }
@keyframes blinker { 0% { opacity: 1; } 50% { opacity: 0; } }
.blink-btn { margin-left: 8px; padding: 2px 10px; background: #007bff; color: #fff; border: none; border-radius: 4px; cursor: pointer; font-size: .75rem; }
.blink-btn:hover { background: #0056b3; }
.text-changes { margin-top: 12px; }
.text-changes h3 { font-size: .95rem; margin-bottom: 8px; }
.text-change { padding: 6px 10px; border-left: 3px solid #007bff; margin-bottom: 8px; background: #f8f9fa; border-radius: 0 4px 4px 0; font-size: .9rem; }
.text-old { text-decoration: line-through; color: #c0392b; background: #fdecea; }
.text-new { color: #1e8449; background: #e8f8ef; }
.font-change { font-size: .8rem; color: #666; margin-top: 2px; }
.no-diff { text-align: center; padding: 40px; color: #999; }
.footer { text-align: center; font-size: .85rem; color: #888; }
#progress { text-align: center; color: #666; font-size: .9rem; }
#progress .tick { color: #aaa; font-size: .8rem; margin: 2px 0; }
#progress .error { color: #c0392b; font-weight: 600; }
.footer a { color: #007bff; }
"""

# CSP でインラインのイベントハンドラは使えないため addEventListener で登録する.
# ブリンク用の旧画像は、旧の列の画像を使い回す（同じ画像を2回埋め込まない）
_JS = """\
document.querySelectorAll('.blink-btn').forEach(function (btn) {
  btn.addEventListener('click', function () {
    var card = btn.closest('.slide-card');
    var stage = card.querySelector('.stage');
    var overlay = stage.querySelector('.old-overlay');
    if (!overlay.getAttribute('src')) overlay.src = card.querySelector('.old-img').src;
    var on = stage.classList.toggle('blinking');
    btn.textContent = on ? 'ブリンク停止' : 'ブリンク比較';
  });
});
"""


# ---------- レンダリング ----------


def _img(b64: str, cls: str, alt: str) -> str:
    return f'<img class="{cls}" src="data:image/webp;base64,{b64}" alt="{alt}">'


def _render_images(visual: SlideVisual | None) -> str:
    """旧 / 新 の2列. 新画像には差分枠を CSS で重ね、ブリンクは旧画像を使い回す."""
    if not visual:
        return ""
    old = _img(visual.old_image_b64, "old-img", "旧") if visual.old_image_b64 else '<div class="missing">なし</div>'
    if visual.new_image_b64:
        boxes = "".join(
            f'<div class="box" style="left:{l}%;top:{t}%;width:{w}%;height:{h}%"></div>'
            for l, t, w, h in visual.boxes
        )
        overlay = '<img class="old-overlay" alt="旧">' if visual.old_image_b64 else ""
        new = f'<div class="stage">{_img(visual.new_image_b64, "new-img", "新")}{overlay}{boxes}</div>'
    else:
        new = '<div class="missing">なし</div>'
    btn = '<button type="button" class="blink-btn">ブリンク比較</button>' if visual.old_image_b64 and visual.new_image_b64 else ""
    return (
        '<div class="images">'
        f"<figure><figcaption>旧</figcaption>{old}</figure>"
        f"<figure><figcaption>新（赤枠＝変更箇所）{btn}</figcaption>{new}</figure>"
        "</div>"
    )


def _render_segments(pc) -> str:
    """文字単位の差分: 削除部分は赤の打ち消し線、追加部分は緑."""
    out = []
    for tag, old, new in pc.segments:
        if tag == "equal":
            out.append(html.escape(new))
        else:
            if old:
                out.append(f'<span class="text-old">{html.escape(old)}</span>')
            if new:
                out.append(f'<span class="text-new">{html.escape(new)}</span>')
    return "".join(out).replace("\v", "↵")


_SHAPE_STATUS = {"added": "追加", "deleted": "削除", "modified": "変更"}


def _render_text_changes(slide_change: SlideChange | None) -> str:
    if not slide_change or not (slide_change.shape_changes or slide_change.visibility):
        return ""

    parts = ['<div class="text-changes">', "<h3>テキスト・オブジェクト変更</h3>"]
    if slide_change.visibility:
        parts.append(f'<div class="text-change">スライドの表示設定：{html.escape(slide_change.visibility)}</div>')
    for sc in slide_change.shape_changes:
        parts.append(f'<div class="shape-change shape-{sc.status}">')
        parts.append(f'<div class="shape-name">{html.escape(sc.shape_name)}'
                     f' <span class="badge badge-{sc.status}">{_SHAPE_STATUS[sc.status]}</span></div>')
        for note in sc.notes:
            parts.append(f'<div class="font-change">{html.escape(note)}</div>')
        for pc in sc.paragraph_changes:
            parts.append('<div class="text-change">')
            if pc.label:
                parts.append(f'<span class="label-tag">{html.escape(pc.label)}</span> ')
            parts.append(_render_segments(pc))
            for fc in pc.font_changes:
                parts.append(
                    f'<div class="font-change">{html.escape(fc.field)}: '
                    f'{html.escape(str(fc.old_value))} → {html.escape(str(fc.new_value))}'
                    f' <span class="fc-text">「{html.escape(fc.text[:40])}」</span></div>'
                )
            parts.append("</div>")
        parts.append("</div>")
    parts.append("</div>")
    return "\n".join(parts)


_STATUS_LABEL = {"modified": "変更", "added": "追加", "deleted": "削除", "changed": "見た目のみ変更", "unchanged": "変更なし"}


def _title(a) -> str:
    if a.old_index is None:
        return f"新 {a.new_index + 1}"
    if a.new_index is None:
        return f"旧 {a.old_index + 1}"
    if a.old_index == a.new_index:
        return f"スライド {a.new_index + 1}"
    return f"旧 {a.old_index + 1} → 新 {a.new_index + 1}"


def generate_report(
    structural: StructuralDiff,
    visual: VisualDiff,
    alignments: list,
    show_all: bool = False,
) -> str:
    """HTML レポート全体を返す（頭 + 本体）."""
    return report_head() + report_body(structural, visual, alignments, show_all)


def report_body(
    structural: StructuralDiff,
    visual: VisualDiff,
    alignments: list,
    show_all: bool = False,
) -> str:
    """レポートの本体（サマリー・スライドカード・末尾）. ストリーミングでは処理中の表示の後に送る."""
    struct_by_num = {s.slide_number: s for s in structural.slides}
    visual_by_num = {s.slide_number: s for s in visual.slides}

    counts: dict[str, int] = {}
    cards: list[str] = []
    for num, a in enumerate(alignments, start=1):
        sc = struct_by_num.get(num)
        sv = visual_by_num.get(num)
        has_visual = sv is not None and sv.has_diff
        if sc:
            status = sc.status if (sc.shape_changes or sc.visibility or sc.status != "modified") else ("changed" if has_visual else "unchanged")
        else:
            status = "changed" if has_visual else "unchanged"
        counts[status] = counts.get(status, 0) + 1
        if a.moved:
            counts["moved"] = counts.get("moved", 0) + 1

        has_change = status != "unchanged" or a.moved
        if not show_all and not has_change:
            continue
        badges = f'<span class="badge badge-{status}">{_STATUS_LABEL[status]}</span>'
        if a.moved:
            badges += '<span class="badge badge-moved">移動</span>'
        if (a.new_hidden if a.new_index is not None else a.old_hidden):
            badges += '<span class="badge badge-hidden">非表示</span>'
        cards.append("\n".join([
            '<div class="slide-card">',
            f"<h2>{_title(a)}{badges}</h2>",
            _render_images(sv),
            _render_text_changes(sc),
            "</div>",
        ]))

    labels = {**_STATUS_LABEL, "moved": "移動"}
    summary = " / ".join(f"{labels[k]}: {counts[k]}" for k in ("modified", "changed", "added", "deleted", "moved", "unchanged") if counts.get(k))
    body = f'<div class="summary">{summary}</div>' + ("\n".join(cards) or '<div class="no-diff">差分はありません</div>')
    return body + REPORT_TAIL


# 末尾のスクリプトは固定なので、ストリーミングで先にヘッダを送るときも CSP のハッシュを計算できる
REPORT_TAIL = f"""
<p class="footer"><a href="/">別のファイルを比較する</a> ・ <a href="/about">このサービスについて</a></p>
<script>{_JS}</script>
</body>
</html>"""


def report_head() -> str:
    return f"""<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>PPTX 差分レポート</title>
<style>{_CSS}</style>
</head>
<body>
<h1>PPTX 差分レポート</h1>
"""
