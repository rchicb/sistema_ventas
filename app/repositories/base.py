from decimal import Decimal

from app.core.database import db_pool
from app.services.inventory import inventory_size_buckets
import psycopg2.extras

class BaseRepository:
    def execute_query(self, query: str, params: tuple = None, fetch: bool = False):
        conn = db_pool.get_connection()
        result = None
        try:
            with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cursor:
                cursor.execute(query, params or ())
                if fetch:
                    result = cursor.fetchall()
                conn.commit()
        finally:
            db_pool.put_connection(conn)
        return result


class CatalogRepository(BaseRepository):
    def actualizar_talla(
        self, letra_anterior, letra, inicio, fin, estado_id
    ) -> bool:
        conn = db_pool.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    "SELECT label FROM sizes WHERE label = %s FOR UPDATE",
                    (letra_anterior,),
                )
                if not cursor.fetchone():
                    conn.rollback()
                    return False

                if letra_anterior == letra:
                    cursor.execute(
                        """
                        UPDATE sizes
                        SET start_number = %s, end_number = %s, state_id = %s
                        WHERE label = %s
                        """,
                        (inicio, fin, estado_id, letra_anterior),
                    )
                else:
                    cursor.execute(
                        "SELECT 1 FROM sizes WHERE label = %s",
                        (letra,),
                    )
                    if cursor.fetchone():
                        raise ValueError("Ya existe una categoría con esa letra.")

                    cursor.execute(
                        """
                        SELECT 1
                        FROM base_price anterior
                        JOIN base_price nueva
                          ON nueva.product_id = anterior.product_id
                         AND nueva.size_label = %s
                        WHERE anterior.size_label = %s
                        LIMIT 1
                        """,
                        (letra, letra_anterior),
                    )
                    if cursor.fetchone():
                        raise ValueError(
                            "No se puede cambiar la letra: algún producto ya tiene "
                            "asignada esa categoría."
                        )

                    cursor.execute(
                        """
                        INSERT INTO sizes (label, start_number, end_number, state_id)
                        VALUES (%s, %s, %s, %s)
                        ON CONFLICT (label) DO NOTHING
                        """,
                        (letra, inicio, fin, estado_id),
                    )
                    if cursor.rowcount == 0:
                        raise ValueError("Ya existe una categoría con esa letra.")

                    cursor.execute(
                        "UPDATE base_price SET size_label = %s WHERE size_label = %s",
                        (letra, letra_anterior),
                    )
                    cursor.execute(
                        "DELETE FROM sizes WHERE label = %s",
                        (letra_anterior,),
                    )

            conn.commit()
            return True
        except Exception:
            conn.rollback()
            raise
        finally:
            db_pool.put_connection(conn)

    @staticmethod
    def _validar_talla_inventario(
        cursor,
        base_price_id: int,
        branch_id: int,
        color_id: int,
        size_start: Decimal,
        size_end: Decimal,
    ) -> None:
        cursor.execute(
            """
            SELECT bp.id, s.start_number, s.end_number
            FROM base_price bp
            JOIN products p ON p.id = bp.product_id
            JOIN companies c ON c.id = p.company_id
            JOIN sizes s ON s.label = bp.size_label
            WHERE bp.id = %s
              AND EXISTS (
                  SELECT 1 FROM branches branch
                  WHERE branch.id = %s
                    AND branch.branch_type = 'bodega'
                    AND branch.state_id = 1
              )
              AND bp.state_id = 1 AND p.state_id = 1
              AND c.state_id = 1 AND s.state_id = 1
              AND (
                  (%s IS NULL AND NOT EXISTS (
                      SELECT 1 FROM product_colors pc
                      WHERE pc.product_id = p.id
                  ))
                  OR EXISTS (
                      SELECT 1 FROM product_colors pc
                      WHERE pc.product_id = p.id AND pc.color_id = %s
                  )
              )
            FOR UPDATE OF bp
            """,
            (base_price_id, branch_id, color_id, color_id),
        )
        producto = cursor.fetchone()
        if not producto:
            raise ValueError(
                "El producto, la talla o el color seleccionado no está activo."
            )
        tallas_validas = inventory_size_buckets(producto[1], producto[2])
        talla_solicitada = (size_start, size_end)
        if talla_solicitada not in tallas_validas:
            raise ValueError("La talla seleccionada no corresponde al rango del producto.")

    @staticmethod
    def _agregar_existencias_a_talla(
        cursor,
        base_price_id: int,
        branch_id: int,
        color_id: int,
        size_start: Decimal,
        size_end: Decimal,
        cantidad: int,
    ) -> None:
        cursor.execute(
            """
            SELECT id FROM inventory_stock
            WHERE base_price_id = %s
              AND branch_id = %s
              AND color_id IS NOT DISTINCT FROM %s
              AND size_start = %s AND size_end = %s
            FOR UPDATE
            """,
            (base_price_id, branch_id, color_id, size_start, size_end),
        )
        fila = cursor.fetchone()
        if fila:
            cursor.execute(
                """
                UPDATE inventory_stock
                SET quantity = quantity + %s
                WHERE id = %s
                """,
                (cantidad, fila[0]),
            )
        else:
            cursor.execute(
                """
                INSERT INTO inventory_stock (
                    base_price_id, branch_id, color_id,
                    size_start, size_end, quantity
                )
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (
                    base_price_id, branch_id, color_id,
                    size_start, size_end, cantidad,
                ),
            )

    def agregar_existencias(
        self,
        base_price_id: int,
        branch_id: int,
        color_id: int,
        size_start: Decimal,
        size_end: Decimal,
        cantidad: int,
    ) -> int:
        if cantidad <= 0:
            raise ValueError("La cantidad de pares debe ser mayor que cero.")
        conn = db_pool.get_connection()
        try:
            with conn.cursor() as cursor:
                self._validar_talla_inventario(
                    cursor, base_price_id, branch_id, color_id, size_start, size_end
                )
                self._agregar_existencias_a_talla(
                    cursor, base_price_id, branch_id, color_id,
                    size_start, size_end, cantidad,
                )
                cursor.execute(
                    """
                    SELECT quantity FROM inventory_stock
                    WHERE base_price_id = %s
                      AND branch_id = %s
                      AND color_id IS NOT DISTINCT FROM %s
                      AND size_start = %s AND size_end = %s
                    """,
                    (base_price_id, branch_id, color_id, size_start, size_end),
                )
                cantidad_actualizada = cursor.fetchone()[0]
            conn.commit()
            return cantidad_actualizada
        except Exception:
            conn.rollback()
            raise
        finally:
            db_pool.put_connection(conn)

    def agregar_existencias_masivo(
        self,
        product_id: int,
        size_label: str,
        branch_id: int,
        items: list[tuple[int, int | None, Decimal, Decimal, int]],
    ) -> int:
        if not items:
            raise ValueError("Seleccione al menos una talla para actualizar.")
        if any(cantidad <= 0 for _, _, _, _, cantidad in items):
            raise ValueError("La cantidad de pares debe ser mayor que cero.")
        claves = {
            (base_price_id, color_id, size_start, size_end)
            for base_price_id, color_id, size_start, size_end, _ in items
        }
        if len(claves) != len(items):
            raise ValueError("No se puede actualizar una talla más de una vez.")

        conn = db_pool.get_connection()
        try:
            with conn.cursor() as cursor:
                for base_price_id, color_id, size_start, size_end, cantidad in items:
                    cursor.execute(
                        """
                        SELECT product_id, size_label
                        FROM base_price
                        WHERE id = %s
                        FOR UPDATE
                        """,
                        (base_price_id,),
                    )
                    producto = cursor.fetchone()
                    if not producto or producto != (product_id, size_label):
                        raise ValueError(
                            "La talla seleccionada no pertenece al producto y rango elegidos."
                        )
                    self._validar_talla_inventario(
                        cursor, base_price_id, branch_id, color_id,
                        size_start, size_end,
                    )
                    self._agregar_existencias_a_talla(
                        cursor, base_price_id, branch_id, color_id,
                        size_start, size_end, cantidad,
                    )
            conn.commit()
            return sum(cantidad for _, _, _, _, cantidad in items)
        except Exception:
            conn.rollback()
            raise
        finally:
            db_pool.put_connection(conn)

    def actualizar_existencias_masivo(
        self,
        branch_id: int,
        items: list[tuple[int, int | None, Decimal, Decimal, str, int]],
    ) -> int:
        if not items:
            raise ValueError("Seleccione al menos una existencia para actualizar.")
        if any(
            operacion not in {"agregar", "descontar", "reemplazar"}
            or cantidad < 0
            or cantidad > 2_147_483_647
            for _, _, _, _, operacion, cantidad in items
        ):
            raise ValueError("La operación o cantidad de una existencia no es válida.")
        claves = {
            (base_price_id, color_id, size_start, size_end)
            for base_price_id, color_id, size_start, size_end, _, _ in items
        }
        if len(claves) != len(items):
            raise ValueError("No se puede actualizar una talla más de una vez.")

        conn = db_pool.get_connection()
        try:
            with conn.cursor() as cursor:
                for (
                    base_price_id, color_id, size_start, size_end,
                    operacion, cantidad,
                ) in items:
                    self._validar_talla_inventario(
                        cursor, base_price_id, branch_id, color_id,
                        size_start, size_end,
                    )
                    cursor.execute(
                        """
                        SELECT id, quantity FROM inventory_stock
                        WHERE base_price_id = %s
                          AND branch_id = %s
                          AND color_id IS NOT DISTINCT FROM %s
                          AND size_start = %s AND size_end = %s
                        FOR UPDATE
                        """,
                        (
                            base_price_id, branch_id, color_id,
                            size_start, size_end,
                        ),
                    )
                    existencia = cursor.fetchone()
                    cantidad_actual = existencia[1] if existencia else 0
                    if operacion == "agregar":
                        cantidad_nueva = cantidad_actual + cantidad
                    elif operacion == "descontar":
                        cantidad_nueva = max(cantidad_actual - cantidad, 0)
                    else:
                        cantidad_nueva = cantidad
                    if cantidad_nueva > 2_147_483_647:
                        raise ValueError(
                            "La cantidad resultante supera el máximo permitido."
                        )
                    if existencia:
                        cursor.execute(
                            "UPDATE inventory_stock SET quantity = %s WHERE id = %s",
                            (cantidad_nueva, existencia[0]),
                        )
                    elif cantidad_nueva:
                        cursor.execute(
                            """
                            INSERT INTO inventory_stock (
                                base_price_id, branch_id, color_id,
                                size_start, size_end, quantity
                            )
                            VALUES (%s, %s, %s, %s, %s, %s)
                            """,
                            (
                                base_price_id, branch_id, color_id,
                                size_start, size_end, cantidad_nueva,
                            ),
                        )
            conn.commit()
            return len(items)
        except Exception:
            conn.rollback()
            raise
        finally:
            db_pool.put_connection(conn)

    def distribuir_existencias(
        self,
        base_price_id: int,
        branch_id: int,
        color_id: int,
        size_start: Decimal,
        size_end: Decimal,
        cantidad: int,
    ) -> int:
        if cantidad <= 0:
            raise ValueError("La cantidad de pares debe ser mayor que cero.")
        conn = db_pool.get_connection()
        try:
            with conn.cursor() as cursor:
                self._validar_talla_inventario(
                    cursor, base_price_id, branch_id, color_id,
                    size_start, size_end,
                )
                cursor.execute(
                    """
                    SELECT id, quantity FROM inventory_stock
                    WHERE base_price_id = %s
                      AND branch_id = %s
                      AND color_id IS NOT DISTINCT FROM %s
                      AND size_start IS NULL AND size_end IS NULL
                    FOR UPDATE
                    """,
                    (base_price_id, branch_id, color_id),
                )
                existencia_sin_talla = cursor.fetchone()
                if not existencia_sin_talla or existencia_sin_talla[1] < cantidad:
                    disponible = existencia_sin_talla[1] if existencia_sin_talla else 0
                    raise ValueError(
                        f"Solo hay {disponible} pares antiguos sin talla para asignar."
                    )

                self._agregar_existencias_a_talla(
                    cursor, base_price_id, branch_id, color_id,
                    size_start, size_end, cantidad,
                )
                cantidad_restante = existencia_sin_talla[1] - cantidad
                if cantidad_restante:
                    cursor.execute(
                        """
                        UPDATE inventory_stock SET quantity = %s WHERE id = %s
                        """,
                        (cantidad_restante, existencia_sin_talla[0]),
                    )
                else:
                    cursor.execute(
                        "DELETE FROM inventory_stock WHERE id = %s",
                        (existencia_sin_talla[0],),
                    )
            conn.commit()
            return cantidad_restante
        except Exception:
            conn.rollback()
            raise
        finally:
            db_pool.put_connection(conn)

    def asignar_muestras(
        self,
        origen_id: int,
        destino_id: int,
        usuario_id: int,
        items: list[tuple[int, int | None, Decimal, Decimal, int]],
    ) -> int:
        if origen_id < 1 or destino_id < 1 or origen_id == destino_id:
            raise ValueError("Seleccione dos ubicaciones diferentes.")
        if not items:
            raise ValueError("Agregue al menos un producto para asignar.")
        for base_price_id, color_id, size_start, size_end, cantidad in items:
            if (
                base_price_id < 1
                or (color_id is not None and color_id < 1)
                or not size_start.is_finite()
                or not size_end.is_finite()
                or size_start < 0
                or size_end < size_start
                or cantidad < 1
                or cantidad > 2_147_483_647
            ):
                raise ValueError("El producto, talla, color o cantidad no es válido.")
        claves = {
            (base_price_id, color_id, size_start, size_end)
            for base_price_id, color_id, size_start, size_end, _ in items
        }
        if len(claves) != len(items):
            raise ValueError("No se puede asignar dos veces el mismo producto, talla y color.")

        conn = db_pool.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT id, branch_type FROM branches
                    WHERE id = ANY(%s) AND branch_type IN ('bodega', 'venta')
                      AND state_id = 1
                    ORDER BY id
                    FOR SHARE
                    """,
                    ([origen_id, destino_id],),
                )
                ubicaciones = {
                    branch_id: branch_type
                    for branch_id, branch_type in cursor.fetchall()
                }
                if len(ubicaciones) != 2:
                    raise ValueError("El origen o destino no está activo.")
                if ubicaciones[origen_id] != "bodega":
                    raise ValueError(
                        "El origen debe ser una bodega activa; los puestos solo reciben "
                        "muestras desde bodegas."
                    )
                cursor.execute(
                    """
                    INSERT INTO sample_assignments (
                        source_branch_id, destination_branch_id, assigned_by
                    )
                    VALUES (%s, %s, %s)
                    RETURNING id
                    """,
                    (origen_id, destino_id, usuario_id),
                )
                assignment_id = cursor.fetchone()[0]

                for base_price_id, color_id, size_start, size_end, cantidad in sorted(
                    items,
                    key=lambda item: (
                        item[0], item[1] or 0, item[2], item[3]
                    ),
                ):
                    self._validar_talla_inventario(
                        cursor, base_price_id, origen_id, color_id,
                        size_start, size_end,
                    )
                    cursor.execute(
                        """
                        SELECT item.id
                        FROM sample_assignment_items item
                        JOIN sample_assignments assignment
                          ON assignment.id = item.assignment_id
                        WHERE assignment.destination_branch_id = %s
                          AND item.base_price_id = %s
                          AND item.color_id IS NOT DISTINCT FROM %s
                          AND item.size_start = %s AND item.size_end = %s
                          AND item.is_active = TRUE
                        ORDER BY item.id
                        FOR UPDATE OF item
                        """,
                        (origen_id, base_price_id, color_id, size_start, size_end),
                    )
                    cursor.fetchall()
                    cursor.execute(
                        """
                        SELECT id
                        FROM inventory_stock
                        WHERE branch_id = ANY(%s)
                          AND base_price_id = %s
                          AND color_id IS NOT DISTINCT FROM %s
                          AND size_start = %s AND size_end = %s
                        ORDER BY branch_id, id
                        FOR UPDATE
                        """,
                        (
                            [origen_id, destino_id], base_price_id, color_id,
                            size_start, size_end,
                        ),
                    )
                    cursor.fetchall()
                    cursor.execute(
                        """
                        SELECT id, quantity
                        FROM inventory_stock
                        WHERE base_price_id = %s
                          AND branch_id = %s
                          AND color_id IS NOT DISTINCT FROM %s
                          AND size_start = %s AND size_end = %s
                        FOR UPDATE
                        """,
                        (base_price_id, origen_id, color_id, size_start, size_end),
                    )
                    existencia = cursor.fetchone()
                    cantidad_disponible = existencia[1] if existencia else 0
                    if cantidad_disponible < cantidad:
                        raise ValueError(
                            f"Existencia insuficiente para el producto {base_price_id}, "
                            f"talla {size_start}-{size_end}: se solicitaron {cantidad} "
                            f"y hay {cantidad_disponible}."
                        )
                    cursor.execute(
                        """
                        UPDATE inventory_stock
                        SET quantity = quantity - %s
                        WHERE id = %s
                        RETURNING quantity
                        """,
                        (cantidad, existencia[0]),
                    )
                    cantidad_restante = cursor.fetchone()[0]
                    self._agregar_existencias_a_talla(
                        cursor, base_price_id, destino_id, color_id,
                        size_start, size_end, cantidad,
                    )
                    if cantidad_restante == 0:
                        cursor.execute(
                            """
                            UPDATE sample_assignment_items AS item
                            SET is_active = FALSE
                            FROM sample_assignments AS assignment
                            WHERE assignment.id = item.assignment_id
                              AND assignment.destination_branch_id = %s
                              AND item.base_price_id = %s
                              AND item.color_id IS NOT DISTINCT FROM %s
                              AND item.size_start = %s AND item.size_end = %s
                              AND item.is_active = TRUE
                            """,
                            (origen_id, base_price_id, color_id, size_start, size_end),
                        )
                    cursor.execute(
                        """
                        INSERT INTO sample_assignment_items (
                            assignment_id, base_price_id, color_id,
                            size_start, size_end, quantity
                        )
                        VALUES (%s, %s, %s, %s, %s, %s)
                        """,
                        (
                            assignment_id, base_price_id, color_id,
                            size_start, size_end, cantidad,
                        ),
                    )

            conn.commit()
            return sum(cantidad for _, _, _, _, cantidad in items)
        except Exception:
            conn.rollback()
            raise
        finally:
            db_pool.put_connection(conn)

    def ajustar_inventario_muestra(
        self,
        ubicacion_id: int,
        bodega_id: int | None,
        base_price_id: int,
        color_id: int | None,
        size_start: Decimal,
        size_end: Decimal,
        cantidad: int,
        operacion: str,
    ) -> int:
        if operacion not in {"disminuir", "devolver", "retirar"}:
            raise ValueError("Seleccione una operación válida.")
        if (
            ubicacion_id < 1
            or (operacion == "devolver" and (bodega_id is None or bodega_id < 1))
            or base_price_id < 1
            or (color_id is not None and color_id < 1)
            or not size_start.is_finite()
            or not size_end.is_finite()
            or size_start < 0
            or size_end < size_start
            or (operacion != "retirar" and cantidad < 1)
            or cantidad < 0
            or cantidad > 2_147_483_647
        ):
            raise ValueError("El producto, talla, color o cantidad no es válido.")

        conn = db_pool.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT id, branch_type FROM branches
                    WHERE id = %s AND branch_type = 'venta' AND state_id = 1
                    FOR SHARE
                    """,
                    (ubicacion_id,),
                )
                ubicacion = cursor.fetchone()
                if not ubicacion:
                    raise ValueError("El puesto seleccionado no está activo.")
                if operacion == "devolver":
                    cursor.execute(
                        """
                        SELECT id FROM branches
                        WHERE id = %s AND branch_type = 'bodega' AND state_id = 1
                        FOR SHARE
                        """,
                        (bodega_id,),
                    )
                    if not cursor.fetchone():
                        raise ValueError("La bodega seleccionada no está activa.")
                cursor.execute(
                    """
                    SELECT item.id
                    FROM sample_assignment_items item
                    JOIN sample_assignments assignment
                      ON assignment.id = item.assignment_id
                    WHERE assignment.destination_branch_id = %s
                      AND item.base_price_id = %s
                      AND item.color_id IS NOT DISTINCT FROM %s
                      AND item.size_start = %s AND item.size_end = %s
                      AND item.is_active = TRUE
                    ORDER BY item.id
                    FOR UPDATE OF item
                    """,
                    (ubicacion_id, base_price_id, color_id, size_start, size_end),
                )
                if not cursor.fetchall():
                    raise ValueError("El producto no está asignado a esta ubicación.")
                cursor.execute(
                    """
                    SELECT id, quantity
                    FROM inventory_stock
                    WHERE branch_id = %s AND base_price_id = %s
                      AND color_id IS NOT DISTINCT FROM %s
                      AND size_start = %s AND size_end = %s
                    FOR UPDATE
                    """,
                    (ubicacion_id, base_price_id, color_id, size_start, size_end),
                )
                existencia = cursor.fetchone()
                cantidad_disponible = existencia[1] if existencia else 0
                if operacion == "retirar":
                    if existencia and cantidad_disponible:
                        cursor.execute(
                            """
                            UPDATE inventory_stock
                            SET quantity = 0
                            WHERE id = %s
                            """,
                            (existencia[0],),
                        )
                    cursor.execute(
                        """
                        UPDATE sample_assignment_items AS item
                        SET is_active = FALSE
                        FROM sample_assignments AS assignment
                        WHERE assignment.id = item.assignment_id
                          AND assignment.destination_branch_id = %s
                          AND item.base_price_id = %s
                          AND item.color_id IS NOT DISTINCT FROM %s
                          AND item.size_start = %s AND item.size_end = %s
                          AND item.is_active = TRUE
                        """,
                        (ubicacion_id, base_price_id, color_id, size_start, size_end),
                    )
                    conn.commit()
                    return cantidad_disponible
                if cantidad_disponible < cantidad:
                    raise ValueError(
                        f"Solo hay {cantidad_disponible} par(es) disponibles en la ubicación."
                    )
                cursor.execute(
                    """
                    UPDATE inventory_stock
                    SET quantity = quantity - %s
                    WHERE id = %s
                    RETURNING quantity
                    """,
                    (cantidad, existencia[0]),
                )
                cantidad_restante = cursor.fetchone()[0]
                if operacion == "devolver":
                    if bodega_id is None:
                        raise ValueError("Seleccione una bodega de destino.")
                    self._agregar_existencias_a_talla(
                        cursor, base_price_id, bodega_id, color_id,
                        size_start, size_end, cantidad,
                    )

            conn.commit()
            return cantidad_restante
        except Exception:
            conn.rollback()
            raise
        finally:
            db_pool.put_connection(conn)

    def guardar_producto_duplicado(
        self,
        company_id: int,
        code: str,
        description: str,
        product_state_id: int,
        size_label: str,
        prices: tuple,
        price_state_id: int,
        color_ids: list[int],
    ):
        conn = db_pool.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    "SELECT id FROM companies WHERE id = %s FOR UPDATE",
                    (company_id,),
                )
                if not cursor.fetchone():
                    conn.commit()
                    return None

                cursor.execute(
                    """
                    SELECT id FROM products
                    WHERE company_id = %s AND code = %s
                    FOR UPDATE
                    """,
                    (company_id, code),
                )
                producto_existente = cursor.fetchone()
                if producto_existente:
                    product_id = producto_existente[0]
                else:
                    cursor.execute(
                        """
                        INSERT INTO products (company_id, code, description, state_id)
                        VALUES (%s, %s, %s, %s)
                        ON CONFLICT (company_id, code) DO NOTHING
                        RETURNING id
                        """,
                        (company_id, code, description, product_state_id),
                    )
                    producto_nuevo = cursor.fetchone()
                    if producto_nuevo:
                        product_id = producto_nuevo[0]
                    else:
                        cursor.execute(
                            """
                            SELECT id FROM products
                            WHERE company_id = %s AND code = %s
                            FOR UPDATE
                            """,
                            (company_id, code),
                        )
                        producto_existente = cursor.fetchone()
                        if not producto_existente:
                            raise ValueError(
                                "No se pudo crear ni localizar el producto duplicado."
                            )
                        product_id = producto_existente[0]

                cursor.execute(
                    """
                    INSERT INTO base_price (
                        product_id, size_label, cost_without_discount,
                        cost_with_discount, sale_price_suggested, state_id
                    )
                    VALUES (%s, %s, %s, %s, %s, %s)
                    ON CONFLICT (product_id, size_label) DO NOTHING
                    RETURNING id
                    """,
                    (
                        product_id, size_label, *prices, price_state_id,
                    ),
                )
                precio_nuevo = cursor.fetchone()
                if not precio_nuevo:
                    raise ValueError(
                        "El producto con ese código ya tiene asignada esa talla."
                    )

                if color_ids:
                    cursor.execute(
                        """
                        INSERT INTO product_colors (product_id, color_id)
                        SELECT %s, selected.color_id
                        FROM unnest(%s::int[]) AS selected(color_id)
                        ON CONFLICT (product_id, color_id) DO NOTHING
                        """,
                        (product_id, color_ids),
                    )
            conn.commit()
            return product_id, precio_nuevo[0]
        except Exception:
            conn.rollback()
            raise
        finally:
            db_pool.put_connection(conn)

    def actualizar_producto_sin_precio(
        self,
        product_id: int,
        company_id: int,
        code: str,
        description: str,
        state_id: int,
        color_ids: list[int],
        size_label: str = None,
        prices: tuple = None,
    ):
        conn = db_pool.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    """
                    UPDATE products
                    SET company_id = %s, code = %s, description = %s, state_id = %s
                    WHERE id = %s
                    RETURNING id
                    """,
                    (company_id, code, description, state_id, product_id),
                )
                if not cursor.fetchone():
                    conn.commit()
                    return None

                if size_label is not None and prices is not None:
                    cursor.execute(
                        """
                        INSERT INTO base_price (
                            product_id, size_label, cost_without_discount,
                            cost_with_discount, sale_price_suggested, state_id
                        )
                        VALUES (%s, %s, %s, %s, %s, %s)
                        ON CONFLICT (product_id, size_label) DO NOTHING
                        RETURNING id
                        """,
                        (product_id, size_label, *prices, state_id),
                    )
                    if not cursor.fetchone():
                        raise ValueError(
                            "Ya existe un registro para ese producto y categoría de talla."
                        )

                cursor.execute(
                    "DELETE FROM product_colors WHERE product_id = %s",
                    (product_id,),
                )
                if color_ids:
                    cursor.execute(
                        """
                        INSERT INTO product_colors (product_id, color_id)
                        SELECT %s, selected.color_id
                        FROM unnest(%s::int[]) AS selected(color_id)
                        """,
                        (product_id, color_ids),
                    )
            conn.commit()
            return product_id
        except Exception:
            conn.rollback()
            raise
        finally:
            db_pool.put_connection(conn)

    def fusionar_talla_duplicada(
        self,
        product_id: int,
        precio_id: int,
        producto_existente_id: int,
        size_label: str,
        prices: tuple,
        state_id: int,
        color_ids: list[int],
    ):
        conn = db_pool.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT id
                    FROM products
                    WHERE id = ANY(%s)
                    ORDER BY id
                    FOR UPDATE
                    """,
                    ([product_id, producto_existente_id],),
                )
                productos_bloqueados = cursor.fetchall()
                if len(productos_bloqueados) != 2 or product_id == producto_existente_id:
                    conn.commit()
                    return None

                cursor.execute(
                    """
                    SELECT id FROM base_price
                    WHERE id = %s AND product_id = %s
                    FOR UPDATE
                    """,
                    (precio_id, product_id),
                )
                if not cursor.fetchone():
                    conn.commit()
                    return None

                cursor.execute(
                    """
                    SELECT 1 FROM sales
                    WHERE base_price_id = %s
                    LIMIT 1
                    """,
                    (precio_id,),
                )
                if cursor.fetchone():
                    raise ValueError(
                        "No se puede asociar esta talla porque ya tiene ventas registradas."
                    )

                cursor.execute(
                    """
                    INSERT INTO base_price (
                        product_id, size_label, cost_without_discount,
                        cost_with_discount, sale_price_suggested, state_id
                    )
                    VALUES (%s, %s, %s, %s, %s, %s)
                    ON CONFLICT (product_id, size_label) DO NOTHING
                    RETURNING id
                    """,
                    (
                        producto_existente_id, size_label, *prices, state_id,
                    ),
                )
                precio_nuevo = cursor.fetchone()
                if not precio_nuevo:
                    raise ValueError(
                        "El producto con ese código ya tiene asignada esa talla."
                    )

                cursor.execute(
                    "DELETE FROM base_price WHERE id = %s AND product_id = %s",
                    (precio_id, product_id),
                )
                if cursor.rowcount != 1:
                    raise ValueError(
                        "No se pudo mover la talla duplicada al producto existente."
                    )

                if color_ids:
                    cursor.execute(
                        """
                        INSERT INTO product_colors (product_id, color_id)
                        SELECT %s, selected.color_id
                        FROM unnest(%s::int[]) AS selected(color_id)
                        ON CONFLICT (product_id, color_id) DO NOTHING
                        """,
                        (producto_existente_id, color_ids),
                    )

                cursor.execute(
                    """
                    DELETE FROM products p
                    WHERE p.id = %s
                      AND NOT EXISTS (
                          SELECT 1 FROM base_price bp WHERE bp.product_id = p.id
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM sales s WHERE s.product_id = p.id
                      )
                    """,
                    (product_id,),
                )
            conn.commit()
            return precio_nuevo[0]
        except Exception:
            conn.rollback()
            raise
        finally:
            db_pool.put_connection(conn)

    def eliminar_registro_catalogo(self, product_id: int, precio_id: int = None):
        conn = db_pool.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    "SELECT id FROM products WHERE id = %s FOR UPDATE",
                    (product_id,),
                )
                if not cursor.fetchone():
                    conn.commit()
                    return None

                if precio_id is not None:
                    cursor.execute(
                        """
                        DELETE FROM base_price bp
                        WHERE bp.id = %s AND bp.product_id = %s
                          AND NOT EXISTS (
                              SELECT 1 FROM sales s WHERE s.base_price_id = bp.id
                          )
                        RETURNING bp.id
                        """,
                        (precio_id, product_id),
                    )
                    eliminado = cursor.fetchone()
                    if eliminado:
                        conn.commit()
                        return eliminado[0]

                    cursor.execute(
                        "SELECT id FROM base_price WHERE id = %s AND product_id = %s",
                        (precio_id, product_id),
                    )
                    if not cursor.fetchone():
                        conn.commit()
                        return None
                    raise ValueError(
                        "No se puede eliminar esta talla porque tiene ventas registradas."
                    )

                cursor.execute(
                    """
                    DELETE FROM products p
                    WHERE p.id = %s
                      AND NOT EXISTS (
                          SELECT 1 FROM base_price bp WHERE bp.product_id = p.id
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM sales s WHERE s.product_id = p.id
                      )
                    RETURNING p.id
                    """,
                    (product_id,),
                )
                eliminado = cursor.fetchone()
                if eliminado:
                    conn.commit()
                    return eliminado[0]
                cursor.execute(
                    "SELECT 1 FROM base_price WHERE product_id = %s LIMIT 1",
                    (product_id,),
                )
                if cursor.fetchone():
                    raise ValueError(
                        "Seleccione la talla y el precio para eliminar solo ese registro."
                    )
                raise ValueError(
                    "No se puede eliminar el producto porque tiene ventas registradas."
                )
        except Exception:
            conn.rollback()
            raise
        finally:
            db_pool.put_connection(conn)

    def reemplazar_colores_producto(self, product_id: int, color_ids: list[int]):
        conn = db_pool.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    "DELETE FROM product_colors WHERE product_id = %s",
                    (product_id,),
                )
                if color_ids:
                    cursor.execute(
                        """
                        INSERT INTO product_colors (product_id, color_id)
                        SELECT %s, selected.color_id
                        FROM unnest(%s::int[]) AS selected(color_id)
                        """,
                        (product_id, color_ids),
                    )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            db_pool.put_connection(conn)

    def guardar_colores_y_precio_producto(
        self,
        product_id: int,
        color_ids: list[int],
        size_label: str = None,
        prices: tuple = None,
    ):
        conn = db_pool.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    "DELETE FROM product_colors WHERE product_id = %s",
                    (product_id,),
                )
                if color_ids:
                    cursor.execute(
                        """
                        INSERT INTO product_colors (product_id, color_id)
                        SELECT %s, selected.color_id
                        FROM unnest(%s::int[]) AS selected(color_id)
                        """,
                        (product_id, color_ids),
                    )
                if size_label is not None and prices is not None:
                    cursor.execute(
                        """
                        INSERT INTO base_price (
                            product_id, size_label, cost_without_discount,
                            cost_with_discount, sale_price_suggested, state_id
                        )
                        VALUES (%s, %s, %s, %s, %s, 1)
                        ON CONFLICT (product_id, size_label)
                        DO UPDATE SET
                            cost_without_discount = EXCLUDED.cost_without_discount,
                            cost_with_discount = EXCLUDED.cost_with_discount,
                            sale_price_suggested = EXCLUDED.sale_price_suggested,
                            state_id = EXCLUDED.state_id
                        """,
                        (product_id, size_label, *prices),
                    )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            db_pool.put_connection(conn)
