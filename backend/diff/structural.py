"""python-pptx によるテキスト・フォント・shape 差分の抽出."""

from __future__ import annotations

from dataclasses import dataclass, field
from difflib import SequenceMatcher
from itertools import groupby
from pathlib import Path
from typing import Any

from pptx import Presentation
from pptx.enum.shapes import MSO_SHAPE_TYPE
from pptx.shapes.picture import Picture
from pptx.text.text import _Run

FONT_FIELDS = ("name", "size", "bold", "italic", "color")
POS_TOLERANCE_EMU = 12700  # 1pt 未満の移動・リサイズは無視
SHAPE_TEXT_SIM = 0.6       # id/名前で照合できない shape をテキストで照合する閾値
SHAPE_ID_SIM = 0.2         # id 一致でもテキスト類似度がこれ未満なら、内容による照合を優先


# ---------- データ構造 ----------


@dataclass
class FontChange:
    field: str  # name / size / bold / italic / color
    old_value: Any
    new_value: Any
    text: str = ""  # 変更が適用された文字列


@dataclass
class ParagraphChange:
    paragraph_index: int
    old_text: str
    new_text: str
    font_changes: list[FontChange] = field(default_factory=list)
    # 文字単位の差分: (tag, old_sub, new_sub)  tag = equal/replace/delete/insert
    segments: list[tuple[str, str, str]] = field(default_factory=list)
    label: str = ""  # 表セル位置など


@dataclass
class ShapeChange:
    shape_id: int
    shape_name: str
    status: str = "modified"  # modified | added | deleted
    notes: list[str] = field(default_factory=list)  # 画像差し替え・移動など
    paragraph_changes: list[ParagraphChange] = field(default_factory=list)


@dataclass
class SlideChange:
    slide_number: int  # アライメント上の位置 (1-based)
    status: str  # "modified" | "added" | "deleted"
    shape_changes: list[ShapeChange] = field(default_factory=list)
    moved: bool = False
    visibility: str = ""  # 表示/非表示の切り替え（例: "表示 → 非表示"）


@dataclass
class StructuralDiff:
    slides: list[SlideChange] = field(default_factory=list)


@dataclass
class Para:
    text: str
    attrs: list[tuple]  # 1文字ごとのフォント属性 (FONT_FIELDS 順)
    label: str = ""


# ---------- 抽出ヘルパー ----------


def _color_to_str(color) -> str | None:
    try:
        if color is None or color.type is None:
            return None
        return str(color.rgb)
    except (AttributeError, TypeError):
        return str(color.theme_color) if color.theme_color else None


def _font_tuple(font) -> tuple:
    return (font.name, font.size.pt if font.size else None, font.bold, font.italic, _color_to_str(font.color))


def is_auto_field(el) -> bool:
    """スライド番号・日付の自動フィールド. ページの増減や開いた日で値が変わるので比較から外す."""
    return el.tag.endswith("}fld") and (el.get("type", "") == "slidenum" or el.get("type", "").startswith("datetime"))


AUTO_FIELD_TEXT = {"slidenum": "〈番号〉", "datetime": "〈日付〉"}


def _para(p, label: str = "") -> Para:
    """段落テキストと1文字ごとの属性を組み立てる（改行 <a:br> も1文字として扱う）."""
    text, attrs = [], []
    for el in p._p.content_children:
        if el.tag.endswith("}br"):
            t, a = "\v", (None,) * len(FONT_FIELDS)
        else:  # a:r / a:fld
            run = _Run(el, p)
            t, a = run.text, _font_tuple(run.font)
            if is_auto_field(el):  # 値ではなく固定の記号で比べる
                t = AUTO_FIELD_TEXT["slidenum" if el.get("type") == "slidenum" else "datetime"]
        text.append(t)
        attrs += [a] * len(t)
    return Para("".join(text), attrs, label)


def iter_shapes(shapes):
    """グループを展開して末端の shape を列挙."""
    for sh in shapes:
        if sh.shape_type == MSO_SHAPE_TYPE.GROUP:
            yield from iter_shapes(sh.shapes)
        else:
            yield sh


def shape_paragraphs(shape) -> list[Para]:
    if shape.has_text_frame:
        return [_para(p) for p in shape.text_frame.paragraphs]
    if shape.has_table:
        out = []
        for r, row in enumerate(shape.table.rows):
            for c, cell in enumerate(row.cells):
                if not cell.is_spanned:
                    out += [_para(p, f"表[{r + 1},{c + 1}]") for p in cell.text_frame.paragraphs]
        return out
    if shape.has_chart:
        out = []
        for plot in shape.chart.plots:
            cats = ", ".join(map(str, plot.categories))
            out.append(Para(f"項目: {cats}", [], "グラフ"))
            for s in plot.series:
                vals = ", ".join("" if v is None else f"{v:g}" for v in s.values)
                out.append(Para(f"{s.name}: {vals}", [], "グラフ"))
        return out
    return []


def auto_field_rects(slide, slide_w: int, slide_h: int) -> list[tuple[float, float, float, float]]:
    """スライド番号・日付を含む図形の範囲を、スライドに対する割合 (left, top, width, height) で返す.

    画像の比較で、この範囲を旧・新の両方で塗りつぶしてから差分を取るのに使う.
    """
    # ponytail: グループ内の図形はグループ内の座標なので位置がずれうる. 番号をグループに入れる例が出たら変換する
    rects = []
    for shape in iter_shapes(slide.shapes):
        if not shape.has_text_frame or not any(is_auto_field(el) for p in shape.text_frame.paragraphs for el in p._p.content_children):
            continue
        try:
            l, t, w, h = shape.left, shape.top, shape.width, shape.height  # プレースホルダはレイアウトから継承
        except Exception:
            continue
        if None not in (l, t, w, h):
            rects.append((l / slide_w, t / slide_h, w / slide_w, h / slide_h))
    return rects


def picture_hash(shape) -> str | None:
    try:
        return shape.image.sha1 if isinstance(shape, Picture) else None  # プレースホルダ画像も含む
    except Exception:  # リンク画像など
        return None


def _text(shape) -> str:
    return "\n".join(p.text for p in shape_paragraphs(shape))


# ---------- 段落差分 ----------


def _font_changes(old: Para, new: Para, char_pairs: list[tuple[int, int]]) -> list[FontChange]:
    """テキストが一致する文字同士で属性を比較し、連続区間ごとにまとめる."""
    if not old.attrs or not new.attrs:
        return []
    changes = []
    for f, name in enumerate(FONT_FIELDS):
        diffs = [(old.attrs[i][f], new.attrs[j][f], new.text[j]) for i, j in char_pairs]
        for key, grp in groupby(diffs, key=lambda d: (d[0], d[1])):
            if key[0] != key[1]:
                text = "".join(d[2] for d in grp)
                if text.strip():
                    changes.append(FontChange(name, key[0], key[1], text))
    return changes


def _diff_para(idx: int, old: Para, new: Para) -> ParagraphChange | None:
    ops = SequenceMatcher(None, old.text, new.text, autojunk=False).get_opcodes()
    pairs = [(i1 + k, j1 + k) for tag, i1, i2, j1, _ in ops if tag == "equal" for k in range(i2 - i1)]
    fonts = _font_changes(old, new, pairs)
    if old.text == new.text and not fonts:
        return None
    segs = [(tag, old.text[i1:i2], new.text[j1:j2]) for tag, i1, i2, j1, j2 in ops]
    return ParagraphChange(idx, old.text, new.text, fonts, segs, new.label or old.label)


def _diff_paragraphs(old: list[Para], new: list[Para]) -> list[ParagraphChange]:
    """段落列をアライメントしてから段落ごとに比較（挿入で後続がずれない）."""
    key = lambda p: f"{p.label}\0{p.text}"
    empty = Para("", [])
    out = []
    for tag, i1, i2, j1, j2 in SequenceMatcher(None, [key(p) for p in old], [key(p) for p in new], autojunk=False).get_opcodes():
        olds, news = old[i1:i2], new[j1:j2]
        for k in range(max(len(olds), len(news))):
            o = olds[k] if k < len(olds) else Para("", [], news[k].label)
            n = news[k] if k < len(news) else Para("", [], olds[k].label)
            if not o.text and not n.text and tag != "equal":
                continue  # 空段落の増減は無視
            if pc := _diff_para(j1 + k if k < len(news) else i1 + k, o, n):
                out.append(pc)
    return out


# ---------- shape 照合 ----------


def _match_shapes(old: list, new: list) -> list[tuple]:
    """照合の優先順で対応付ける. 未対応は (o, None)/(None, n).

    shape_id は小さな連番で、作り直した別物と偶然一致することがあるため、
    内容が明らかに違う id 一致は後回しにし、内容の一致を優先する.
    """
    pairs, rest_o, rest_n = [], list(old), list(new)
    texts = {id(s): _text(s) for s in old + new}

    def text_sim(o, n) -> float | None:  # 両方テキストがなければ判定しない
        a, b = texts[id(o)], texts[id(n)]
        return SequenceMatcher(None, a, b, autojunk=False).ratio() if a and b else None

    def take(match):
        for o in list(rest_o):
            n = next((n for n in rest_n if match(o, n)), None)
            if n is not None:
                pairs.append((o, n)); rest_o.remove(o); rest_n.remove(n)

    same_id = lambda o, n: o.shape_id == n.shape_id and o.shape_type == n.shape_type
    same_name = lambda o, n: o.name == n.name and o.shape_type == n.shape_type
    take(lambda o, n: same_id(o, n) and (text_sim(o, n) is None or text_sim(o, n) >= SHAPE_ID_SIM))
    take(lambda o, n: picture_hash(o) is not None and picture_hash(o) == picture_hash(n))
    take(lambda o, n: (text_sim(o, n) or 0.0) >= SHAPE_TEXT_SIM)
    take(same_id)    # 全面書き換えなど: 内容で対応が取れなかった残りは id で
    take(same_name)
    return pairs + [(o, None) for o in rest_o] + [(None, n) for n in rest_n]


def _geometry_notes(o, n) -> list[str]:
    def get(s, a):
        try:
            return getattr(s, a)
        except Exception:
            return None
    cm = lambda v: f"{v / 360000:.1f}cm"
    notes = []
    for label, a, b in (("位置", "left", "top"), ("サイズ", "width", "height")):
        ov, nv = (get(o, a), get(o, b)), (get(n, a), get(n, b))
        if None not in ov + nv and any(abs(x - y) > POS_TOLERANCE_EMU for x, y in zip(ov, nv)):
            notes.append(f"{label}変更: ({cm(ov[0])}, {cm(ov[1])}) → ({cm(nv[0])}, {cm(nv[1])})")
    return notes


def _preview(shape) -> list[str]:
    t = _text(shape).strip().replace("\n", " / ")
    return [f"内容: {t[:80]}{'…' if len(t) > 80 else ''}"] if t else []


def _diff_shapes(old_shape, new_shape) -> ShapeChange | None:
    if new_shape is None:
        return ShapeChange(old_shape.shape_id, old_shape.name, "deleted", _preview(old_shape))
    if old_shape is None:
        return ShapeChange(new_shape.shape_id, new_shape.name, "added", _preview(new_shape))
    notes = _geometry_notes(old_shape, new_shape)
    if picture_hash(old_shape) != picture_hash(new_shape):
        notes.insert(0, "画像を差し替え")
    paras = _diff_paragraphs(shape_paragraphs(old_shape), shape_paragraphs(new_shape))
    if not notes and not paras:
        return None
    return ShapeChange(new_shape.shape_id, new_shape.name, "modified", notes, paras)


def _notes_paras(slide) -> list[Para]:
    if not slide.has_notes_slide or slide.notes_slide.notes_text_frame is None:
        return []
    return [_para(p) for p in slide.notes_slide.notes_text_frame.paragraphs]


def _diff_slide(old_slide, new_slide) -> list[ShapeChange]:
    pairs = _match_shapes(list(iter_shapes(old_slide.shapes)), list(iter_shapes(new_slide.shapes)))
    changes = [c for o, n in pairs if (c := _diff_shapes(o, n))]
    if notes := _diff_paragraphs(_notes_paras(old_slide), _notes_paras(new_slide)):
        changes.append(ShapeChange(-1, "スピーカーノート", "modified", [], notes))
    return changes


# ---------- メインAPI ----------


def extract_structural_diff(
    old_path: Path, new_path: Path, alignments: list | None = None
) -> StructuralDiff:
    """2 つの pptx を比較し構造差分を返す."""
    from diff.matching import align_slides

    old_slides = list(Presentation(str(old_path)).slides)
    new_slides = list(Presentation(str(new_path)).slides)
    if alignments is None:
        alignments = align_slides(old_path, new_path)

    diff = StructuralDiff()
    for pos, a in enumerate(alignments, start=1):
        if a.old_index is None:
            diff.slides.append(SlideChange(pos, "added"))
        elif a.new_index is None:
            diff.slides.append(SlideChange(pos, "deleted"))
        else:
            changes = _diff_slide(old_slides[a.old_index], new_slides[a.new_index])
            label = lambda hidden: "非表示" if hidden else "表示"
            visibility = f"{label(a.old_hidden)} → {label(a.new_hidden)}" if a.old_hidden != a.new_hidden else ""
            if changes or a.moved or visibility:
                diff.slides.append(SlideChange(pos, "modified", changes, a.moved, visibility))
    return diff
