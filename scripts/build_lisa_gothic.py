"""Рисунок кириллицы для системных подписей Лизы. Для пересборки нужен только fontTools."""
from pathlib import Path

from fontTools.fontBuilder import FontBuilder
from fontTools.pens.ttGlyphPen import TTGlyphPen

# Сетка пера. Высота строчной буквы 24, срез большого пера 6, малого 2.
STEM = "0,3 4,0 8,3 8,19 10,21 6,24 2,21 2,5"
LEFT = "0,3 4,0 8,3 8,24 2,24 2,5"
FOOT = "0,0 6,0 6,19 8,21 4,24 0,21"
BAR = "0,0 5,2 12,0 12,4 6,6 0,4"
BOWL = "0,6 9,0 18,3 18,18 9,24 0,21 / !6,4 6,18 12,21 12,6"
DOT = "0,3 3,0 6,3 3,6"
TAIL = "0,0 6,0 6,4 2,10 0,10"
CURL = "0,0 6,0 6,4 1,10 -5,13 -8,10 -4,7 -1,9 0,7"


def move(shape, x=0, y=0, w=1, h=1):
    result = []
    for part in shape.split(" / "):
        pts = [tuple(map(int, p.split(","))) for p in part.lstrip("!").split()]
        hole = "!" if part.startswith("!") else ""
        result.append(hole + " ".join(f"{round(x + a*w)},{round(y + b*h)}" for a, b in pts))
    return " / ".join(result)


def draw(*shapes):
    return " / ".join(shapes)


def flip(shape, width=18):
    return move(shape, width, 0, -1)


def alphabet():
    g = {}
    g["о"] = BOWL
    g["а"] = draw("0,4 5,0 11,2 17,0 17,5 10,7 4,4 2,6",
                  "0,14 12,8 13,10 6,15 6,19 10,21 14,17 14,20 7,24 0,21", move(FOOT, 12, 3, 1, .88))
    g["б"] = draw(move(BOWL, 0, 6, 1, .75), "0,13 0,3 9,-3 16,-5 19,-7 18,-1 6,2 6,11")
    g["в"] = draw(LEFT, "6,3 13,0 18,3 18,8 12,11 19,13 19,19 10,24 5,23 5,19 13,21 13,15 6,12 6,10 12,8 12,5 6,4")
    g["г"] = draw(STEM, "6,3 14,0 18,1 16,7 12,5 6,6")
    g["д"] = draw("0,19 4,19 7,4 5,2 11,0 19,1 19,20 13,21 13,5 10,4 7,20 20,19 20,23 0,23",
                  move(TAIL, 0, 20, .8, .8), move(TAIL, 16, 20, .8, .8))
    g["е"] = "0,6 10,0 18,7 6,15 6,18 12,20 17,17 18,19 10,24 0,21 / !6,4 6,12 12,9"
    g["ё"] = draw(g["е"], move(DOT, 2, -7), move(DOT, 11, -7))
    arm = "5,13 12,8 14,2 18,0 21,3 14,11 20,19 22,21 18,24 15,23 10,14 6,15"
    g["к"] = draw(STEM, arm)
    g["ж"] = draw(move(STEM, 10), move(arm, 9), flip(move(arm, 9), 30))
    g["з"] = "0,4 7,0 16,3 16,8 10,11 17,14 17,19 8,24 0,22 2,17 9,21 11,20 11,15 4,12 4,10 10,8 10,5 5,4 1,6"
    g["и"] = draw(STEM, move(STEM, 11), "5,20 15,10 15,6 5,16")
    g["й"] = draw(g["и"], "4,-6 11,-4 16,-7 18,-5 11,-1 3,-3")
    g["л"] = draw("0,20 3,17 5,3 13,0 17,3 17,6 8,4 6,19 3,24 -2,22", move(FOOT, 12, 2, 1, .92))
    g["м"] = draw(STEM, move(STEM, 17), "4,2 8,3 14,15 19,3 22,2 13,24 11,24 4,9")
    g["н"] = draw(STEM, move(STEM, 12), move(BAR, 5, 9))
    g["п"] = draw(STEM, move(FOOT, 13, 3, 1, .88), "5,4 13,0 19,3 14,6 11,4 6,7")
    g["р"] = draw(move(LEFT, 0, 0, 1, 1.35), "5,4 13,0 20,3 20,18 12,24 6,22 6,18 14,21 14,6 10,4 5,7")
    g["с"] = "0,6 9,0 17,3 14,8 6,4 6,18 12,21 16,18 17,20 10,24 0,21"
    g["т"] = draw("0,7 2,0 7,1 14,1 19,0 20,6 14,5 5,4", move(FOOT, 7, 3, 1, .88))
    g["у"] = draw(STEM, move(LEFT, 11, 0, 1, .87), move(CURL, 13, 19), "6,20 14,15 14,18 7,23")
    g["ф"] = draw(move(BOWL, 0, 2, .88, .85), move(BOWL, 11, 2, .88, .85), move(STEM, 8, -6, 1, 1.55))
    g["х"] = draw("0,3 5,0 8,2 18,20 20,21 15,24 12,22 2,5", "0,21 17,0 20,3 16,6 3,24")
    g["ч"] = draw(move(LEFT, 0, 0, 1, .55), "2,13 9,16 17,12 17,9 11,12 7,10", move(STEM, 12))
    g["ш"] = draw(STEM, move(STEM, 10), move(STEM, 20), "5,19 25,19 25,22 6,22")
    g["ц"] = draw(STEM, move(STEM, 11), "5,19 19,19 19,22 5,22", move(TAIL, 15, 20))
    g["щ"] = draw(g["ш"], move(TAIL, 24, 20))
    g["ь"] = draw(LEFT, "6,11 14,8 20,11 20,18 11,24 4,23 4,19 14,21 14,14 11,12 6,14")
    g["ы"] = draw(g["ь"], move(STEM, 21))
    g["ъ"] = draw(move(g["ь"], 4), "0,1 8,1 8,5 0,6")
    g["э"] = draw(flip(g["с"]), move(BAR, 2, 10))
    g["ю"] = draw(STEM, move(BOWL, 12), move(BAR, 5, 9))
    g["я"] = draw(move(STEM, 12), "16,4 9,0 1,4 1,11 7,14 0,21 4,24 11,14 16,14 16,11 7,9 7,4 13,6")
    # У прописных удлинён верхний срез. Вынесенные штрихи не должны касаться строки выше.
    for char, contour in tuple(g.items()):
        g[char.upper()] = move(contour, 0, -8, 1.14, 1.33)
    g["А"] = draw("0,21 10,-7 15,-9 23,19 26,21 20,24 17,22 10,-1 5,20 7,22 2,24", move(BAR, 5, 8))
    g["П"] = draw(move(STEM, 0, -7, 1, 1.3), move(STEM, 15, -7, 1, 1.3),
                  "0,-5 7,-9 18,-7 24,-9 22,-3 14,-2 6,-5 0,-1")
    g["У"] = draw("0,-5 5,-9 10,-5 14,6 21,-8 24,-6 11,20 5,24 0,21 4,16 8,18 11,13 3,-3")
    return g


def build():
    glyphs = alphabet()
    glyphs.update({" ": "", ".": move(DOT, 0, 18), ",": move(TAIL, 0, 18),
                   ":": draw(move(DOT, 0, 4), move(DOT, 0, 17)),
                   "?": draw("0,-4 9,-9 18,-5 18,2 10,10 10,14 7,14 7,8 12,2 12,-2 6,-5 2,0",
                             move(DOT, 6, 18))})
    angle = "0,12 6,4 8,5 5,12 8,19 6,20"
    ring = move(BOWL, 0, -6, .55, .5)
    slash = "0,23 18,-5 20,-4 2,24"
    glyphs.update({
        "«": draw(angle, move(angle, 7)), "»": flip(draw(angle, move(angle, 7)), 15),
        "°": ring, "%": draw(ring, slash, move(ring, 11, 18)),
        "0": move(BOWL, 0, -4, 1, 1.16),
        "1": "0,1 8,-5 10,-4 10,19 14,21 12,24 6,22 1,24 0,22 4,19 4,1 1,3",
        "2": "0,1 8,-5 17,-2 17,5 5,18 17,17 17,24 10,22 0,24 0,20 11,6 11,1 6,-1 1,4",
        "3": move(glyphs["з"], 0, -4, 1, 1.16),
        "4": draw("0,12 9,-5 13,-5 4,11 19,11 19,15 0,15", move(FOOT, 10, 4, 1, .83)),
        "5": "2,-4 13,-3 17,-5 16,1 5,1 4,7 10,5 17,8 17,18 9,24 0,22 3,17 10,21 11,20 11,11 6,9 1,11",
        "6": glyphs["б"],
        "7": "0,2 2,-5 11,-3 18,-5 18,-1 9,24 4,22 14,1 7,2 4,0",
        "8": draw(move(BOWL, 0, -5, 1, .65), move(BOWL, 0, 8, 1, .67)),
        "9": move(glyphs["б"], 18, 18, -1, -1),
    })
    order = [".notdef", *("uni%04X" % ord(c) for c in glyphs)]
    outlines = {}
    metrics = {}
    for name, shape in zip(order, ["", *glyphs.values()]):
        pen = TTGlyphPen(None)
        xs = []
        for part in shape.split(" / ") if shape else ():
            pts = [tuple(map(int, p.split(","))) for p in part.lstrip("!").split()]
            # Направление обхода определяет просвет внутри буквы.
            if sum(x*a-y*b for (x, y), (b, a) in zip(pts, pts[1:] + pts[:1])) < 0:
                pts.reverse()
            if part.startswith("!"):
                pts.reverse()
            xs.extend(x for x, _ in pts)
            for i, (x, y) in enumerate(pts):
                (pen.lineTo if i else pen.moveTo)((x*20, (24-y)*20))
            pen.closePath()
        outlines[name] = pen.glyph()
        metrics[name] = (20*(max(xs)-min(xs)+3), 30) if xs else (250, 0)
    builder = FontBuilder(1000, isTTF=True)
    builder.setupGlyphOrder(order)
    builder.setupCharacterMap({ord(c): n for c, n in zip(glyphs, order[1:])})
    builder.setupGlyf(outlines)
    builder.setupHorizontalMetrics(metrics)
    builder.setupHorizontalHeader(ascent=800, descent=-200)
    builder.setupNameTable({"familyName": "Lisa Gothic", "styleName": "Regular",
                            "fullName": "Lisa Gothic Regular", "psName": "LisaGothic-Regular"})
    builder.setupOS2(sTypoAscender=800, sTypoDescender=-200, usWinAscent=820, usWinDescent=220)
    builder.setupPost()
    # Одинаковые исходники дают байт в байт один ресурс.
    builder.font.recalcTimestamp = False
    builder.font["head"].created = builder.font["head"].modified = 3849033600
    builder.font.flavor = "woff"
    builder.save(Path(__file__).resolve().parents[1] / "bot/devweb/static/lisa-gothic.woff")


if __name__ == "__main__":
    build()
