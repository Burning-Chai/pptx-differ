"""スライド間のマッチング（内容類似度 + 順序保存DPによるアライメント）."""

from __future__ import annotations

from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path

from pptx import Presentation

from diff.structural import auto_field_rects, iter_shapes, picture_hash, shape_paragraphs

MIN_SIM = 0.3   # これ未満は同一スライドとみなさない（削除+追加になる）
MOVE_SIM = 0.8  # 順序が入れ替わったスライドを「移動」とみなす類似度
ID_SIM = 0.9    # 派生ファイルで slide_id が一致するスライドの類似度下限
DERIVED_SIM = 0.5  # slide_id 一致ペアの平均類似度がこれ以上なら「同じファイルから派生」とみなす


@dataclass
class SlideAlignment:
    """old_index / new_index が None なら追加 or 削除."""
    old_index: int | None  # 0-based, None = added
    new_index: int | None  # 0-based, None = deleted
    moved: bool = False
    old_hidden: bool = False  # 非表示スライド（スライドショーで飛ばされる）か
    new_hidden: bool = False
    # スライド番号・日付の範囲（割合）. 画像の比較で塗りつぶす
    old_masks: list = field(default_factory=list)
    new_masks: list = field(default_factory=list)


def is_hidden(slide) -> bool:
    return slide._element.get("show") in ("0", "false")


def _signature(slide) -> tuple[str, frozenset[str]]:
    texts, pics = [], set()
    for shape in iter_shapes(slide.shapes):
        texts += [p.text for p in shape_paragraphs(shape)]
        if h := picture_hash(shape):
            pics.add(h)
    return "\n".join(t for t in texts if t), frozenset(pics)


def _similarity(a: tuple[str, frozenset], b: tuple[str, frozenset]) -> float:
    (ta, pa), (tb, pb) = a, b
    scores = []
    if ta or tb:
        sm = SequenceMatcher(None, ta, tb, autojunk=False)
        # quick_ratio は上限値なので、低ければ高価な ratio を省略
        scores.append(sm.ratio() if sm.quick_ratio() >= MIN_SIM else 0.0)
    if pa or pb:
        scores.append(len(pa & pb) / len(pa | pb))
    # テキストも画像もない（空 or 図形のみ）スライド同士は弱く一致させる
    return sum(scores) / len(scores) if scores else MIN_SIM


def _apply_slide_ids(sim: list[list[float]], old_ids: list[int], new_ids: list[int]) -> None:
    """同じファイルから派生した版なら、slide_id 一致を類似度のボーナスとして使う.

    無関係なファイル同士も 256, 257… と ID が偶然一致するため、
    ID 一致ペアの内容が平均的に似ている場合だけ派生とみなす.
    """
    new_pos = {sid: j for j, sid in enumerate(new_ids)}
    same = [(i, new_pos[sid]) for i, sid in enumerate(old_ids) if sid in new_pos]
    if not same or sum(sim[i][j] for i, j in same) / len(same) < DERIVED_SIM:
        return
    # ponytail: 派生ファイル内の ID 一致は内容を問わず信用する. 末尾スライド削除後に
    # PowerPoint が ID を再利用した場合は誤対応しうる（実例が出たら内容の下限を設ける）
    for i, j in same:
        sim[i][j] = max(sim[i][j], ID_SIM)


def align_slides(old_path: Path, new_path: Path) -> list[SlideAlignment]:
    """2つのpptxのスライドを内容ベースでアライメントする."""
    old_prs, new_prs = Presentation(str(old_path)), Presentation(str(new_path))
    old_slides, new_slides = list(old_prs.slides), list(new_prs.slides)
    old = [_signature(s) for s in old_slides]
    new = [_signature(s) for s in new_slides]
    n, m = len(old), len(new)
    sim = [[_similarity(o, w) for w in new] for o in old]
    _apply_slide_ids(sim, [s.slide_id for s in old_slides], [s.slide_id for s in new_slides])

    # 重み付きLCS: 順序を保ったまま類似度の総和が最大になる対応を求める
    dp = [[0.0] * (m + 1) for _ in range(n + 1)]
    for i in range(n):
        for j in range(m):
            best = max(dp[i][j + 1], dp[i + 1][j])
            if sim[i][j] >= MIN_SIM:
                best = max(best, dp[i][j] + sim[i][j])
            dp[i + 1][j + 1] = best

    out: list[SlideAlignment] = []
    i, j = n, m
    while i > 0 or j > 0:
        if i > 0 and j > 0 and sim[i - 1][j - 1] >= MIN_SIM and dp[i][j] == dp[i - 1][j - 1] + sim[i - 1][j - 1]:
            out.append(SlideAlignment(i - 1, j - 1)); i -= 1; j -= 1
        elif j > 0 and (i == 0 or dp[i][j] == dp[i][j - 1]):
            out.append(SlideAlignment(None, j - 1)); j -= 1
        else:
            out.append(SlideAlignment(i - 1, None)); i -= 1
    out.reverse()

    # 削除+追加のうち、ほぼ同一の組は「移動」として新側の位置にまとめる
    for d in [a for a in out if a.new_index is None]:
        cands = [a for a in out if a.old_index is None]
        best = max(cands, key=lambda a: sim[d.old_index][a.new_index], default=None)
        if best and sim[d.old_index][best.new_index] >= MOVE_SIM:
            best.old_index, best.moved = d.old_index, True
            out.remove(d)
    for a in out:
        a.old_hidden = a.old_index is not None and is_hidden(old_slides[a.old_index])
        a.new_hidden = a.new_index is not None and is_hidden(new_slides[a.new_index])
        if a.old_index is not None:
            a.old_masks = auto_field_rects(old_slides[a.old_index], old_prs.slide_width, old_prs.slide_height)
        if a.new_index is not None:
            a.new_masks = auto_field_rects(new_slides[a.new_index], new_prs.slide_width, new_prs.slide_height)
    return out
