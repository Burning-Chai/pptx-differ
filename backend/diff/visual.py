"""LibreOffice + Pillow によるビジュアル差分の抽出."""

from __future__ import annotations

import base64
import os
import subprocess
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter

SOFFICE_TIMEOUT = int(os.getenv("SOFFICE_TIMEOUT", "240"))  # 1ファイルあたり. 大きな資料の変換に余裕を持たせる
SLIDE_DPI = int(os.getenv("SLIDE_DPI", "100"))
WEBP_QUALITY = 80
DIFF_THRESHOLD = 15


@dataclass
class SlideVisual:
    slide_number: int  # 1-based
    old_image_b64: str | None  # Base64 WebP
    new_image_b64: str | None  # Base64 WebP
    has_diff: bool
    # 差分領域 (left, top, width, height) を新画像に対する % で. 描画はブラウザ側で行う
    boxes: list[tuple[float, float, float, float]] = field(default_factory=list)


@dataclass
class VisualDiff:
    slides: list[SlideVisual] = field(default_factory=list)


# ---------- 変換ヘルパー ----------


def _pptx_to_images(pptx_path: Path, output_dir: Path, prefix: str) -> list[Path]:
    """pptx → PDF → PNG 画像リストを返す."""
    pdf_path = output_dir / f"{prefix}.pdf"

    # LibreOffice headless で PDF 変換
    subprocess.run(
        [
            "libreoffice",
            "--headless",
            # 非表示スライドも出力する. 省くと python-pptx のスライド番号と画像の番号がずれる
            "--convert-to", 'pdf:impress_pdf_Export:{"ExportHiddenSlides":{"type":"boolean","value":"true"}}',
            "--outdir", str(output_dir),
            str(pptx_path),
        ],
        timeout=SOFFICE_TIMEOUT,
        check=True,
        capture_output=True,
    )

    # libreoffice は入力ファイル名ベースで出力するのでリネーム
    generated_pdf = output_dir / (pptx_path.stem + ".pdf")
    if generated_pdf != pdf_path:
        generated_pdf.rename(pdf_path)

    # pdftoppm で PNG 変換
    png_prefix = str(output_dir / prefix)
    subprocess.run(
        [
            "pdftoppm",
            "-png",
            "-r", str(SLIDE_DPI),
            str(pdf_path),
            png_prefix,
        ],
        timeout=SOFFICE_TIMEOUT,
        check=True,
        capture_output=True,
    )

    # pdftoppm は prefix-01.png, prefix-02.png, ... を生成
    images = sorted(output_dir.glob(f"{prefix}-*.png"))
    return images


def _image_to_b64(img: Image.Image) -> str:
    """レポートの転送量を抑えるため WebP で埋め込む."""
    buf = BytesIO()
    img.save(buf, format="WEBP", quality=WEBP_QUALITY, method=6)
    return base64.b64encode(buf.getvalue()).decode("ascii")


# ---------- 差分検出 ----------

CELL = 8  # 差分マスクを粗いグリッドに落とすセルサイズ (px)
GAP = 2   # このセル数以内に近接する変更は1つの枠にまとめる


def _pixel_boxes(old_img: Image.Image, new_img: Image.Image) -> list[tuple[int, int, int, int]]:
    """変化ピクセルを近接ごとにまとめた Bounding Box のリストを返す."""
    diff = ImageChops.difference(old_img, new_img)
    r, g, b = diff.split()
    mask = ImageChops.lighter(ImageChops.lighter(r, g), b).point(lambda v: 255 if v >= DIFF_THRESHOLD else 0)
    if not mask.getbbox():
        return []

    # dilate → グリッド化 → 連結成分ごとに矩形
    mask = mask.filter(ImageFilter.MaxFilter(size=5))
    gw, gh = -(-mask.width // CELL), -(-mask.height // CELL)
    grid = mask.resize((gw, gh), Image.Resampling.BOX).load()
    todo = {(x, y) for y in range(gh) for x in range(gw) if grid[x, y]}
    boxes = []
    while todo:
        stack = [todo.pop()]
        x0 = x1 = stack[0][0]; y0 = y1 = stack[0][1]
        while stack:
            cx, cy = stack.pop()
            x0, x1, y0, y1 = min(x0, cx), max(x1, cx), min(y0, cy), max(y1, cy)
            for dx in range(-GAP, GAP + 1):
                for dy in range(-GAP, GAP + 1):
                    if (nb := (cx + dx, cy + dy)) in todo:
                        todo.remove(nb); stack.append(nb)
        boxes.append((x0 * CELL, y0 * CELL, min((x1 + 1) * CELL, mask.width) - 1, min((y1 + 1) * CELL, mask.height) - 1))
    return sorted(boxes, key=lambda b: (b[1], b[0]))


def _rows(img: Image.Image) -> list[bytes]:
    w = img.width * 3
    data = img.tobytes()
    return [data[i * w:(i + 1) * w] for i in range(img.height)]


def _diff_boxes(old_img: Image.Image, new_img: Image.Image) -> list[tuple[int, int, int, int]]:
    """ピクセル差分の各枠内で画素の行をアライメントし、上下にずれただけの行を除外する.

    段落の挿入などで下の内容がずれても、実際に増減・変化した行だけが枠に残る.
    """
    blank = lambda r: r == r[:3] * (len(r) // 3)  # 単色の行
    out = []
    for x0, y0, x1, y1 in _pixel_boxes(old_img, new_img):
        # 枠の横幅で画像の高さ全体を比べる（ずれた内容が別の枠に分かれていても追える）
        band = (x0, 0, x1 + 1, new_img.height)
        ra, rb = _rows(old_img.crop(band)), _rows(new_img.crop(band))
        spans = []
        for tag, i1, i2, j1, j2 in SequenceMatcher(None, ra, rb, autojunk=False).get_opcodes():
            if tag == "equal" or all(blank(r) for r in ra[i1:i2] + rb[j1:j2]):
                continue
            # 削除のみ (j1 == j2) は新画像側の該当位置に細い枠. 枠の y 範囲に切り取る
            top, bottom = max(j1, y0), min(max(j2, j1 + 1) - 1, y1)
            if top > bottom:
                continue
            if spans and top - spans[-1][1] <= GAP * CELL:  # 近接する行範囲は結合
                spans[-1][1] = bottom
            else:
                spans.append([top, bottom])
        out += [(x0, t, x1, b) for t, b in spans if not _only_shifted(old_img, new_img, (x0, t, x1, b))]
    return out


SHIFT = 2          # 何 px までのずれを「ずれただけ」とみなすか
SHIFT_BLUR = 1.5   # 小数 px のずれによるアンチエイリアスの違いを、ぼかして吸収する
SHIFT_RATIO = 0.25 # ずらし比べた後の差が、枠内のコントラストのこの割合未満なら変化なし


def _only_shifted(old_img: Image.Image, new_img: Image.Image, box) -> bool:
    """枠の中身が、上下左右に SHIFT px 以内ずれただけかを判定する.

    図形を 0.2pt 動かしただけでも、描画が小数 px ずれて枠全体が変化扱いになるのを防ぐ.
    実測では、ずれだけの場合の差はコントラストの約16%、句点1つの追加でも約43%.
    """
    x0, y0, x1, y1 = box
    w, h = new_img.size
    m = SHIFT + 4  # ぼかしの端の影響を避ける余白
    cx0, cy0 = max(0, x0 - m), max(0, y0 - m)
    region = (cx0, cy0, min(w, x1 + 1 + m), min(h, y1 + 1 + m))
    a, b = (img.convert("L").crop(region).filter(ImageFilter.GaussianBlur(SHIFT_BLUR)) for img in (old_img, new_img))
    # 画像の端ではずらす余地がないので、ずらせる範囲だけ比べる
    ix0, iy0 = max(x0, SHIFT) - cx0, max(y0, SHIFT) - cy0
    ix1, iy1 = min(x1 + 1, w - SHIFT) - cx0, min(y1 + 1, h - SHIFT) - cy0
    if ix0 >= ix1 or iy0 >= iy1:
        return False
    inner = lambda img, dx=0, dy=0: img.crop((ix0 + dx, iy0 + dy, ix1 + dx, iy1 + dy))
    span = lambda img: (lambda lo, hi: hi - lo)(*inner(img).getextrema())
    contrast = max(span(a), span(b), DIFF_THRESHOLD)  # 薄い色の文字でも同じ基準で判定する
    best = min(
        ImageChops.difference(inner(a, dx, dy), inner(b)).getextrema()[1]
        for dx in range(-SHIFT, SHIFT + 1) for dy in range(-SHIFT, SHIFT + 1)
    )
    return best < contrast * SHIFT_RATIO


def _compute_boxes(old_img: Image.Image, new_img: Image.Image, masks=()) -> list[tuple[float, float, float, float]]:
    """差分領域を、新画像に重ねて描くための % 座標 (left, top, width, height) で返す.

    masks（スライドに対する割合の矩形）は、旧・新の両方で白く塗ってから比べる（スライド番号・日付）.
    """
    w, h = max(old_img.width, new_img.width), max(old_img.height, new_img.height)
    old_c = Image.new("RGB", (w, h), (255, 255, 255)); old_c.paste(old_img, (0, 0))
    new_c = Image.new("RGB", (w, h), (255, 255, 255)); new_c.paste(new_img, (0, 0))
    pad = 4
    for img in (old_c, new_c):
        draw = ImageDraw.Draw(img)
        for ml, mt, mw, mh in masks:
            draw.rectangle([ml * w - pad, mt * h - pad, (ml + mw) * w + pad, (mt + mh) * h + pad], fill=(255, 255, 255))
    out = []
    for x0, y0, x1, y1 in _diff_boxes(old_c, new_c):
        x0, y0, x1, y1 = max(0, x0 - pad), max(0, y0 - pad), min(w, x1 + 1 + pad), min(h, y1 + 1 + pad)
        out.append((round(x0 / w * 100, 2), round(y0 / h * 100, 2), round((x1 - x0) / w * 100, 2), round((y1 - y0) / h * 100, 2)))
    return out


# ---------- メインAPI ----------


def extract_visual_diff(
    old_path: Path, new_path: Path, work_dir: Path,
    alignments: list | None = None,
) -> VisualDiff:
    """2 つの pptx をビジュアル比較し結果を返す."""
    from diff.matching import align_slides

    old_images = _pptx_to_images(old_path, work_dir, "old")
    new_images = _pptx_to_images(new_path, work_dir, "new")
    if alignments is None:
        alignments = align_slides(old_path, new_path)

    load = lambda paths, i: Image.open(paths[i]).convert("RGB") if i is not None and i < len(paths) else None
    result = VisualDiff()
    for pos, a in enumerate(alignments, start=1):
        old_img, new_img = load(old_images, a.old_index), load(new_images, a.new_index)
        boxes = _compute_boxes(old_img, new_img, a.old_masks + a.new_masks) if old_img and new_img else []
        result.slides.append(SlideVisual(
            slide_number=pos,
            old_image_b64=_image_to_b64(old_img) if old_img else None,
            new_image_b64=_image_to_b64(new_img) if new_img else None,
            has_diff=bool(boxes) or old_img is None or new_img is None,  # 追加/削除は常に差分あり
            boxes=boxes,
        ))
    return result
