"""Build a COLRv0 color font whose glyphs are pixel-art frames.

Each frame is drawn on a W x H art grid; every color is one layer glyph made of merged rectangles.
The font's em is the grid height, so at text_size = H * scale each art pixel is `scale` px.
"""
import sys
from fontTools.fontBuilder import FontBuilder
from fontTools.pens.ttGlyphPen import TTGlyphPen
from fontTools.colorLib.builder import buildCOLR, buildCPAL

U = 32  # font units per art pixel


def rects_glyph(cells, H):
    """cells: iterable of (x, y), y = 0 at the top. Horizontal runs merged, then identical runs merged down."""
    rows = {}
    for x, y in cells:
        rows.setdefault(y, []).append(x)
    runs_by_row = {}
    for y, xs in rows.items():
        xs = sorted(set(xs))
        runs, start, prev = [], xs[0], xs[0]
        for x in xs[1:]:
            if x == prev + 1:
                prev = x
                continue
            runs.append((start, prev))
            start = prev = x
        runs.append((start, prev))
        runs_by_row[y] = runs
    # vertical merge of identical runs
    rects = []
    open_ = {}  # run -> (y_start)
    for y in range(0, H + 1):
        cur = set(runs_by_row.get(y, []))
        for run in list(open_):
            if run not in cur:
                rects.append((run[0], open_[run], run[1], y - 1))
                del open_[run]
        for run in cur:
            if run not in open_:
                open_[run] = y
    pen = TTGlyphPen(None)
    for x0, y0, x1, y1 in rects:
        X0, X1 = x0 * U, (x1 + 1) * U
        Y1, Y0 = (H - y0) * U, (H - y1 - 1) * U
        pen.moveTo((X0, Y0))
        pen.lineTo((X0, Y1))
        pen.lineTo((X1, Y1))
        pen.lineTo((X1, Y0))
        pen.closePath()
    return pen.glyph()


def build(path, family, frames, palette, W, H, first=0xE000):
    """frames: list of dict {palette_index: set of (x, y)}; codepoints first, first+1, ..."""
    UPM = H * U
    names = ['.notdef', 'space']
    glyphs = {'.notdef': TTGlyphPen(None).glyph(), 'space': TTGlyphPen(None).glyph()}
    cmap = {0x20: 'space'}
    layers = {}
    for i, fr in enumerate(frames):
        base = f'f{i}'
        names.append(base)
        cmap[first + i] = base
        lay = []
        for ci, cells in sorted(fr.items()):
            if not cells:
                continue
            ln = f'f{i}c{ci}'
            glyphs[ln] = rects_glyph(cells, H)
            names.append(ln)
            lay.append((ln, ci))
        # base glyph: union of all layers (used where color is not supported)
        allc = set().union(*[c for c in fr.values()]) if fr else set()
        glyphs[base] = rects_glyph(allc, H) if allc else TTGlyphPen(None).glyph()
        layers[base] = lay
    fb = FontBuilder(UPM, isTTF=True)
    fb.setupGlyphOrder(names)
    fb.setupCharacterMap(cmap)
    fb.setupGlyf(glyphs)
    adv = W * U
    glyf = fb.font['glyf']
    for n in names:
        glyf[n].recalcBounds(glyf)
    # lsb = xMin, or Windows shifts each colour layer by its own xMin and the layers stop lining up
    fb.setupHorizontalMetrics({n: (adv, getattr(glyf[n], 'xMin', 0) if glyf[n].numberOfContours else 0) for n in names})
    fb.setupHorizontalHeader(ascent=UPM, descent=0)
    fb.setupNameTable({'familyName': family, 'styleName': 'Regular', 'uniqueFontIdentifier': family + '-Regular', 'fullName': family + ' Regular', 'psName': family.replace(' ', '') + '-Regular', 'version': 'Version 1.000'})
    fb.setupOS2(sTypoAscender=UPM, sTypoDescender=0, sTypoLineGap=0, usWinAscent=UPM, usWinDescent=0,
                fsType=0)
    fb.setupPost()
    fb.font['COLR'] = buildCOLR(layers)
    fb.font['CPAL'] = buildCPAL([[tuple(c / 255 for c in col[:3]) + ((col[3] / 255) if len(col) > 3 else 1.0,) for col in palette]])
    fb.save(path)


LAYER_FIRST = 0xF0000  # Supplementary Private Use Area-A: where mac_layers maps each colour layer


def empty_glyph(unit=32):
    """A glyph that draws nothing in the sprite's box but still has an outline: one unit square far below it."""
    pen = TTGlyphPen(None)
    y = -128 * unit
    pen.moveTo((0, y)); pen.lineTo((0, y + unit)); pen.lineTo((unit, y + unit)); pen.lineTo((unit, y)); pen.closePath()
    return pen.glyph()


def rect_cells(glyph, glyf, H):
    """The art pixels (x, y), y = 0 at the top, of a glyph made by rects_glyph: each contour one rectangle."""
    if not glyph.numberOfContours:
        return []
    coords, ends, _ = glyph.getCoordinates(glyf)
    cells, start = [], 0
    for end in ends:
        xs = [x for x, _ in coords[start:end + 1]]
        ys = [y for _, y in coords[start:end + 1]]
        start = end + 1
        for y in range(H - max(ys) // U, H - min(ys) // U):
            cells.extend((x, y) for x in range(min(xs) // U, max(xs) // U))
    return cells


def over(dst, src):
    """src over dst, straight alpha, RGBA 0-255."""
    sa, da = src[3] / 255, dst[3] / 255
    oa = sa + da * (1 - sa)
    if oa <= 0:
        return (0, 0, 0, 0)
    return tuple(round((src[i] * sa + dst[i] * da * (1 - sa)) / oa) for i in range(3)) + (round(oa * 255),)


def reduce_palette(counts, k):
    """At most k colours for a font's pixels ({rgba: count}): the opaque ones by median cut and up to a quarter of
    the slots for translucent ones (shadows, glows) by octree. Each distinct colour counts once (repeated by the
    square root of its count), so a small bright detail (a flame, a 'z') keeps its colour."""
    from PIL import Image
    opaque = [c[:3] for c, n in counts.items() if c[3] == 255 for _ in range(max(1, int(n ** 0.5)))]
    semi = [c for c, n in counts.items() if c[3] < 255 for _ in range(max(1, int(n ** 0.5)))]
    n_semi = min(len(set(semi)), max(1, k // 4)) if semi else 0
    out = []
    if opaque:
        strip = Image.new('RGB', (len(opaque), 1))
        strip.putdata(opaque)
        n = min(k - n_semi, len(set(opaque)))
        qp = strip.quantize(colors=n, method=Image.Quantize.MEDIANCUT).getpalette()
        out += [tuple(qp[i * 3:i * 3 + 3]) + (255,) for i in range(n)]
    if semi:
        strip = Image.new('RGBA', (len(semi), 1))
        strip.putdata(semi)
        q = strip.quantize(colors=n_semi, method=Image.Quantize.FASTOCTREE)
        qp = q.getpalette(rawmode='RGBA')
        out += [tuple(qp[i * 4:i * 4 + 4]) for i in sorted(set(q.getdata()))]
    return out


def mac_layers(path, json_path=None, colors=16):
    """Make a finished COLRv0 font usable where colour fonts draw in one colour (Herdr on macOS and Linux).

    - maps 'm' (to the empty space glyph): GPUI on macOS skips a font family that has no 'm', so without it the
      family is never used and every sprite shows as a missing-glyph box;
    - draws every base glyph as its colour layers show it, cuts the font's colours down to `colors` (20 for a
      monster font of more than 200; 48 for the effects and specials, a few layers a glyph), and gives each colour of each base glyph a code
      point of its own (from LAYER_FIRST), so a mod can draw a sprite as a stack of one-colour texts. Every layer
      is one more text to draw and animate: a character's frames use some 40 of its ~170 colours, and drawing them
      all kept Herdr busy (80% of a core on Linux); 16 look the same and cost a third;
    - after each base glyph's layers, an empty glyph with the base's advance. It has one 1-pixel square far below
      the baseline (cut off by the sprite's box): on Linux, GPUI treats a glyph with no outline as missing and
      draws that code point from another font instead (a Nerd Font has icons there);
    - writes <font>.layers.json: {"palette": ["#rrggbbaa", ...], "g": {"<base code point>": [first, c0, c1, ...]}}:
      layer k of that base (palette index ck) is at first + k, and its empty glyph at first + len(cs).
    Windows keeps drawing the base glyphs in colour; nothing it uses changes."""
    import json
    from collections import Counter
    from fontTools.ttLib import TTFont
    from fontTools.ttLib.tables._c_m_a_p import CmapSubtable
    font = TTFont(path)
    glyf, hmtx = font['glyf'], font['hmtx']
    H = font['head'].unitsPerEm // U
    best = font.getBestCmap()
    cmap = {cp: g for cp, g in best.items() if cp < LAYER_FIRST}
    cmap[ord('m')] = 'space'
    layers = font['COLR'].ColorLayers
    cpal = font['CPAL'].palettes[0]
    rgba = [(c.red, c.green, c.blue, c.alpha) for c in cpal]
    # every base glyph as its layers paint it: {(x, y): rgba}
    pictures = {}
    for base_cp, base in sorted(cmap.items()):
        if base_cp == ord('m') or not layers.get(base):
            continue
        px = {}
        for l in layers[base]:
            for cell in rect_cells(glyf[l.name], glyf, H):
                px[cell] = over(px.get(cell, (0, 0, 0, 0)), rgba[l.colorID])
        pictures[base_cp] = (base, px)
    counts = Counter(c for _, px in pictures.values() for c in px.values() if c[3])
    # Effects and specials draw a few layers a glyph, so they keep more of their many colours; a character or
    # monster draws many, so it keeps `colors` (20 for a monster font of more than 200).
    per_glyph = sum(len(layers[b]) for b, _ in pictures.values()) / max(1, len(pictures))
    palette = reduce_palette(counts, 48 if per_glyph < 10 else 20 if len(rgba) > 200 else colors)
    nearest = {}

    def pick(c):
        if c not in nearest:
            pool = [i for i, p in enumerate(palette) if (p[3] == 255) == (c[3] == 255)] or range(len(palette))
            nearest[c] = min(pool, key=lambda i: sum((a - b) ** 2 for a, b in zip(c, palette[i])))
        return nearest[c]

    entries, cp = {}, LAYER_FIRST
    for base_cp, (base, px) in pictures.items():
        by = {}
        for cell, c in px.items():
            if c[3]:
                by.setdefault(pick(c), []).append(cell)
        used = sorted(by)
        entries[str(base_cp)] = [cp] + used
        adv = hmtx[base][0]
        for k in used:
            name = f'{base}.q{k}'
            glyf[name] = rects_glyph(by[k], H)
            glyf[name].recalcBounds(glyf)
            hmtx[name] = (adv, glyf[name].xMin)  # lsb = xMin, or the layer is drawn shifted
            cmap[cp] = name
            cp += 1
        empty = f'{base}.empty'
        glyf[empty] = empty_glyph()  # also appends it to the glyph order the first time
        hmtx[empty] = (adv, 0)
        cmap[cp] = empty
        cp += 1
    order = list(glyf.glyphOrder)
    font.setGlyphOrder(order)
    font['maxp'].numGlyphs = len(order)
    if 'post' in font and font['post'].formatType == 2.0:
        font['post'].extraNames = []
        font['post'].mapping = {}
    bmp = {c: g for c, g in cmap.items() if c <= 0xFFFF}
    tables = []
    for pid, eid, fmt, m in ((0, 3, 4, bmp), (3, 1, 4, bmp), (0, 4, 12, cmap), (3, 10, 12, cmap)):
        t = CmapSubtable.newSubtable(fmt)
        t.platformID, t.platEncID, t.language, t.cmap = pid, eid, 0, dict(m)
        tables.append(t)
    font['cmap'].tables = tables
    font.save(path)
    data = {'palette': ['#%02x%02x%02x%02x' % c for c in palette], 'g': entries}
    jp = json_path or (path[:-4] if path.endswith('.new') else path) + '.layers.json'
    with open(jp, 'w', encoding='utf-8', newline='\n') as f:
        json.dump(data, f, separators=(',', ':'))
    return jp


if __name__ == '__main__' and len(sys.argv) > 2 and sys.argv[1] == '--mac-layers':
    # python colrfont.py --mac-layers <font.ttf> ...: add the layer code points to fonts already built
    for p in sys.argv[2:]:
        print(mac_layers(p))
    sys.exit(0)

if __name__ == '__main__':
    pal = [(255, 0, 0), (0, 200, 0), (40, 80, 255), (255, 220, 0), (20, 20, 20)]
    frames = []
    for k in range(4):
        fr = {4: {(x, y) for x in range(4, 28) for y in range(4, 28) if x in (4, 27) or y in (4, 27)},
              k: {(x, y) for x in range(5 + k * 2, 27) for y in range(5, 27)}}
        frames.append(fr)
    build(sys.argv[1], 'PixelTestColor', frames, pal, 32, 32)

