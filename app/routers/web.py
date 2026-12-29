import math
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode

from fastapi import APIRouter, Request, Form, Depends, HTTPException
from fastapi.responses import RedirectResponse, HTMLResponse, JSONResponse, Response
from fastapi.templating import Jinja2Templates
from app.services.reporting import (
    agrupar_gastos_por_fecha,
    listar_dias_sin_gastos,
    procesar_reporte_ventas,
    procesar_reporte_vendedores,
    ventas_del_dia,
)
from app.services.inventory import inventory_size_buckets
from app.services.inventory_report import (
    construir_matriz_inventario,
    crear_pdf_reporte_inventario,
    crear_pdf_reporte_alertas_inventario,
)
from app.repositories.contracts import (
    CatalogRepositoryPort,
    SalesRepositoryPort,
    UserRepositoryPort,
)
from app.core.time import fecha_actual_guatemala
from app.core.dependencies import (
    administrador_actual,
    get_catalog_repo,
    get_venta_repo,
    get_usuario_repo,
    usuario_actual,
)
from app.services.passwords import hash_password

router = APIRouter()
templates = Jinja2Templates(directory="app/templates")
GASTOS_CATEGORIAS = (
    "Comida", "Refacciones", "Tortillas", "Frescos",
    "Desayuno", "Almuerzo", "Pago Bodega","Pago Puestos","Otros gastos varios"
)
COMISIONES_PERMITIDAS = frozenset(
    Decimal(monto) for monto in ("0", "2", "3", "5", "10", "15", "20")
)

def url_reporte_ventas(
    fecha=None,
    mes=None,
    fecha_inicio=None,
    fecha_fin=None,
    vendedor_id=None,
    todos=False,
    pago_vendedor_id=None,
):
    filtros = {
        nombre: valor
        for nombre, valor in (
            ("fecha", fecha),
            ("mes", mes),
            ("fecha_inicio", fecha_inicio),
            ("fecha_fin", fecha_fin),
            ("vendedor_id", vendedor_id),
            ("pago_vendedor_id", pago_vendedor_id),
            ("todos", "true" if todos else None),
        )
        if valor not in (None, "")
    }
    return f"/?{urlencode(filtros)}" if filtros else "/"

def url_inventario(
    busqueda="", producto_id=None, color_filtro="", sucursal_id=None,
    rango_filtro="", empresa_id=None,
):
    filtros = {
        nombre: valor
        for nombre, valor in (
            ("busqueda", busqueda.strip()),
            ("producto_id", producto_id),
            ("color_filtro", color_filtro),
            ("sucursal_id", sucursal_id),
            ("rango_filtro", rango_filtro),
            ("empresa_id", empresa_id),
        )
        if valor not in (None, "")
    }
    return f"/inventario?{urlencode(filtros)}" if filtros else "/inventario"


def _cargar_sucursales_venta(base_repo):
    return base_repo.execute_query(
        """
        SELECT id, code, description
        FROM branches
        WHERE branch_type = 'venta' AND state_id = 1
        ORDER BY code
        """,
        fetch=True,
    ) or []


def _resolver_periodo_reporte(fecha, mes, fecha_inicio, fecha_fin):
    if bool(fecha_inicio) != bool(fecha_fin):
        raise HTTPException(
            status_code=400,
            detail="Seleccione una fecha inicial y una fecha final para el rango.",
        )
    cantidad_periodos = sum(
        (bool(fecha), bool(mes), bool(fecha_inicio and fecha_fin))
    )
    if cantidad_periodos > 1:
        raise HTTPException(
            status_code=400, detail="Seleccione solo un filtro: día, mes o rango."
        )

    inicio_periodo = fin_periodo = None
    try:
        if fecha:
            inicio_periodo = date.fromisoformat(fecha)
            fin_periodo = inicio_periodo + timedelta(days=1)
        elif mes:
            primer_dia = date.fromisoformat(f"{mes}-01")
            siguiente_mes = (
                date(primer_dia.year + 1, 1, 1)
                if primer_dia.month == 12
                else date(primer_dia.year, primer_dia.month + 1, 1)
            )
            inicio_periodo, fin_periodo = primer_dia, siguiente_mes
        elif fecha_inicio and fecha_fin:
            inicio_periodo = date.fromisoformat(fecha_inicio)
            fecha_final = date.fromisoformat(fecha_fin)
            if inicio_periodo > fecha_final:
                raise HTTPException(
                    status_code=400,
                    detail="La fecha inicial no puede ser posterior a la fecha final.",
                )
            fin_periodo = fecha_final + timedelta(days=1)
    except (ValueError, TypeError, OverflowError):
        raise HTTPException(
            status_code=400, detail="El filtro de fecha, mes o rango no es válido."
        )
    return inicio_periodo, fin_periodo


@router.get("/")
def dashboard(
    request: Request,
    fecha: str = None,
    mes: str = None,
    fecha_inicio: str = None,
    fecha_fin: str = None,
    todos: bool = False,
    vendedor_id: int = None,
    historial_vendedor_id: int = None,
    historial_sucursal_id: int = None,
    estado_pago: str = "",
    pago_vendedor_id: int = None,
    filtro_aplicado: bool = False,
    venta_repo: SalesRepositoryPort = Depends(get_venta_repo),
    base_repo: CatalogRepositoryPort = Depends(get_catalog_repo),
    usuario=Depends(usuario_actual),
):
    if fecha or mes or fecha_inicio or fecha_fin:
        todos = False
    elif not todos:
        fecha = fecha_actual_guatemala().isoformat()

    es_admin = usuario["role"] == "admin"
    sucursales_venta = _cargar_sucursales_venta(base_repo)
    if historial_sucursal_id is not None and not any(
        sucursal[0] == historial_sucursal_id for sucursal in sucursales_venta
    ):
        raise HTTPException(
            status_code=400, detail="La sucursal de venta seleccionada no es válida."
        )
    existencias_bajas = base_repo.execute_query(
        """
        SELECT c.name, p.code, branch.description,
               inventory.size_start, inventory.size_end,
               colors.name, inventory.quantity
        FROM inventory_stock inventory
        JOIN base_price bp ON bp.id = inventory.base_price_id
        JOIN products p ON p.id = bp.product_id
        JOIN companies c ON c.id = p.company_id
        JOIN sizes s ON s.label = bp.size_label
        JOIN branches branch ON branch.id = inventory.branch_id
        LEFT JOIN colors ON colors.id = inventory.color_id
        WHERE inventory.quantity = 1
          AND inventory.size_start IS NOT NULL
          AND inventory.size_end IS NOT NULL
          AND bp.state_id = 1 AND p.state_id = 1
          AND c.state_id = 1 AND s.state_id = 1
          AND branch.branch_type = 'bodega' AND branch.state_id = 1
          AND NOT (
              LOWER(BTRIM(c.name)) = 'rebajado'
              AND LOWER(BTRIM(p.code)) = 'rebajado'
          )
        ORDER BY c.name, p.code, branch.description,
                 inventory.size_start, inventory.size_end, colors.name
        """,
        fetch=True,
    ) or []
    if estado_pago not in ("", "pagado", "parcial", "pendiente"):
        raise HTTPException(
            status_code=400, detail="El estado de pago seleccionado no es válido."
        )
    if not es_admin:
        if not usuario["seller_id"]:
            raise HTTPException(status_code=403, detail="La cuenta no tiene vendedor asignado.")
        if vendedor_id is not None and vendedor_id != usuario["seller_id"]:
            raise HTTPException(status_code=403, detail="No puede consultar reportes de otros vendedores.")
        vendedor_id = usuario["seller_id"]
        historial_vendedor_id = None

    inicio_periodo, fin_periodo = _resolver_periodo_reporte(
        fecha, mes, fecha_inicio, fecha_fin
    )

    raw_ventas = venta_repo.obtener_reporte_ganancias(
        inicio_periodo, fin_periodo, vendedor_id
    ) or []
    
    (
        ventas_procesadas,
        total_bruto,
        total_comisiones,
        utilidad_antes_gastos,
    ) = procesar_reporte_ventas(raw_ventas)

    if historial_vendedor_id is not None or historial_sucursal_id is not None or estado_pago:
        historial_raw_ventas = venta_repo.obtener_reporte_ganancias(
            inicio_periodo,
            fin_periodo,
            vendedor_id,
            historial_vendedor_id,
            estado_pago or None,
            sucursal_venta_id=historial_sucursal_id,
        ) or []
        ventas_ids_historial = {venta[0] for venta in historial_raw_ventas}
        ventas_procesadas = [
            venta for venta in ventas_procesadas
            if venta["id"] in ventas_ids_historial
        ]

    total_ventas_historial = len(ventas_procesadas)
    total_precio_historial = sum(venta["vendido"] for venta in ventas_procesadas)
    total_utilidad_historial = sum(venta["utilidad"] for venta in ventas_procesadas)
    vendedor_comision_historial = historial_vendedor_id or vendedor_id
    total_comision_pagada_historial = 0.0
    if vendedor_comision_historial is not None:
        comision_asignada, total_comision_pagada_historial = (
            venta_repo.obtener_resumen_comisiones_vendedor(
                [venta["id"] for venta in ventas_procesadas],
                vendedor_comision_historial,
            )
        )
        total_comision_historial = max(
            comision_asignada - total_comision_pagada_historial, 0
        )
    else:
        total_comision_historial = sum(
            venta["comision"] for venta in ventas_procesadas
        )

    if es_admin:
        gastos = venta_repo.obtener_gastos(inicio_periodo, fin_periodo) or []
        total_gastos = sum(float(gasto[4]) for gasto in gastos)
        gastos_por_fecha = agrupar_gastos_por_fecha(gastos)
        fechas_reporte = [
            date.fromisoformat(str(venta[9])[:10]) for venta in raw_ventas
        ] + [grupo["fecha"] for grupo in gastos_por_fecha]
        fecha_inicio_gastos = inicio_periodo or (
            min(fechas_reporte) if fechas_reporte else None
        )
        fecha_fin_gastos = (
            fin_periodo - timedelta(days=1)
            if fin_periodo is not None
            else (max(fechas_reporte) if fechas_reporte else None)
        )
        dias_sin_gastos = listar_dias_sin_gastos(
            gastos_por_fecha, fecha_inicio_gastos, fecha_fin_gastos
        )
        total_utilidad = round(utilidad_antes_gastos - total_gastos, 2)
        vendedores = base_repo.execute_query(
            "SELECT id, name FROM seller WHERE state_id = 1 ORDER BY name",
            fetch=True,
        ) or []
        administradores = base_repo.execute_query(
            """
            SELECT id, username FROM app_users
            WHERE role = 'admin' AND state_id = 1
            ORDER BY username
            """,
            fetch=True,
        ) or []
    else:
        gastos = []
        gastos_por_fecha = []
        dias_sin_gastos = []
        total_gastos = 0
        total_utilidad = 0
        vendedores = []
        administradores = []
    vendedor_ids_activos = {vendedor[0] for vendedor in vendedores}
    if pago_vendedor_id is not None and pago_vendedor_id not in vendedor_ids_activos:
        raise HTTPException(
            status_code=400, detail="El vendedor del filtro de pagos no está activo."
        )
    vendedor_pago_seleccionado = (
        pago_vendedor_id
        if pago_vendedor_id is not None
        else (vendedores[0][0] if vendedores else None)
    )
    ventas_pendientes_pago = (
        venta_repo.obtener_ventas_pendientes_pago(
            vendedor_pago_seleccionado, inicio_periodo, fin_periodo
        ) or []
        if es_admin and vendedor_pago_seleccionado is not None else []
    )
    raw_reporte_vendedores = venta_repo.obtener_reporte_vendedores(
        inicio_periodo, fin_periodo, vendedor_id
    ) or []
    (
        reporte_vendedores,
        total_pagado_vendedores,
        total_pendiente_vendedores,
        total_comision_vendedores,
    ) = procesar_reporte_vendedores(raw_reporte_vendedores)

    # SOLUCIÓN INGENIERIL: Forzamos el contexto directamente a través del motor Jinja2 subyacente
    # Esto evita que Starlette intente procesar o mutar el diccionario en sus middlewares internos
    html_content = templates.env.get_template("dashboard.html").render(
        request=request,
        ventas=ventas_procesadas,
        total_bruto=round(total_bruto, 2),
        total_comisiones=round(total_comisiones, 2),
        utilidad_antes_gastos=round(utilidad_antes_gastos, 2),
        total_gastos=round(total_gastos, 2),
        total_utilidad=total_utilidad,
        gastos=gastos,
        gastos_por_fecha=gastos_por_fecha,
        dias_sin_gastos=dias_sin_gastos,
        dias_gastos_registrados=len(gastos_por_fecha),
        categorias_gastos=GASTOS_CATEGORIAS,
        reporte_vendedores=reporte_vendedores,
        total_pagado_vendedores=total_pagado_vendedores,
        total_pendiente_vendedores=total_pendiente_vendedores,
        total_comision_vendedores=total_comision_vendedores,
        total_ventas_historial=total_ventas_historial,
        total_precio_historial=total_precio_historial,
        total_comision_historial=total_comision_historial,
        total_comision_pagada_historial=total_comision_pagada_historial,
        total_utilidad_historial=total_utilidad_historial,
        vendedor_comision_historial=vendedor_comision_historial,
        vendedores=vendedores,
        filtro_fecha=fecha or "",
        filtro_mes=mes or "",
        filtro_fecha_inicio=fecha_inicio or "",
        filtro_fecha_fin=fecha_fin or "",
        filtro_todos=todos,
        vendedor_seleccionado=vendedor_id,
        historial_vendedor_seleccionado=historial_vendedor_id,
        sucursales_venta=sucursales_venta,
        historial_sucursal_seleccionada=historial_sucursal_id,
        estado_pago_seleccionado=estado_pago,
        filtro_aplicado=filtro_aplicado,
        administradores=administradores,
        ventas_pendientes_pago=ventas_pendientes_pago,
        vendedor_pago_seleccionado=vendedor_pago_seleccionado,
        pago_fecha_inicio=(
            inicio_periodo.isoformat() if inicio_periodo is not None else ""
        ),
        pago_fecha_fin=(
            (fin_periodo - timedelta(days=1)).isoformat()
            if fin_periodo is not None else ""
        ),
        existencias_bajas=existencias_bajas,
        fecha_hoy=fecha_actual_guatemala().isoformat(),
        usuario=usuario,
        es_admin=es_admin,
    )
    return HTMLResponse(content=html_content)


def _cargar_bodegas_alertas(base_repo, sucursal_id):
    sucursales = base_repo.execute_query(
        """
        SELECT id, code, description FROM branches
        WHERE branch_type = 'bodega' AND state_id = 1
        ORDER BY code
        """,
        fetch=True,
    ) or []
    if not sucursales:
        raise HTTPException(
            status_code=409, detail="No hay bodegas activas para consultar inventario."
        )

    sucursal_predeterminada = next(
        (sucursal[0] for sucursal in sucursales if sucursal[1] == "MERCADO"),
        sucursales[0][0],
    )
    if sucursal_id is None:
        sucursal_id = sucursal_predeterminada
    elif not any(sucursal[0] == sucursal_id for sucursal in sucursales):
        raise HTTPException(status_code=400, detail="La bodega seleccionada no está activa.")
    nombre_sucursal = next(
        sucursal[2] for sucursal in sucursales if sucursal[0] == sucursal_id
    )
    return sucursales, sucursal_id, nombre_sucursal


def _formatear_numero_alerta(valor):
    texto = format(Decimal(str(valor)).normalize(), "f")
    return texto.rstrip("0").rstrip(".") if "." in texto else texto


def _cargar_existencias_alertas(base_repo, sucursal_id):
    productos = base_repo.execute_query(
        """
        SELECT bp.id, p.id, c.name, p.code, p.description, bp.size_label,
               s.start_number, s.end_number, colors.id, colors.name
        FROM base_price bp
        JOIN products p ON p.id = bp.product_id
        JOIN companies c ON c.id = p.company_id
        JOIN sizes s ON s.label = bp.size_label
        LEFT JOIN product_colors pc ON pc.product_id = p.id
        LEFT JOIN colors ON colors.id = pc.color_id
        WHERE bp.state_id = 1 AND p.state_id = 1
          AND c.state_id = 1 AND s.state_id = 1
          AND NOT (
              LOWER(BTRIM(c.name)) = 'rebajado'
              AND LOWER(BTRIM(p.code)) = 'rebajado'
          )
        ORDER BY c.name, p.code, s.start_number, s.end_number,
                 bp.size_label, colors.name
        """,
        fetch=True,
    ) or []
    existencias_guardadas = []
    if productos:
        existencias_guardadas = base_repo.execute_query(
            """
            SELECT base_price_id, color_id, size_start, size_end, quantity
            FROM inventory_stock
            WHERE branch_id = %s AND base_price_id = ANY(%s)
            """,
            (sucursal_id, [producto[0] for producto in productos]),
            fetch=True,
        ) or []
    existencias_por_talla = {
        (base_price_id, color_id, size_start, size_end): cantidad
        for base_price_id, color_id, size_start, size_end, cantidad
        in existencias_guardadas
        if size_start is not None and size_end is not None
    }

    detalles = []
    for producto in productos:
        (
            base_price_id, producto_id, marca, codigo, descripcion, categoria,
            rango_inicio, rango_fin, color_id, color_nombre,
        ) = producto
        for size_start, size_end in inventory_size_buckets(rango_inicio, rango_fin):
            detalles.append(
                {
                    "producto_id": producto_id,
                    "color_id": color_id,
                    "marca": marca,
                    "codigo": codigo,
                    "descripcion": descripcion,
                    "categoria": categoria,
                    "categoria_inicio": rango_inicio,
                    "categoria_fin": rango_fin,
                    "size_start": size_start,
                    "size_end": size_end,
                    "color": color_nombre or "Sin color",
                    "cantidad": existencias_por_talla.get(
                        (base_price_id, color_id, size_start, size_end), 0
                    ),
                }
            )
    return detalles


def _parsear_numero_filtro_alertas(numero_filtro):
    numero_busqueda = rango_numero_busqueda = categoria_numero_busqueda = None
    if not numero_filtro:
        return numero_busqueda, rango_numero_busqueda, categoria_numero_busqueda

    partes_numero = numero_filtro.split("|")
    try:
        if len(partes_numero) == 3:
            categoria_numero_busqueda = (
                partes_numero[0],
                Decimal(partes_numero[1]),
                Decimal(partes_numero[2]),
            )
            if (
                not categoria_numero_busqueda[0]
                or not all(
                    numero.is_finite()
                    for numero in categoria_numero_busqueda[1:]
                )
                or categoria_numero_busqueda[1] > categoria_numero_busqueda[2]
            ):
                raise InvalidOperation
        elif len(partes_numero) == 2:
            rango_numero_busqueda = (
                Decimal(partes_numero[0]),
                Decimal(partes_numero[1]),
            )
            if (
                not all(numero.is_finite() for numero in rango_numero_busqueda)
                or rango_numero_busqueda[0] > rango_numero_busqueda[1]
            ):
                raise InvalidOperation
        elif len(partes_numero) == 1:
            numero_busqueda = Decimal(partes_numero[0])
            if not numero_busqueda.is_finite():
                raise InvalidOperation
        else:
            raise InvalidOperation
    except InvalidOperation:
        raise HTTPException(status_code=400, detail="El número seleccionado no es válido.")
    return numero_busqueda, rango_numero_busqueda, categoria_numero_busqueda


def _construir_matriz_existencias_alertas(detalles, alertas, filtros_numero):
    numero_busqueda, rango_numero_busqueda, categoria_numero_busqueda = filtros_numero
    claves_productos = {
        (item["producto_id"], item["color_id"]) for item in alertas
    }
    filas_matriz_fuente = [
        item for item in detalles
        if (item["producto_id"], item["color_id"]) in claves_productos
        and (
            categoria_numero_busqueda is None
            or (
                item["categoria"] == categoria_numero_busqueda[0]
                and item["categoria_inicio"] == categoria_numero_busqueda[1]
                and item["categoria_fin"] == categoria_numero_busqueda[2]
            )
        )
        and (
            rango_numero_busqueda is None
            or (
                item["size_start"] == rango_numero_busqueda[0]
                and item["size_end"] == rango_numero_busqueda[1]
            )
        )
        and (
            numero_busqueda is None
            or item["size_start"] <= numero_busqueda <= item["size_end"]
        )
    ]

    claves_columnas = {
        (
            item["categoria"],
            item["categoria_inicio"],
            item["categoria_fin"],
            item["size_start"],
            item["size_end"],
        )
        for item in filas_matriz_fuente
    }
    claves_columnas_ordenadas = sorted(
        claves_columnas,
        key=lambda clave: (
            clave[1],
            clave[2],
            clave[3],
            clave[4],
            str(clave[0]).casefold(),
        ),
    )
    columnas = [
        {
            "categoria": categoria,
            "categoria_inicio": _formatear_numero_alerta(inicio_categoria),
            "categoria_fin": _formatear_numero_alerta(fin_categoria),
            "size_start": inicio,
            "size_end": fin,
            "talla": (
                _formatear_numero_alerta(inicio)
                if inicio == fin
                else (
                    f"{_formatear_numero_alerta(inicio)}-"
                    f"{_formatear_numero_alerta(fin)}"
                )
            ),
        }
        for categoria, inicio_categoria, fin_categoria, inicio, fin
        in claves_columnas_ordenadas
    ]

    filas_por_producto = {}
    for item in filas_matriz_fuente:
        clave_producto = (item["producto_id"], item["color_id"])
        fila = filas_por_producto.setdefault(
            clave_producto,
            {
                "producto_id": item["producto_id"],
                "empresa": item["marca"],
                "codigo": item["codigo"],
                "descripcion": item["descripcion"],
                "color": item["color"],
                "existencias": {},
            },
        )
        clave_columna = (
            item["categoria"],
            item["categoria_inicio"],
            item["categoria_fin"],
            item["size_start"],
            item["size_end"],
        )
        fila["existencias"][clave_columna] = item["cantidad"]

    filas = []
    for fila in sorted(
        filas_por_producto.values(),
        key=lambda item: (
            item["empresa"].casefold(),
            str(item["codigo"]).casefold(),
            item["color"].casefold(),
        ),
    ):
        cantidades = [
            fila["existencias"].get(clave_columna)
            for clave_columna in claves_columnas_ordenadas
        ]
        filas.append(
            {
                **fila,
                "cantidades": cantidades,
                "total": sum(cantidad for cantidad in cantidades if cantidad is not None),
            }
        )
    totales_columnas = [
        sum(fila["cantidades"][indice] or 0 for fila in filas)
        for indice in range(len(columnas))
    ]
    return columnas, filas, totales_columnas


def _separar_matriz_alertas_por_empresa(columnas, filas):
    empresas = sorted({fila["empresa"] for fila in filas}, key=str.casefold)
    secciones = []
    for empresa in empresas:
        filas_empresa = [
            fila for fila in filas if fila["empresa"] == empresa
        ]
        rangos_por_producto = {}
        for fila in filas_empresa:
            rangos = {
                (
                    columnas[indice]["categoria"],
                    columnas[indice]["categoria_inicio"],
                    columnas[indice]["categoria_fin"],
                )
                for indice, cantidad in enumerate(fila["cantidades"])
                if cantidad is not None
            }
            rangos_por_producto.setdefault(fila["producto_id"], set()).update(rangos)
        rangos_por_producto = {
            producto_id: tuple(
                sorted(
                    rangos,
                    key=lambda rango: (
                        Decimal(rango[1]),
                        Decimal(rango[2]),
                        str(rango[0]).casefold(),
                    ),
                )
            )
            for producto_id, rangos in rangos_por_producto.items()
        }

        grupos_rangos = []
        firmas_rangos = sorted(
            set(rangos_por_producto.values()),
            key=lambda firma: tuple(
                (Decimal(rango[1]), Decimal(rango[2]), str(rango[0]).casefold())
                for rango in firma
            ),
        )
        for firma in firmas_rangos:
            codigos_en_grupo = {
                producto_id
                for producto_id, rangos in rangos_por_producto.items()
                if rangos == firma
            }
            indices_columnas = [
                indice
                for indice, columna in enumerate(columnas)
                if (
                    columna["categoria"],
                    columna["categoria_inicio"],
                    columna["categoria_fin"],
                ) in firma
            ]
            columnas_grupo = [columnas[indice] for indice in indices_columnas]
            filas_grupo = []
            for fila in filas_empresa:
                if fila["producto_id"] not in codigos_en_grupo:
                    continue
                cantidades = [
                    fila["cantidades"][indice] for indice in indices_columnas
                ]
                filas_grupo.append(
                    {
                        **fila,
                        "cantidades": cantidades,
                        "total": sum(
                            cantidad for cantidad in cantidades
                            if cantidad is not None
                        ),
                    }
                )
            totales_columnas = [
                sum(fila["cantidades"][indice] or 0 for fila in filas_grupo)
                for indice in range(len(columnas_grupo))
            ]
            titulo_rangos = ", ".join(
                f"{categoria} [{inicio}-{fin}]"
                for categoria, inicio, fin in firma
            )
            grupos_rangos.append(
                {
                    "rango_titulo": titulo_rangos,
                    "columnas": columnas_grupo,
                    "filas": filas_grupo,
                    "totales_columnas": totales_columnas,
                    "total": sum(fila["total"] for fila in filas_grupo),
                }
            )
        secciones.append(
            {
                "empresa": empresa,
                "grupos_rangos": grupos_rangos,
                "total": sum(grupo["total"] for grupo in grupos_rangos),
            }
        )
    return secciones


def _preparar_contexto_alertas(
    base_repo,
    sucursal_id,
    empresa_filtro,
    codigo_filtro,
    numero_filtro,
    color_filtro,
):
    sucursales, sucursal_id, sucursal_nombre = _cargar_bodegas_alertas(
        base_repo, sucursal_id
    )
    detalles_existencias = _cargar_existencias_alertas(base_repo, sucursal_id)
    empresas = sorted({item["marca"] for item in detalles_existencias})
    empresa_filtro = empresa_filtro.strip()
    codigo_filtro = codigo_filtro.strip()
    numero_filtro = numero_filtro.strip()
    color_filtro = color_filtro.strip()
    if empresa_filtro and empresa_filtro not in empresas:
        raise HTTPException(status_code=400, detail="La empresa seleccionada no está activa.")

    filtros_numero = _parsear_numero_filtro_alertas(numero_filtro)
    numero_busqueda, rango_numero_busqueda, categoria_numero_busqueda = filtros_numero

    def coincide_numero(item):
        return (
            (
                categoria_numero_busqueda is None
                or (
                    item["categoria"] == categoria_numero_busqueda[0]
                    and item["categoria_inicio"] == categoria_numero_busqueda[1]
                    and item["categoria_fin"] == categoria_numero_busqueda[2]
                )
            )
            and (
                rango_numero_busqueda is None
                or (
                    item["size_start"] == rango_numero_busqueda[0]
                    and item["size_end"] == rango_numero_busqueda[1]
                )
            )
            and (
                numero_busqueda is None
                or item["size_start"] <= numero_busqueda <= item["size_end"]
            )
        )

    def coincide_producto(item):
        return (
            (not empresa_filtro or item["marca"] == empresa_filtro)
            and (not codigo_filtro or item["codigo"] == codigo_filtro)
            and (
                not color_filtro
                or item["color"].casefold() == color_filtro.casefold()
            )
        )

    alertas_disponibles = [
        item for item in detalles_existencias if item["cantidad"] <= 1
    ]
    alertas = [
        item for item in alertas_disponibles
        if coincide_producto(item) and coincide_numero(item)
    ]
    columnas, filas, totales_columnas = _construir_matriz_existencias_alertas(
        detalles_existencias, alertas, filtros_numero
    )
    secciones = _separar_matriz_alertas_por_empresa(columnas, filas)
    opciones_filtros = [
        {
            "empresa": item["marca"],
            "codigo": item["codigo"],
            "categoria": item["categoria"],
            "categoria_inicio": _formatear_numero_alerta(item["categoria_inicio"]),
            "categoria_fin": _formatear_numero_alerta(item["categoria_fin"]),
            "color": item["color"],
        }
        for item in alertas_disponibles
    ]
    filtros_pdf = []
    if empresa_filtro:
        filtros_pdf.append(f"Empresa: {empresa_filtro}")
    if codigo_filtro:
        filtros_pdf.append(f"Código: {codigo_filtro}")
    if categoria_numero_busqueda is not None:
        filtros_pdf.append(
            "Rango: "
            f"{categoria_numero_busqueda[0]} "
            f"[{_formatear_numero_alerta(categoria_numero_busqueda[1])}-"
            f"{_formatear_numero_alerta(categoria_numero_busqueda[2])}]"
        )
    if color_filtro:
        filtros_pdf.append(f"Color: {color_filtro}")

    return {
        "sucursales": sucursales,
        "sucursal_id": sucursal_id,
        "sucursal_seleccionada": sucursal_id,
        "sucursal_nombre": sucursal_nombre,
        "empresas": empresas,
        "empresa_filtro": empresa_filtro,
        "codigo_filtro": codigo_filtro,
        "numero_filtro": numero_filtro,
        "color_filtro": color_filtro,
        "alertas": alertas,
        "opciones_filtros": opciones_filtros,
        "secciones": secciones,
        "filas": filas,
        "totales_columnas": totales_columnas,
        "total_general": sum(fila["total"] for fila in filas),
        "filtros_pdf": filtros_pdf,
    }


@router.get("/inventario/alertas")
def mostrar_alertas_inventario(
    request: Request,
    sucursal_id: int = None,
    empresa_filtro: str = "",
    codigo_filtro: str = "",
    numero_filtro: str = "",
    color_filtro: str = "",
    base_repo: CatalogRepositoryPort = Depends(get_catalog_repo),
    usuario=Depends(usuario_actual),
):
    contexto = _preparar_contexto_alertas(
        base_repo,
        sucursal_id,
        empresa_filtro,
        codigo_filtro,
        numero_filtro,
        color_filtro,
    )
    pdf_url = "/inventario/alertas/pdf?" + urlencode(
        {
            "sucursal_id": contexto["sucursal_id"],
            "empresa_filtro": contexto["empresa_filtro"],
            "codigo_filtro": contexto["codigo_filtro"],
            "numero_filtro": contexto["numero_filtro"],
            "color_filtro": contexto["color_filtro"],
        }
    )
    return HTMLResponse(
        content=templates.env.get_template("alertas_inventario.html").render(
            request=request,
            **contexto,
            alertas_count=len(contexto["alertas"]),
            pdf_url=pdf_url,
            usuario=usuario,
            es_admin=usuario["role"] == "admin",
        )
    )


@router.get("/inventario/alertas/pdf")
def descargar_alertas_inventario_pdf(
    sucursal_id: int = None,
    empresa_filtro: str = "",
    codigo_filtro: str = "",
    numero_filtro: str = "",
    color_filtro: str = "",
    base_repo: CatalogRepositoryPort = Depends(get_catalog_repo),
    usuario=Depends(usuario_actual),
):
    contexto = _preparar_contexto_alertas(
        base_repo,
        sucursal_id,
        empresa_filtro,
        codigo_filtro,
        numero_filtro,
        color_filtro,
    )
    pdf = crear_pdf_reporte_alertas_inventario(
        contexto["secciones"],
        contexto["sucursal_nombre"],
        contexto["filtros_pdf"],
    )
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={
            "Content-Disposition": 'attachment; filename="alertas-inventario.pdf"'
        },
    )


@router.get("/ventas/historial/tabla")
def filtrar_historial_ventas(
    fecha: str = "",
    mes: str = "",
    fecha_inicio: str = "",
    fecha_fin: str = "",
    todos: bool = False,
    vendedor_id: int = None,
    historial_vendedor_id: int = None,
    historial_sucursal_id: int = None,
    estado_pago: str = "",
    historial_fecha_inicio: str = "",
    historial_fecha_fin: str = "",
    busqueda: str = "",
    venta_repo: SalesRepositoryPort = Depends(get_venta_repo),
    base_repo: CatalogRepositoryPort = Depends(get_catalog_repo),
    usuario=Depends(usuario_actual),
):
    es_admin = usuario["role"] == "admin"
    if not es_admin:
        if not usuario["seller_id"]:
            raise HTTPException(
                status_code=403, detail="La cuenta no tiene vendedor asignado."
            )
        if vendedor_id is not None and vendedor_id != usuario["seller_id"]:
            raise HTTPException(
                status_code=403,
                detail="No puede consultar reportes de otros vendedores.",
            )
        vendedor_id = usuario["seller_id"]
        historial_vendedor_id = None

    if estado_pago not in ("", "pagado", "parcial", "pendiente"):
        raise HTTPException(
            status_code=400, detail="El estado de pago seleccionado no es válido."
        )
    sucursales_venta = _cargar_sucursales_venta(base_repo)
    if historial_sucursal_id is not None and not any(
        sucursal[0] == historial_sucursal_id for sucursal in sucursales_venta
    ):
        raise HTTPException(
            status_code=400, detail="La sucursal de venta seleccionada no es válida."
        )
    inicio_periodo, fin_periodo = _resolver_periodo_reporte(
        fecha, mes, fecha_inicio, fecha_fin
    )

    if bool(historial_fecha_inicio) != bool(historial_fecha_fin):
        raise HTTPException(
            status_code=400,
            detail="Seleccione ambas fechas para filtrar el historial.",
        )
    if len(busqueda) > 100:
        raise HTTPException(
            status_code=400, detail="La búsqueda no puede superar 100 caracteres."
        )
    try:
        if historial_fecha_inicio:
            inicio_historial = date.fromisoformat(historial_fecha_inicio)
            fin_historial = date.fromisoformat(historial_fecha_fin)
            if inicio_historial > fin_historial:
                raise HTTPException(
                    status_code=400,
                    detail="La fecha inicial no puede ser posterior a la fecha final.",
                )
            inicio_periodo = inicio_historial
            fin_periodo = fin_historial + timedelta(days=1)
    except (ValueError, OverflowError):
        raise HTTPException(
            status_code=400, detail="El rango de fechas del historial no es válido."
        )

    raw_ventas = []
    if inicio_periodo is None or fin_periodo is None or inicio_periodo < fin_periodo:
        raw_ventas = venta_repo.obtener_reporte_ganancias(
            inicio_periodo,
            fin_periodo,
            vendedor_id,
            historial_vendedor_id,
            estado_pago or None,
            busqueda.strip() or None,
            sucursal_venta_id=historial_sucursal_id,
        ) or []

    ventas_procesadas, _, _, _ = procesar_reporte_ventas(raw_ventas)
    total_ventas_historial = len(ventas_procesadas)
    total_precio_historial = sum(venta["vendido"] for venta in ventas_procesadas)
    total_utilidad_historial = sum(venta["utilidad"] for venta in ventas_procesadas)
    vendedor_comision_historial = historial_vendedor_id or vendedor_id
    total_comision_pagada_historial = 0.0
    if vendedor_comision_historial is not None:
        comision_asignada, total_comision_pagada_historial = (
            venta_repo.obtener_resumen_comisiones_vendedor(
                [venta["id"] for venta in ventas_procesadas],
                vendedor_comision_historial,
            )
        )
        total_comision_historial = max(
            comision_asignada - total_comision_pagada_historial, 0
        )
    else:
        total_comision_historial = sum(
            venta["comision"] for venta in ventas_procesadas
        )

    return HTMLResponse(
        content=templates.env.get_template(
            "partials/historial_ventas_tabla.html"
        ).render(
            ventas=ventas_procesadas,
            total_ventas_historial=total_ventas_historial,
            total_precio_historial=total_precio_historial,
            total_comision_historial=total_comision_historial,
            total_comision_pagada_historial=total_comision_pagada_historial,
            total_utilidad_historial=total_utilidad_historial,
            vendedor_comision_historial=vendedor_comision_historial,
            es_admin=es_admin,
            filtro_fecha=fecha,
            filtro_mes=mes,
            filtro_fecha_inicio=fecha_inicio,
            filtro_fecha_fin=fecha_fin,
            filtro_todos=todos,
            vendedor_seleccionado=vendedor_id,
        )
    )


@router.get("/formularios")
def mostrar_formularios(
    request: Request,
    marca_filtro: str = "",
    codigo_filtro: str = "",
    busqueda_filtro: str = "",
    duplicado_id: int = None,
    base_repo: CatalogRepositoryPort = Depends(get_catalog_repo),
    usuario_repo: UserRepositoryPort = Depends(get_usuario_repo),
    usuario=Depends(administrador_actual),
):
    marca_filtro = marca_filtro.strip()
    marca_filtro_id = None
    if marca_filtro:
        try:
            marca_filtro_id = int(marca_filtro)
        except ValueError:
            raise HTTPException(status_code=400, detail="La marca seleccionada no es válida.")
    codigo_filtro = codigo_filtro.strip()
    busqueda_filtro = busqueda_filtro.strip()
    productos_catalogo = []
    filtros_catalogo_aplicados = bool(
        marca_filtro_id or codigo_filtro or busqueda_filtro
    )
    if filtros_catalogo_aplicados:
        condiciones = []
        parametros = []
        if marca_filtro_id:
            condiciones.append("c.id = %s")
            parametros.append(marca_filtro_id)
        if codigo_filtro:
            condiciones.append("p.code ILIKE %s")
            parametros.append(f"%{codigo_filtro}%")
        if busqueda_filtro:
            condiciones.append(
                "(c.name ILIKE %s OR p.code ILIKE %s OR p.description ILIKE %s)"
            )
            termino = f"%{busqueda_filtro}%"
            parametros.extend((termino, termino, termino))
        if duplicado_id:
            parametros.append(duplicado_id)
        productos_catalogo = base_repo.execute_query(
            f"""
            SELECT bp.id, p.id, c.id, c.name, p.code, bp.size_label,
                   s.start_number, s.end_number, bp.cost_without_discount,
                   bp.cost_with_discount, bp.sale_price_suggested,
                   COALESCE(bp.state_id, p.state_id),
                   p.description,
                   ARRAY(
                       SELECT pc.color_id
                       FROM product_colors pc
                       WHERE pc.product_id = p.id
                       ORDER BY pc.color_id
                   )
            FROM products p
            JOIN companies c ON c.id = p.company_id
            LEFT JOIN base_price bp ON bp.product_id = p.id
            LEFT JOIN sizes s ON bp.size_label = s.label
            WHERE ({" AND ".join(condiciones)})
            {"OR bp.id = %s" if duplicado_id else ""}
            ORDER BY c.name, p.code, bp.size_label, bp.id
            """,
            tuple(parametros),
            fetch=True,
        ) or []
    tallas = base_repo.execute_query(
        """
        SELECT label, start_number || ' - ' || end_number
        FROM sizes
        ORDER BY label
        """,
        fetch=True
    ) or []
    tallas_catalogo = base_repo.execute_query(
        """
        SELECT label, start_number || ' - ' || end_number, state_id
        FROM sizes
        ORDER BY label
        """,
        fetch=True,
    ) or []
    estados = [(1, "Activo"), (2, "Inactivo")]
    empresas = base_repo.execute_query(
        "SELECT id, name FROM companies WHERE state_id = 1 ORDER BY name",
        fetch=True,
    ) or []
    empresas_catalogo = base_repo.execute_query(
        "SELECT id, name FROM companies ORDER BY name",
        fetch=True,
    ) or []
    colores = base_repo.execute_query(
        "SELECT id, name FROM colors ORDER BY name",
        fetch=True,
    ) or []
    productos_asignacion_colores = base_repo.execute_query(
        """
        SELECT p.id, c.name, p.code, p.description,
               ARRAY(
                   SELECT pc.color_id
                   FROM product_colors pc
                   WHERE pc.product_id = p.id
                   ORDER BY pc.color_id
               )
        FROM products p
        JOIN companies c ON c.id = p.company_id
        ORDER BY c.name, p.code
        """,
        fetch=True,
    ) or []
    productos_para_colores = [
        {
            "id": producto[0],
            "label": f"{producto[1]} · {producto[2]}"
            + (f" — {producto[3]}" if producto[3] else ""),
            "color_ids": producto[4],
        }
        for producto in productos_asignacion_colores
    ]
    tallas_activas = base_repo.execute_query(
        """
        SELECT label, start_number || ' - ' || end_number
        FROM sizes
        WHERE state_id = 1
        ORDER BY label
        """,
        fetch=True,
    ) or []
    usuarios = usuario_repo.listar_usuarios() or []
    vendedores_disponibles = usuario_repo.listar_vendedores() or []
    vendedores_catalogo = base_repo.execute_query(
        "SELECT id, code, name, state_id FROM seller ORDER BY name",
        fetch=True,
    ) or []

    # Usamos .render() directo para saltarnos el middleware conflictivo de Starlette
    html_content = templates.env.get_template("formularios.html").render(
        request=request,
        productos_catalogo=productos_catalogo,
        marca_filtro=marca_filtro_id,
        codigo_filtro=codigo_filtro,
        busqueda_filtro=busqueda_filtro,
        filtros_catalogo_aplicados=filtros_catalogo_aplicados,
        duplicado_id=duplicado_id,
        tallas=tallas_activas,
        tallas_catalogo=tallas_catalogo,
        estados=estados,
        empresas=empresas,
        empresas_catalogo=empresas_catalogo,
        colores=colores,
        productos_para_colores=productos_para_colores,
        es_admin=True,
        usuario=usuario,
        usuarios=usuarios,
        vendedores_disponibles=vendedores_disponibles,
        vendedores_catalogo=vendedores_catalogo,
    )
    return HTMLResponse(content=html_content)

@router.get("/inventario")
def mostrar_inventario(
    request: Request,
    busqueda: str = "",
    producto_id: str = "",
    color_filtro: str = "",
    sucursal_id: int = None,
    rango_filtro: str = "",
    empresa_id: str = "",
    base_repo: CatalogRepositoryPort = Depends(get_catalog_repo),
    usuario=Depends(administrador_actual),
):
    busqueda = busqueda.strip()
    producto_id = _entero_filtro(producto_id, "producto")
    empresa_id = _entero_filtro(empresa_id, "empresa")
    sucursales = base_repo.execute_query(
        """
        SELECT id, code, description FROM branches
        WHERE branch_type = 'bodega' AND state_id = 1 ORDER BY code
        """,
        fetch=True,
    ) or []
    if not sucursales:
        raise HTTPException(
            status_code=409, detail="No hay sucursales activas para consultar inventario."
        )
    sucursal_predeterminada = next(
        (sucursal[0] for sucursal in sucursales if sucursal[1] == "MERCADO"),
        sucursales[0][0],
    )
    if sucursal_id is None:
        sucursal_id = sucursal_predeterminada
    elif not any(sucursal[0] == sucursal_id for sucursal in sucursales):
        raise HTTPException(status_code=400, detail="La sucursal seleccionada no está activa.")
    sucursal_nombre = next(
        sucursal[2] for sucursal in sucursales if sucursal[0] == sucursal_id
    )

    empresas = base_repo.execute_query(
        """
        SELECT id, name FROM companies
        WHERE state_id = 1
        ORDER BY name
        """,
        fetch=True,
    ) or []
    if empresa_id is not None and not any(
        empresa[0] == empresa_id for empresa in empresas
    ):
        raise HTTPException(status_code=400, detail="La empresa seleccionada no está activa.")

    productos_catalogo = base_repo.execute_query(
        """
        SELECT DISTINCT p.id, c.id, c.name, p.code, p.description
        FROM products p
        JOIN companies c ON c.id = p.company_id
        JOIN base_price bp ON bp.product_id = p.id
        JOIN sizes s ON s.label = bp.size_label
        WHERE bp.state_id = 1 AND p.state_id = 1
          AND c.state_id = 1 AND s.state_id = 1
        ORDER BY c.name, p.code
        """,
        fetch=True,
    ) or []
    colores_por_producto = {}
    relaciones_colores = base_repo.execute_query(
        """
        SELECT DISTINCT pc.product_id, colors.id, colors.name
        FROM product_colors pc
        JOIN products p ON p.id = pc.product_id
        JOIN colors ON colors.id = pc.color_id
        WHERE p.state_id = 1
        ORDER BY pc.product_id, colors.name
        """,
        fetch=True,
    ) or []
    for product_id_color, color_id, nombre_color in relaciones_colores:
        colores_por_producto.setdefault(product_id_color, []).append(
            {"id": color_id, "name": nombre_color}
        )

    rangos_por_producto = {}
    relaciones_rangos = base_repo.execute_query(
        """
        SELECT DISTINCT bp.product_id, bp.size_label,
               s.start_number, s.end_number
        FROM base_price bp
        JOIN products p ON p.id = bp.product_id
        JOIN sizes s ON s.label = bp.size_label
        WHERE bp.state_id = 1 AND p.state_id = 1 AND s.state_id = 1
        ORDER BY bp.product_id, s.start_number, s.end_number, bp.size_label
        """,
        fetch=True,
    ) or []
    for product_id_rango, size_label, rango_inicio, rango_fin in relaciones_rangos:
        rangos_por_producto.setdefault(product_id_rango, []).append(
            {
                "value": size_label,
                "label": f"{size_label} ({rango_inicio}–{rango_fin})",
            }
        )

    producto_ids_activos = {producto[0] for producto in productos_catalogo}
    if producto_id is not None and producto_id not in producto_ids_activos:
        raise HTTPException(status_code=404, detail="El producto seleccionado no está activo.")
    empresa_por_producto = {
        producto[0]: producto[1] for producto in productos_catalogo
    }
    if (
        producto_id is not None
        and empresa_id is not None
        and empresa_por_producto[producto_id] != empresa_id
    ):
        raise HTTPException(
            status_code=400,
            detail="El producto seleccionado no pertenece a la empresa indicada.",
        )
    if producto_id is None and (color_filtro or rango_filtro):
        raise HTTPException(
            status_code=400,
            detail="Seleccione un producto antes de filtrar por color o rango.",
        )
    if producto_id is not None and color_filtro:
        colores_del_producto = colores_por_producto.get(producto_id, [])
        if color_filtro == "sin_color":
            if colores_del_producto:
                raise HTTPException(
                    status_code=400, detail="El producto seleccionado tiene colores asignados."
                )
        else:
            try:
                color_filtro_id = int(color_filtro)
            except ValueError:
                raise HTTPException(
                    status_code=400, detail="El color seleccionado no es válido."
                )
            if not any(color["id"] == color_filtro_id for color in colores_del_producto):
                raise HTTPException(
                    status_code=400, detail="El color no está asignado al producto seleccionado."
                )

    condiciones = [
        "bp.state_id = 1",
        "p.state_id = 1",
        "c.state_id = 1",
        "s.state_id = 1",
    ]
    parametros = []
    if producto_id is not None:
        condiciones.append("p.id = %s")
        parametros.append(producto_id)
    if empresa_id is not None:
        condiciones.append("c.id = %s")
        parametros.append(empresa_id)
    if busqueda:
        condiciones.append(
            "(c.name ILIKE %s OR p.code ILIKE %s "
            "OR COALESCE(p.description, '') ILIKE %s)"
        )
        parametros.extend([f"%{busqueda}%"] * 3)
    if color_filtro == "sin_color":
        condiciones.append("colors.id IS NULL")
    elif color_filtro:
        condiciones.append("colors.id = %s")
        parametros.append(int(color_filtro))
    productos = base_repo.execute_query(
        f"""
        SELECT bp.id, c.name, p.code, p.description, bp.size_label,
               s.start_number, s.end_number, colors.id, colors.name
        FROM base_price bp
        JOIN products p ON p.id = bp.product_id
        JOIN companies c ON c.id = p.company_id
        JOIN sizes s ON s.label = bp.size_label
        LEFT JOIN product_colors pc ON pc.product_id = p.id
        LEFT JOIN colors ON colors.id = pc.color_id
        WHERE {" AND ".join(condiciones)}
        ORDER BY c.name, p.code, s.start_number, s.end_number,
                 bp.size_label, colors.name
        """,
        tuple(parametros),
        fetch=True,
    ) or []
    rangos_disponibles = {
        rango["value"] for rango in rangos_por_producto.get(producto_id, [])
    }
    if rango_filtro and rango_filtro not in rangos_disponibles:
        raise HTTPException(
            status_code=400,
            detail="El rango seleccionado no corresponde al producto.",
        )
    if rango_filtro:
        productos = [
            producto for producto in productos
            if producto[4] == rango_filtro
        ]

    existencias_guardadas = []
    if productos:
        existencias_guardadas = base_repo.execute_query(
            """
            SELECT base_price_id, branch_id, color_id,
                   size_start, size_end, quantity
            FROM inventory_stock
            WHERE branch_id = %s AND base_price_id = ANY(%s)
            """,
            (sucursal_id, [producto[0] for producto in productos]),
            fetch=True,
        ) or []
    existencias_por_talla = {}
    existencias_sin_talla = {}
    for (
        base_price_id, stock_sucursal_id, color_id,
        size_start, size_end, cantidad,
    ) in existencias_guardadas:
        clave_producto = (base_price_id, stock_sucursal_id, color_id)
        if size_start is None or size_end is None:
            existencias_sin_talla[clave_producto] = cantidad
        else:
            existencias_por_talla[
                (base_price_id, stock_sucursal_id, color_id, size_start, size_end)
            ] = cantidad

    existencias = []
    for producto in productos:
        (
            base_price_id, marca, codigo, descripcion, categoria,
            rango_inicio, rango_fin, color_id, color_nombre,
        ) = producto
        clave_producto = (base_price_id, sucursal_id, color_id)
        tallas = inventory_size_buckets(rango_inicio, rango_fin)
        for indice, (size_start, size_end) in enumerate(tallas):
            existencias.append(
                {
                    "base_price_id": base_price_id,
                    "sucursal_id": sucursal_id,
                    "marca": marca,
                    "codigo": codigo,
                    "descripcion": descripcion,
                    "categoria": categoria,
                    "size_start": size_start,
                    "size_end": size_end,
                    "color_id": color_id,
                    "color": color_nombre,
                    "cantidad": existencias_por_talla.get(
                        (
                            base_price_id, sucursal_id, color_id,
                            size_start, size_end,
                        ),
                        0,
                    ),
                    "cantidad_sin_talla": (
                        existencias_sin_talla.get(clave_producto, 0)
                        if indice == 0 else 0
                    ),
                }
            )
    total_sin_talla = sum(item["cantidad_sin_talla"] for item in existencias)
    productos_para_selector = [
        {
            "id": producto[0],
            "empresa_id": producto[1],
            "label": f"{producto[2]} · {producto[3]}"
            + (f" — {producto[4]}" if producto[4] else ""),
            "search": f"{producto[2]} {producto[3]} {producto[4] or ''}",
        }
        for producto in productos_catalogo
    ]
    return HTMLResponse(
        content=templates.env.get_template("inventario.html").render(
            request=request,
            existencias=existencias,
            productos=productos_para_selector,
            empresas=empresas,
            empresa_seleccionada=empresa_id,
            colores_por_producto=colores_por_producto,
            rangos_por_producto=rangos_por_producto,
            sucursales=sucursales,
            sucursal_seleccionada=sucursal_id,
            sucursal_nombre=sucursal_nombre,
            producto_seleccionado=producto_id,
            busqueda=busqueda,
            color_filtro=color_filtro,
            rango_filtro=rango_filtro,
            total_sin_talla=total_sin_talla,
            usuario=usuario,
            es_admin=True,
        )
    )

@router.get("/muestras/asignar")
def mostrar_asignacion_muestras(
    request: Request,
    origen_id: int = None,
    destino_id: int = None,
    bodega_id: int = None,
    asignadas: int = 0,
    base_repo: CatalogRepositoryPort = Depends(get_catalog_repo),
    usuario=Depends(administrador_actual),
):
    ubicaciones = base_repo.execute_query(
        """
        SELECT id, code, description, branch_type
        FROM branches
        WHERE branch_type IN ('bodega', 'venta') AND state_id = 1
        ORDER BY CASE branch_type WHEN 'bodega' THEN 0 ELSE 1 END, code
        """,
        fetch=True,
    ) or []
    bodegas = [ubicacion for ubicacion in ubicaciones if ubicacion[3] == "bodega"]
    if not bodegas:
        raise HTTPException(
            status_code=409,
            detail="Se necesita al menos una bodega activa para asignar muestras.",
        )
    if len(ubicaciones) < 2:
        raise HTTPException(
            status_code=409,
            detail="Se necesita otra ubicación activa para asignar o trasladar productos.",
        )
    if origen_id is None:
        origen_id = bodega_id if bodega_id is not None else next(
            (
                bodega[0] for bodega in bodegas
                if bodega[1] == "MERCADO"
            ),
            bodegas[0][0],
        )
    bodega_ids = {bodega[0] for bodega in bodegas}
    if origen_id not in bodega_ids:
        raise HTTPException(
            status_code=400,
            detail="El origen debe ser una bodega activa.",
        )
    ubicacion_ids = {ubicacion[0] for ubicacion in ubicaciones}
    destinos_disponibles = [
        ubicacion for ubicacion in ubicaciones if ubicacion[0] != origen_id
    ]
    if destino_id is None:
        destino_id = next(
            (
                ubicacion[0] for ubicacion in destinos_disponibles
                if ubicacion[3] == "venta"
            ),
            destinos_disponibles[0][0],
        )
    elif destino_id not in ubicacion_ids or destino_id == origen_id:
        raise HTTPException(
            status_code=400,
            detail="Seleccione una ubicación de destino activa y diferente del origen.",
        )

    productos = base_repo.execute_query(
        """
        SELECT bp.id, c.id, c.name, p.code, p.description,
               s.start_number, s.end_number, colors.id, colors.name
        FROM base_price bp
        JOIN products p ON p.id = bp.product_id
        JOIN companies c ON c.id = p.company_id
        JOIN sizes s ON s.label = bp.size_label
        LEFT JOIN product_colors pc ON pc.product_id = p.id
        LEFT JOIN colors ON colors.id = pc.color_id
        WHERE bp.state_id = 1 AND p.state_id = 1
          AND c.state_id = 1 AND s.state_id = 1
        ORDER BY c.name, p.code, s.start_number, s.end_number,
                 bp.size_label, colors.name
        """,
        fetch=True,
    ) or []
    opciones = []
    empresas_filtro = {}
    existencias_por_producto = {}
    if productos:
        existencias_por_ubicacion = base_repo.execute_query(
            """
            SELECT base_price_id, branch_id, color_id,
                   size_start, size_end, quantity
            FROM inventory_stock
            WHERE branch_id = ANY(%s)
              AND base_price_id = ANY(%s)
              AND size_start IS NOT NULL AND size_end IS NOT NULL
            """,
            (
                [ubicacion[0] for ubicacion in ubicaciones],
                list({producto[0] for producto in productos}),
            ),
            fetch=True,
        ) or []
        for (
            base_price_id, branch_stock_id, stock_color_id,
            stock_size_start, stock_size_end, quantity,
        ) in existencias_por_ubicacion:
            clave_stock = (
                base_price_id, stock_color_id, stock_size_start, stock_size_end
            )
            existencias_por_producto.setdefault(clave_stock, {})[
                str(branch_stock_id)
            ] = quantity

    for (
        base_price_id, empresa_id, empresa, codigo, descripcion,
        rango_inicio, rango_fin, color_id, color,
    ) in productos:
        empresas_filtro[empresa_id] = empresa
        rango_valor = f"{rango_inicio}-{rango_fin}"
        color_valor = str(color_id) if color_id is not None else "sin_color"
        for size_start, size_end in inventory_size_buckets(rango_inicio, rango_fin):
            token = "|".join(
                (
                    str(base_price_id),
                    str(color_id) if color_id is not None else "",
                    str(size_start),
                    str(size_end),
                )
            )
            talla = (
                str(size_start)
                if size_start == size_end
                else f"{size_start}-{size_end}"
            )
            etiqueta = f"{empresa} · {codigo}"
            if descripcion:
                etiqueta += f" · {descripcion}"
            etiqueta += f" · Talla {talla} · {color or 'Sin color'}"
            opciones.append(
                {
                    "token": token,
                    "etiqueta": etiqueta,
                    "empresa_id": empresa_id,
                    "codigo": codigo.casefold(),
                    "codigo_label": codigo,
                    "descripcion": (descripcion or "").casefold(),
                    "descripcion_label": descripcion or "",
                    "rango": rango_valor,
                    "color_id": color_valor,
                    "color_label": color or "Sin color",
                    "stock_por_ubicacion": existencias_por_producto.get(
                        (base_price_id, color_id, size_start, size_end), {}
                    ),
                }
            )

    return HTMLResponse(
        content=templates.env.get_template("asignar_muestras.html").render(
            request=request,
            ubicaciones=ubicaciones,
            bodegas=bodegas,
            origen_seleccionado=origen_id,
            destino_seleccionado=destino_id,
            opciones=opciones,
            empresas_filtro=sorted(empresas_filtro.items(), key=lambda item: item[1]),
            asignadas=asignadas,
            usuario=usuario,
            es_admin=True,
        )
    )

@router.post("/muestras/asignar")
def asignar_muestras(
    origen_id: int = Form(..., ge=1),
    destino_id: int = Form(..., ge=1),
    referencias: list[str] = Form([]),
    cantidades: list[str] = Form([]),
    base_repo: CatalogRepositoryPort = Depends(get_catalog_repo),
    usuario=Depends(administrador_actual),
):
    if len(referencias) != len(cantidades):
        raise HTTPException(
            status_code=400,
            detail="Los productos y las cantidades no coinciden.",
        )

    items = []
    for referencia, cantidad_texto in zip(referencias, cantidades):
        try:
            base_price_texto, color_texto, inicio_texto, fin_texto = referencia.split("|")
            base_price_id = int(base_price_texto)
            color_id = int(color_texto) if color_texto else None
            size_start = Decimal(inicio_texto)
            size_end = Decimal(fin_texto)
            cantidad = int(cantidad_texto)
        except (ValueError, ArithmeticError):
            raise HTTPException(
                status_code=400,
                detail="Uno de los productos, tallas, colores o cantidades no es válido.",
            )
        if (
            base_price_id < 1
            or (color_id is not None and color_id < 1)
            or not size_start.is_finite()
            or not size_end.is_finite()
            or size_start < 0
            or size_end < size_start
            or cantidad < 1
        ):
            raise HTTPException(
                status_code=400,
                detail="Cada cantidad debe ser positiva y el producto seleccionado válido.",
            )
        items.append((base_price_id, color_id, size_start, size_end, cantidad))

    try:
        total_asignado = base_repo.asignar_muestras(
            origen_id, destino_id, usuario["id"], items
        )
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error))

    parametros = urlencode(
        {
            "origen_id": origen_id,
            "destino_id": destino_id,
            "asignadas": total_asignado,
        }
    )
    return RedirectResponse(
        url=f"/muestras/asignar?{parametros}",
        status_code=303,
    )

@router.get("/muestras/inventario")
def mostrar_inventario_muestras(
    request: Request,
    ubicacion_id: int = None,
    sucursal_id: int = None,
    actualizada: int = 0,
    operacion: str = "",
    base_repo: CatalogRepositoryPort = Depends(get_catalog_repo),
    usuario=Depends(administrador_actual),
):
    puestos = base_repo.execute_query(
        """
        SELECT id, code, description, branch_type
        FROM branches
        WHERE branch_type = 'venta' AND state_id = 1
        ORDER BY code
        """,
        fetch=True,
    ) or []
    bodegas = base_repo.execute_query(
        """
        SELECT id, code, description
        FROM branches
        WHERE branch_type = 'bodega' AND state_id = 1
        ORDER BY code
        """,
        fetch=True,
    ) or []
    if not puestos:
        raise HTTPException(status_code=409, detail="No hay puestos activos.")
    puesto_predeterminado = next(
        (puesto[0] for puesto in puestos if puesto[1] == "A"),
        puestos[0][0],
    )
    if ubicacion_id is None:
        ubicacion_id = sucursal_id if sucursal_id is not None else puesto_predeterminado
    if not any(puesto[0] == ubicacion_id for puesto in puestos):
        raise HTTPException(
            status_code=400, detail="El puesto seleccionado no está activo."
        )
    ubicacion_actual = next(puesto for puesto in puestos if puesto[0] == ubicacion_id)
    ubicacion_nombre = f"Puesto {ubicacion_actual[1]} - {ubicacion_actual[2]}"

    existencias = base_repo.execute_query(
        """
        SELECT stock.base_price_id, company.name, product.code,
               product.description, stock.color_id, colors.name,
               stock.size_start, stock.size_end, stock.quantity
        FROM inventory_stock stock
        JOIN branches point ON point.id = stock.branch_id
        JOIN base_price bp ON bp.id = stock.base_price_id
        JOIN products product ON product.id = bp.product_id
        JOIN companies company ON company.id = product.company_id
        LEFT JOIN colors ON colors.id = stock.color_id
        WHERE point.id = %s
          AND EXISTS (
              SELECT 1
              FROM sample_assignment_items item
              JOIN sample_assignments assignment
                ON assignment.id = item.assignment_id
              WHERE assignment.destination_branch_id = point.id
                AND item.base_price_id = stock.base_price_id
                AND item.color_id IS NOT DISTINCT FROM stock.color_id
                AND item.size_start = stock.size_start
                AND item.size_end = stock.size_end
                AND item.is_active = TRUE
          )
        ORDER BY company.name, product.code, stock.size_start,
                 stock.size_end, colors.name
        """,
        (ubicacion_id,),
        fetch=True,
    ) or []
    return HTMLResponse(
        content=templates.env.get_template("muestras_inventario.html").render(
            request=request,
            ubicaciones=puestos,
            bodegas=bodegas,
            ubicacion_seleccionada=ubicacion_id,
            ubicacion_nombre=ubicacion_nombre,
            existencias=existencias,
            actualizada=actualizada,
            operacion=operacion,
            usuario=usuario,
            es_admin=True,
        )
    )

@router.post("/muestras/inventario/agregar")
def agregar_producto_muestra(
    origen_id: int = Form(..., ge=1),
    destino_id: int = Form(..., ge=1),
    referencia: str = Form(...),
    cantidad: int = Form(..., gt=0, le=2_147_483_647),
    base_repo: CatalogRepositoryPort = Depends(get_catalog_repo),
    usuario=Depends(administrador_actual),
):
    try:
        base_price_texto, color_texto, inicio_texto, fin_texto = referencia.split("|")
        base_price_id = int(base_price_texto)
        color_id = int(color_texto) if color_texto else None
        size_start = Decimal(inicio_texto)
        size_end = Decimal(fin_texto)
    except (ValueError, ArithmeticError):
        raise HTTPException(
            status_code=400,
            detail="El producto, talla o color seleccionado no es válido.",
        )
    try:
        total_asignado = base_repo.asignar_muestras(
            origen_id,
            destino_id,
            usuario["id"],
            [(base_price_id, color_id, size_start, size_end, cantidad)],
        )
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error))
    parametros = urlencode(
        {
            "ubicacion_id": destino_id,
            "actualizada": total_asignado,
            "operacion": "agregar",
        }
    )
    return RedirectResponse(
        url=f"/muestras/inventario?{parametros}",
        status_code=303,
    )

@router.post("/muestras/inventario/ajustar")
def ajustar_inventario_muestra(
    ubicacion_id: int = Form(..., ge=1),
    bodega_id: int | None = Form(None, ge=1),
    base_price_id: int = Form(..., ge=1),
    color_texto: str = Form(""),
    size_start: Decimal = Form(..., ge=0),
    size_end: Decimal = Form(..., ge=0),
    cantidad: int = Form(0, ge=0, le=2_147_483_647),
    operacion: str = Form(...),
    base_repo: CatalogRepositoryPort = Depends(get_catalog_repo),
    usuario=Depends(administrador_actual),
):
    try:
        color_id = int(color_texto) if color_texto else None
    except ValueError:
        raise HTTPException(status_code=400, detail="El color seleccionado no es válido.")
    if operacion not in {"disminuir", "devolver", "retirar"}:
        raise HTTPException(status_code=400, detail="Seleccione una operación válida.")
    try:
        cantidad_retirada = base_repo.ajustar_inventario_muestra(
            ubicacion_id, bodega_id, base_price_id, color_id,
            size_start, size_end, cantidad, operacion,
        )
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error))
    parametros = urlencode(
        {
            "ubicacion_id": ubicacion_id,
            "actualizada": cantidad_retirada if operacion == "retirar" else cantidad,
            "operacion": operacion,
        }
    )
    return RedirectResponse(
        url=f"/muestras/inventario?{parametros}",
        status_code=303,
    )

def _entero_filtro(valor: str, nombre: str) -> int | None:
    if not valor:
        return None
    try:
        return int(valor)
    except ValueError:
        raise HTTPException(
            status_code=400, detail=f"El filtro de {nombre} no es válido."
        )

def _cargar_reporte_inventario(
    base_repo,
    sucursal_id: int | None,
    empresa_id: int | None,
    codigo: str,
    cantidad_existencia: int | None,
    mezclar_sucursales: bool = False,
):
    bodegas = base_repo.execute_query(
        """
        SELECT id, code, description FROM branches
        WHERE branch_type = 'bodega' AND state_id = 1
        ORDER BY code
        """,
        fetch=True,
    ) or []
    if not bodegas:
        raise HTTPException(
            status_code=409, detail="No hay bodegas activas para generar el reporte."
        )
    bodega_default = next(
        (bodega[0] for bodega in bodegas if bodega[1] == "MERCADO"),
        bodegas[0][0],
    )
    if sucursal_id is None:
        sucursal_id = bodega_default
    elif not any(bodega[0] == sucursal_id for bodega in bodegas):
        raise HTTPException(status_code=400, detail="La bodega seleccionada no está activa.")

    empresas = base_repo.execute_query(
        """
        SELECT id, name FROM companies
        WHERE state_id = 1
        ORDER BY name
        """,
        fetch=True,
    ) or []
    if empresa_id is not None and not any(
        empresa[0] == empresa_id for empresa in empresas
    ):
        raise HTTPException(status_code=400, detail="La empresa seleccionada no está activa.")
    if cantidad_existencia is not None and cantidad_existencia not in range(6):
        raise HTTPException(
            status_code=400, detail="La existencia debe ser un valor entre 0 y 5."
        )

    codigo = codigo.strip()
    bodega_nombre = (
        "Todas las bodegas"
        if mezclar_sucursales
        else next(bodega[2] for bodega in bodegas if bodega[0] == sucursal_id)
    )
    empresa_nombre = next(
        (empresa[1] for empresa in empresas if empresa[0] == empresa_id),
        "",
    )
    secciones = construir_matriz_inventario(
        base_repo,
        [bodega[0] for bodega in bodegas] if mezclar_sucursales else sucursal_id,
        empresa_id,
        codigo,
        cantidad_existencia,
    )
    filtros_pdf = {
        "sucursal_id": sucursal_id,
        "empresa_id": empresa_id,
        "codigo": codigo,
        "cantidad_existencia": cantidad_existencia,
        "mezclar_sucursales": mezclar_sucursales,
    }
    pdf_url = "/inventario/reporte/pdf?" + urlencode(
        {
            nombre: valor
            for nombre, valor in filtros_pdf.items()
            if valor not in (None, "")
        }
    )
    return {
        "bodegas": bodegas,
        "sucursal_id": sucursal_id,
        "bodega_nombre": bodega_nombre,
        "empresas": empresas,
        "empresa_id": empresa_id,
        "empresa_nombre": empresa_nombre,
        "codigo": codigo,
        "cantidad_existencia": cantidad_existencia,
        "mezclar_sucursales": mezclar_sucursales,
        "secciones": secciones,
        "total_general": sum(seccion["total"] for seccion in secciones),
        "pdf_url": pdf_url,
    }

@router.get("/inventario/reporte")
def mostrar_reporte_inventario(
    request: Request,
    sucursal_id: int = None,
    empresa_id: str = "",
    codigo: str = "",
    cantidad_existencia: str = "",
    mezclar_sucursales: bool = False,
    base_repo: CatalogRepositoryPort = Depends(get_catalog_repo),
    usuario=Depends(administrador_actual),
):
    contexto = _cargar_reporte_inventario(
        base_repo,
        sucursal_id,
        _entero_filtro(empresa_id, "empresa"),
        codigo,
        _entero_filtro(cantidad_existencia, "existencia"),
        mezclar_sucursales,
    )
    return HTMLResponse(
        content=templates.env.get_template("reporte_inventario.html").render(
            request=request,
            usuario=usuario,
            es_admin=True,
            **contexto,
        )
    )

@router.get("/inventario/reporte/pdf")
def descargar_reporte_inventario_pdf(
    sucursal_id: int = None,
    empresa_id: str = "",
    codigo: str = "",
    cantidad_existencia: str = "",
    mezclar_sucursales: bool = False,
    base_repo: CatalogRepositoryPort = Depends(get_catalog_repo),
    usuario=Depends(administrador_actual),
):
    contexto = _cargar_reporte_inventario(
        base_repo,
        sucursal_id,
        _entero_filtro(empresa_id, "empresa"),
        codigo,
        _entero_filtro(cantidad_existencia, "existencia"),
        mezclar_sucursales,
    )
    pdf = crear_pdf_reporte_inventario(
        contexto["secciones"],
        contexto["bodega_nombre"],
        contexto["empresa_nombre"],
        contexto["codigo"],
        contexto["cantidad_existencia"],
    )
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={
            "Content-Disposition": 'attachment; filename="reporte-inventario.pdf"'
        },
    )

@router.post("/inventario/agregar")
def agregar_existencias(
    base_price_id: int = Form(..., ge=1),
    sucursal_id: int = Form(..., ge=1),
    size_start: Decimal = Form(..., ge=0),
    size_end: Decimal = Form(..., ge=0),
    cantidad: int = Form(..., gt=0),
    color_id: int = Form(None, ge=1),
    busqueda: str = Form(""),
    producto_id: int = Form(None, ge=1),
    color_filtro: str = Form(""),
    rango_filtro: str = Form(""),
    empresa_id: str = Form(""),
    base_repo: CatalogRepositoryPort = Depends(get_catalog_repo),
    usuario=Depends(administrador_actual),
):
    try:
        base_repo.agregar_existencias(
            base_price_id, sucursal_id, color_id,
            size_start, size_end, cantidad,
        )
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error))
    return RedirectResponse(
        url=url_inventario(
            busqueda, producto_id, color_filtro, sucursal_id, rango_filtro,
            empresa_id,
        ),
        status_code=303,
    )

@router.post("/inventario/distribuir")
def distribuir_existencias(
    base_price_id: int = Form(..., ge=1),
    sucursal_id: int = Form(..., ge=1),
    size_start: Decimal = Form(..., ge=0),
    size_end: Decimal = Form(..., ge=0),
    cantidad: int = Form(..., gt=0),
    color_id: int = Form(None, ge=1),
    busqueda: str = Form(""),
    producto_id: int = Form(None, ge=1),
    color_filtro: str = Form(""),
    rango_filtro: str = Form(""),
    empresa_id: str = Form(""),
    base_repo: CatalogRepositoryPort = Depends(get_catalog_repo),
    usuario=Depends(administrador_actual),
):
    try:
        base_repo.distribuir_existencias(
            base_price_id, sucursal_id, color_id,
            size_start, size_end, cantidad,
        )
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error))
    return RedirectResponse(
        url=url_inventario(
            busqueda, producto_id, color_filtro, sucursal_id, rango_filtro,
            empresa_id,
        ),
        status_code=303,
    )

@router.post("/inventario/actualizar-masivo")
def actualizar_existencias_masivo(
    sucursal_id: int = Form(..., ge=1),
    base_price_ids: list[int] = Form([]),
    color_ids: list[str] = Form([]),
    size_starts: list[Decimal] = Form([]),
    size_ends: list[Decimal] = Form([]),
    operaciones: list[str] = Form([]),
    cantidades: list[str] = Form([]),
    busqueda: str = Form(""),
    producto_id: str = Form(""),
    color_filtro: str = Form(""),
    rango_filtro: str = Form(""),
    empresa_id: str = Form(""),
    base_repo: CatalogRepositoryPort = Depends(get_catalog_repo),
    usuario=Depends(administrador_actual),
):
    campos_existencias = (
        base_price_ids, color_ids, size_starts, size_ends,
        operaciones, cantidades,
    )
    if len({len(campo) for campo in campos_existencias}) != 1:
        raise HTTPException(
            status_code=400, detail="Los datos de las existencias no coinciden."
        )

    items = []
    for base_price_id, color_texto, size_start, size_end, operacion, cantidad_texto in zip(
        *campos_existencias
    ):
        try:
            color_id = int(color_texto) if color_texto else None
            cantidad = int(cantidad_texto) if cantidad_texto.strip() else 0
        except ValueError:
            raise HTTPException(
                status_code=400, detail="La cantidad o el color no son válidos."
            )
        if cantidad < 0:
            raise HTTPException(
                status_code=400,
                detail="La cantidad no puede ser negativa.",
            )
        if not operacion:
            if cantidad:
                raise HTTPException(
                    status_code=400,
                    detail="Seleccione una operación para cada cantidad ingresada.",
                )
            continue
        if operacion not in {"agregar", "descontar", "reemplazar"}:
            raise HTTPException(
                status_code=400, detail="La operación seleccionada no es válida."
            )
        if cantidad == 0 and operacion != "reemplazar":
            continue
        items.append(
            (
                base_price_id, color_id, size_start, size_end,
                operacion, cantidad,
            )
        )

    if not items:
        raise HTTPException(
            status_code=400,
            detail="Seleccione al menos una fila con cambios para aplicar.",
        )
    if color_filtro:
        try:
            color_esperado = (
                None if color_filtro == "sin_color" else int(color_filtro)
            )
        except ValueError:
            raise HTTPException(
                status_code=400, detail="El color seleccionado no es válido."
            )
        if any(item[1] != color_esperado for item in items):
            raise HTTPException(
                status_code=400,
                detail="Las filas no coinciden con el color seleccionado.",
            )

    try:
        base_repo.actualizar_existencias_masivo(sucursal_id, items)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error))
    return RedirectResponse(
        url=url_inventario(
            busqueda,
            _entero_filtro(producto_id, "producto"),
            color_filtro,
            sucursal_id,
            rango_filtro,
            _entero_filtro(empresa_id, "empresa"),
        ),
        status_code=303,
    )


@router.post("/inventario/agregar-masivo")
def agregar_existencias_masivo(
    sucursal_id: int = Form(..., ge=1),
    producto_id: int = Form(..., ge=1),
    rango_filtro: str = Form(..., min_length=1),
    base_price_ids: list[int] = Form(...),
    color_ids: list[str] = Form(...),
    size_starts: list[Decimal] = Form(...),
    size_ends: list[Decimal] = Form(...),
    cantidades: list[str] = Form(...),
    busqueda: str = Form(""),
    color_filtro: str = Form(""),
    empresa_id: str = Form(""),
    base_repo: CatalogRepositoryPort = Depends(get_catalog_repo),
    usuario=Depends(administrador_actual),
):
    cantidades_campos = (
        base_price_ids, color_ids, size_starts, size_ends, cantidades
    )
    if len({len(campo) for campo in cantidades_campos}) != 1:
        raise HTTPException(
            status_code=400, detail="Los datos de las tallas no coinciden."
        )

    items = []
    for base_price_id, color_texto, size_start, size_end, cantidad_texto in zip(
        base_price_ids, color_ids, size_starts, size_ends, cantidades
    ):
        try:
            color_id = int(color_texto) if color_texto else None
            cantidad = int(cantidad_texto) if cantidad_texto else 0
        except ValueError:
            raise HTTPException(
                status_code=400, detail="La cantidad o el color no son válidos."
            )
        if cantidad < 0:
            raise HTTPException(
                status_code=400, detail="La cantidad a agregar no puede ser negativa."
            )
        if cantidad:
            items.append(
                (base_price_id, color_id, size_start, size_end, cantidad)
            )
    if not items:
        raise HTTPException(
            status_code=400,
            detail="Ingrese una cantidad mayor que cero en al menos una talla.",
        )
    if color_filtro:
        try:
            color_esperado = (
                None if color_filtro == "sin_color" else int(color_filtro)
            )
        except ValueError:
            raise HTTPException(
                status_code=400, detail="El color seleccionado no es válido."
            )
        if any(item[1] != color_esperado for item in items):
            raise HTTPException(
                status_code=400,
                detail="Las tallas enviadas no coinciden con el color seleccionado.",
            )

    try:
        base_repo.agregar_existencias_masivo(
            producto_id, rango_filtro, sucursal_id, items
        )
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error))
    return RedirectResponse(
        url=url_inventario(
            busqueda, producto_id, color_filtro, sucursal_id, rango_filtro,
            empresa_id,
        ),
        status_code=303,
    )

@router.get("/ventas")
def mostrar_ventas(
    request: Request,
    fecha: str = "",
    duplicar_id: int = None,
    vendedor_id: int = None,
    sucursal_id: int = None,
    existencia_baja: bool = False,
    existencia_agotada: bool = False,
    venta_repo: SalesRepositoryPort = Depends(get_venta_repo),
    base_repo: CatalogRepositoryPort = Depends(get_catalog_repo),
    usuario=Depends(usuario_actual),
):
    es_admin = usuario["role"] == "admin"
    if es_admin:
        vendedores = base_repo.execute_query(
            """
            SELECT id, name, code
            FROM seller
            WHERE state_id = 1
            ORDER BY code, name, id
            """,
            fetch=True,
        ) or []
    else:
        vendedores = base_repo.execute_query(
            "SELECT id, name, code FROM seller WHERE id = %s AND state_id = 1",
            (usuario["seller_id"],),
            fetch=True,
        ) or []
        if not vendedores:
            raise HTTPException(status_code=403, detail="El vendedor asociado está inactivo.")

    try:
        fecha_consulta = date.fromisoformat(fecha) if fecha else fecha_actual_guatemala()
    except ValueError:
        raise HTTPException(status_code=400, detail="La fecha de venta no es válida.")

    form_venta = {}
    if vendedor_id is not None and any(
        vendedor[0] == vendedor_id for vendedor in vendedores
    ):
        form_venta["vendedor_id"] = vendedor_id
    if duplicar_id is not None:
        venta = venta_repo.obtener_venta_para_editar(duplicar_id)
        if not venta:
            raise HTTPException(status_code=404, detail="No se encontró la venta que desea duplicar.")
        comisiones = venta_repo.obtener_comisiones_venta(duplicar_id) or []
        comisiones_por_vendedor = {
            vendedor_id: comision for vendedor_id, comision in comisiones
        }
        if not es_admin and usuario["seller_id"] not in comisiones_por_vendedor:
            raise HTTPException(status_code=403, detail="No puede duplicar esta venta.")

        if fecha:
            fecha_venta = fecha_consulta
        else:
            fecha_venta = venta[10]
            fecha_consulta = fecha_venta

        if es_admin:
            vendedor_primario_id = venta[1]
            vendedor_secundario_id = next(
                (
                    vendedor_id for vendedor_id in comisiones_por_vendedor
                    if vendedor_id != vendedor_primario_id
                ),
                None,
            )
        else:
            vendedor_primario_id = usuario["seller_id"]
            vendedor_secundario_id = (
                venta[1] if venta[1] != vendedor_primario_id else next(
                    (
                        vendedor_id for vendedor_id in comisiones_por_vendedor
                        if vendedor_id != vendedor_primario_id
                    ),
                    None,
                )
            )

        if es_admin and not any(
            vendedor[0] == vendedor_primario_id for vendedor in vendedores
        ):
            raise HTTPException(status_code=409, detail="El vendedor de la venta original ya no está activo.")
        form_venta = {
            "vendedor_id": vendedor_primario_id,
            "segundo_vendedor_id": vendedor_secundario_id,
            "sucursal_id": venta[2],
            "base_price_id": venta[9],
            "color_id": venta[4],
            "number_sold": venta[5],
            "precio_vendido": venta[7],
            "comision_vendedor": comisiones_por_vendedor.get(
                vendedor_primario_id, 0
            ),
            "comision_segundo_vendedor": (
                comisiones_por_vendedor.get(vendedor_secundario_id, 0)
                if vendedor_secundario_id is not None else 0
            ),
            "product_description": venta[11] or "",
            "fecha": fecha_venta.isoformat(),
            "puesto_muestra_id": (
                venta[14] or (venta[2] if venta[13] else None)
            ),
        }

    vendedores_comision = base_repo.execute_query(
        """
        SELECT id, name, code
        FROM seller
        WHERE state_id = 1
        ORDER BY code, name, id
        """,
        fetch=True,
    ) or []
    if form_venta.get("segundo_vendedor_id") is not None and not any(
        vendedor[0] == form_venta["segundo_vendedor_id"]
        for vendedor in vendedores_comision
    ):
        raise HTTPException(
            status_code=409,
            detail="El segundo vendedor de la venta original ya no está activo.",
        )
    sucursales = base_repo.execute_query(
        """
        SELECT id, code, description
        FROM branches
        WHERE (branch_type = 'venta' AND state_id = 1) OR id = %s
        ORDER BY code
        """,
        (form_venta.get("sucursal_id", -1),),
        fetch=True,
    ) or []
    puestos = base_repo.execute_query(
        """
        SELECT id, code, description
        FROM branches
        WHERE branch_type = 'venta' AND state_id = 1
        ORDER BY code
        """,
        fetch=True,
    ) or []
    if duplicar_id is None and sucursal_id is not None and any(
        sucursal[0] == sucursal_id for sucursal in sucursales
    ):
        form_venta["sucursal_id"] = sucursal_id
    if "sucursal_id" in form_venta and not any(
        sucursal[0] == form_venta["sucursal_id"] for sucursal in sucursales
    ):
        raise HTTPException(
            status_code=409,
            detail="La sucursal de la venta original ya no está activa.",
        )
    productos = base_repo.execute_query(
        """
        SELECT bp.id, c.name, p.code,
               ' [' || s.start_number || ' - ' || s.end_number || ' ]',
               bp.cost_without_discount, bp.cost_with_discount,
               bp.sale_price_suggested, p.id, p.description,
               LOWER(BTRIM(c.name)) = 'rebajado'
                   AND LOWER(BTRIM(p.code)) = 'rebajado'
        FROM products p
        JOIN companies c ON c.id = p.company_id
        JOIN base_price bp ON bp.product_id = p.id
        JOIN sizes s ON bp.size_label = s.label
        WHERE bp.state_id = 1 AND p.state_id = 1
          AND c.state_id = 1 AND s.state_id = 1
        ORDER BY c.name, p.code, bp.size_label
        """,
        fetch=True,
    ) or []
    if "base_price_id" in form_venta and not any(
        producto[0] == form_venta["base_price_id"] for producto in productos
    ):
        raise HTTPException(
            status_code=409,
            detail="El producto original ya no está activo y no se puede duplicar.",
        )
    relaciones_colores = base_repo.execute_query(
        """
        SELECT pc.product_id, colors.id, colors.name
        FROM product_colors pc
        JOIN colors ON colors.id = pc.color_id
        ORDER BY colors.name
        """,
        fetch=True,
    ) or []
    colores_por_producto = {}
    for product_id, color_id, nombre_color in relaciones_colores:
        colores_por_producto.setdefault(product_id, []).append(
            {"id": color_id, "name": nombre_color}
        )
    if form_venta.get("color_id") is not None and not any(
        color["id"] == form_venta["color_id"]
        for color in colores_por_producto.get(venta[3], [])
    ):
        color_actual = base_repo.execute_query(
            "SELECT id, name FROM colors WHERE id = %s",
            (form_venta["color_id"],),
            fetch=True,
        )
        if color_actual:
            colores_por_producto.setdefault(venta[3], []).append(
                {"id": color_actual[0][0], "name": color_actual[0][1]}
            )
    vendedor_historial_id = None if es_admin else usuario["seller_id"]
    historial_ventas = ventas_del_dia(
        venta_repo, fecha_consulta.isoformat(), vendedor_historial_id
    )
    html_content = templates.env.get_template("ventas.html").render(
        request=request,
        vendedores=vendedores,
        vendedores_comision=vendedores_comision,
        sucursales=sucursales,
        puestos=puestos,
        productos=productos,
        colores_por_producto=colores_por_producto,
        fecha_hoy=fecha_consulta.isoformat(),
        historial_ventas=historial_ventas,
        fecha_consulta=fecha_consulta.isoformat(),
        form_venta=form_venta,
        existencia_baja=existencia_baja,
        existencia_agotada=existencia_agotada,
        es_admin=es_admin,
        usuario=usuario,
    )
    return HTMLResponse(content=html_content)

@router.get("/ventas/historial")
def mostrar_historial_ventas_dia(
    fecha: str,
    venta_repo: SalesRepositoryPort = Depends(get_venta_repo),
    usuario=Depends(usuario_actual),
):
    try:
        fecha_consulta = date.fromisoformat(fecha)
    except ValueError:
        raise HTTPException(status_code=400, detail="La fecha del historial no es válida.")
    vendedor_id = None if usuario["role"] == "admin" else usuario["seller_id"]
    historial_ventas = ventas_del_dia(
        venta_repo, fecha_consulta.isoformat(), vendedor_id
    )
    return HTMLResponse(
        content=templates.env.get_template("historial_ventas_dia.html").render(
            historial_ventas=historial_ventas,
            fecha_consulta=fecha_consulta.isoformat(),
            es_admin=usuario["role"] == "admin",
        )
    )

@router.get("/vendedores/pagos/ventas")
def listar_ventas_pendientes_pago(
    vendedor_id: int,
    fecha: date = None,
    fecha_inicio: date = None,
    fecha_fin: date = None,
    venta_repo: SalesRepositoryPort = Depends(get_venta_repo),
    usuario=Depends(administrador_actual),
):
    if fecha and (fecha_inicio or fecha_fin):
        raise HTTPException(
            status_code=400,
            detail="Use una fecha o un rango, no ambos.",
        )
    if fecha:
        fecha_inicio = fecha
        fecha_fin = fecha
    if bool(fecha_inicio) != bool(fecha_fin):
        raise HTTPException(
            status_code=400,
            detail="Seleccione una fecha inicial y una fecha final para el rango.",
        )
    if fecha_inicio and fecha_inicio > fecha_fin:
        raise HTTPException(
            status_code=400,
            detail="La fecha inicial no puede ser posterior a la fecha final.",
        )
    try:
        fecha_fin_exclusiva = (
            fecha_fin + timedelta(days=1) if fecha_fin else None
        )
    except OverflowError:
        raise HTTPException(status_code=400, detail="El rango de fechas no es válido.")
    ventas = venta_repo.obtener_ventas_pendientes_pago(
        vendedor_id, fecha_inicio, fecha_fin_exclusiva
    ) or []
    return JSONResponse(
        [
            {
                "id": venta[0],
                "fecha": venta[1].isoformat(),
                "empresa": venta[2],
                "codigo": venta[3],
                "talla": venta[4],
                "numero": float(venta[5]) if venta[5] is not None else None,
                "color": venta[6],
                "comision": float(venta[7]),
            }
            for venta in ventas
        ]
    )

@router.get("/ventas/{venta_id}/editar")
def mostrar_editar_venta(
    venta_id: int,
    request: Request,
    fecha: str = "",
    mes: str = "",
    fecha_inicio: str = "",
    fecha_fin: str = "",
    todos: bool = False,
    vendedor_id: int = None,
    venta_repo: SalesRepositoryPort = Depends(get_venta_repo),
    base_repo: CatalogRepositoryPort = Depends(get_catalog_repo),
    usuario=Depends(administrador_actual),
):
    venta = venta_repo.obtener_venta_para_editar(venta_id)
    if not venta:
        raise HTTPException(status_code=404, detail="No se encontró la venta.")
    comisiones_venta = venta_repo.obtener_comisiones_venta(venta_id) or []
    comisiones_por_vendedor = {
        vendedor_id: comision for vendedor_id, comision in comisiones_venta
    }
    vendedores_asignados = [venta[1], *comisiones_por_vendedor.keys()]
    vendedores_secundarios = [
        vendedor
        for vendedor in base_repo.execute_query(
            "SELECT id, name, code FROM seller WHERE state_id = 1 OR id = ANY(%s) ORDER BY name",
            (vendedores_asignados,),
            fetch=True,
        ) or []
        if vendedor[0] != venta[1]
    ]

    vendedores = base_repo.execute_query(
        "SELECT id, name, code FROM seller WHERE state_id = 1 OR id = %s ORDER BY name",
        (venta[1],),
        fetch=True,
    ) or []
    sucursales = base_repo.execute_query(
        """
        SELECT id, code, description FROM branches
        WHERE (branch_type = 'venta' AND state_id = 1) OR id = %s
        ORDER BY code
        """,
        (venta[2],),
        fetch=True,
    ) or []
    puesto_muestra_actual = (
        (venta[14] or venta[2]) if venta[13] else 0
    )
    puestos = base_repo.execute_query(
        """
        SELECT id, code, description FROM branches
        WHERE (branch_type = 'venta' AND state_id = 1) OR id = %s
        ORDER BY code
        """,
        (puesto_muestra_actual,),
        fetch=True,
    ) or []
    productos = base_repo.execute_query(
        """
        SELECT bp.id, p.id, c.name, p.code, bp.size_label, p.description,
               s.start_number, s.end_number,
               s.start_number || ' - ' || s.end_number AS size_range,
               LOWER(BTRIM(c.name)) = 'rebajado'
                   AND LOWER(BTRIM(p.code)) = 'rebajado'
        FROM base_price bp
        JOIN products p ON p.id = bp.product_id
        JOIN companies c ON c.id = p.company_id
        JOIN sizes s ON s.label = bp.size_label
        WHERE (
            bp.state_id = 1 AND p.state_id = 1
            AND c.state_id = 1 AND s.state_id = 1
        ) OR bp.id = %s
        ORDER BY c.name, p.code, bp.size_label
        """,
        (venta[9],),
        fetch=True,
    ) or []
    relaciones_colores = base_repo.execute_query(
        """
        SELECT pc.product_id, colors.id, colors.name
        FROM product_colors pc
        JOIN colors ON colors.id = pc.color_id
        ORDER BY colors.name
        """,
        fetch=True,
    ) or []
    colores_por_producto = {}
    for product_id, color_id, nombre_color in relaciones_colores:
        colores_por_producto.setdefault(product_id, []).append(
            {"id": color_id, "name": nombre_color}
        )
    if venta[4] is not None and not any(
        color["id"] == venta[4]
        for color in colores_por_producto.get(venta[3], [])
    ):
        color_actual = base_repo.execute_query(
            "SELECT id, name FROM colors WHERE id = %s",
            (venta[4],),
            fetch=True,
        )
        if color_actual:
            colores_por_producto.setdefault(venta[3], []).append(
                {"id": color_actual[0][0], "name": color_actual[0][1]}
            )

    html_content = templates.env.get_template("editar_venta.html").render(
        request=request,
        venta=venta,
        vendedores=vendedores,
        sucursales=sucursales,
        puestos=puestos,
        productos=productos,
        colores_por_producto=colores_por_producto,
        vendedores_secundarios=vendedores_secundarios,
        comisiones_por_vendedor=comisiones_por_vendedor,
        segundo_vendedor_id=next(
            (
                vendedor_id
                for vendedor_id, _ in comisiones_venta
                if vendedor_id != venta[1]
            ),
            None,
        ),
        url_retorno=url_reporte_ventas(
            fecha, mes, fecha_inicio, fecha_fin, vendedor_id, todos
        ),
        filtros_reporte={
            "fecha": fecha,
            "mes": mes,
            "fecha_inicio": fecha_inicio,
            "fecha_fin": fecha_fin,
            "todos": todos,
            "vendedor_id": vendedor_id or "",
        },
        usuario=usuario,
    )
    return HTMLResponse(content=html_content)

@router.post("/ventas/registrar")
def registrar_venta(
    base_price_id: int = Form(..., ge=1),
    sucursal_id: int = Form(..., ge=1),
    precio_vendido: float = Form(..., gt=0),
    comision_vendedor: Decimal = Form(..., ge=0),
    segundo_vendedor_id: int = Form(None, ge=1),
    comision_segundo_vendedor: Decimal = Form(Decimal("0"), ge=0),
    number_sold: Decimal = Form(..., ge=0),
    fecha: date = Form(...),
    color_id: int = Form(None, ge=1),
    vendedor_id: int = Form(None, ge=1),
    product_description: str = Form("", max_length=200),
    puesto_muestra_id: int = Form(None, ge=1),
    venta_repo: SalesRepositoryPort = Depends(get_venta_repo),
    usuario=Depends(usuario_actual),
):
    if usuario["role"] == "vendedor":
        vendedor_id = usuario["seller_id"]
    elif vendedor_id is None:
        raise HTTPException(status_code=400, detail="Debe seleccionar un vendedor.")
    if (
        comision_vendedor not in COMISIONES_PERMITIDAS
        or comision_segundo_vendedor not in COMISIONES_PERMITIDAS
    ):
        raise HTTPException(
            status_code=400,
            detail="Seleccione una de las comisiones disponibles.",
        )
    if segundo_vendedor_id == vendedor_id:
        raise HTTPException(
            status_code=400,
            detail="Seleccione vendedores diferentes para asignar la comisión.",
        )
    if segundo_vendedor_id is None and comision_segundo_vendedor != 0:
        raise HTTPException(
            status_code=400,
            detail="Seleccione el segundo vendedor para asignar esa comisión.",
        )
    try:
        existencia_restante = venta_repo.registrar_venta(
            vendedor_id,
            sucursal_id,
            base_price_id,
            precio_vendido,
            comision_vendedor,
            number_sold,
            color_id,
            fecha,
            segundo_vendedor_id,
            comision_segundo_vendedor,
            product_description.strip() or None,
            puesto_muestra_id,
        )
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error))
    parametros_retorno = {
        "fecha": fecha.isoformat(),
        "vendedor_id": vendedor_id,
        "sucursal_id": sucursal_id,
    }
    if existencia_restante == 1:
        parametros_retorno["existencia_baja"] = "true"
    elif existencia_restante == 0:
        parametros_retorno["existencia_agotada"] = "true"
    return RedirectResponse(
        url="/ventas?" + urlencode(parametros_retorno),
        status_code=303,
    )

@router.post("/ventas/{venta_id}/modificar")
def modificar_venta(
    venta_id: int,
    vendedor_id: int = Form(..., ge=1),
    sucursal_id: int = Form(..., ge=1),
    base_price_id: int = Form(..., ge=1),
    numero_vendido: Decimal = Form(..., ge=0),
    precio_vendido: float = Form(..., gt=0),
    comision_vendedor: Decimal = Form(..., ge=0),
    segundo_vendedor_id: int = Form(None, ge=1),
    comision_segundo_vendedor: Decimal = Form(Decimal("0"), ge=0),
    fecha: date = Form(...),
    color_id: int = Form(None, ge=1),
    puesto_muestra_id: int = Form(None, ge=1),
    product_description: str = Form("", max_length=200),
    reporte_fecha: str = Form(""),
    reporte_mes: str = Form(""),
    reporte_fecha_inicio: str = Form(""),
    reporte_fecha_fin: str = Form(""),
    reporte_todos: bool = Form(False),
    reporte_vendedor_id: int = Form(None, ge=1),
    venta_repo: SalesRepositoryPort = Depends(get_venta_repo),
    usuario=Depends(administrador_actual),
):
    if (
        comision_vendedor not in COMISIONES_PERMITIDAS
        or comision_segundo_vendedor not in COMISIONES_PERMITIDAS
    ):
        raise HTTPException(
            status_code=400,
            detail="Seleccione una de las comisiones disponibles.",
        )
    if segundo_vendedor_id == vendedor_id:
        raise HTTPException(
            status_code=400,
            detail="Seleccione vendedores diferentes para asignar la comisión.",
        )
    if segundo_vendedor_id is None and comision_segundo_vendedor != 0:
        raise HTTPException(
            status_code=400,
            detail="Seleccione el segundo vendedor para asignar esa comisión.",
        )
    try:
        venta_repo.actualizar_venta(
            venta_id, vendedor_id, sucursal_id, base_price_id, color_id,
            numero_vendido, precio_vendido,
            comision_vendedor, fecha, segundo_vendedor_id,
            comision_segundo_vendedor, product_description.strip() or None,
            puesto_muestra_id,
        )
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error))
    return RedirectResponse(
        url=url_reporte_ventas(
            reporte_fecha, reporte_mes, reporte_fecha_inicio, reporte_fecha_fin,
            reporte_vendedor_id, reporte_todos,
        ),
        status_code=303,
    )

@router.post("/ventas/{venta_id}/eliminar")
def eliminar_venta(
    venta_id: int,
    reporte_fecha: str = Form(""),
    reporte_mes: str = Form(""),
    reporte_fecha_inicio: str = Form(""),
    reporte_fecha_fin: str = Form(""),
    reporte_todos: bool = Form(False),
    reporte_vendedor_id: int = Form(None, ge=1),
    venta_repo: SalesRepositoryPort = Depends(get_venta_repo),
    usuario=Depends(administrador_actual),
):
    try:
        if not venta_repo.eliminar_venta(venta_id):
            raise HTTPException(status_code=404, detail="No se encontró la venta.")
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error))
    return RedirectResponse(
        url=url_reporte_ventas(
            reporte_fecha, reporte_mes, reporte_fecha_inicio, reporte_fecha_fin,
            reporte_vendedor_id, reporte_todos,
        ),
        status_code=303,
    )

@router.post("/gastos/registrar")
def registrar_gasto(
    fecha: list[date] = Form(...),
    categoria: list[str] = Form(...),
    monto: list[float] = Form(...),
    descripcion: list[str] = Form(...),
    venta_repo: SalesRepositoryPort = Depends(get_venta_repo),
    usuario=Depends(administrador_actual),
):
    cantidad_gastos = len(fecha)
    if not cantidad_gastos or any(
        len(valores) != cantidad_gastos
        for valores in (categoria, monto, descripcion)
    ):
        raise HTTPException(
            status_code=400, detail="Los datos de los gastos no están completos."
        )
    if any(item not in GASTOS_CATEGORIAS for item in categoria):
        raise HTTPException(status_code=400, detail="La categoría de gasto no es válida.")
    if any(not math.isfinite(item) or item < 0 for item in monto):
        raise HTTPException(status_code=400, detail="El monto de gasto no es válido.")
    venta_repo.registrar_gastos(list(zip(fecha, categoria, descripcion, monto)))
    return RedirectResponse(url="/", status_code=303)

@router.post("/gastos/modificar")
def modificar_gastos(
    gasto_id: list[int] = Form(...),
    fecha: list[date] = Form(...),
    categoria: list[str] = Form(...),
    monto: list[float] = Form(...),
    descripcion: list[str] = Form(...),
    venta_repo: SalesRepositoryPort = Depends(get_venta_repo),
    usuario=Depends(administrador_actual),
):
    cantidad_gastos = len(gasto_id)
    if not cantidad_gastos or any(
        len(valores) != cantidad_gastos
        for valores in (fecha, categoria, monto, descripcion)
    ):
        raise HTTPException(
            status_code=400, detail="Los datos de los gastos no están completos."
        )
    if any(item < 1 for item in gasto_id) or len(set(gasto_id)) != cantidad_gastos:
        raise HTTPException(status_code=400, detail="Los identificadores de gasto no son válidos.")
    if any(item not in GASTOS_CATEGORIAS for item in categoria):
        raise HTTPException(status_code=400, detail="La categoría de gasto no es válida.")
    if any(not math.isfinite(item) or item < 0 for item in monto):
        raise HTTPException(status_code=400, detail="El monto de gasto no es válido.")
    if any(len(item) > 200 for item in descripcion):
        raise HTTPException(status_code=400, detail="La descripción no puede superar 200 caracteres.")
    try:
        venta_repo.actualizar_gastos(
            list(zip(gasto_id, fecha, categoria, descripcion, monto))
        )
    except ValueError as error:
        raise HTTPException(status_code=404, detail=str(error))
    return RedirectResponse(url="/", status_code=303)

@router.post("/vendedores/pagos")
def registrar_pago_vendedor(
    vendedor_id: int = Form(...),
    fecha: date = Form(...),
    admin_user_id: int = Form(...),
    venta_ids: list[int] = Form(...),
    notas: str = Form(""),
    reporte_fecha: str = Form(""),
    reporte_mes: str = Form(""),
    reporte_fecha_inicio: str = Form(""),
    reporte_fecha_fin: str = Form(""),
    reporte_todos: bool = Form(False),
    reporte_vendedor_id: int = Form(None),
    pago_vendedor_id: int = Form(None),
    venta_repo: SalesRepositoryPort = Depends(get_venta_repo),
    usuario=Depends(administrador_actual),
):
    try:
        venta_repo.registrar_pago_vendedor(
            vendedor_id, fecha, notas, admin_user_id, venta_ids
        )
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error))
    return RedirectResponse(
        url=url_reporte_ventas(
            fecha=reporte_fecha,
            mes=reporte_mes,
            fecha_inicio=reporte_fecha_inicio,
            fecha_fin=reporte_fecha_fin,
            vendedor_id=reporte_vendedor_id,
            pago_vendedor_id=pago_vendedor_id,
            todos=reporte_todos,
        ),
        status_code=303,
    )

@router.post("/vendedores/agregar")
def agregar_vendedor(
    code: int = Form(..., ge=1),
    nombre: str = Form(...),
    estado_id: int = Form(...),
    base_repo: CatalogRepositoryPort = Depends(get_catalog_repo),
    usuario=Depends(administrador_actual),
):
    if estado_id not in (1, 2):
        raise HTTPException(status_code=400, detail="El estado seleccionado no es válido.")
    base_repo.execute_query(
        "INSERT INTO seller (name, code, state_id) VALUES ( %s, %s, %s)",
        ( nombre, code, estado_id)
    )
    return RedirectResponse(url="/formularios#vendedores", status_code=303)

@router.post("/vendedores/modificar")
def modificar_vendedor(
    vendedor_id: int = Form(..., ge=1),
    code: int = Form(..., ge=1),
    nombre: str = Form(..., min_length=1, max_length=100),
    estado_id: int = Form(...),
    base_repo: CatalogRepositoryPort = Depends(get_catalog_repo),
    usuario=Depends(administrador_actual),
):
    nombre = nombre.strip()
    if not nombre:
        raise HTTPException(status_code=400, detail="El nombre del vendedor es obligatorio.")
    if estado_id not in (1, 2):
        raise HTTPException(status_code=400, detail="El estado seleccionado no es válido.")
    actualizado = base_repo.execute_query(
        """
        UPDATE seller SET code = %s, name = %s, state_id = %s
        WHERE id = %s RETURNING id
        """,
        (code, nombre, estado_id, vendedor_id),
        fetch=True,
    )
    if not actualizado:
        raise HTTPException(status_code=404, detail="No se encontró el vendedor.")
    return RedirectResponse(url="/formularios#vendedores", status_code=303)

@router.post("/productos/agregar")
def agregar_producto(
    codigo: str = Form(...),
    descripcion: str = Form("", max_length=100),
    talla_letra: str = Form(...),
    precio_base: float = Form(..., gt=0),
    precio_descuento: float = Form(..., gt=0),
    precio_sugerido: float = Form(..., gt=0),
    estado_id: int = Form(...),
    empresa_id: int = Form(None),
    nueva_empresa: str = Form(""),
    color_ids: list[int] = Form([]),
    base_repo: CatalogRepositoryPort = Depends(get_catalog_repo),
    usuario=Depends(administrador_actual),
):
    if estado_id not in (1, 2):
        raise HTTPException(status_code=400, detail="El estado seleccionado no es válido.")
    color_ids = sorted(set(color_ids))
    if color_ids and len(
        base_repo.execute_query(
            "SELECT id FROM colors WHERE id = ANY(%s)",
            (color_ids,),
            fetch=True,
        ) or []
    ) != len(color_ids):
        raise HTTPException(status_code=400, detail="Uno o más colores seleccionados no existen.")
    if not base_repo.execute_query(
        "SELECT label FROM sizes WHERE label = %s",
        (talla_letra.upper(),),
        fetch=True,
    ):
        raise HTTPException(status_code=400, detail="La categoría de talla no existe.")
    if empresa_id:
        empresa = base_repo.execute_query(
            "SELECT id FROM companies WHERE id = %s AND state_id = 1",
            (empresa_id,),
            fetch=True,
        )
        if not empresa:
            raise HTTPException(status_code=400, detail="La marca seleccionada no está activa.")
        company_id = empresa[0][0]
    else:
        nombre_empresa = nueva_empresa.strip()
        if not nombre_empresa:
            raise HTTPException(status_code=400, detail="Seleccione una marca o escriba una nueva.")
        empresa = base_repo.execute_query(
            """
            INSERT INTO companies (name, state_id)
            VALUES (%s, %s)
            ON CONFLICT (name) DO UPDATE SET name = EXCLUDED.name
            RETURNING id, state_id
            """,
            (nombre_empresa, estado_id),
            fetch=True,
        )
        company_id, company_state = empresa[0]
        if company_state != 1 and estado_id == 1:
            raise HTTPException(status_code=400, detail="La marca existente está inactiva.")

    producto = base_repo.execute_query(
        """
        INSERT INTO products (company_id, code, description, state_id)
        VALUES (%s, %s, %s, %s)
        ON CONFLICT (company_id, code)
        DO UPDATE SET description = EXCLUDED.description,
                      state_id = EXCLUDED.state_id
        RETURNING id
        """,
        (company_id, codigo.strip(), descripcion.strip(), estado_id),
        fetch=True,
    )
    product_id = producto[0][0]
    base_repo.execute_query(
        """
        INSERT INTO base_price (
            product_id, size_label, cost_without_discount, cost_with_discount,
            sale_price_suggested, state_id
        )
        VALUES (%s, %s, %s, %s, %s, %s)
        ON CONFLICT (product_id, size_label)
        DO UPDATE SET cost_without_discount = EXCLUDED.cost_without_discount,
                      cost_with_discount = EXCLUDED.cost_with_discount,
                      sale_price_suggested = EXCLUDED.sale_price_suggested,
                      state_id = EXCLUDED.state_id
        """,
        (
            product_id, talla_letra.upper(), precio_base, precio_descuento,
            precio_sugerido, estado_id
        ),
    )
    base_repo.reemplazar_colores_producto(product_id, color_ids)
    return RedirectResponse(url="/formularios", status_code=303)

@router.post("/colores/agregar")
def agregar_color(
    nombre: str = Form(..., min_length=1, max_length=100),
    base_repo: CatalogRepositoryPort = Depends(get_catalog_repo),
    usuario=Depends(administrador_actual),
):
    nombre = nombre.strip()
    if not nombre:
        raise HTTPException(status_code=400, detail="El nombre del color es obligatorio.")
    if base_repo.execute_query(
        "SELECT id FROM colors WHERE lower(name) = lower(%s)",
        (nombre,),
        fetch=True,
    ):
        raise HTTPException(status_code=409, detail="Ya existe un color con ese nombre.")
    base_repo.execute_query(
        "INSERT INTO colors (name) VALUES (%s)",
        (nombre,),
    )
    return RedirectResponse(url="/formularios#colores", status_code=303)

@router.post("/colores/modificar")
def modificar_color(
    color_id: int = Form(..., ge=1),
    nombre: str = Form(..., min_length=1, max_length=100),
    base_repo: CatalogRepositoryPort = Depends(get_catalog_repo),
    usuario=Depends(administrador_actual),
):
    nombre = nombre.strip()
    if not nombre:
        raise HTTPException(status_code=400, detail="El nombre del color es obligatorio.")
    if base_repo.execute_query(
        "SELECT id FROM colors WHERE lower(name) = lower(%s) AND id <> %s",
        (nombre, color_id),
        fetch=True,
    ):
        raise HTTPException(status_code=409, detail="Ya existe un color con ese nombre.")
    actualizado = base_repo.execute_query(
        "UPDATE colors SET name = %s WHERE id = %s RETURNING id",
        (nombre, color_id),
        fetch=True,
    )
    if not actualizado:
        raise HTTPException(status_code=404, detail="No se encontró el color.")
    return RedirectResponse(url="/formularios#colores", status_code=303)

@router.post("/productos/asignar-colores")
def asignar_colores_producto(
    producto_id: int = Form(..., ge=1),
    color_ids: list[int] = Form([]),
    talla_letra: str = Form(""),
    precio_base: str = Form(""),
    precio_descuento: str = Form(""),
    precio_sugerido: str = Form(""),
    base_repo: CatalogRepositoryPort = Depends(get_catalog_repo),
    usuario=Depends(administrador_actual),
):
    color_ids = sorted(set(color_ids))
    if not base_repo.execute_query(
        "SELECT id FROM products WHERE id = %s",
        (producto_id,),
        fetch=True,
    ):
        raise HTTPException(status_code=404, detail="No se encontró el producto.")
    if color_ids and len(
        base_repo.execute_query(
            "SELECT id FROM colors WHERE id = ANY(%s)",
            (color_ids,),
            fetch=True,
        ) or []
    ) != len(color_ids):
        raise HTTPException(status_code=400, detail="Uno o más colores seleccionados no existen.")
    talla_letra = talla_letra.strip().upper() or None
    precios_ingresados = tuple(
        precio.strip() for precio in (precio_base, precio_descuento, precio_sugerido)
    )
    precios = None
    if talla_letra is None:
        if any(precios_ingresados):
            raise HTTPException(
                status_code=400,
                detail="Seleccione una talla para registrar sus precios.",
            )
    else:
        if any(not precio for precio in precios_ingresados):
            raise HTTPException(
                status_code=400,
                detail="Complete el precio base, el precio con descuento y el precio sugerido.",
            )
        try:
            precios = tuple(float(precio) for precio in precios_ingresados)
        except ValueError:
            raise HTTPException(status_code=400, detail="Los precios ingresados no son válidos.")
        if any(not math.isfinite(precio) or precio <= 0 for precio in precios):
            raise HTTPException(status_code=400, detail="Los precios deben ser mayores que cero.")
        if not base_repo.execute_query(
            "SELECT label FROM sizes WHERE label = %s AND state_id = 1",
            (talla_letra,),
            fetch=True,
        ):
            raise HTTPException(status_code=400, detail="La talla seleccionada no está activa.")
    base_repo.guardar_colores_y_precio_producto(
        producto_id,
        color_ids,
        talla_letra,
        precios,
    )
    return RedirectResponse(url="/formularios#asignar-colores", status_code=303)

@router.post("/productos/modificar")
def modificar_producto(
    precio_id: int = Form(None, ge=1),
    producto_id: int = Form(..., ge=1),
    es_duplicado: bool = Form(False),
    empresa_id: int = Form(..., ge=1),
    codigo: str = Form(..., min_length=1, max_length=50),
    descripcion: str = Form("", max_length=100),
    marca_filtro: str = Form(""),
    codigo_filtro: str = Form(""),
    busqueda_filtro: str = Form(""),
    duplicado_id: int = Form(None, ge=1),
    color_ids: list[int] = Form([]),
    talla_letra: str = Form(""),
    precio_base: str = Form(""),
    precio_descuento: str = Form(""),
    precio_sugerido: str = Form(""),
    estado_id: int = Form(...),
    base_repo: CatalogRepositoryPort = Depends(get_catalog_repo),
    usuario=Depends(administrador_actual),
):
    if estado_id not in (1, 2):
        raise HTTPException(status_code=400, detail="El estado seleccionado no es válido.")
    color_ids = sorted(set(color_ids))
    if color_ids and len(
        base_repo.execute_query(
            "SELECT id FROM colors WHERE id = ANY(%s)",
            (color_ids,),
            fetch=True,
        ) or []
    ) != len(color_ids):
        raise HTTPException(status_code=400, detail="Uno o más colores seleccionados no existen.")
    codigo = codigo.strip()
    if not codigo:
        raise HTTPException(status_code=400, detail="El código del producto es obligatorio.")
    talla_letra = talla_letra.strip().upper()
    precios_ingresados = tuple(
        precio.strip()
        for precio in (precio_base, precio_descuento, precio_sugerido)
    )
    registrar_precio = bool(talla_letra or any(precios_ingresados))
    precios = None
    if precio_id is not None or registrar_precio:
        if not talla_letra or any(not precio for precio in precios_ingresados):
            raise HTTPException(
                status_code=400,
                detail="Complete la talla y los tres precios para guardar el registro.",
            )
        try:
            precios = tuple(float(precio) for precio in precios_ingresados)
        except ValueError:
            raise HTTPException(status_code=400, detail="Los precios ingresados no son válidos.")
        if any(not math.isfinite(precio) or precio <= 0 for precio in precios):
            raise HTTPException(
                status_code=400, detail="Los precios deben ser mayores que cero."
            )
        if not base_repo.execute_query(
            "SELECT label FROM sizes WHERE label = %s",
            (talla_letra,),
            fetch=True,
        ):
            raise HTTPException(status_code=400, detail="La categoría de talla no existe.")
        if es_duplicado:
            registro_existente = []
        elif precio_id is None:
            registro_existente = base_repo.execute_query(
                """
                SELECT id FROM base_price
                WHERE product_id = %s AND size_label = %s
                """,
                (producto_id, talla_letra),
                fetch=True,
            )
        else:
            registro_existente = base_repo.execute_query(
                """
                SELECT id FROM base_price
                WHERE product_id = %s AND size_label = %s AND id <> %s
                """,
                (producto_id, talla_letra, precio_id),
                fetch=True,
            )
        if registro_existente:
            raise HTTPException(
                status_code=409,
                detail="Ya existe un registro para ese producto y categoría de talla.",
            )
    if not base_repo.execute_query(
        "SELECT id FROM companies WHERE id = %s",
        (empresa_id,),
        fetch=True,
    ):
        raise HTTPException(status_code=400, detail="La marca seleccionada no existe.")
    producto_existente_id = None
    if not es_duplicado:
        producto_existente = base_repo.execute_query(
            """
            SELECT id FROM products
            WHERE company_id = %s AND code = %s AND id <> %s
            """,
            (empresa_id, codigo, producto_id),
            fetch=True,
        ) or []
        if producto_existente:
            if precio_id is None or duplicado_id != precio_id:
                raise HTTPException(
                    status_code=409,
                    detail="Ya existe otro producto con ese código para la marca seleccionada.",
                )
            producto_existente_id = producto_existente[0][0]

    if es_duplicado:
        if not registrar_precio:
            raise HTTPException(
                status_code=400,
                detail="Seleccione una talla y complete los tres precios para guardar el duplicado.",
            )
        try:
            resultado = base_repo.guardar_producto_duplicado(
                empresa_id,
                codigo,
                descripcion.strip(),
                estado_id,
                talla_letra,
                precios,
                estado_id,
                color_ids,
            )
        except ValueError as error:
            raise HTTPException(status_code=409, detail=str(error))
        if not resultado:
            raise HTTPException(status_code=404, detail="No se encontró la marca.")
        _, duplicado_id = resultado
    elif producto_existente_id is not None:
        try:
            precio_nuevo_id = base_repo.fusionar_talla_duplicada(
                producto_id,
                precio_id,
                producto_existente_id,
                talla_letra,
                precios,
                estado_id,
                color_ids,
            )
        except ValueError as error:
            raise HTTPException(status_code=409, detail=str(error))
        if not precio_nuevo_id:
            raise HTTPException(
                status_code=404, detail="No se encontró el registro duplicado."
            )
        duplicado_id = precio_nuevo_id
    elif precio_id is not None:
        resultado = base_repo.execute_query(
            """
            WITH precio_actualizado AS (
                UPDATE base_price
                SET size_label = %s,
                    cost_without_discount = %s,
                    cost_with_discount = %s,
                    sale_price_suggested = %s,
                    state_id = %s
                WHERE id = %s AND product_id = %s
                RETURNING product_id
            )
            UPDATE products
            SET company_id = %s, code = %s, description = %s, state_id = %s
            WHERE id = (SELECT product_id FROM precio_actualizado)
            RETURNING id
            """,
            (
                talla_letra, *precios, estado_id, precio_id, producto_id,
                empresa_id, codigo, descripcion.strip(), estado_id,
            ),
            fetch=True,
        )
        if not resultado:
            raise HTTPException(
                status_code=404, detail="No se encontró el registro del catálogo."
            )
        base_repo.reemplazar_colores_producto(resultado[0][0], color_ids)
    else:
        try:
            resultado = base_repo.actualizar_producto_sin_precio(
                producto_id,
                empresa_id,
                codigo,
                descripcion.strip(),
                estado_id,
                color_ids,
                talla_letra if registrar_precio else None,
                precios,
            )
        except ValueError as error:
            raise HTTPException(status_code=409, detail=str(error))
        if not resultado:
            raise HTTPException(status_code=404, detail="No se encontró el producto.")

    filtros = {
        key: value
        for key, value in (
            ("marca_filtro", marca_filtro.strip()),
            ("codigo_filtro", codigo_filtro.strip()),
            ("busqueda_filtro", busqueda_filtro.strip()),
            ("duplicado_id", duplicado_id),
        )
        if value not in (None, "")
    }
    query = urlencode(filtros)
    return RedirectResponse(
        url=f"/formularios?{query}#productos" if query else "/formularios#productos",
        status_code=303,
    )

@router.post("/productos/eliminar")
def eliminar_producto_catalogo(
    producto_id: int = Form(..., ge=1),
    precio_id: int = Form(None, ge=1),
    marca_filtro: str = Form(""),
    codigo_filtro: str = Form(""),
    busqueda_filtro: str = Form(""),
    base_repo: CatalogRepositoryPort = Depends(get_catalog_repo),
    usuario=Depends(administrador_actual),
):
    try:
        eliminado = base_repo.eliminar_registro_catalogo(producto_id, precio_id)
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error))
    if eliminado is None:
        raise HTTPException(status_code=404, detail="No se encontró el registro del catálogo.")

    filtros = {
        key: value
        for key, value in (
            ("marca_filtro", marca_filtro.strip()),
            ("codigo_filtro", codigo_filtro.strip()),
            ("busqueda_filtro", busqueda_filtro.strip()),
        )
        if value
    }
    query = urlencode(filtros)
    return RedirectResponse(
        url=f"/formularios?{query}#productos" if query else "/formularios#productos",
        status_code=303,
    )

@router.post("/tallas/agregar")
def agregar_talla(
    letra: str = Form(...),
    rango: str = Form(...),
    estado_id: int = Form(...),
    base_repo: CatalogRepositoryPort = Depends(get_catalog_repo),
    usuario=Depends(administrador_actual),
):
    try:
        inicio, fin = [int(value.strip()) for value in rango.split("-", 1)]
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="El rango debe tener el formato 42 - 46.")
    if estado_id not in (1, 2) or inicio > fin:
        raise HTTPException(status_code=400, detail="El estado o el rango de talla no es válido.")
    base_repo.execute_query(
        """
        INSERT INTO sizes (label, start_number, end_number, state_id)
        VALUES (%s, %s, %s, %s)
        """,
        (letra.upper(), inicio, fin, estado_id)
    )
    return RedirectResponse(url="/formularios#tallas", status_code=303)

@router.post("/tallas/modificar")
def modificar_talla(
    letra_anterior: str = Form(..., min_length=1, max_length=1),
    letra: str = Form(..., min_length=1, max_length=1),
    rango: str = Form(...),
    estado_id: int = Form(...),
    base_repo: CatalogRepositoryPort = Depends(get_catalog_repo),
    usuario=Depends(administrador_actual),
):
    try:
        inicio, fin = [int(value.strip()) for value in rango.split("-", 1)]
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="El rango debe tener el formato 42 - 46.")
    letra_anterior = letra_anterior.strip().upper()
    letra = letra.strip().upper()
    if (
        len(letra_anterior) != 1
        or len(letra) != 1
        or estado_id not in (1, 2)
        or inicio > fin
    ):
        raise HTTPException(status_code=400, detail="La letra, estado o rango de talla no es válido.")
    try:
        actualizado = base_repo.actualizar_talla(
            letra_anterior, letra, inicio, fin, estado_id
        )
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error))
    if not actualizado:
        raise HTTPException(status_code=404, detail="No se encontró la categoría de talla.")
    return RedirectResponse(url="/formularios#tallas", status_code=303)

@router.post("/usuarios/agregar")
def agregar_usuario(
    username: str = Form(..., min_length=3, max_length=80),
    password: str = Form(..., min_length=12, max_length=256),
    role: str = Form(...),
    seller_id: int = Form(None),
    estado_id: int = Form(...),
    usuario_repo: UserRepositoryPort = Depends(get_usuario_repo),
    usuario=Depends(administrador_actual),
):
    if len(username.strip()) < 3:
        raise HTTPException(
            status_code=400, detail="El usuario debe tener al menos 3 caracteres."
        )
    if role not in ("admin", "vendedor") or estado_id not in (1, 2):
        raise HTTPException(status_code=400, detail="El rol o estado seleccionado no es válido.")
    if role == "vendedor":
        if seller_id is None or not usuario_repo.execute_query(
            "SELECT id FROM seller WHERE id = %s AND state_id = 1",
            (seller_id,),
            fetch=True,
        ):
            raise HTTPException(status_code=400, detail="Seleccione un vendedor válido.")
    else:
        seller_id = None

    user_id = usuario_repo.crear_usuario(
        username, hash_password(password), role, seller_id, estado_id
    )
    if user_id is None:
        raise HTTPException(
            status_code=409,
            detail="El usuario o vendedor ya tiene una cuenta registrada.",
        )
    return RedirectResponse(url="/formularios", status_code=303)

@router.get("/usuarios")
def administrar_usuarios(usuario=Depends(administrador_actual)):
    return RedirectResponse(url="/formularios#usuarios", status_code=303)

@router.post("/usuarios/estado")
def actualizar_estado_usuario(
    usuario_id: int = Form(..., ge=1),
    estado_id: int = Form(...),
    usuario_repo: UserRepositoryPort = Depends(get_usuario_repo),
    usuario=Depends(administrador_actual),
):
    if estado_id not in (1, 2):
        raise HTTPException(status_code=400, detail="El estado seleccionado no es válido.")
    if usuario_id == usuario["id"] and estado_id != 1:
        raise HTTPException(status_code=400, detail="No puede desactivar su propia cuenta.")
    if not usuario_repo.actualizar_estado(usuario_id, estado_id):
        raise HTTPException(
            status_code=400,
            detail="No se puede desactivar el último administrador activo o el usuario no existe.",
        )
    return RedirectResponse(url="/formularios#usuarios", status_code=303)
