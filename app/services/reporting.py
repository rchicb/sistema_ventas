from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any

from app.repositories.contracts import SalesRepositoryPort
from app.services.pricing import PricingService


def _fecha_reporte(valor: Any) -> date:
    if isinstance(valor, datetime):
        return valor.date()
    if isinstance(valor, date):
        return valor
    return date.fromisoformat(str(valor)[:10])


def agrupar_gastos_por_fecha(gastos: list[Any]) -> list[dict[str, Any]]:
    grupos = defaultdict(list)
    for gasto in gastos:
        grupos[_fecha_reporte(gasto[1])].append(gasto)

    return [
        {
            "fecha": fecha,
            "gastos": items,
            "total": sum(float(item[4]) for item in items),
        }
        for fecha, items in sorted(grupos.items(), reverse=True)
    ]


def listar_dias_sin_gastos(
    gastos_por_fecha: list[dict[str, Any]],
    fecha_inicio: date | None,
    fecha_fin: date | None,
) -> list[date]:
    if fecha_inicio is None or fecha_fin is None:
        return []

    fechas_registradas = {grupo["fecha"] for grupo in gastos_por_fecha}
    dias_sin_gastos = []
    fecha_actual = fecha_inicio
    while fecha_actual <= fecha_fin:
        if fecha_actual not in fechas_registradas:
            dias_sin_gastos.append(fecha_actual)
        fecha_actual += timedelta(days=1)
    return dias_sin_gastos


def procesar_reporte_vendedores(
    raw_reporte: list[Any],
) -> tuple[list[dict[str, Any]], float, float, float]:
    grupos = {}

    for fila in raw_reporte:
        vendedor_id, vendedor, fecha, ventas, comision = fila[:5]
        tipo = fila[10]
        if tipo == "resumen":
            fecha = _fecha_reporte(fecha)
            clave = (vendedor_id, fecha)
            grupo = grupos.setdefault(
                clave,
                {
                    "fecha": fecha,
                    "vendedor": vendedor,
                    "ventas": 0,
                    "comision": 0.0,
                    "pagado": 0.0,
                    "pendiente": 0.0,
                    "detalles": [],
                    "historico": True,
                },
            )
            grupo.update(
                ventas=ventas or 0,
                comision=float(comision or 0),
                pagado=float(fila[6] or 0),
                pendiente=float(fila[7] or 0),
                historico=False,
            )
        elif tipo == "pago":
            fecha = _fecha_reporte(fecha)
            grupo = grupos.get((vendedor_id, fecha))
            if grupo is not None:
                grupo["detalles"].append(
                    {
                        "fecha_pago": fila[8],
                        "monto": float(fila[5] or 0),
                        "pagado_acumulado": float(fila[6] or 0),
                        "pendiente": float(fila[7] or 0),
                        "administrador": fila[9],
                    }
                )
        elif tipo == "historico":
            fecha = _fecha_reporte(fila[8])
            clave = (vendedor_id, fecha)
            grupo = grupos.setdefault(
                clave,
                {
                    "fecha": fecha,
                    "vendedor": vendedor,
                    "ventas": 0,
                    "comision": 0.0,
                    "pagado": 0.0,
                    "pendiente": 0.0,
                    "detalles": [],
                    "historico": True,
                },
            )
            monto = float(fila[5] or 0)
            grupo["pagado"] += monto
            grupo["detalles"].append(
                {
                    "fecha_pago": fila[8],
                    "monto": monto,
                    "pagado_acumulado": float(fila[6] or 0),
                    "pendiente": 0.0,
                    "administrador": fila[9],
                }
            )

    reporte = list(grupos.values())
    reporte.sort(key=lambda fila: (fila["fecha"], fila["vendedor"]), reverse=True)
    total_pagado = sum(fila["pagado"] for fila in reporte)
    total_pendiente = sum(fila["pendiente"] for fila in reporte)
    total_comision = sum(fila["comision"] for fila in reporte)
    return reporte, total_pagado, total_pendiente, total_comision


def ventas_del_dia(
    venta_repo: SalesRepositoryPort, fecha: str, vendedor_id: int = None
) -> list[dict[str, Any]]:
    inicio = date.fromisoformat(fecha)
    ventas = venta_repo.obtener_reporte_ganancias(
        inicio, inicio + timedelta(days=1), vendedor_id
    ) or []
    return [
        {
            "id": venta[0],
            "vendedor": venta[1],
            "vendedores": [
                {"nombre": nombre, "pagado": nombre in (venta[11] or [])}
                for nombre in (venta[12] or [])
            ],
            "empresa": venta[2],
            "numero": venta[4],
            "color": venta[5],
            "base": venta[6],
            "vendido": venta[7],
            "comision": venta[8],
            "estado_pago": venta[10],
            "codigo": (
                f"{venta[3]} - {venta[13]}"
                if venta[13]
                else venta[3]
            ),
        }
        for venta in ventas
    ]


def procesar_reporte_ventas(
    raw_ventas: list[Any],
) -> tuple[list[dict[str, Any]], float, float, float]:
    ventas_procesadas = []
    total_bruto = 0.0
    total_comisiones = 0.0
    utilidad_antes_gastos = 0.0

    for item in raw_ventas:
        (
            venta_id,
            vendedor,
            empresa,
            codigo,
            talla,
            color,
            precio_base,
            precio_vendido,
            comision_asignada,
            fecha_venta,
            estado_pago,
            vendedores_pagados,
            vendedores_asignados,
            descripcion_producto,
            excluir_de_utilidad,
            sucursal_codigo,
            sucursal_nombre,
        ) = item

        precio_base = float(precio_base)
        precio_vendido = float(precio_vendido)
        comision_asignada = float(comision_asignada)
        comision = PricingService.calcular_ganancia_vendedor(comision_asignada)
        excluir_de_utilidad = bool(excluir_de_utilidad)
        precio_bruto = (
            precio_vendido - comision
            if excluir_de_utilidad
            else precio_vendido
        )
        utilidad = (
            0
            if excluir_de_utilidad
            else PricingService.calcular_utilidad_empresa(
                precio_vendido, precio_base, comision
            )
        )

        total_bruto += precio_bruto
        total_comisiones += comision
        utilidad_antes_gastos += utilidad
        ventas_procesadas.append(
            {
                "id": venta_id,
                "vendedor": vendedor,
                "vendedores": [
                    {
                        "nombre": nombre,
                        "pagado": nombre in (vendedores_pagados or []),
                    }
                    for nombre in (vendedores_asignados or [])
                ],
                "empresa": empresa,
                "codigo": (
                    f"{codigo} - {descripcion_producto}"
                    if descripcion_producto
                    else codigo
                ),
                "talla": talla,
                "color": color,
                "base": precio_base,
                "vendido": precio_vendido,
                "comision": comision,
                "utilidad": utilidad,
                "fecha": fecha_venta,
                "estado_pago": estado_pago,
                "sucursal_venta": f"{sucursal_codigo}",
            }
        )

    return (
        ventas_procesadas,
        total_bruto,
        total_comisiones,
        utilidad_antes_gastos,
    )
