"""Local-only social images. Render the same pixels for preview, clipboard and export."""
from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from functools import lru_cache

import segno
from PySide6.QtCore import QRect, Qt, QUrl
from PySide6.QtGui import QColor, QFont, QFontMetrics, QImage, QLinearGradient, QPainter, QPen

from . import __version__
from .formatting import compact_tokens
from .usage import PROVIDER_LABELS

DOWNLOAD = "https://github.com/cervinho/PokeTokenBar-Windows/releases/latest"
REGIONS = (("Kanto", 1, 151), ("Johto", 152, 251), ("Hoenn", 252, 386),
           ("Sinnoh", 387, 493), ("Unova", 494, 649))
MINT = "#6ef2cc"
WHITE = "#f4f8ff"
MUTED = "#b2c5e0"
GOLD = "#ffda79"
PANEL = "#1c3050"

_WORDS = {
    "share": ("Share via…", "Compartir con…", "Compartir con…"),
    "image": ("Copy image", "Copiar imagen", "Copiar imaxe"),
    "text": ("Copy message", "Copiar mensaje", "Copiar mensaxe"),
    "save": ("Save PNG", "Guardar PNG", "Gardar PNG"),
    "saved": ("Saved", "Guardado", "Gardado"),
    "copied": ("Copied", "Copiado", "Copiado"),
    "failed": ("Could not save PNG", "No se pudo guardar el PNG", "Non se puido gardar o PNG"),
    "fallback": ("Share unavailable. Copy the image or message.", "Usa Copiar imagen o Copiar mensaje.", "Usa Copiar imaxe ou Copiar mensaxe."),
    "caption": ("Include download message", "Incluir mensaje de descarga", "Incluír mensaxe de descarga"),
    "download": ("Download or update", "Descargar o actualizar", "Descargar ou actualizar"),
    "trainer": ("Trainer card", "Carné de entrenador", "Carné de adestrador"),
    "poster": ("Full poster", "Póster completo", "Póster completo"),
    "catch": ("Catch card", "Carta de captura", "Carta de captura"),
    "alias": ("Trainer name", "Nombre de entrenador", "Nome de adestrador"),
    "providers": ("Providers", "Proveedores", "Provedores"),
    "cost": ("Estimated cost", "Coste estimado", "Custo estimado"),
    "today": ("Today", "Hoy", "Hoxe"),
    "week": ("This week", "Esta semana", "Esta semana"),
    "month": ("This month", "Este mes", "Este mes"),
    "dex": ("Species", "Especies", "Especies"),
    "legend": ("Legendary", "Legendarios", "Lendarios"),
    "caught": ("Caught", "Capturado", "Capturado"),
    "recent": ("Recent catches", "Últimas capturas", "Últimas capturas"),
    "peak": ("Peak", "Máximo", "Máximo"),
    "catches": ("Catches", "Capturas", "Capturas"),
    "vs": ("vs. previous period", "vs. periodo anterior", "vs. período anterior"),
    "day": ("Daily recap", "Resumen diario", "Resumo diario"),
    "weekly": ("Weekly recap", "Resumen semanal", "Resumo semanal"),
    "monthly": ("Monthly recap", "Resumen mensual", "Resumo mensual"),
    "empty": ("No catches yet", "Sin capturas", "Sen capturas"),
    "partial": ("Partial data", "Datos parciales", "Datos parciais"),
    "zoom": ("Click to zoom", "Pulsa para ampliar", "Preme para ampliar"),
}


def words(language):
    column = {"es": 1, "gl": 2}.get(language, 0)
    return {key: values[column] for key, values in _WORDS.items()}


def previous_total(path, start, end, period):
    """Compare equal elapsed calendar days. Never turn missing days into zeros."""
    if not path or not path.is_file():
        return None
    if period == "month":
        before = (start - timedelta(days=1)).replace(day=1)
    else:
        before = start - timedelta(days=7 if period == "week" else 1)
    last = before + (end - start)
    if last >= start:
        return None
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=.1)) as db:
            count, total = db.execute(
                "SELECT COUNT(DISTINCT day), SUM(tokens) FROM daily_usage WHERE day BETWEEN ? AND ?",
                (before.isoformat(), last.isoformat()),
            ).fetchone()
            return total if count == (end - start).days + 1 else None
    except sqlite3.Error:
        return None


def recap(snapshot, period, archive, catches):
    end = (snapshot.scanned_at or datetime.now()).astimezone().date()
    start = {"today": end, "week": end - timedelta(days=end.weekday()), "month": end.replace(day=1)}[period]
    daily = [0] * ((end - start).days + 1)
    providers = []
    cost = 0
    for key, usage in snapshot.providers.items():
        count = getattr(usage, period + "_tokens")
        if count:
            providers.append((PROVIDER_LABELS.get(key, key.title()), count))
        cost += getattr(usage, period + "_cost")
        series = [count] if period == "today" else getattr(usage, period + "_daily")
        for i, value in enumerate(series[:len(daily)]):
            daily[i] += value
    total = sum(v for _, v in providers)
    previous = previous_total(archive, start, end, period)
    selected = []
    for row in catches:
        try:
            day = datetime.fromisoformat(row["caughtAt"].replace("Z", "+00:00")).astimezone().date()
        except (ValueError, TypeError, OverflowError):
            continue
        if start <= day <= end:
            selected.append(row)
    return dict(total=total, daily=daily if sum(daily) == total else [], cost=cost,
                providers=sorted(providers, key=lambda pair: -pair[1]), catches=selected,
                change=100 * (total / previous - 1) if previous else None,
                start=start, end=end)


@lru_cache(maxsize=1)
def download_qr():
    code = segno.make_qr(DOWNLOAD, error="m")
    size = code.symbol_size(scale=4)[0]
    image = QImage(size, size, QImage.Format_RGB32)
    image.fill(Qt.white)
    painter = QPainter(image)
    for y, row in enumerate(code.matrix):
        for x, bit in enumerate(row):
            if bit:
                painter.fillRect((x + 4) * 4, (y + 4) * 4, 4, 4, QColor("#08172b"))
    painter.end()
    return image


class Canvas:
    def __init__(self, height, labels, accent=MINT):
        self.t = labels
        self.accent = accent
        self.image = QImage(1080, height, QImage.Format_RGB32)
        self.p = QPainter(self.image)
        self.p.setRenderHint(QPainter.Antialiasing)
        gradient = QLinearGradient(0, 0, 920, 1200)
        gradient.setColorAt(0, QColor("#213961"))
        gradient.setColorAt(1, QColor("#091628"))
        self.p.fillRect(self.image.rect(), gradient)
        self.p.setPen(QPen(QColor(accent), 12))
        self.p.drawLine(0, 0, 1080, 0)

    def label(self, x, y, width, value, size=32, color=WHITE, align="left", bold=True):
        font = QFont("Segoe UI")
        font.setBold(bold)
        font.setPixelSize(size)
        while size > 16 and QFontMetrics(font).horizontalAdvance(str(value)) > width:
            size -= 2
            font.setPixelSize(size)
        self.p.setFont(font)
        self.p.setPen(QColor(color))
        flags = {"left": Qt.AlignLeft, "center": Qt.AlignHCenter, "right": Qt.AlignRight}
        self.p.drawText(QRect(x, y, width, size + 22), flags[align] | Qt.AlignVCenter,
                        QFontMetrics(font).elidedText(str(value), Qt.ElideRight, width))

    def box(self, x, y, w, h, color=PANEL, radius=22):
        self.p.setPen(Qt.NoPen)
        self.p.setBrush(QColor(color))
        self.p.drawRoundedRect(x, y, w, h, radius, radius)

    def sprite(self, row, x, y, size):
        path = QUrl(row.get("sprite", "")).toLocalFile()
        img = QImage(path) if path else QImage()
        if img.isNull():
            self.label(x, y + size // 2 - 30, size, row.get("number", "—"), 34, MUTED, "center")
        else:
            self.p.drawImage(QRect(x, y, size, size), img)

    def hero(self, row, x, y, size):
        for margin, alpha in [(0, "15"), (18, "25"), (46, "35")]:
            self.box(x+margin, y+margin, size-margin*2, size-margin*2,
                     "#" + alpha + self.accent[1:], size)
        self.sprite(row, x-24, y-24, size+48)

    def header(self, title, alias):
        self.label(56, 35, 560, title.upper(), 32, self.accent)
        self.label(630, 35, 394, alias, 30, WHITE, "right")

    def footer(self):
        # A tall poster is downscaled much further than the other formats in chat.
        large = self.image.height() > 3000
        y = self.image.height() - (416 if large else 224)
        if large:
            self.box(0, y, 1080, 416, "#081427", 0)
            self.p.translate(0, 96)
        self.box(0, y, 1080, 224, "#081427", 0)
        self.box(54, y+76, 72, 72, WHITE, 36)
        self.p.setBrush(QColor("#ff646c"))
        self.p.drawPie(54, y+76, 72, 72, 0, 180*16)
        self.box(54, y+108, 72, 8, "#081427", 0)
        self.box(75, y+97, 30, 30, "#081427", 15)
        self.box(82, y+104, 16, 16, WHITE, 8)
        self.label(150, y+48, 655, "PokeTokenBar   /   Windows   v" + __version__, 32)
        self.label(150, y+106, 655, self.t["download"] + "   →", 29, self.accent)
        qr = download_qr()
        if large:
            qr = qr.scaledToWidth(qr.width()*2, Qt.FastTransformation)
            self.p.translate(0, -96)
            self.p.drawImage(1024-qr.width(), y+(416-qr.height())//2, qr)
            return
        self.p.drawImage(1024-qr.width(), y+(224-qr.height())//2, qr)

    def trainer(self, rows, catches, hero, alias):
        self.header(self.t["trainer"], alias)
        self.hero(hero, 663, 120, 330)
        self.label(56, 120, 590, hero.get("name", "Pokédex"), 76)
        self.label(56, 226, 570, hero.get("number", "") + ("   ★ Shiny" if hero.get("showShiny", hero.get("shiny")) else ""), 36, GOLD)
        for i, (title, value) in enumerate([(self.t["dex"], len(rows)), ("Shiny", sum(r["hasShiny"] for r in rows)),
                                           (self.t["legend"], sum(r["rarity"] == "legendary" for r in rows))]):
            x = 56 + 194*i
            self.label(x, 311, 180, value, 54)
            self.label(x, 382, 180, title, 26, MUTED)
        self.box(56, 458, 968, 10, "#354c6d", 5)
        if rows:
            self.box(56, 458, max(6, round(968*len(rows)/649)), 10, self.accent, 5)
        self.label(745, 486, 279, f"{len(rows)} / 649", 30, MUTED, "right")
        self.label(56, 486, 680, self.t["recent"], 32, self.accent)
        if not catches:
            self.label(56, 590, 750, self.t["empty"])
        for i, row in enumerate(catches[:5]):
            x = 56 + 196*i
            self.box(x, 557, 182, 198)
            self.sprite(row, x+11, 550, 160)
            self.label(x+6, 691, 170, row["name"], 23, GOLD if row["shiny"] else WHITE, "center")

    def poster(self, rows, alias):
        self.header("Pokédex", alias)
        self.label(56, 96, 500, f'{len(rows)} / 649', 60)
        self.label(570, 115, 454, f'★  {sum(r["hasShiny"] for r in rows)} Shiny', 34, GOLD, "right")
        owned = {r["speciesId"]: r for r in rows}
        y = 201
        for region, first, last in REGIONS:
            count = sum(first <= key <= last for key in owned)
            self.label(56, y, 510, region, 33, self.accent)
            self.label(580, y, 444, f"{count} / {last-first+1}", 30, MUTED, "right")
            y += 65
            for number in range(first, last+1):
                line, col = divmod(number-first, 16)
                x, top = 52 + col*61, y + line*68
                row = owned.get(number)
                self.box(x, top, 57, 64, "#36547c" if row else "#13243c", 8)
                if row:
                    self.sprite(row, x-2, top-9, 61)
                    if row["hasShiny"]:
                        self.label(x+32, top-12, 24, "★", 19, GOLD)
                self.label(x, top+(35 if row else 13), 57, f"{number:03}", 17,
                           WHITE if row else "#849bb9", "center")
            y += (line+1)*68 + 12

    def card(self, row, alias):
        self.header(self.t["catch"], alias)
        self.label(56, 104, 630, row["number"], 40, MUTED)
        if row["shiny"]:
            self.label(650, 104, 374, "★  SHINY", 38, GOLD, "right")
        self.hero(row, 306, 168, 468)
        self.label(48, 646, 984, row["name"], 78, WHITE, "center")
        self.label(48, 748, 984, row["traits"], 34, self.accent, "center")
        stages = [s for s in row["stages"] if s["owned"]]
        self.box(56, 835, 968, 224)
        width = 930 // len(stages)
        for i, stage in enumerate(stages):
            x = 75 + i*width
            self.sprite(stage, x+width//2-82, 830, 164)
            self.label(x+6, 988, width-12, stage["name"], 28, WHITE, "center")
            if i:
                self.label(x-28, 906, 56, "→", 32, self.accent, "center")
        self.label(56, 1080, 968, f'{self.t["caught"]}   ·   {stages[0]["name"]}   /   {row["date"]}', 30, MUTED, "center")

    def usage(self, data, period, options, alias, hero):
        title = {"today": "day", "week": "weekly", "month": "monthly"}[period]
        self.header(self.t[title], alias)
        start, end = data["start"], data["end"]
        dates = end.strftime("%d.%m.%Y")
        if start != end:
            dates = start.strftime("%d.%m") + "  —  " + dates
        self.label(56, 103, 510, dates, 30, MUTED)
        self.label(56, 166, 940, compact_tokens(data["total"]) + " tokens", 85)
        if options["cost"]:
            self.label(570, 103, 454, f'{self.t["cost"]}   ${data["cost"]:,.2f}', 28, GOLD, "right")
        if data.get("partial"):
            self.label(56, 277, 960, self.t["partial"], 28, GOLD)
        elif data["change"] is not None:
            self.label(56, 277, 960, f'{data["change"]:+.0f}%   {self.t["vs"]}', 28, self.accent)
        y = 358
        daily = data["daily"]
        if len(daily) > 1:
            peak = max(daily)
            self.box(56, y, 968, 300)
            if peak:
                high = start + timedelta(days=daily.index(peak))
                self.label(88, y+14, 880, f'{self.t["peak"]}   {high:%d.%m}   /   {compact_tokens(peak)}', 28)
            for i, count in enumerate(daily):
                step = 894 / len(daily)
                width = int(min(94, step*.8))
                x = int(93 + step*(i+.5))
                h = max(4, round(150*count/max(1, peak)))
                self.box(x-width//2, y+230-h, width, h, self.accent if count == peak and peak else "#749be7", 6)
                if len(daily) <= 14 or i % 3 == 0:
                    self.label(x-26, y+232, 52, (start+timedelta(days=i)).day, 21, MUTED, "center")
            y += 326
        if options["providers"]:
            for name, count in data["providers"]:
                self.label(56, y, 280, name, 29)
                self.box(355, y+17, 430, 17, PANEL, 8)
                self.box(355, y+17, max(3, round(430*count/data["total"])), 17, self.accent, 8)
                self.label(800, y, 220, compact_tokens(count), 29, WHITE, "right")
                y += 62
        if options["pokemon"]:
            rows = data["catches"]
            featured = next((r for r in rows if r["shiny"]), rows[0] if rows else hero)
            self.box(56, y+22, 968, 208)
            self.sprite(featured, 62, y+15, 222)
            self.label(304, y+56, 685, f'{self.t["catches"]}   {len(rows)}     /     ★  {sum(r["shiny"] for r in rows)} Shiny', 30, GOLD)
            self.label(304, y+111, 685, featured.get("name", "Pokédex") if rows else self.t["empty"], 42)


def render(kind, labels, dex, catches, alias, *, index=0, period="week", options=None, data=None):
    hero = next((r for r in dex if r["representative"]), catches[0] if catches else {})
    accent = MINT
    if kind == "usage":
        height = 638 + (326 if len(data["daily"]) > 1 else 0)
        if options["providers"]:
            height += 62 * len(data["providers"])
        if options["pokemon"]:
            height += 236
    elif kind == "catch":
        row = catches[index]
        height = 1400
        accent = GOLD if row["shiny"] else {
            "rare": "#c2a6ff", "uncommon": "#89d1ff", "legendary": "#ffa773"
        }.get(row["rarity"], MINT)
    elif kind == "poster":
        height = 1046 + sum((last-first+16)//16 * 68 for _, first, last in REGIONS)
    else:
        height = 1040
    canvas = Canvas(height, labels, accent)
    try:
        if kind == "usage":
            canvas.usage(data, period, options, alias, hero)
        elif kind == "catch":
            canvas.card(row, alias)
        elif kind == "poster":
            canvas.poster(dex, alias)
        else:
            canvas.trainer(dex, catches, hero, alias)
        canvas.footer()
    finally:
        canvas.p.end()
    return canvas.image
