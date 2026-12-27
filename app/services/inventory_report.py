from decimal import Decimal
from io import BytesIO
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A3, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.platypus import (
    Flowable,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from app.repositories.contracts import CatalogRepositoryPort
from app.services.inventory import inventory_size_buckets

# import logging

# Lo defines una sola vez arriba del archivo
# logger = logging.getLogger("uvicorn")

def _formatear_numero(valor: Decimal) -> str:
    texto = format(Decimal(valor), "f")
    return texto.rstrip("0").rstrip(".") if "." in texto else texto


def _colores_existencia(cantidad: int):
    if cantidad >= 4:
        return colors.HexColor("#198754"), colors.white
    if cantidad >= 2:
        return colors.HexColor("#0d6efd"), colors.white
    if cantidad == 1:
        return colors.HexColor("#ffc107"), colors.HexColor("#212529")
    return colors.HexColor("#dc3545"), colors.white


def _consolidar_secciones_inventario(secciones: dict, rangos_por_producto: dict) -> list[dict]:
    grupos = {}
    for seccion in secciones.values():
        clave_rango = (
            seccion["rango_nombre"],
            seccion["rango_inicio"],
            seccion["rango_fin"],
        )
        for producto in seccion["productos"]:
            firma_rangos = rangos_por_producto[producto["producto_id"]]
            clave_grupo = (seccion["empresa_id"], firma_rangos)
            grupo = grupos.setdefault(
                clave_grupo,
                {
                    "empresa_id": seccion["empresa_id"],
                    "empresa": seccion["empresa"],
                    "firma_rangos": firma_rangos,
                    "incluye_sin_talla": False,
                    "productos": {},
                },
            )
            grupo["incluye_sin_talla"] |= seccion["incluye_sin_talla"]
            clave_producto_color = (producto["producto_id"], producto["color_id"])
            fila = grupo["productos"].setdefault(
                clave_producto_color,
                {
                    "codigo": producto["codigo"],
                    "color": producto["color"],
                    "cantidades_por_rango": {},
                },
            )
            fila["cantidades_por_rango"][clave_rango] = producto["cantidades"]

    grupos_por_empresa = {}
    for grupo in grupos.values():
        columnas = []
        for rango_nombre, inicio, fin in grupo["firma_rangos"]:
            for indice, (talla_inicio, talla_fin) in enumerate(
                inventory_size_buckets(inicio, fin)
            ):
                etiqueta = (
                    _formatear_numero(talla_inicio)
                    if talla_inicio == talla_fin
                    else (
                        f"{_formatear_numero(talla_inicio)}–"
                        f"{_formatear_numero(talla_fin)}"
                    )
                )
                columnas.append(
                    (
                        rango_nombre,
                        inicio,
                        fin,
                        talla_inicio,
                        talla_fin,
                        indice,
                        etiqueta,
                    )
                )
        columnas.sort(
            key=lambda columna: (
                columna[3],
                columna[4],
                columna[1],
                columna[2],
                columna[0].casefold(),
            )
        )

        productos = []
        for fila in sorted(
            grupo["productos"].values(),
            key=lambda item: (item["codigo"].casefold(), item["color"].casefold()),
        ):
            cantidades_sin_talla = [
                cantidades[0]
                for cantidades in fila["cantidades_por_rango"].values()
                if cantidades[0] is not None
            ]
            cantidad_sin_talla = (
                sum(cantidades_sin_talla) if cantidades_sin_talla else None
            )
            cantidades_tallas = []
            for rango_nombre, inicio, fin, _, _, indice, _ in columnas:
                cantidades_rango = fila["cantidades_por_rango"].get(
                    (rango_nombre, inicio, fin)
                )
                cantidades_tallas.append(
                    cantidades_rango[indice + 1]
                    if cantidades_rango is not None else None
                )
            cantidades = [cantidad_sin_talla, *cantidades_tallas]
            productos.append(
                {
                    "codigo": fila["codigo"],
                    "color": fila["color"],
                    "cantidades": cantidades,
                    "total": sum(
                        cantidad for cantidad in cantidades if cantidad is not None
                    ),
                }
            )

        totales_cantidades = [
            sum(
                producto["cantidades"][indice]
                for producto in productos
                if producto["cantidades"][indice] is not None
            )
            for indice in range(len(columnas) + 1)
        ]
        grupo_resultado = {
            "rango_titulo": ", ".join(
                f"{nombre} "
                f"({_formatear_numero(inicio)}–{_formatear_numero(fin)})"
                for nombre, inicio, fin in grupo["firma_rangos"]
            ),
            "incluye_sin_talla": grupo["incluye_sin_talla"],
            "tallas": [columna[6] for columna in columnas],
            "productos": productos,
            "totales_cantidades": totales_cantidades,
            "total": sum(producto["total"] for producto in productos),
        }
        empresa = grupos_por_empresa.setdefault(
            grupo["empresa_id"],
            {"empresa": grupo["empresa"], "grupos_rangos": []},
        )
        empresa["grupos_rangos"].append((grupo["firma_rangos"], grupo_resultado))

    resultado = []
    for empresa in sorted(
        grupos_por_empresa.values(), key=lambda item: item["empresa"].casefold()
    ):
        grupos_empresa = [
            grupo
            for _, grupo in sorted(
                empresa["grupos_rangos"],
                key=lambda item: tuple(
                    (rango[1], rango[2], rango[0].casefold())
                    for rango in item[0]
                ),
            )
        ]
        resultado.append(
            {
                "empresa": empresa["empresa"],
                "grupos_rangos": grupos_empresa,
                "total": sum(grupo["total"] for grupo in grupos_empresa),
            }
        )
    return resultado


class _InsigniaExistencia(Flowable):
    def __init__(self, cantidad: int):
        super().__init__()
        self.texto = str(cantidad)
        self.fondo, self.color_texto = _colores_existencia(cantidad)
        self.tamano_fuente = 8
        self.width = max(
            18,
            stringWidth(self.texto, "Helvetica-Bold", self.tamano_fuente) + 8,
        )
        self.height = 12

    def wrap(self, ancho_disponible, alto_disponible):
        return self.width, self.height

    def draw(self):
        self.canv.setFillColor(self.fondo)
        self.canv.roundRect(0, 0, self.width, self.height, 3, stroke=0, fill=1)
        self.canv.setFillColor(self.color_texto)
        self.canv.setFont("Helvetica-Bold", self.tamano_fuente)
        self.canv.drawCentredString(self.width / 2, 3, self.texto)


def construir_matriz_inventario(
    base_repo: CatalogRepositoryPort,
    bodega_id: int | list[int],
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
        SELECT bp.id, p.id, c.id, c.name, p.code, bp.size_label,
               s.start_number, s.end_number, colors.id, colors.name
        FROM base_price bp
        JOIN products p ON p.id = bp.product_id
        JOIN companies c ON c.id = p.company_id
        JOIN sizes s ON s.label = bp.size_label
        LEFT JOIN product_colors pc ON pc.product_id = p.id
        LEFT JOIN colors ON colors.id = pc.color_id
        WHERE {" AND ".join(condiciones)}
        ORDER BY c.name, s.start_number, s.end_number, p.code, colors.name
        """,
        tuple(parametros),
        fetch=True,
    ) or []
    if not productos:
        return []

    rangos_por_producto = {}
    for producto in productos:
        _, producto_id, _, _, _, rango, inicio, fin, _, _ = producto
        rangos_por_producto.setdefault(producto_id, set()).add((rango, inicio, fin))
    rangos_por_producto = {
        producto_id: tuple(
            sorted(rangos, key=lambda rango: (rango[1], rango[2], rango[0].casefold()))
        )
        for producto_id, rangos in rangos_por_producto.items()
    }

    base_price_ids = list({producto[0] for producto in productos})
    bodega_ids = [bodega_id] if isinstance(bodega_id, int) else bodega_id


    existencias = base_repo.execute_query(
        """
        SELECT base_price_id, color_id, size_start, size_end, SUM(quantity)
        FROM inventory_stock
        WHERE branch_id = ANY(%s) AND base_price_id = ANY(%s)
        GROUP BY base_price_id, color_id, size_start, size_end
        """,
        (bodega_ids, base_price_ids),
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
        base_price_id, producto_id, empresa_id_fila, empresa, codigo_producto, rango,
        inicio, fin, color_id, color,
    ) in productos:
        tallas = inventory_size_buckets(inicio, fin)
        key_seccion = (empresa_id_fila, rango, inicio, fin)
        seccion = secciones.setdefault(
            key_seccion,
            {
                "empresa_id": empresa_id_fila,
                "empresa": empresa,
                "rango_nombre": rango,
                "rango_inicio": inicio,
                "rango_fin": fin,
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
                "producto_id": producto_id,
                "color_id": color_id,
                "codigo": codigo_producto,
                "color": color or "Sin color",
                "cantidades": cantidades_visibles,
                "total": sum(
                    cantidad
                    for cantidad in cantidades_visibles
                    if cantidad is not None
                ),
            }
        )

    resultado = [
        seccion for seccion in secciones.values() if seccion["productos"]
    ]
    for seccion in resultado:
        seccion["incluye_sin_talla"] = any(
            producto["cantidades"][0] not in (None, 0)
            for producto in seccion["productos"]
        )
        seccion["totales_cantidades"] = [
            sum(
                producto["cantidades"][indice]
                for producto in seccion["productos"]
                if producto["cantidades"][indice] is not None
            )
            for indice in range(len(seccion["tallas"]) + 1)
        ]
        seccion["total"] = sum(
            producto["total"] for producto in seccion["productos"]
        )
    return _consolidar_secciones_inventario(secciones, rangos_por_producto)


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
        pagesize=landscape(A3),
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
        ancho_disponible = landscape(A3)[0] - 2 * margen
        for seccion in secciones:
            contenido.append(Paragraph(escape(seccion["empresa"]), estilo_seccion))
            for grupo in seccion["grupos_rangos"]:
                contenido.append(
                    Paragraph(
                        f"Rangos: {escape(grupo['rango_titulo'])}",
                        estilos["Heading4"],
                    )
                )
                encabezados = ["Código", "Color"]
                if grupo["incluye_sin_talla"]:
                    encabezados.append("Sin talla")
                encabezados.extend(grupo["tallas"])
                encabezados.append("Total")
                tabla_datos = [encabezados]
                for producto in grupo["productos"]:
                    cantidades = [
                        "" if cantidad is None else _InsigniaExistencia(cantidad)
                        for cantidad in producto["cantidades"]
                    ]
                    if not grupo["incluye_sin_talla"]:
                        cantidades = cantidades[1:]
                    tabla_datos.append(
                        [
                            Paragraph(escape(str(producto["codigo"])), estilo_celda),
                            Paragraph(escape(str(producto["color"])), estilo_celda),
                            *cantidades,
                            str(producto["total"]),
                        ]
                    )
                totales_cantidades = grupo["totales_cantidades"]
                if not grupo["incluye_sin_talla"]:
                    totales_cantidades = totales_cantidades[1:]
                tabla_datos.append(
                    ["Totales", "", *map(str, totales_cantidades), str(grupo["total"])]
                )
                ancho_fijos = [75, 75]
                if grupo["incluye_sin_talla"]:
                    ancho_fijos.append(55)
                ancho_total = 48
                ancho_talla = (
                    ancho_disponible - sum(ancho_fijos) - ancho_total
                ) / max(len(grupo["tallas"]), 1)
                tabla = Table(
                    tabla_datos,
                    colWidths=[*ancho_fijos]
                    + [ancho_talla] * len(grupo["tallas"])
                    + [ancho_total],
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
                            ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#d9e2f3")),
                            ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
                        ]
                    )
                )
                contenido.extend([tabla, Spacer(1, 8)])
    total_general = sum(seccion["total"] for seccion in secciones)
    contenido.append(
        Paragraph(
            f"<b>Total general: {total_general} pares</b>",
            estilo_seccion,
        )
    )

    documento.build(contenido)
    return buffer.getvalue()


def _crear_tabla_alertas_pdf(seccion: dict, ancho_disponible: float, estilos: dict):
    estilo_celda = ParagraphStyle(
        "AlertInventoryCell",
        parent=estilos["BodyText"],
        fontSize=6,
        leading=7,
        alignment=TA_CENTER,
    )
    estilo_encabezado = ParagraphStyle(
        "AlertInventoryHeader",
        parent=estilo_celda,
        fontName="Helvetica-Bold",
        fontSize=5.5,
        leading=6.5,
    )
    columnas = seccion["columnas"]
    filas = seccion["filas"]
    encabezados = [
        Paragraph("Código", estilo_encabezado),
        Paragraph("Color", estilo_encabezado),
    ]
    for columna in columnas:
        encabezados.append(
            Paragraph(f"<b>{escape(str(columna['talla']))}</b>", estilo_encabezado)
        )
    encabezados.append(Paragraph("Total", estilo_encabezado))

    datos_tabla = [encabezados]
    for fila in filas:
        codigo = escape(str(fila["codigo"]))
        if fila["descripcion"]:
            codigo += f"<br/>{escape(str(fila['descripcion']))}"
        datos_tabla.append(
            [
                Paragraph(codigo, estilo_celda),
                Paragraph(escape(str(fila["color"])), estilo_celda),
                *[
                    "" if cantidad is None else str(cantidad)
                    for cantidad in fila["cantidades"]
                ],
                str(fila["total"]),
            ]
        )
    datos_tabla.append(
        [
            Paragraph("<b>Totales</b>", estilo_celda),
            "",
            *map(str, seccion["totales_columnas"]),
            str(seccion["total"]),
        ]
    )

    anchos_fijos = [35 * mm, 28 * mm]
    ancho_total = 18 * mm
    ancho_talla = max(
        3 * mm,
        (ancho_disponible - sum(anchos_fijos) - ancho_total)
        / max(len(columnas), 1),
    )
    tabla = Table(
        datos_tabla,
        colWidths=[
            *anchos_fijos,
            *([ancho_talla] * len(columnas)),
            ancho_total,
        ],
        repeatRows=1,
        hAlign="LEFT",
    )
    estilos_tabla = [
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#d9e2f3")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.HexColor("#1f2937")),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, 0), 6),
        ("ALIGN", (0, 0), (-1, -1), "CENTER"),
        ("ALIGN", (0, 0), (1, -1), "LEFT"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#7f8c9a")),
        ("ROWBACKGROUNDS", (0, 1), (-1, -2), [
            colors.white, colors.HexColor("#f3f6fa")
        ]),
        ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#d9e2f3")),
        ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
        ("LEFTPADDING", (0, 0), (-1, -1), 2),
        ("RIGHTPADDING", (0, 0), (-1, -1), 2),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]
    for fila_indice, fila in enumerate(filas, start=1):
        for columna_indice, cantidad in enumerate(fila["cantidades"], start=2):
            if cantidad is not None:
                fondo, texto = _colores_existencia(cantidad)
                estilos_tabla.extend(
                    [
                        ("BACKGROUND", (columna_indice, fila_indice),
                         (columna_indice, fila_indice), fondo),
                        ("TEXTCOLOR", (columna_indice, fila_indice),
                         (columna_indice, fila_indice), texto),
                        ("FONTNAME", (columna_indice, fila_indice),
                         (columna_indice, fila_indice), "Helvetica-Bold"),
                    ]
                )
    tabla.setStyle(TableStyle(estilos_tabla))
    return tabla


def crear_pdf_reporte_alertas_inventario(
    secciones: list[dict],
    bodega: str,
    filtros: list[str],
) -> bytes:
    buffer = BytesIO()
    margen = 10 * mm
    ancho_pagina, _ = landscape(A3)
    documento = SimpleDocTemplate(
        buffer,
        pagesize=landscape(A3),
        rightMargin=margen,
        leftMargin=margen,
        topMargin=10 * mm,
        bottomMargin=10 * mm,
        title="Existencias bajas o agotadas",
    )
    estilos = getSampleStyleSheet()
    estilo_titulo = ParagraphStyle(
        "AlertInventoryTitle",
        parent=estilos["Title"],
        alignment=TA_CENTER,
        fontSize=15,
        leading=18,
        spaceAfter=6,
    )
    estilo_empresa = ParagraphStyle(
        "AlertInventoryCompany",
        parent=estilos["Heading2"],
        fontSize=10,
        leading=12,
        spaceBefore=8,
        spaceAfter=4,
    )
    estilo_rangos = ParagraphStyle(
        "AlertInventoryRanges",
        parent=estilos["Heading3"],
        fontSize=8,
        leading=10,
        spaceBefore=4,
        spaceAfter=3,
    )

    contenido = [
        Paragraph("EXISTENCIAS BAJAS O AGOTADAS", estilo_titulo),
        Paragraph(escape(f"Bodega: {bodega}"), estilos["Normal"]),
    ]
    if filtros:
        contenido.append(
            Paragraph(escape(" | ".join(filtros)), estilos["Normal"])
        )
    contenido.append(Spacer(1, 6))

    if not secciones:
        contenido.append(
            Paragraph("No se encontraron productos para los filtros seleccionados.",
                      estilos["Normal"])
        )
    else:
        ancho_disponible = ancho_pagina - 2 * margen
        for seccion in secciones:
            contenido.append(
                Paragraph(escape(str(seccion["empresa"])), estilo_empresa)
            )
            for grupo in seccion["grupos_rangos"]:
                contenido.append(
                    Paragraph(
                        f"Rangos: {escape(str(grupo['rango_titulo']))}",
                        estilo_rangos,
                    )
                )
                contenido.append(
                    _crear_tabla_alertas_pdf(grupo, ancho_disponible, estilos)
                )
                contenido.append(Spacer(1, 6))
        total_general = sum(seccion["total"] for seccion in secciones)
        contenido.append(
            Paragraph(f"<b>Total general: {total_general} pares</b>", estilos["Normal"])
        )
        contenido.append(Spacer(1, 6))
        contenido.append(
            Paragraph(
                "Existencia: 0 agotado · 1 queda un par · 2–3 baja · "
                "4 o más suficiente. Celdas vacías: combinación no aplicable.",
                estilos["Normal"],
            )
        )

    documento.build(contenido)
    return buffer.getvalue()
