"""Excel export utility — exports discovered/verified URLs to .xlsx using openpyxl."""
from __future__ import annotations

import io
import json
import re
import urllib.request
from datetime import datetime, timezone

from models import database as db
from models.provider import Provider


def _parse_selector_counts(error_msg: str) -> dict:
    """Parse 'contenedor:24 nombre:5 precio:5' → {'contenedor': 24, ...}"""
    result = {}
    for m in re.finditer(r'(contenedor|nombre|precio):(\d+)', error_msg):
        result[m.group(1)] = int(m.group(2))
    return result


def _fetch_image_bytes(url: str, timeout: int = 5) -> bytes | None:
    """Download image bytes from URL, return None on any error."""
    if not url or not url.startswith("http"):
        return None
    try:
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "Mozilla/5.0"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read(512 * 1024)  # max 512 KB
        return data if data else None
    except Exception:
        return None


def _serialize_cell_value(value):
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def _add_image_to_cell(ws, img_bytes: bytes, col_letter: str, row_num: int,
                        max_px: int = 60, row_h_px: int = 70):
    """Embed image in worksheet cell. Returns True on success."""
    try:
        from openpyxl.drawing.image import Image as XLImage
        img_stream = io.BytesIO(img_bytes)
        xl_img = XLImage(img_stream)
        ratio = max_px / max(xl_img.height, 1)
        xl_img.width = int(xl_img.width * ratio)
        xl_img.height = max_px
        ws.add_image(xl_img, f"{col_letter}{row_num}")
        ws.row_dimensions[row_num].height = row_h_px
        return True
    except Exception:
        return False


def export_provider_to_excel(provider: Provider, path: str) -> int:
    """Write provider URLs to an Excel file. Returns number of URL rows written."""
    try:
        import openpyxl
        from openpyxl.styles import Font, PatternFill, Alignment
    except ImportError:
        raise RuntimeError(
            "openpyxl no está instalado. Ejecuta: pip install openpyxl"
        )

    wb = openpyxl.Workbook()

    # ── Sheet 1: URLs ─────────────────────────────────────────────────
    ws = wb.active
    ws.title = "URLs"

    header_font = Font(bold=True, color="FFFFFF", size=11)
    header_fill = PatternFill("solid", fgColor="1A1B2E")
    center = Alignment(horizontal="center", vertical="center")
    wrap   = Alignment(wrap_text=False, vertical="center")

    STATUS_COLORS = {True: "1A3A1A", False: "3A1A1A", None: "2A2A2A"}
    STATUS_LABELS = {True: "✓ Válida", False: "✗ Inválida", None: "Pendiente"}

    urls = db.get_urls(provider.id)
    sample_excluded_fields = {"nombre", "precio", "imagen_url", "producto_url"}
    url_extra_fields = sorted({
        key
        for u in urls
        for key in u.sample.keys()
        if key not in sample_excluded_fields
    })

    headers = [
        "#", "URL", "Descripción", "Estado", "Contenedor", "Nombre", "Precio",
        "Imagen", "Nombre (muestra)", "Precio (muestra)", "Link (muestra)",
    ] + url_extra_fields
    col_widths = [4, 70, 40, 12, 12, 10, 10, 18, 40, 18, 40] + [24 for _ in url_extra_fields]
    IMG_COL    = 8

    for col_idx, (h, w) in enumerate(zip(headers, col_widths), start=1):
        cell = ws.cell(row=1, column=col_idx, value=h)
        cell.font      = header_font
        cell.fill      = header_fill
        cell.alignment = center
        ws.column_dimensions[openpyxl.utils.get_column_letter(col_idx)].width = w
    ws.row_dimensions[1].height = 20

    row_num = 2
    has_any_image = False

    for u in urls:
        fill_color = STATUS_COLORS[u.is_valid]
        row_fill   = PatternFill("solid", fgColor=fill_color)
        counts     = _parse_selector_counts(u.error_msg or "")
        first      = u.sample  # first product (dict)

        values = [
            row_num - 1,
            u.url,
            u.description,
            STATUS_LABELS[u.is_valid],
            counts.get("contenedor", "—"),
            counts.get("nombre", "—"),
            counts.get("precio", "—"),
            "",
            first.get("nombre", ""),
            first.get("precio", ""),
            first.get("producto_url", ""),
        ] + [_serialize_cell_value(first.get(field, "")) for field in url_extra_fields]
        for col_idx, val in enumerate(values, start=1):
            cell = ws.cell(row=row_num, column=col_idx, value=val)
            cell.fill      = row_fill
            cell.alignment = wrap
            cell.font      = Font(color="E0E4F0", size=10)

        imagen_url = first.get("imagen_url", "")
        if imagen_url:
            img_bytes = _fetch_image_bytes(imagen_url)
            if img_bytes:
                col_letter = openpyxl.utils.get_column_letter(IMG_COL)
                ok = _add_image_to_cell(ws, img_bytes, col_letter, row_num)
                if ok:
                    has_any_image = True

        if not has_any_image or not imagen_url:
            ws.row_dimensions[row_num].height = 16

        row_num += 1

    if has_any_image:
        ws.column_dimensions[openpyxl.utils.get_column_letter(IMG_COL)].width = 14

    # ── Sheet 2: Productos (una fila por producto) ─────────────────────
    ws2 = wb.create_sheet("Productos")

    product_extra_fields = sorted({
        key
        for u in urls
        for sample in u.samples
        for key in sample.keys()
        if key not in sample_excluded_fields
    })

    prod_headers = [
        "#", "URL categoría", "Descripción cat.", "Estado URL", "# Prod",
        "Nombre", "Precio", "Imagen", "Link producto",
    ] + product_extra_fields + ["Aviso: Duplicado"]
    prod_col_widths = [4, 55, 30, 12, 7, 45, 18, 16, 55] + [24 for _ in product_extra_fields] + [12]
    PROD_IMG_COL    = 8

    for col_idx, (h, w) in enumerate(zip(prod_headers, prod_col_widths), start=1):
        cell = ws2.cell(row=1, column=col_idx, value=h)
        cell.font      = header_font
        cell.fill      = header_fill
        cell.alignment = center
        ws2.column_dimensions[openpyxl.utils.get_column_letter(col_idx)].width = w
    ws2.row_dimensions[1].height = 20

    # First pass: collect all producto_url values to detect duplicates
    all_producto_urls: list[str] = []
    for u in urls:
        for s in u.samples:
            pu = s.get("producto_url", "")
            if pu:
                all_producto_urls.append(pu)

    seen_producto_urls: dict[str, int] = {}  # url → first row it appeared on
    for pu in all_producto_urls:
        if pu not in seen_producto_urls:
            seen_producto_urls[pu] = 0  # will fill in row below

    # Second pass: write rows
    prod_row = 2
    prod_num = 0
    has_prod_image = False

    for u in urls:
        samples = u.samples
        if not samples:
            continue

        fill_color = STATUS_COLORS[u.is_valid]
        row_fill   = PatternFill("solid", fgColor=fill_color)

        for prod_idx, s in enumerate(samples):
            prod_num += 1
            nombre       = s.get("nombre", "")
            precio       = s.get("precio", "")
            imagen_url   = s.get("imagen_url", "")
            producto_url = s.get("producto_url", "")

            # Duplicate detection
            is_dup = False
            if producto_url:
                if seen_producto_urls.get(producto_url, -1) == 0:
                    seen_producto_urls[producto_url] = prod_row  # first occurrence
                else:
                    is_dup = True
            dup_label = "Aviso: SÍ" if is_dup else ""

            dup_fill = PatternFill("solid", fgColor="5A1A1A") if is_dup else row_fill

            row_values = [
                prod_num,
                u.url,
                u.description,
                STATUS_LABELS[u.is_valid],
                prod_idx + 1,
                nombre,
                precio,
                "",          # image placeholder
                producto_url,
            ] + [_serialize_cell_value(s.get(field, "")) for field in product_extra_fields] + [dup_label]
            for col_idx, val in enumerate(row_values, start=1):
                cell = ws2.cell(row=prod_row, column=col_idx, value=val)
                cell.fill      = dup_fill
                cell.alignment = wrap
                cell.font      = Font(color="E0E4F0", size=10)

            # Duplicate label bold red
            if is_dup:
                ws2.cell(row=prod_row, column=len(prod_headers)).font = Font(color="FF6B6B", size=10, bold=True)

            # Embed image
            if imagen_url:
                img_bytes = _fetch_image_bytes(imagen_url)
                if img_bytes:
                    col_letter = openpyxl.utils.get_column_letter(PROD_IMG_COL)
                    ok = _add_image_to_cell(ws2, img_bytes, col_letter, prod_row, max_px=55, row_h_px=65)
                    if ok:
                        has_prod_image = True

            if not has_prod_image or not imagen_url:
                ws2.row_dimensions[prod_row].height = 16

            prod_row += 1

    if has_prod_image:
        ws2.column_dimensions[openpyxl.utils.get_column_letter(PROD_IMG_COL)].width = 12

    # ── Sheet 3: Info ─────────────────────────────────────────────────
    ws_meta = wb.create_sheet("Info")
    counts_total = db.get_url_counts(provider.id)
    meta_rows = [
        ("Proveedor",       provider.domain),
        ("URL base",        provider.url),
        ("Fase actual",     provider.phase.value),
        ("Total URLs",      counts_total["total"]),
        ("Válidas",         counts_total["valid"]),
        ("Inválidas",       counts_total["invalid"]),
        ("Pendientes",      counts_total["pending"]),
        ("Total productos", prod_num),
        ("Exportado el",    datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")),
    ]
    for r, (k, v) in enumerate(meta_rows, start=1):
        ws_meta.cell(row=r, column=1, value=k).font = Font(bold=True, color="FFFFFF")
        ws_meta.cell(row=r, column=2, value=str(v)).font = Font(color="E0E4F0")
    ws_meta.sheet_view.showGridLines = False
    ws_meta.column_dimensions["A"].width = 20
    ws_meta.column_dimensions["B"].width = 50

    # ── Sheet 3: Productos Extraídos ──────────────────────────────────
    all_products = []
    for u in urls:
        if u.is_valid and getattr(u, 'samples', None):
            all_products.extend(u.samples)

    if all_products:
        ws_prod = wb.create_sheet("Productos Extraídos")
        # Gather all unique keys across all products
        prod_keys = []
        for p in all_products:
            for k in p.keys():
                if k not in prod_keys:
                    prod_keys.append(k)

        # Ensure preferred order for standard keys
        std_keys = ["nombre", "precio", "imagen", "url", "proveedor", "descripcion"]
        ordered_keys = [k for k in std_keys if k in prod_keys] + [k for k in prod_keys if k not in std_keys]

        # Header
        for col_idx, key in enumerate(ordered_keys, start=1):
            cell = ws_prod.cell(row=1, column=col_idx, value=key.capitalize())
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = center
            ws_prod.column_dimensions[openpyxl.utils.get_column_letter(col_idx)].width = 30

        for r_idx, prod in enumerate(all_products, start=2):
            for c_idx, key in enumerate(ordered_keys, start=1):
                ws_prod.cell(row=r_idx, column=c_idx, value=str(prod.get(key, "")))

    wb.save(path)
    return row_num - 2
