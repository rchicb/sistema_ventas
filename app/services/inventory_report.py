from decimal import Decimal
from io import BytesIO
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from app.repositories.contracts import CatalogRepositoryPort
from app.services.inventory import inventory_size_buckets


def _formatear_numero(valor: Decimal) -> str:
    texto = format(Decimal(valor), "f")
    return texto.rstrip("0").rstrip(".") if "." in texto else texto


def construir_matriz_inventario(
    base_repo: CatalogRepositoryPort,
    bodega_id: int,
    empresa_id: int | None = None,
    codigo: str = "",
    cantidad_existencia: int | None = None,
) -> list[dict]:
    condiciones = [
        "bp.state_id = 1",
        "p.state_id = 1",
        "c.state_id = 1",
        "s.state_id = 1",
    ]
    parametros = []
    if empresa_id is not None:
        condiciones.append("c.id = %s")
        parametros.append(empresa_id)
    if codigo:
        condiciones.append("p.code ILIKE %s")
        parametros.append(f"%{codigo}%")

    productos = base_repo.execute_query(
        f"""
        SELECT bp.id, c.id, c.name, p.code, bp.size_label,
               s.start_number, s.end_number, colors.id, colors.name
        FROM base_price bp
        JOIN products p ON p.id = bp.product_id
        JOIN companies c ON c.id = p.company_id
        JOIN sizes s ON s.label = bp.size_label
        LEFT JOIN product_colors pc ON pc.product_id = p.id
        LEFT JOIN colors ON colors.id = pc.color_id
        WHERE {" AND ".join(condiciones)}
        ORDER BY c.name, bp.size_label, p.code, colors.name
        """,
        tuple(parametros),
        fetch=True,
    ) or []
    if not productos:
        return []

    base_price_ids = list({producto[0] for producto in productos})
    existencias = base_repo.execute_query(
        """
        SELECT base_price_id, color_id, size_start, size_end, quantity
        FROM inventory_stock
        WHERE branch_id = %s AND base_price_id = ANY(%s)
        """,
        (bodega_id, base_price_ids),
        fetch=True,
    ) or []
    existencias_por_talla = {}
    existencias_sin_talla = {}
    for base_price_id, color_id, inicio, fin, cantidad in existencias:
        key = (base_price_id, color_id)
        if inicio is None or fin is None:
            existencias_sin_talla[key] = cantidad
        else:
            existencias_por_talla[(base_price_id, color_id, inicio, fin)] = cantidad

    secciones = {}
    for (
        base_price_id, empresa_id_fila, empresa, codigo_producto, rango,
        inicio, fin, color_id, color,
    ) in productos:
        tallas = inventory_size_buckets(inicio, fin)
        key_seccion = (empresa_id_fila, rango, inicio, fin)
        seccion = secciones.setdefault(
            key_seccion,
            {
                "empresa": empresa,
                "rango_nombre": rango,
                "rango": f"{_formatear_numero(inicio)}–{_formatear_numero(fin)}",
                "tallas": [
                    (
                        _formatear_numero(talla_inicio)
                        if talla_inicio == talla_fin
                        else (
                            f"{_formatear_numero(talla_inicio)}–"
                            f"{_formatear_numero(talla_fin)}"
                        )
                    )
                    for talla_inicio, talla_fin in tallas
                ],
                "productos": [],
            },
        )
        cantidad_sin_talla = existencias_sin_talla.get(
            (base_price_id, color_id), 0
        )
        cantidades = [
            existencias_por_talla.get(
                (base_price_id, color_id, talla_inicio, talla_fin), 0
            )
            for talla_inicio, talla_fin in tallas
        ]
        cantidades_completas = [cantidad_sin_talla, *cantidades]
        if cantidad_existencia is not None:
            if cantidad_existencia not in cantidades_completas:
                continue
            cantidades_visibles = [
                cantidad if cantidad == cantidad_existencia else None
                for cantidad in cantidades_completas
            ]
        else:
            cantidades_visibles = cantidades_completas

        seccion["productos"].append(
            {
                "codigo": codigo_producto,
                "color": color or "Sin color",
                "cantidades": cantidades_visibles,
            }
        )

    resultado = [
        seccion for seccion in secciones.values() if seccion["productos"]
    ]
    return sorted(
        resultado,
        key=lambda seccion: (
            seccion["empresa"].casefold(),
            seccion["rango_nombre"],
            seccion["rango"],
        ),
    )


def crear_pdf_reporte_inventario(
    secciones: list[dict],
    bodega: str,
    empresa: str,
    codigo: str,
    cantidad_existencia: int | None,
) -> bytes:
    buffer = BytesIO()
    margen = 14 * mm
    documento = SimpleDocTemplate(
        buffer,
        pagesize=landscape(A4),
        rightMargin=margen,
        leftMargin=margen,
        topMargin=14 * mm,
        bottomMargin=14 * mm,
        title="Reporte de inventario",
    )
    estilos = getSampleStyleSheet()
    estilo_titulo = ParagraphStyle(
        "InventoryTitle",
        parent=estilos["Title"],
        alignment=TA_CENTER,
        fontSize=16,
        leading=20,
        spaceAfter=8,
    )
    estilo_seccion = ParagraphStyle(
        "InventorySection",
        parent=estilos["Heading3"],
        fontSize=10,
        leading=13,
        spaceBefore=8,
        spaceAfter=4,
    )
    estilo_celda = ParagraphStyle(
        "InventoryCell",
        parent=estilos["BodyText"],
        fontSize=7,
        leading=8,
    )

    filtros = [f"Bodega: {bodega}"]
    if empresa:
        filtros.append(f"Empresa: {empresa}")
    if codigo:
        filtros.append(f"Código: {codigo}")
    if cantidad_existencia is not None:
        filtros.append(f"Existencia exacta: {cantidad_existencia}")

    contenido = [
        Paragraph("REPORTE DE INVENTARIO", estilo_titulo),
        Paragraph(escape(" | ".join(filtros)), estilos["Normal"]),
        Spacer(1, 8),
    ]
    if not secciones:
        contenido.append(
            Paragraph("No se encontraron existencias para los filtros seleccionados.",
                      estilos["Normal"])
        )
    else:
        ancho_disponible = landscape(A4)[0] - 2 * margen
        for seccion in secciones:
            encabezado = (
                f"{escape(seccion['empresa'])} - "
                f"Rango {escape(seccion['rango_nombre'])} "
                f"({escape(seccion['rango'])})"
            )
            contenido.append(Paragraph(encabezado, estilo_seccion))
            encabezados = [
                "Código", "Color", "Sin talla", *seccion["tallas"]
            ]
            tabla_datos = [encabezados]
            for producto in seccion["productos"]:
                cantidades = [
                    "" if cantidad is None else str(cantidad)
                    for cantidad in producto["cantidades"]
                ]
                tabla_datos.append(
                    [
                        Paragraph(escape(str(producto["codigo"])), estilo_celda),
                        Paragraph(escape(str(producto["color"])), estilo_celda),
                        *cantidades,
                    ]
                )
            ancho_fijos = (75, 75, 55)
            ancho_talla = (
                ancho_disponible - sum(ancho_fijos)
            ) / max(len(seccion["tallas"]), 1)
            tabla = Table(
                tabla_datos,
                colWidths=[*ancho_fijos] + [ancho_talla] * len(seccion["tallas"]),
                repeatRows=1,
                hAlign="LEFT",
            )
            tabla.setStyle(
                TableStyle(
                    [
                        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#d9e2f3")),
                        ("TEXTCOLOR", (0, 0), (-1, 0), colors.HexColor("#1f2937")),
                        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                        ("FONTSIZE", (0, 0), (-1, 0), 7),
                        ("ALIGN", (2, 0), (-1, -1), "CENTER"),
                        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#7f8c9a")),
                        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [
                            colors.white, colors.HexColor("#f3f6fa")
                        ]),
                        ("LEFTPADDING", (0, 0), (-1, -1), 4),
                        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
                        ("TOPPADDING", (0, 0), (-1, -1), 3),
                        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
                    ]
                )
            )
            contenido.extend([tabla, Spacer(1, 8)])

    documento.build(contenido)
    return buffer.getvalue()
