from contextlib import contextmanager
import time
import psycopg2
from psycopg2 import pool
from app.core.config import settings

class DatabaseConnectionPool:
    def __init__(self):
        self._pool = None

    def initialize(self):
        for i in range(5):
            try:
                self._pool = psycopg2.pool.ThreadedConnectionPool(
                    1,
                    10,
                    dsn=settings.DATABASE_URL,
                    options="-c timezone=America/Guatemala",
                )
                print("Pool de conexiones a PostgreSQL inicializado con éxito.")
                return
            except psycopg2.OperationalError as e:
                print(f"Esperando a la base de datos... Reintento {i+1}/5. Error: {e}")
                time.sleep(3)
        raise Exception("No se pudo conectar a la base de datos PostgreSQL.")

    def get_connection(self):
        if not self._pool:
            raise Exception("El pool de conexiones no está inicializado.")
        return self._pool.getconn()

    def put_connection(self, conn):
        if self._pool and conn:
            self._pool.putconn(conn)

    @contextmanager
    def transaction(self):
        conn = self.get_connection()
        try:
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            self.put_connection(conn)

    def close_all(self):
        if self._pool:
            self._pool.closeall()

db_pool = DatabaseConnectionPool()

def init_db():
    commands = [
        """
        CREATE TABLE IF NOT EXISTS states (
            id INT PRIMARY KEY,
            name VARCHAR(50) UNIQUE NOT NULL,
            module VARCHAR(30) NOT NULL,
            description VARCHAR(150)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS sizes (
            label CHAR(1) PRIMARY KEY,
            start_number INT NOT NULL,
            end_number INT NOT NULL,
            state_id INT NOT NULL DEFAULT 1 REFERENCES states(id)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS seller (
            id SERIAL PRIMARY KEY,
            name VARCHAR(100) NOT NULL,
            code INT NOT NULL,
            state_id INT NOT NULL DEFAULT 1 REFERENCES states(id)
        )
        """,
        """
        CREATE SEQUENCE IF NOT EXISTS seller_id_seq
        """,
        """
        ALTER SEQUENCE seller_id_seq OWNED BY seller.id
        """,
        """
        ALTER TABLE seller
        ALTER COLUMN id SET DEFAULT nextval('seller_id_seq')
        """,
        """
        CREATE TABLE IF NOT EXISTS app_users (
            id SERIAL PRIMARY KEY,
            username VARCHAR(80) NOT NULL,
            password_hash VARCHAR(255) NOT NULL,
            role VARCHAR(20) NOT NULL CHECK (role IN ('admin', 'vendedor')),
            seller_id INT UNIQUE REFERENCES seller(id),
            state_id INT NOT NULL DEFAULT 1 REFERENCES states(id),
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CHECK (
                (role = 'admin' AND seller_id IS NULL)
                OR (role = 'vendedor' AND seller_id IS NOT NULL)
            )
        )
        """,
        """
        CREATE UNIQUE INDEX IF NOT EXISTS app_users_username_lower_idx
        ON app_users (lower(username))
        """,
        """
        CREATE TABLE IF NOT EXISTS companies (
            id SERIAL PRIMARY KEY,
            name VARCHAR(100) NOT NULL UNIQUE,
            state_id INT NOT NULL DEFAULT 1 REFERENCES states(id)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS products (
            id SERIAL PRIMARY KEY,
            company_id INT NOT NULL REFERENCES companies(id) ON DELETE RESTRICT,
            code VARCHAR(50) NOT NULL,
            description VARCHAR(100) NOT NULL DEFAULT '',
            state_id INT NOT NULL DEFAULT 1 REFERENCES states(id),
            UNIQUE (company_id, code)
        )
        """,
        """
        ALTER TABLE products
        ADD COLUMN IF NOT EXISTS description VARCHAR(100) NOT NULL DEFAULT ''
        """,
        """
        CREATE TABLE IF NOT EXISTS colors (
            id SERIAL PRIMARY KEY,
            name VARCHAR(100) NOT NULL UNIQUE
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS product_colors (
            product_id INT NOT NULL REFERENCES products(id) ON DELETE CASCADE,
            color_id INT NOT NULL REFERENCES colors(id) ON DELETE RESTRICT,
            PRIMARY KEY (product_id, color_id)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS base_price (
            id SERIAL PRIMARY KEY,
            product_id INT NOT NULL REFERENCES products(id) ON DELETE CASCADE,
            size_label CHAR(1) NOT NULL REFERENCES sizes(label),
            cost_without_discount NUMERIC(10, 2) NOT NULL,
            cost_with_discount NUMERIC(10, 2) NOT NULL,
            sale_price_suggested NUMERIC(10, 2) NOT NULL,
            state_id INT NOT NULL DEFAULT 1 REFERENCES states(id),
            UNIQUE (product_id, size_label)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS branches (
            id SERIAL PRIMARY KEY,
            code VARCHAR(20) NOT NULL UNIQUE,
            description VARCHAR(100) NOT NULL,
            branch_type VARCHAR(20) NOT NULL DEFAULT 'venta',
            state_id INT NOT NULL DEFAULT 1 REFERENCES states(id)
        )
        """,
        """
        ALTER TABLE branches
        ADD COLUMN IF NOT EXISTS branch_type VARCHAR(20) NOT NULL DEFAULT 'venta'
        """,
        """
        CREATE TABLE IF NOT EXISTS sales (
            id SERIAL PRIMARY KEY,
            seller_id INT NOT NULL REFERENCES seller(id),
            branch_id INT REFERENCES branches(id),
            product_id INT NOT NULL REFERENCES products(id),
            color_id INT REFERENCES colors(id),
            number_sold NUMERIC(10, 2) NOT NULL DEFAULT 0,
            historical_base_price NUMERIC(10, 2) NOT NULL,
            sale_price NUMERIC(10, 2) NOT NULL,
            commission INT NOT NULL,
            base_price_id INT REFERENCES base_price(id),
            created_at DATE DEFAULT CURRENT_DATE,
            product_description VARCHAR(200),
            exclude_from_profit BOOLEAN NOT NULL DEFAULT FALSE
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS inventory_stock (
            id SERIAL PRIMARY KEY,
            base_price_id INT NOT NULL REFERENCES base_price(id) ON DELETE CASCADE,
            branch_id INT REFERENCES branches(id),
            color_id INT REFERENCES colors(id) ON DELETE RESTRICT,
            size_start NUMERIC(5, 2),
            size_end NUMERIC(5, 2),
            quantity INT NOT NULL DEFAULT 0 CHECK (quantity >= 0)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS sample_assignments (
            id SERIAL PRIMARY KEY,
            source_branch_id INT NOT NULL REFERENCES branches(id),
            destination_branch_id INT NOT NULL REFERENCES branches(id),
            assigned_by INT NOT NULL REFERENCES app_users(id),
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS sample_assignment_items (
            id SERIAL PRIMARY KEY,
            assignment_id INT NOT NULL
                REFERENCES sample_assignments(id) ON DELETE CASCADE,
            base_price_id INT NOT NULL REFERENCES base_price(id) ON DELETE RESTRICT,
            color_id INT REFERENCES colors(id) ON DELETE RESTRICT,
            size_start NUMERIC(5, 2) NOT NULL,
            size_end NUMERIC(5, 2) NOT NULL,
            quantity INT NOT NULL CHECK (quantity > 0),
            is_active BOOLEAN NOT NULL DEFAULT TRUE,
            CHECK (size_start <= size_end)
        )
        """,
        """
        ALTER TABLE sample_assignment_items
        ADD COLUMN IF NOT EXISTS is_active BOOLEAN NOT NULL DEFAULT TRUE
        """,
        """
        ALTER TABLE inventory_stock
        ADD COLUMN IF NOT EXISTS size_start NUMERIC(5, 2)
        """,
        """
        ALTER TABLE inventory_stock
        ADD COLUMN IF NOT EXISTS size_end NUMERIC(5, 2)
        """,
        """
        ALTER TABLE inventory_stock
        ADD COLUMN IF NOT EXISTS branch_id INT REFERENCES branches(id)
        """,
        """
        DROP INDEX IF EXISTS inventory_stock_without_color_idx
        """,
        """
        DROP INDEX IF EXISTS inventory_stock_with_color_idx
        """,
        """
        DROP INDEX IF EXISTS inventory_stock_without_color_size_idx
        """,
        """
        DROP INDEX IF EXISTS inventory_stock_with_color_size_idx
        """,
        """
        DROP INDEX IF EXISTS inventory_stock_without_color_unassigned_idx
        """,
        """
        DROP INDEX IF EXISTS inventory_stock_with_color_unassigned_idx
        """,
        """
        CREATE UNIQUE INDEX IF NOT EXISTS inventory_stock_without_color_size_branch_idx
        ON inventory_stock (branch_id, base_price_id, size_start, size_end)
        WHERE color_id IS NULL AND size_start IS NOT NULL AND size_end IS NOT NULL
        """,
        """
        CREATE UNIQUE INDEX IF NOT EXISTS inventory_stock_with_color_size_branch_idx
        ON inventory_stock (branch_id, base_price_id, color_id, size_start, size_end)
        WHERE color_id IS NOT NULL AND size_start IS NOT NULL AND size_end IS NOT NULL
        """,
        """
        CREATE UNIQUE INDEX IF NOT EXISTS inventory_stock_without_color_unassigned_branch_idx
        ON inventory_stock (branch_id, base_price_id)
        WHERE color_id IS NULL AND size_start IS NULL AND size_end IS NULL
        """,
        """
        CREATE UNIQUE INDEX IF NOT EXISTS inventory_stock_with_color_unassigned_branch_idx
        ON inventory_stock (branch_id, base_price_id, color_id)
        WHERE color_id IS NOT NULL AND size_start IS NULL AND size_end IS NULL
        """,
        """
        ALTER TABLE sales
        ADD COLUMN IF NOT EXISTS inventory_deducted BOOLEAN NOT NULL DEFAULT FALSE
        """,
        """
        ALTER TABLE sales
        ADD COLUMN IF NOT EXISTS is_sample BOOLEAN NOT NULL DEFAULT FALSE
        """,
        """
        ALTER TABLE sales
        ADD COLUMN IF NOT EXISTS inventory_branch_id INT REFERENCES branches(id)
        """,
        """
        ALTER TABLE sales
        ADD COLUMN IF NOT EXISTS product_description VARCHAR(200)
        """,
        """
        ALTER TABLE sales
        ADD COLUMN IF NOT EXISTS exclude_from_profit BOOLEAN NOT NULL DEFAULT FALSE
        """,
        """
        UPDATE sales AS sale
        SET exclude_from_profit = TRUE
        FROM products p
        JOIN companies c ON c.id = p.company_id
        WHERE sale.product_id = p.id
          AND LOWER(BTRIM(c.name)) = 'rebajado'
          AND LOWER(BTRIM(p.code)) = 'rebajado'
          AND sale.exclude_from_profit = FALSE
        """,
        """
        ALTER TABLE sales
        ADD COLUMN IF NOT EXISTS branch_id INT REFERENCES branches(id)
        """,
        """
        ALTER TABLE sales
        ADD COLUMN IF NOT EXISTS color_id INT REFERENCES colors(id)
        """,
        """
        ALTER TABLE sales
        ADD COLUMN IF NOT EXISTS number_sold NUMERIC(10, 2) NOT NULL DEFAULT 0
        """,
        """
        ALTER TABLE sales
        ALTER COLUMN number_sold TYPE NUMERIC(10, 2)
        USING number_sold::NUMERIC(10, 2)
        """,
        """
        ALTER TABLE sales
        DROP COLUMN IF EXISTS numero_vendido
        """,
        """
        ALTER TABLE sales
        DROP COLUMN IF EXISTS quantity_sold
        """,
        """
        ALTER TABLE sales
        ALTER COLUMN commission TYPE NUMERIC(10, 2)
        USING commission::NUMERIC(10, 2)
        """,
        """
        CREATE TABLE IF NOT EXISTS sales_commissions (
            sale_id INT NOT NULL REFERENCES sales(id) ON DELETE CASCADE,
            seller_id INT NOT NULL REFERENCES seller(id) ON DELETE RESTRICT,
            commission NUMERIC(10, 2) NOT NULL CHECK (commission >= 0),
            PRIMARY KEY (sale_id, seller_id)
        )
        """,
        """
        INSERT INTO sales_commissions (sale_id, seller_id, commission)
        SELECT id, seller_id, commission
        FROM sales
        ON CONFLICT (sale_id, seller_id) DO NOTHING
        """,
        """
        CREATE TABLE IF NOT EXISTS daily_expenses (
            id SERIAL PRIMARY KEY,
            expense_date DATE NOT NULL DEFAULT CURRENT_DATE,
            category VARCHAR(30) NOT NULL CHECK (
                category IN (
                    'Comida', 'Refacciones', 'Tortillas', 'Frescos',
                    'Desayuno', 'Almuerzo', 'Pan', 'Pago Bodega', 'Pago Puestos', 'Otros gastos varios'
                )
            ),
            description VARCHAR(200),
            amount NUMERIC(10, 2) NOT NULL CHECK (amount >= 0),
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS seller_payments (
            id SERIAL PRIMARY KEY,
            seller_id INT NOT NULL REFERENCES seller(id),
            payment_date DATE NOT NULL DEFAULT CURRENT_DATE,
            amount NUMERIC(10, 2) NOT NULL CHECK (amount >= 0),
            notes VARCHAR(200),
            UNIQUE (seller_id, payment_date)
        )
        """,
        """
        ALTER TABLE seller_payments
        DROP CONSTRAINT IF EXISTS seller_payments_seller_id_payment_date_key
        """,
        """
        ALTER TABLE seller_payments
        ADD COLUMN IF NOT EXISTS admin_user_id INT REFERENCES app_users(id)
        """,
        """
        CREATE TABLE IF NOT EXISTS seller_payment_sales (
            seller_payment_id INT NOT NULL REFERENCES seller_payments(id) ON DELETE CASCADE,
            sale_id INT NOT NULL,
            seller_id INT NOT NULL,
            PRIMARY KEY (sale_id, seller_id),
            FOREIGN KEY (sale_id, seller_id)
                REFERENCES sales_commissions(sale_id, seller_id) ON DELETE CASCADE
        )
        """,
        """
        ALTER TABLE seller_payment_sales
        ADD COLUMN IF NOT EXISTS commission_paid NUMERIC(10, 2)
        """,
        """
        UPDATE seller_payment_sales paid_sale
        SET commission_paid = commission.commission
        FROM sales_commissions commission
        WHERE commission.sale_id = paid_sale.sale_id
          AND commission.seller_id = paid_sale.seller_id
          AND paid_sale.commission_paid IS NULL
        """,
        """
        UPDATE seller_payment_sales
        SET commission_paid = 0
        WHERE commission_paid IS NULL
        """,
        """
        ALTER TABLE seller_payment_sales
        ALTER COLUMN commission_paid SET DEFAULT 0,
        ALTER COLUMN commission_paid SET NOT NULL
        """,
        """
        ALTER TABLE seller_payment_sales
        DROP CONSTRAINT IF EXISTS seller_payment_sales_sale_id_seller_id_fkey
        """,
        """
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conrelid = 'seller_payment_sales'::regclass
                  AND conname = 'seller_payment_sales_sale_id_fkey'
            ) THEN
                ALTER TABLE seller_payment_sales
                ADD CONSTRAINT seller_payment_sales_sale_id_fkey
                FOREIGN KEY (sale_id) REFERENCES sales(id) ON DELETE CASCADE;
            END IF;
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conrelid = 'seller_payment_sales'::regclass
                  AND conname = 'seller_payment_sales_seller_id_fkey'
            ) THEN
                ALTER TABLE seller_payment_sales
                ADD CONSTRAINT seller_payment_sales_seller_id_fkey
                FOREIGN KEY (seller_id) REFERENCES seller(id) ON DELETE RESTRICT;
            END IF;
            IF EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conrelid = 'seller_payment_sales'::regclass
                  AND conname = 'seller_payment_sales_pkey'
                  AND pg_get_constraintdef(oid)
                      <> 'PRIMARY KEY (seller_payment_id, sale_id, seller_id)'
            ) THEN
                ALTER TABLE seller_payment_sales
                DROP CONSTRAINT seller_payment_sales_pkey;
            END IF;
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conrelid = 'seller_payment_sales'::regclass
                  AND conname = 'seller_payment_sales_pkey'
            ) THEN
                ALTER TABLE seller_payment_sales
                ADD CONSTRAINT seller_payment_sales_pkey
                PRIMARY KEY (seller_payment_id, sale_id, seller_id);
            END IF;
        END;
        $$
        """,
        """
        CREATE TABLE IF NOT EXISTS app_data_migrations (
            version VARCHAR(100) PRIMARY KEY,
            applied_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
    ]

    conn = None
    try:
        conn = db_pool.get_connection()
        with conn.cursor() as cursor:
            for command in commands:
                cursor.execute(command)

            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s))",
                ("daily_expense_category_check_v1",),
            )
            cursor.execute(
                "SELECT 1 FROM app_data_migrations WHERE version = %s",
                ("daily_expense_category_check_v1",),
            )
            if not cursor.fetchone():
                cursor.execute(
                    """
                    ALTER TABLE daily_expenses
                    DROP CONSTRAINT IF EXISTS daily_expenses_category_check
                    """
                )
                cursor.execute(
                    """
                    ALTER TABLE daily_expenses
                    ADD CONSTRAINT daily_expenses_category_check
                    CHECK (
                        category IN (
                            'Comida', 'Refacciones', 'Tortillas', 'Frescos',
                            'Desayuno', 'Almuerzo', 'Pan', 'Pago Bodega',
                            'Pago Puestos', 'Otros gastos varios'
                        )
                    )
                    """
                )
                cursor.execute(
                    """
                    INSERT INTO app_data_migrations (version)
                    VALUES (%s)
                    ON CONFLICT (version) DO NOTHING
                    """,
                    ("daily_expense_category_check_v1",),
                )

            cursor.execute(
                """
                INSERT INTO states (id, name, module, description)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (id) DO NOTHING
                """,
                (1, "Activo", "general", "Registro activo")
            )
            cursor.execute(
                """
                INSERT INTO states (id, name, module, description)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (id) DO NOTHING
                """,
                (2, "Inactivo", "general", "Registro inactivo")
            )
            cursor.executemany(
                """
                INSERT INTO branches (code, description, branch_type, state_id)
                VALUES (%s, %s, 'venta', 1)
                ON CONFLICT (code) DO NOTHING
                """,
                [
                    ("A", "Puesto Arriba"),
                    ("B", "Puesto Esquina"),
                    ("C", "Puesto Salida"),
                ],
            )
            cursor.executemany(
                """
                INSERT INTO branches (code, description, branch_type, state_id)
                VALUES (%s, %s, 'bodega', 1)
                ON CONFLICT (code)
                DO UPDATE SET
                    description = EXCLUDED.description,
                    branch_type = 'bodega',
                    state_id = 1
                """,
                [
                    ("CASA", "Casa"),
                    ("MERCADO", "Mercado"),
                ],
            )
            cursor.execute(
                """
                UPDATE inventory_stock
                SET branch_id = (
                    SELECT id FROM branches WHERE code = 'MERCADO'
                )
                WHERE branch_id IS NULL
                """
            )
            cursor.execute(
                "ALTER TABLE inventory_stock ALTER COLUMN branch_id SET NOT NULL"
            )
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s))",
                ("inventory_branch_types_v1",),
            )
            cursor.execute(
                "SELECT 1 FROM app_data_migrations WHERE version = %s",
                ("inventory_branch_types_v1",),
            )
            if not cursor.fetchone():
                cursor.execute(
                    """
                    UPDATE branches
                    SET branch_type = 'venta', state_id = 1
                    WHERE code NOT IN ('CASA', 'MERCADO')
                    """
                )
                cursor.execute(
                    """
                    CREATE TEMP TABLE inventory_stock_by_warehouse
                    ON COMMIT DROP AS
                    SELECT MIN(stock.id) AS id,
                           stock.base_price_id,
                           CASE
                               WHEN old_branch.code = 'CASA' THEN casa.id
                               ELSE mercado.id
                           END AS branch_id,
                           stock.color_id,
                           stock.size_start,
                           stock.size_end,
                           SUM(stock.quantity)::INT AS quantity
                    FROM inventory_stock stock
                    LEFT JOIN branches old_branch
                        ON old_branch.id = stock.branch_id
                    CROSS JOIN branches mercado
                    LEFT JOIN branches casa
                        ON casa.code = 'CASA' AND casa.branch_type = 'bodega'
                    WHERE mercado.code = 'MERCADO'
                      AND mercado.branch_type = 'bodega'
                    GROUP BY stock.base_price_id,
                             CASE
                                 WHEN old_branch.code = 'CASA' THEN casa.id
                                 ELSE mercado.id
                             END,
                             stock.color_id, stock.size_start, stock.size_end
                    """
                )
                cursor.execute("DELETE FROM inventory_stock")
                cursor.execute(
                    """
                    INSERT INTO inventory_stock (
                        id, base_price_id, branch_id, color_id,
                        size_start, size_end, quantity
                    )
                    SELECT id, base_price_id, branch_id, color_id,
                           size_start, size_end, quantity
                    FROM inventory_stock_by_warehouse
                    """
                )
                cursor.execute(
                    """
                    INSERT INTO app_data_migrations (version)
                    VALUES (%s)
                    ON CONFLICT (version) DO NOTHING
                    """,
                    ("inventory_branch_types_v1",),
                )
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s))",
                ("sample_assignment_stock_v1",),
            )
            cursor.execute(
                "SELECT 1 FROM app_data_migrations WHERE version = %s",
                ("sample_assignment_stock_v1",),
            )
            if not cursor.fetchone():
                cursor.execute(
                    """
                    WITH assigned AS (
                        SELECT assignment.destination_branch_id AS branch_id,
                               item.base_price_id, item.color_id,
                               item.size_start, item.size_end,
                               SUM(item.quantity)::INT AS quantity,
                               MIN(assignment.created_at::DATE) AS first_assignment_date
                        FROM sample_assignment_items item
                        JOIN sample_assignments assignment
                          ON assignment.id = item.assignment_id
                        WHERE item.color_id IS NULL
                        GROUP BY assignment.destination_branch_id, item.base_price_id,
                                 item.color_id, item.size_start, item.size_end
                    ),
                    sold AS (
                        SELECT assigned.branch_id, assigned.base_price_id,
                               assigned.color_id, assigned.size_start, assigned.size_end,
                               COUNT(sale.id)::INT AS quantity
                        FROM assigned
                        JOIN sales sale
                          ON sale.branch_id = assigned.branch_id
                         AND sale.base_price_id = assigned.base_price_id
                         AND sale.color_id IS NOT DISTINCT FROM assigned.color_id
                         AND (
                             sale.number_sold BETWEEN assigned.size_start AND assigned.size_end
                             OR (
                                 assigned.size_start = 30
                                 AND assigned.size_end = 34
                                 AND sale.number_sold = 35
                             )
                         )
                         AND sale.created_at >= assigned.first_assignment_date
                        WHERE sale.is_sample = TRUE
                          AND sale.inventory_deducted = FALSE
                        GROUP BY assigned.branch_id, assigned.base_price_id,
                                 assigned.color_id, assigned.size_start, assigned.size_end
                    )
                    INSERT INTO inventory_stock (
                        base_price_id, branch_id, color_id,
                        size_start, size_end, quantity
                    )
                    SELECT assigned.base_price_id, assigned.branch_id,
                           assigned.color_id, assigned.size_start, assigned.size_end,
                           GREATEST(0, assigned.quantity - COALESCE(sold.quantity, 0))
                    FROM assigned
                    LEFT JOIN sold
                      ON sold.branch_id = assigned.branch_id
                     AND sold.base_price_id = assigned.base_price_id
                     AND sold.color_id IS NOT DISTINCT FROM assigned.color_id
                     AND sold.size_start = assigned.size_start
                     AND sold.size_end = assigned.size_end
                    ON CONFLICT (branch_id, base_price_id, size_start, size_end)
                    WHERE color_id IS NULL
                      AND size_start IS NOT NULL AND size_end IS NOT NULL
                    DO UPDATE SET
                        quantity = inventory_stock.quantity + EXCLUDED.quantity
                    """
                )
                cursor.execute(
                    """
                    WITH assigned AS (
                        SELECT assignment.destination_branch_id AS branch_id,
                               item.base_price_id, item.color_id,
                               item.size_start, item.size_end,
                               SUM(item.quantity)::INT AS quantity,
                               MIN(assignment.created_at::DATE) AS first_assignment_date
                        FROM sample_assignment_items item
                        JOIN sample_assignments assignment
                          ON assignment.id = item.assignment_id
                        WHERE item.color_id IS NOT NULL
                        GROUP BY assignment.destination_branch_id, item.base_price_id,
                                 item.color_id, item.size_start, item.size_end
                    ),
                    sold AS (
                        SELECT assigned.branch_id, assigned.base_price_id,
                               assigned.color_id, assigned.size_start, assigned.size_end,
                               COUNT(sale.id)::INT AS quantity
                        FROM assigned
                        JOIN sales sale
                          ON sale.branch_id = assigned.branch_id
                         AND sale.base_price_id = assigned.base_price_id
                         AND sale.color_id IS NOT DISTINCT FROM assigned.color_id
                         AND (
                             sale.number_sold BETWEEN assigned.size_start AND assigned.size_end
                             OR (
                                 assigned.size_start = 30
                                 AND assigned.size_end = 34
                                 AND sale.number_sold = 35
                             )
                         )
                         AND sale.created_at >= assigned.first_assignment_date
                        WHERE sale.is_sample = TRUE
                          AND sale.inventory_deducted = FALSE
                        GROUP BY assigned.branch_id, assigned.base_price_id,
                                 assigned.color_id, assigned.size_start, assigned.size_end
                    )
                    INSERT INTO inventory_stock (
                        base_price_id, branch_id, color_id,
                        size_start, size_end, quantity
                    )
                    SELECT assigned.base_price_id, assigned.branch_id,
                           assigned.color_id, assigned.size_start, assigned.size_end,
                           GREATEST(0, assigned.quantity - COALESCE(sold.quantity, 0))
                    FROM assigned
                    LEFT JOIN sold
                      ON sold.branch_id = assigned.branch_id
                     AND sold.base_price_id = assigned.base_price_id
                     AND sold.color_id IS NOT DISTINCT FROM assigned.color_id
                     AND sold.size_start = assigned.size_start
                     AND sold.size_end = assigned.size_end
                    ON CONFLICT (
                        branch_id, base_price_id, color_id, size_start, size_end
                    )
                    WHERE color_id IS NOT NULL
                      AND size_start IS NOT NULL AND size_end IS NOT NULL
                    DO UPDATE SET
                        quantity = inventory_stock.quantity + EXCLUDED.quantity
                    """
                )
                cursor.execute(
                    """
                    WITH assigned AS (
                        SELECT assignment.destination_branch_id AS branch_id,
                               item.base_price_id, item.color_id,
                               item.size_start, item.size_end,
                               SUM(item.quantity)::INT AS quantity,
                               MIN(assignment.created_at::DATE) AS first_assignment_date
                        FROM sample_assignment_items item
                        JOIN sample_assignments assignment
                          ON assignment.id = item.assignment_id
                        GROUP BY assignment.destination_branch_id, item.base_price_id,
                                 item.color_id, item.size_start, item.size_end
                    ),
                    historical_sales AS (
                        SELECT sale.id,
                               ROW_NUMBER() OVER (
                                   PARTITION BY assigned.branch_id, assigned.base_price_id,
                                                assigned.color_id, assigned.size_start,
                                                assigned.size_end
                                   ORDER BY sale.created_at, sale.id
                               ) AS sale_number,
                               assigned.quantity
                        FROM assigned
                        JOIN sales sale
                          ON sale.branch_id = assigned.branch_id
                         AND sale.base_price_id = assigned.base_price_id
                         AND sale.color_id IS NOT DISTINCT FROM assigned.color_id
                         AND (
                             sale.number_sold BETWEEN assigned.size_start AND assigned.size_end
                             OR (
                                 assigned.size_start = 30
                                 AND assigned.size_end = 34
                                 AND sale.number_sold = 35
                             )
                         )
                         AND sale.created_at >= assigned.first_assignment_date
                        WHERE sale.is_sample = TRUE
                          AND sale.inventory_deducted = FALSE
                    )
                    UPDATE sales sale
                    SET inventory_deducted = TRUE
                    FROM historical_sales
                    WHERE sale.id = historical_sales.id
                      AND historical_sales.sale_number <= historical_sales.quantity
                    """
                )
                cursor.execute(
                    """
                    INSERT INTO app_data_migrations (version)
                    VALUES (%s)
                    ON CONFLICT (version) DO NOTHING
                    """,
                    ("sample_assignment_stock_v1",),
                )
            sizes_base = [
                ('A', 20, 26), ('B', 27, 32), ('C', 33, 36), ('D', 37, 43),
                ('E', 16, 21), ('F', 19, 26), ('G', 5, 12), ('H', 34, 43),
                ('I', 37, 40), ('J', 33, 39), ('K', 33, 37)
            ]
            cursor.executemany(
                """
                INSERT INTO sizes (label, start_number, end_number)
                VALUES (%s, %s, %s)
                ON CONFLICT (label) DO NOTHING
                """,
                sizes_base
            )
            colors_base = [
                "Negro liso", "Negro Nubock", "Blanco", "Azul", "Cafe",
                "Arena", "Hongo", "Amarillo", "Cafe Graso", "Cocoa",
                "Blanco/Lila",
            ]
            cursor.executemany(
                """
                INSERT INTO colors (name) VALUES (%s)
                ON CONFLICT (name) DO NOTHING
                """,
                [(name,) for name in colors_base],
            )
            cursor.execute(
                "INSERT INTO seller (id, name, code) VALUES (%s, %s, %s) "
                "ON CONFLICT (id) DO NOTHING",
                (1, "Brandon Soria", 1)
            )
            cursor.execute(
                """
                SELECT setval(
                    pg_get_serial_sequence('seller', 'id'),
                    COALESCE(MAX(id), 1),
                    MAX(id) IS NOT NULL
                )
                FROM seller
                """
            )

            companies_base = ["Kanguro", "Dicalsa", "Coban", "Roy", "Dibercati"]
            cursor.executemany(
                """
                INSERT INTO companies (name) VALUES (%s)
                ON CONFLICT (name) DO NOTHING
                """,
                [(name,) for name in companies_base]
            )

            products_base = [
                ("Kanguro", "4144"),
                ("Kanguro", "4151"),
                ("Dicalsa", "856"),
                ("Dicalsa", "921 / 925 / 930 / 926"),
                ("Dicalsa", "940")
            ]
            cursor.executemany(
                """
                INSERT INTO products (company_id, code)
                SELECT id, %s FROM companies WHERE name = %s
                ON CONFLICT (company_id, code) DO NOTHING
                """,
                [(code, company) for company, code in products_base]
            )

            base_prices = [
                ("Kanguro", "4144", "A", 121.00, 121.00, 121.00),
                ("Kanguro", "4144", "B", 129.00, 129.00, 129.00),
                ("Kanguro", "4144", "C", 142.00, 142.00, 142.00),
                ("Kanguro", "4151", "A", 114.00, 114.00, 114.00),
                ("Kanguro", "4151", "B", 122.00, 122.00, 122.00),
                ("Kanguro", "4151", "C", 135.00, 135.00, 135.00),
                ("Dicalsa", "856", "F", 122.00, 122.00, 122.00),
                ("Dicalsa", "921 / 925 / 930 / 926", "F", 135.00, 135.00, 135.00),
                ("Dicalsa", "940", "F", 139.00, 139.00, 139.00)
            ]
            cursor.executemany(
                """
                INSERT INTO base_price (
                    product_id, size_label, cost_without_discount,
                    cost_with_discount, sale_price_suggested
                )
                SELECT p.id, %s, %s, %s, %s
                FROM products p
                JOIN companies c ON c.id = p.company_id
                WHERE c.name = %s AND p.code = %s
                ON CONFLICT (product_id, size_label) DO NOTHING
                """,
                [
                    (
                        size_label, cost_without_discount, cost_with_discount,
                        sale_price_suggested, company, code
                    )
                    for (
                        company, code, size_label, cost_without_discount,
                        cost_with_discount, sale_price_suggested
                    ) in base_prices
                ]
            )
            cursor.execute(
                """
                INSERT INTO app_data_migrations (version)
                VALUES (%s)
                ON CONFLICT (version) DO NOTHING
                RETURNING version
                """,
                ("sales_historical_price_uses_discount_v1",),
            )
            if cursor.fetchone():
                cursor.execute(
                    """
                    UPDATE sales AS sale
                    SET historical_base_price = bp.cost_with_discount
                    FROM base_price bp
                    WHERE sale.base_price_id = bp.id
                      AND sale.historical_base_price IS DISTINCT FROM bp.cost_with_discount
                    """
                )
        conn.commit()
    except Exception:
        if conn:
            conn.rollback()
        raise
    finally:
        if conn:
            db_pool.put_connection(conn)
