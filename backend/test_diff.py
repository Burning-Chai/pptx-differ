"""差分ロジックの自己チェック. コンテナ内で `python test_diff.py` で実行."""

import tempfile
from pathlib import Path

from PIL import Image, ImageDraw
from pptx import Presentation
from pptx.util import Inches, Pt

from diff.matching import align_slides
from diff.structural import extract_structural_diff
from diff.visual import _diff_boxes


def _deck(path: Path, slides: list[dict]) -> Path:
    prs = Presentation()
    for spec in slides:
        s = prs.slides.add_slide(prs.slide_layouts[6])
        tb = s.shapes.add_textbox(Inches(1), Inches(1), Inches(6), Inches(3))
        tb.name = "body"
        tf = tb.text_frame
        for i, para in enumerate(spec["paras"]):
            p = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
            for text, bold in para:  # para = [(run_text, bold), ...]
                r = p.add_run()
                r.text = text
                r.font.bold = bold
                r.font.size = Pt(18)
        if spec.get("table"):
            t = s.shapes.add_table(2, 2, Inches(1), Inches(4), Inches(4), Inches(1)).table
            for (r, c), v in spec["table"].items():
                t.cell(r, c).text = v
    prs.save(path)
    return path


def P(*texts, bold=False):
    return [(t, bold) for t in texts]


def main():
    tmp = Path(tempfile.mkdtemp())
    old = _deck(tmp / "old.pptx", [
        {"paras": [P("表紙"), P("2025年度 計画")]},
        {"paras": [P("売上"), P("A社"), P("B社")], "table": {(0, 0): "Q1", (1, 1): "100"}},
        {"paras": [P("まとめ"), P("以上です")]},
    ])
    new = _deck(tmp / "new.pptx", [
        {"paras": [P("表紙"), P("2026年度 計画")]},                       # 編集
        {"paras": [P("新しいスライド"), P("追加分")]},                     # 挿入
        {"paras": [P("売上"), P("X社"), P("A社"), P("B", "社")],           # 段落挿入 + run分割
         "table": {(0, 0): "Q1", (1, 1): "120"}},
        {"paras": [P("まとめ", bold=True), P("以上です")]},                # フォントのみ
    ])

    al = align_slides(old, new)
    pairs = [(a.old_index, a.new_index) for a in al]
    assert pairs == [(0, 0), (None, 1), (1, 2), (2, 3)], pairs

    d = {s.slide_number: s for s in extract_structural_diff(old, new, al).slides}
    assert d[2].status == "added"

    # 表紙: 1段落だけ変更, 文字単位の差分
    paras = d[1].shape_changes[0].paragraph_changes
    assert len(paras) == 1 and paras[0].new_text == "2026年度 計画", paras

    # 売上: 段落挿入1件のみ (後続段落が全部変更扱いにならない), run分割でフォント誤検出なし, 表セル変更
    body = next(sc for sc in d[3].shape_changes if sc.shape_name == "body")
    assert [(p.old_text, p.new_text) for p in body.paragraph_changes] == [("", "X社")], body.paragraph_changes
    table = next(sc for sc in d[3].shape_changes if sc.shape_name != "body")
    assert [(p.old_text, p.new_text) for p in table.paragraph_changes] == [("100", "120")], table

    # まとめ: テキスト変更なし, bold のみ
    pc = d[4].shape_changes[0].paragraph_changes
    assert len(pc) == 1 and [f.field for f in pc[0].font_changes] == ["bold"], pc

    # slide_id: 同じファイルから派生 → 全面書き換えでも同じスライドとして追える
    prs = Presentation(old)
    for sh in prs.slides[1].shapes:
        if sh.has_table:
            for c in sh.table.iter_cells():
                c.text = ""
        else:
            sh.text_frame.text = "全く別の内容に書き換えました"
    prs.save(tmp / "rewritten.pptx")
    pairs = [(a.old_index, a.new_index) for a in align_slides(old, tmp / "rewritten.pptx")]
    assert pairs == [(0, 0), (1, 1), (2, 2)], pairs

    # slide_id: 無関係なファイル同士は ID が偶然一致しても対応させない
    x = _deck(tmp / "x.pptx", [{"paras": [P("会議の議事録"), P("出席者は5名")]}, {"paras": [P("次回の予定"), P("来週の月曜日")]}])
    y = _deck(tmp / "y.pptx", [{"paras": [P("製品の紹介"), P("価格は3万円")]}, {"paras": [P("導入の事例"), P("製造業の会社")]}])
    pairs = [(a.old_index, a.new_index) for a in align_slides(x, y)]
    assert all(o is None or n is None for o, n in pairs), pairs

    # shape_id: 同じ id でも内容が無関係なら、内容の一致する shape を優先
    def boxes(path, texts):
        prs = Presentation()
        s = prs.slides.add_slide(prs.slide_layouts[6])
        for k, t in enumerate(texts):
            s.shapes.add_textbox(Inches(1), Inches(1 + k), Inches(6), Inches(1)).text_frame.text = t
        prs.save(path)
        return path
    sd = extract_structural_diff(boxes(tmp / "s1.pptx", ["見出し", "本文の内容です"]), boxes(tmp / "s2.pptx", ["本文の内容です"]))
    changes = [(c.status, c.paragraph_changes) for c in sd.slides[0].shape_changes]
    assert ("deleted", []) in changes and not any(st == "modified" and pc for st, pc in changes), changes

    # 画像差分: 離れた2か所の変更は別々の枠になる
    a = Image.new("RGB", (800, 600), "white")
    b = a.copy()
    dr = ImageDraw.Draw(b)
    dr.rectangle([10, 10, 40, 30], fill="black")
    dr.rectangle([700, 500, 760, 560], fill="blue")
    boxes = _diff_boxes(a, b)
    assert len(boxes) == 2, boxes
    assert _diff_boxes(a, a.copy()) == []

    # 先頭に行を挿入して下の行がずれても、枠は挿入行だけ
    def lines(texts):
        im = Image.new("RGB", (400, 300), "white")
        d = ImageDraw.Draw(im)
        for k, t in enumerate(texts):
            d.text((20, 20 + k * 30), t, fill="black")
        return im
    boxes = _diff_boxes(lines(["alpha", "beta", "gamma"]), lines(["NEW", "alpha", "beta", "gamma"]))
    assert len(boxes) == 1 and boxes[0][3] < 60, boxes

    # 非表示スライド: 画像の数がスライドの数と一致し（番号がずれない）、表示の切り替えを検出する
    from diff.visual import _pptx_to_images
    def hidden_deck(path, hidden_idx):
        _deck(path, [{"paras": [P("スライドA")]}, {"paras": [P("スライドB")]}, {"paras": [P("スライドC")]}])
        prs = Presentation(path)
        for k in hidden_idx:
            prs.slides[k]._element.set("show", "0")
        prs.save(path)
        return path
    ho = hidden_deck(tmp / "h_old.pptx", [1])      # B が非表示
    hn = hidden_deck(tmp / "h_new.pptx", [2])      # B を表示に戻し、C を非表示に
    work = tmp / "render"; work.mkdir()
    assert len(_pptx_to_images(ho, work, "old")) == 3, "非表示スライドも画像にする"
    al = align_slides(ho, hn)
    assert [(a.old_hidden, a.new_hidden) for a in al] == [(False, False), (True, False), (False, True)], al
    vis = {s.slide_number: s.visibility for s in extract_structural_diff(ho, hn, al).slides}
    assert vis == {2: "非表示 → 表示", 3: "表示 → 非表示"}, vis

    # スライド番号・日付の自動フィールド: 値が変わってもテキストの差分にせず、画像では範囲を塗って比べる
    from lxml import etree
    from diff.structural import auto_field_rects
    from diff.visual import _compute_boxes
    A = "http://schemas.openxmlformats.org/drawingml/2006/main"
    def field_deck(path, num, date):
        prs = Presentation()
        sl = prs.slides.add_slide(prs.slide_layouts[6])
        sl.shapes.add_textbox(Inches(1), Inches(1), Inches(6), Inches(1)).text_frame.text = "本文"
        tb = sl.shapes.add_textbox(Inches(8), Inches(6.8), Inches(1.5), Inches(0.5))
        p_el = tb.text_frame.paragraphs[0]._p
        for typ, val in (("slidenum", num), ("datetime1", date)):
            fld = etree.SubElement(p_el, f"{{{A}}}fld", id="{11111111-2222-3333-4444-555555555555}", type=typ)
            etree.SubElement(fld, f"{{{A}}}t").text = val
        prs.save(path)
        return path
    fo = field_deck(tmp / "f_old.pptx", "2", "2026/12/05")
    fn = field_deck(tmp / "f_new.pptx", "3", "2026/12/16")
    assert extract_structural_diff(fo, fn).slides == [], "番号・日付の値の違いは差分にしない"
    rects = auto_field_rects(Presentation(fo).slides[0], Presentation(fo).slide_width, Presentation(fo).slide_height)
    assert len(rects) == 1 and abs(rects[0][0] - 0.8) < 0.01, rects  # 左から 8/10 インチの位置
    a, b = Image.new("RGB", (1000, 750), "white"), Image.new("RGB", (1000, 750), "white")
    ImageDraw.Draw(b).text((820, 700), "3", fill="black")             # 番号の範囲の中だけ違う
    assert _compute_boxes(a, b, rects) == [], "番号の範囲は塗ってから比べる"
    ImageDraw.Draw(b).rectangle([100, 100, 150, 150], fill="black")  # 範囲の外の変更は検出する
    assert len(_compute_boxes(a, b, rects)) == 1

    # 小数 px ずれただけの描画は差分にしない（4倍で描いて縮小し、0.25〜0.5px のずれを作る）
    def text_at(dx, extra=""):
        big = Image.new("RGB", (1600, 400), "white")
        ImageDraw.Draw(big).text((200 + dx, 160), "Revenue grew 12%" + extra, fill="black", font_size=96)
        return big.resize((400, 100), Image.Resampling.LANCZOS)
    for dx in (1, 2):
        assert _diff_boxes(text_at(0), text_at(dx)) == [], f"{dx / 4}px のずれ"
    assert _diff_boxes(text_at(0), text_at(1, ".")) != [], "ずれていても、本物の追加は残す"

    print("OK")


if __name__ == "__main__":
    main()
