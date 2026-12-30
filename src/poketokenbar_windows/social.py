"""Local-only social images. Render the same pixels for preview, clipboard and export."""
from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from functools import lru_cache

import segno
from PySide6.QtCore import QDate, QLocale, QRect, QRectF, Qt, QUrl
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtGui import QColor, QFont, QFontMetrics, QImage, QLinearGradient, QPainter, QPen

from . import __version__
from .formatting import compact_tokens, display_saved_date
from .github_mark import SVG
from .pokemon import COLLECTIBLE_IDS, LAST_SPECIES_ID
from .usage import PROVIDER_LABELS

REPO = "cervinho/PokeTokenBar-Windows"
DOWNLOAD = f"https://github.com/{REPO}/releases/latest"
REGIONS = (("Kanto", 1, 151), ("Johto", 152, 251), ("Hoenn", 252, 386),
           ("Sinnoh", 387, 493), ("Unova", 494, LAST_SPECIES_ID))
MINT = "#6ef2cc"
WHITE = "#f4f8ff"
MUTED = "#b2c5e0"
GOLD = "#ffda79"
PANEL = "#1c3050"

_WORDS = {
    "share": ("Share via…", "Compartir con…", "Compartir con…"),
    "drag_hint": ("Drag the image into a chat. Drop it to copy the caption, then paste with Ctrl+V.",
                  "Arrastra la imagen al chat. Al soltarla se copia el pie para pegarlo con Ctrl+V.",
                  "Arrastra a imaxe ao chat. Ao soltala, cópiase o pé para pegalo con Ctrl+V."),
    "caption_copied": ("Caption copied. Paste with Ctrl+V before sending.",
                       "Pie copiado. Pégalo con Ctrl+V antes de enviar.",
                       "Pé copiado. Pégao con Ctrl+V antes de enviar."),
    "image": ("Copy image", "Copiar imagen", "Copiar imaxe"),
    "text": ("Copy message", "Copiar mensaje", "Copiar mensaxe"),
    "save": ("Save PNG", "Guardar PNG", "Gardar PNG"),
    "saved": ("Saved", "Guardado", "Gardado"),
    "copied": ("Copied", "Copiado", "Copiado"),
    "failed": ("Could not save PNG", "No se pudo guardar el PNG", "Non se puido gardar o PNG"),
    "fallback": ("Share unavailable. Copy the image or message.", "Usa Copiar imagen o Copiar mensaje.", "Usa Copiar imaxe ou Copiar mensaxe."),
    "download": ("Download or update", "Descargar o actualizar", "Descargar ou actualizar"),
    "trainer": ("Trainer card", "Carné de entrenador", "Carné de adestrador"),
    "poster": ("Collection poster", "Póster de colección", "Póster da colección"),
    "all": ("All regions", "Todas las regiones", "Todas as rexións"),
    "language": ("Export language", "Idioma de exportación", "Idioma da exportación"),
    "both": ("Copy in two formats", "Copiar en dos formatos", "Copiar en dous formatos"),
    "paste_hint": ("The app you paste into chooses the image or the text.",
                   "La aplicación de destino elige si pega la imagen o el texto.",
                   "A aplicación de destino escolle se pega a imaxe ou o texto."),
    "format": ("Format", "Formato", "Formato"),
    "period": ("Period", "Período", "Período"),
    "region": ("Region", "Región", "Rexión"),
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
}


def words(language):
    column = {"es": 1, "gl": 2}.get(language, 0)
    return dict({key: values[column] for key, values in _WORDS.items()}, lang=language)


def date_label(day, lang):
    loc = QLocale({"en": "en_US", "es": "es_ES", "gl": "gl_ES"}[lang])
    fmt = "dddd, MMM d" if lang == "en" else "dddd d MMM"
    return loc.toString(QDate(day.year, day.month, day.day), fmt)


def period_label(start, end, period, lang):
    if period == "month":
        month = QLocale(lang).monthName(end.month)
        return f"{month.capitalize()} {end.year}"
    if period == "week":
        code = "W" if lang == "en" else "S"
        first = display_saved_date(start.isoformat(), lang)
        last = display_saved_date(end.isoformat(), lang)
        return f"{code}{start.isocalendar().week}  ·  {first} – {last}"
    return f"{date_label(end, lang)} {end.year}"


def region_ids(region):
    return [i for name, first, last in REGIONS if name == region
            for i in COLLECTIBLE_IDS if first <= i <= last]


def poster_layout(rows, region):
    # The overview only draws owned species. Zoom into a region to see unfilled slots.
    ids = region_ids(region) if region else sorted(r["speciesId"] for r in rows)
    columns = next(c for c in (8, 10, 13, 16, 20, 24, 27) if len(ids) <= c*c)
    step = 972 // columns
    height = 514 + max(1, (len(ids)+columns-1)//columns)*step + 270
    return ids, columns, step, height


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


def archived_providers(path, start, end, total):
    """Omit a breakdown if the archive no longer matches the preview snapshot."""
    if not path or not path.is_file():
        return []
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=.1)) as db:
            rows = db.execute(
                "SELECT provider, SUM(tokens) FROM daily_usage WHERE day BETWEEN ? AND ? GROUP BY provider",
                (start.isoformat(), end.isoformat()),
            ).fetchall()
    except sqlite3.Error:
        return []
    if sum(count for _, count in rows) != total:
        return []
    return [(PROVIDER_LABELS.get(key, key.title()), count) for key, count in rows if count]


def recap(snapshot, period, archive, catches, month_series=None):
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
    retained = month_series or snapshot.archived_month
    if period == "month" and retained and retained[0]:
        history, costs = retained
        daily = history[:end.day]
        cost = sum(costs[:end.day])
        if sum(daily) != total:
            total = sum(daily)
            providers = archived_providers(archive, start, end, total)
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


def token_ticks(peak: int) -> range:
    """Choose up to four evenly spaced intervals with round token counts."""
    minimum = max(1, (peak + 3) // 4)
    unit = 10 ** (len(str(minimum)) - 1)
    step = next(n * unit for n in (1, 2, 3, 4, 5, 6, 8, 10) if n * unit >= minimum)
    return range(0, max(1, peak) + step, step)


def day_labels(length: int) -> set[int]:
    if length <= 14:
        return set(range(length))
    # Leave at least two slots between the final pair of labels.
    return set(range(0, length - 2, 3)) | {length - 1}


def usage_header_height(data, options):
    extra_line = options["cost"] and (data.get("partial") or data["change"] is not None)
    return 404 if extra_line else 358


def featured_pokemon(kind, dex, catches, index, options, data):
    if kind == "poster" or (kind == "usage" and not options["pokemon"]):
        return {}
    if kind == "catch":
        return catches[index]
    # The chosen variant wins even when other recent catches are shiny.
    chosen = next((row for row in dex if row.get("representative")), None)
    if chosen:
        return chosen
    current = next((row for row in catches if row.get("current")), None)
    recent = data["catches"] if kind == "usage" else catches
    return current or (recent[0] if recent else {})


class Canvas:
    def __init__(self, height, labels, night=False):
        self.t = labels
        self.night = night
        self.accent = "#ffc866" if night else MINT
        self.panel = "#29264a" if night else PANEL
        self.track = "#4b416e" if night else "#354c6d"
        self.image = QImage(1080, height, QImage.Format_RGB32)
        self.p = QPainter(self.image)
        self.p.setRenderHint(QPainter.Antialiasing)
        gradient = QLinearGradient(0, 0, 920, 1200)
        gradient.setColorAt(0, QColor("#352768" if night else "#213961"))
        gradient.setColorAt(1, QColor("#100f26" if night else "#091628"))
        self.p.fillRect(self.image.rect(), gradient)
        self.p.setPen(QPen(QColor(self.accent), 12))
        self.p.drawLine(0, 0, 1080, 0)

    def halo(self, cx, cy):
        self.p.setPen(QPen(QColor("#125c6ac4" if self.night else "#0e83dffc"), 43))
        self.p.setBrush(Qt.NoBrush)
        for radius in (158, 228, 298):
            self.p.drawEllipse(cx - radius, cy - radius, radius * 2, radius * 2)
        stars = [(-151, -78, 18), (82, -47, 22), (-105, 70, 19), (58, 48, 13), (-124, 1, 13)]
        for dx, dy, size in stars:
            self.label(cx + dx, cy + dy - 23, 40, "✦", size, "#c4b8ff" if self.night else "#a4e7ef")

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

    def box(self, x, y, w, h, color=None, radius=22):
        self.p.setPen(Qt.NoPen)
        self.p.setBrush(QColor(color or self.panel))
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
        if self.night:
            for dx, dy in [(0.15, 0.12), (0.80, 0.75), (0.9, 0.27), (0.07, 0.67)]:
                self.label(x + int(dx*size), y + int(dy*size), 42, "✦", 29, GOLD)

    def header(self, title, alias):
        self.label(56, 35, 560, title.upper(), 32, self.accent)
        self.label(630, 35, 394, alias, 30, WHITE, "right")

    def footer(self):
        y = self.image.height() - 224
        footer_bg = "#100e22" if self.night else "#081427"
        self.box(0, y, 1080, 224, footer_bg, 0)
        self.box(54, y+76, 72, 72, WHITE, 36)
        self.p.setBrush(QColor("#ff646c"))
        self.p.drawPie(54, y+76, 72, 72, 0, 180*16)
        self.box(54, y+108, 72, 8, footer_bg, 0)
        self.box(75, y+97, 30, 30, footer_bg, 15)
        self.box(82, y+104, 16, 16, WHITE, 8)
        self.label(150, y+26, 650, "PokeTokenBar  ·  Windows  ·  v" + __version__, 33)
        QSvgRenderer(SVG).render(self.p, QRectF(151, y+98, 30, 30))
        self.label(195, y+88, 600, REPO, 28, MUTED, bold=False)
        self.label(150, y+139, 650, self.t["download"] + "   →", 29, self.accent)
        qr = download_qr()
        self.p.drawImage(1024-qr.width(), y+(224-qr.height())//2, qr)

    def trainer(self, rows, catches, hero, alias):
        if hero:
            self.halo(828, 285)
        self.header(self.t["trainer"], alias)
        self.hero(hero, 663, 120, 330)
        self.label(56, 120, 590, hero.get("name", "Pokédex"), 76)
        self.label(56, 226, 570, hero.get("number", "") + ("   ★ Shiny" if hero.get("showShiny", hero.get("shiny")) else ""), 36, GOLD)
        for i, (title, value) in enumerate([(self.t["dex"], len(rows)), ("Shiny", sum(r["hasShiny"] for r in rows)),
                                           (self.t["legend"], sum(r["rarity"] == "legendary" for r in rows))]):
            x = 56 + 194*i
            self.label(x, 311, 180, value, 54)
            self.label(x, 382, 180, title, 26, MUTED)
        self.box(56, 458, 968, 10, self.track, 5)
        if rows:
            self.box(56, 458, max(6, round(968*len(rows)/len(COLLECTIBLE_IDS))), 10, self.accent, 5)
        self.label(745, 486, 279, f"{len(rows)} / {len(COLLECTIBLE_IDS)}", 30, MUTED, "right")
        self.label(56, 486, 680, self.t["recent"], 32, self.accent)
        if not catches:
            self.label(56, 590, 750, self.t["empty"])
        for i, row in enumerate(catches[:5]):
            x = 56 + 196*i
            self.box(x, 557, 182, 198)
            self.sprite(row, x+11, 550, 160)
            self.label(x+6, 691, 170, row["name"], 23, GOLD if row["shiny"] else WHITE, "center")

    def poster(self, rows, alias, region):
        ids, columns, step, _ = poster_layout(rows, region)
        owned = {r["speciesId"]: r for r in rows}
        self.header("Pokédex" + ("  ·  " + region if region else ""), alias)
        present = [owned[i] for i in ids if i in owned]
        total = len(ids) if region else len(COLLECTIBLE_IDS)
        self.label(56, 103, 540, f"{len(present)} / {total}", 64)
        self.label(650, 122, 374, f'★  {sum(r["hasShiny"] for r in present)} Shiny', 34, GOLD, "right")
        for j, (name, _, _) in enumerate(REGIONS):
            numbers = region_ids(name)
            count = sum(i in owned for i in numbers)
            y = 206 + j*54
            color = self.accent if not region or name == region else MUTED
            self.label(56, y, 175, name, 27, color)
            self.box(242, y+19, 581, 12, "#354c6d", 6)
            if count:
                self.box(242, y+19, max(6, round(581*count/len(numbers))), 12, color, 6)
            self.label(832, y, 192, f"{count} / {len(numbers)}", 26, WHITE, "right")
        if not ids:
            self.label(56, 540, 968, self.t["empty"], 33, MUTED, "center")
        for i, number in enumerate(ids):
            line, col = divmod(i, columns)
            x, y = (1080-columns*step)//2 + col*step, 514 + line*step
            row = owned.get(number)
            color = "#334160" if row else "#13243c"
            if row and row["hasShiny"]:
                color = "#675536"
            self.box(x, y, step-3, step-3, color, 8)
            if row:
                size = step if step < 70 else step-12
                self.sprite(row, x+(step-size)//2, y-5, size)
                if row["hasShiny"]:
                    self.label(x+2, y-9, 22, "★", 16, GOLD)
            if not row or step >= 70:
                self.label(x, y+(step-36 if row else step//2-20), step-3,
                           f"{number:03}", 16, WHITE if row else MUTED, "center")

    def card(self, row, alias):
        self.halo(540, 402)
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
        self.label(56, 1080, 968, f'{self.t["caught"]}   ·   {stages[0]["name"]}   ·   {row["date"]}', 30, MUTED, "center")

    def usage(self, data, period, options, alias, hero):
        title = {"today": "day", "week": "weekly", "month": "monthly"}[period]
        if hero:
            self.halo(882, 231)
        self.header(self.t[title], alias)
        start, end = data["start"], data["end"]
        dates = period_label(start, end, period, self.t["lang"])
        self.label(56, 103, 675 if hero else 968, dates, 30, MUTED)
        if hero:
            self.sprite(hero, 760, 110, 244)
        self.label(56, 166, 675 if hero else 940, compact_tokens(data["total"]) + " tokens", 85)
        detail_y = 277
        if options["cost"]:
            self.label(56, detail_y, 675, f'{self.t["cost"]}   ${data["cost"]:,.2f}', 28, GOLD)
            detail_y += 46
        if data.get("partial"):
            self.label(56, detail_y, 690 if hero else 960, self.t["partial"], 28, GOLD)
        elif data["change"] is not None:
            self.label(56, detail_y, 690 if hero else 960, f'{data["change"]:+.0f}%   {self.t["vs"]}', 28, self.accent)
        y = usage_header_height(data, options)
        daily = data["daily"]
        if len(daily) > 1:
            peak = max(daily)
            self.box(56, y, 968, 300)
            if peak:
                high = start + timedelta(days=daily.index(peak))
                self.label(88, y+14, 880, f'{self.t["peak"]}   ·   {date_label(high, self.t["lang"])}   ·   {compact_tokens(peak)} tokens', 28)
            ticks = token_ticks(peak)
            scale = 148 / ticks[-1]
            baseline = y + 230
            for value in ticks:
                line_y = baseline - round(value * scale)
                self.label(72, line_y - 22, 74, compact_tokens(value), 22, MUTED, "right")
                self.box(162, line_y, 830, 1, self.track, 0)
            labels = day_labels(len(daily))
            step = 830 / len(daily)
            width = int(min(94, step * .8))
            bar_color = "#af8cfe" if self.night else "#749be7"
            for i, count in enumerate(daily):
                x = round(162 + step * (i + .5))
                if count:
                    h = max(2, round(count * scale))
                    color = self.accent if count == peak else bar_color
                    self.box(x-width//2, baseline-h, width, h, color, min(6, h//2))
                if i in labels:
                    self.label(x-26, y+232, 52, (start+timedelta(days=i)).day, 21, MUTED, "center")
            y += 326
        if options["providers"]:
            for name, count in data["providers"]:
                self.label(56, y, 280, name, 29)
                self.box(355, y+17, 430, 17, self.panel, 8)
                self.box(355, y+17, max(3, round(430*count/data["total"])), 17, self.accent, 8)
                self.label(800, y, 220, compact_tokens(count), 29, WHITE, "right")
                y += 62
        if options["pokemon"]:
            rows = data["catches"]
            self.box(56, y+22, 968, 208)
            shiny = sum(r["shiny"] for r in rows)
            self.label(86, y + (54 if shiny else 86), 335, f'{self.t["catches"]}  {len(rows)}', 35)
            if shiny:
                self.label(86, y+117, 335, f'★  {shiny} Shiny', 28, GOLD)
            if not rows:
                self.label(440, y+90, 530, self.t["empty"], 28, MUTED, "right")
            for i, row in enumerate(sorted(rows, key=lambda r: not r["shiny"])[:5]):
                x = 1020 - min(5, len(rows))*119 + i*119
                self.sprite(row, x, y+47, 118)
                self.label(x, y+146, 115, row["name"], 19, GOLD if row["shiny"] else WHITE, "center")


def render(kind, labels, dex, catches, alias, *, index=0, period="week", options=None, data=None, region=None):
    if kind in ("poster", "trainer"):
        dex = [r for r in dex if r["speciesId"] in COLLECTIBLE_IDS]
    hero = featured_pokemon(kind, dex, catches, index, options, data)
    night = hero.get("showShiny", hero.get("shiny", False))
    if kind == "usage":
        height = usage_header_height(data, options) + 280
        if len(data["daily"]) > 1:
            height += 326
        if options["providers"]:
            height += 62 * len(data["providers"])
        if options["pokemon"]:
            height += 236
    elif kind == "catch":
        height = 1400
    elif kind == "poster":
        height = poster_layout(dex, region)[3]
    else:
        height = 1040
    canvas = Canvas(height, labels, night)
    try:
        if kind == "usage":
            canvas.usage(data, period, options, alias, hero)
        elif kind == "catch":
            canvas.card(hero, alias)
        elif kind == "poster":
            canvas.poster(dex, alias, region)
        else:
            canvas.trainer(dex, catches, hero, alias)
        canvas.footer()
    finally:
        canvas.p.end()
    return canvas.image
