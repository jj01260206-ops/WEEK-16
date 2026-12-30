# -*- coding: utf-8 -*-
"""
BakeryMIS 資料庫模組 (SQLite3)
負責建立資料表、自動塞入預設測試資料，以及核心庫存／配方扣除與審計紀錄函式。
"""

import os
import sqlite3
from datetime import date, datetime, timedelta
from werkzeug.security import generate_password_hash

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "bakery.db")

LARGE_ORDER_THRESHOLD = 1500  # 超過此金額標記為大額訂單，可由主管核准


def get_db_connection():
    """取得 SQLite3 連線，啟用 Row 字典存取與外鍵約束。"""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def init_db():
    """若資料庫尚未初始化，自動建表並寫入預設測試資料。"""
    db_exists = os.path.exists(DB_PATH)
    conn = get_db_connection()
    cur = conn.cursor()

    cur.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            full_name TEXT NOT NULL,
            role TEXT NOT NULL CHECK(role IN ('customer', 'staff', 'manager', 'admin')),
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS ingredients (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE NOT NULL,
            temp_zone TEXT NOT NULL CHECK(temp_zone IN ('常溫', '冷藏', '冷凍')),
            stock REAL NOT NULL DEFAULT 0,
            unit TEXT NOT NULL,
            safety_stock REAL NOT NULL DEFAULT 0,
            expiry_date TEXT NOT NULL,
            cost_per_unit REAL NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS products (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE NOT NULL,
            category TEXT NOT NULL CHECK(category IN ('麵包', '蛋糕', '點心', '禮盒')),
            price INTEGER NOT NULL,
            temp_zone TEXT NOT NULL CHECK(temp_zone IN ('常溫', '冷藏', '冷凍')),
            description TEXT NOT NULL DEFAULT '',
            image_url TEXT NOT NULL DEFAULT '',
            is_featured INTEGER NOT NULL DEFAULT 0,
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS recipes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            product_id INTEGER NOT NULL,
            ingredient_id INTEGER NOT NULL,
            quantity_needed REAL NOT NULL,
            UNIQUE(product_id, ingredient_id),
            FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE CASCADE,
            FOREIGN KEY (ingredient_id) REFERENCES ingredients(id) ON DELETE RESTRICT
        );

        CREATE TABLE IF NOT EXISTS orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_no TEXT UNIQUE NOT NULL,
            user_id INTEGER NOT NULL,
            customer_name TEXT NOT NULL,
            phone TEXT NOT NULL DEFAULT '',
            pickup_type TEXT NOT NULL DEFAULT '門市自取',
            note TEXT NOT NULL DEFAULT '',
            total_amount INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT '待處理'
                CHECK(status IN ('待處理', '製作中', '待取貨', '已完成', '已取消')),
            stock_deducted INTEGER NOT NULL DEFAULT 1,
            needs_approval INTEGER NOT NULL DEFAULT 0,
            is_approved INTEGER NOT NULL DEFAULT 1,
            cancel_reason TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY (user_id) REFERENCES users(id)
        );

        CREATE TABLE IF NOT EXISTS order_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id INTEGER NOT NULL,
            product_id INTEGER NOT NULL,
            product_name TEXT NOT NULL,
            unit_price INTEGER NOT NULL,
            quantity INTEGER NOT NULL,
            subtotal INTEGER NOT NULL,
            FOREIGN KEY (order_id) REFERENCES orders(id) ON DELETE CASCADE,
            FOREIGN KEY (product_id) REFERENCES products(id)
        );

        CREATE TABLE IF NOT EXISTS inventory_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ingredient_id INTEGER NOT NULL,
            change_amount REAL NOT NULL,
            log_type TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            operator_id INTEGER,
            created_at TEXT NOT NULL,
            FOREIGN KEY (ingredient_id) REFERENCES ingredients(id) ON DELETE CASCADE,
            FOREIGN KEY (operator_id) REFERENCES users(id)
        );

        CREATE TABLE IF NOT EXISTS audit_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            username TEXT NOT NULL,
            role TEXT NOT NULL,
            action TEXT NOT NULL,
            target TEXT NOT NULL DEFAULT '',
            detail TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS favorites (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            product_id INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE(user_id, product_id),
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
            FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE CASCADE
        );
        """
    )
    conn.commit()

    # 漸進式欄位遷移（保留既有 bakery.db 資料不遺失）
    _ensure_column(conn, "users", "points", "INTEGER NOT NULL DEFAULT 150")
    _ensure_column(conn, "users", "member_level", "TEXT NOT NULL DEFAULT '紫韻銀卡'")
    _ensure_column(conn, "users", "birthday_month", "INTEGER NOT NULL DEFAULT 12")
    _ensure_column(conn, "users", "phone", "TEXT NOT NULL DEFAULT ''")
    _ensure_column(conn, "users", "email", "TEXT NOT NULL DEFAULT ''")
    _ensure_column(conn, "orders", "points_used", "INTEGER NOT NULL DEFAULT 0")
    _ensure_column(conn, "orders", "discount_amount", "INTEGER NOT NULL DEFAULT 0")
    _ensure_column(conn, "products", "is_vegan", "INTEGER NOT NULL DEFAULT 0")
    conn.commit()

    # 檢查是否已有使用者資料，若無則寫入種子資料
    user_count = cur.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    if not db_exists or user_count == 0:
        seed_data(conn)
    else:
        _ensure_vegan_product_and_demo_member(conn)
        _migrate_product_images(conn)

    conn.close()


def _migrate_product_images(conn):
    """將既有 SVG 商品圖片路徑安全遷移至本機寫實攝影 .jpg 路徑。"""
    mapping = {
        "原味海綿蛋糕": "/static/images/products/sponge_cake.jpg",
        "巧克力戚風蛋糕": "/static/images/products/choco_chiffon.jpg",
        "奶油磅蛋糕": "/static/images/products/pound_cake.jpg",
        "經典原味餅乾": "/static/images/products/butter_cookies.jpg",
        "鮮奶油水果杯": "/static/images/products/fruit_cup.jpg",
        "奶油小餐包": "/static/images/products/butter_rolls.jpg",
        "濃厚鮮奶吐司": "/static/images/products/milk_toast.jpg",
        "紫韻經典雙享禮盒": "/static/images/products/gift_box.jpg",
        "植蔬燕麥奶吐司": "/static/images/products/vegan_oat_toast.jpg",
    }
    for name, img_path in mapping.items():
        conn.execute(
            """
            UPDATE products
            SET image_url = ?
            WHERE name = ? AND (image_url LIKE '%.svg' OR image_url = '')
            """,
            (img_path, name),
        )
    conn.commit()


def _ensure_column(conn, table, column, ddl):
    """若資料表缺少指定欄位則自動新增。"""
    cols = [r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


def _ensure_vegan_product_and_demo_member(conn):
    """確保植蔬示範商品與示範顧客會員點數／收藏存在。"""
    cur = conn.cursor()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cur.execute(
        """
        UPDATE users
        SET member_level = COALESCE(NULLIF(member_level, ''), '紫韻金卡'),
            birthday_month = CASE WHEN username = 'user' THEN ? ELSE birthday_month END,
            phone = CASE WHEN username = 'user' AND phone = '' THEN '0912-345-678' ELSE phone END,
            email = CASE WHEN username = 'user' AND email = '' THEN 'mei@bakerymis.tw' ELSE email END
        WHERE username = 'user'
        """,
        (date.today().month,),
    )
    existing_vegan = cur.execute(
        "SELECT id FROM products WHERE name = '植蔬燕麥奶吐司'"
    ).fetchone()
    if not existing_vegan:
        cur.execute(
            """
            INSERT OR IGNORE INTO products
                (name, category, price, temp_zone, description, image_url, is_featured, is_active, is_vegan, created_at)
            VALUES (?, '麵包', 165, '常溫', ?, '/static/images/products/vegan_oat_toast.jpg', 1, 1, 1, ?)
            """,
            (
                "植蔬燕麥奶吐司",
                "純植物性配方！以濃醇燕麥奶與冷壓初榨橄欖油揉製，無蛋奶也能擁有雲朵般柔軟口感。",
                now_str,
            ),
        )
        prod_row = cur.execute("SELECT id FROM products WHERE name = '植蔬燕麥奶吐司'").fetchone()
        flour = cur.execute("SELECT id FROM ingredients WHERE name = '高筋麵粉'").fetchone()
        sugar = cur.execute("SELECT id FROM ingredients WHERE name = '細砂糖'").fetchone()
        if prod_row and flour and sugar:
            cur.execute(
                "INSERT OR IGNORE INTO recipes (product_id, ingredient_id, quantity_needed) VALUES (?, ?, 260)",
                (prod_row["id"], flour["id"]),
            )
            cur.execute(
                "INSERT OR IGNORE INTO recipes (product_id, ingredient_id, quantity_needed) VALUES (?, ?, 25)",
                (prod_row["id"], sugar["id"]),
            )
    conn.commit()


def seed_data(conn):
    """寫入預設 4 種角色帳號、8 樣核心原物料、8 款商品與配方、歷史與今日範例訂單。"""
    cur = conn.cursor()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    today = date.today()

    # 1. 預設 4 種角色帳號
    users = [
        ("user", generate_password_hash("user123"), "王小美（示範顧客）", "customer", 1, now_str),
        ("staff", generate_password_hash("staff123"), "林小陳（門市店員）", "staff", 1, now_str),
        ("manager", generate_password_hash("manager123"), "張雅婷（門市主管）", "manager", 1, now_str),
        ("admin", generate_password_hash("admin123"), "陳志明（品牌老闆）", "admin", 1, now_str),
    ]
    cur.executemany(
        """
        INSERT OR IGNORE INTO users (username, password_hash, full_name, role, is_active, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        users,
    )

    # 2. 預設 8 樣高重疊核心原物料（刻意設計部分低庫存紅燈與即期黃燈，方便展示警示）
    ingredients = [
        # (name, temp_zone, stock, unit, safety_stock, expiry_date, cost_per_unit, updated_at)
        ("低筋麵粉", "常溫", 5200, "g", 3000, (today + timedelta(days=60)).isoformat(), 0.08, now_str),
        ("高筋麵粉", "常溫", 1800, "g", 2500, (today + timedelta(days=50)).isoformat(), 0.09, now_str),
        ("無鹽奶油", "冷凍", 4500, "g", 2000, (today + timedelta(days=75)).isoformat(), 0.45, now_str),
        ("雞蛋", "冷藏", 42, "顆", 60, (today + timedelta(days=6)).isoformat(), 8.50, now_str),
        ("細砂糖", "常溫", 6000, "g", 2000, (today + timedelta(days=180)).isoformat(), 0.06, now_str),
        ("鮮奶", "冷藏", 4800, "ml", 3000, (today + timedelta(days=4)).isoformat(), 0.11, now_str),
        ("動物性鮮奶油", "冷藏", 1100, "ml", 1500, (today + timedelta(days=5)).isoformat(), 0.38, now_str),
        ("可可粉", "常溫", 1600, "g", 800, (today + timedelta(days=95)).isoformat(), 0.55, now_str),
    ]
    cur.executemany(
        """
        INSERT OR IGNORE INTO ingredients
            (name, temp_zone, stock, unit, safety_stock, expiry_date, cost_per_unit, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        ingredients,
    )

    # 建立原物料名稱對 ID 對照表
    ing_map = {
        row["name"]: row["id"]
        for row in cur.execute("SELECT id, name FROM ingredients").fetchall()
    }

    # 3. 預設商品（包含指定 6 款＋補齊麵包與禮盒分類，共 8 款）
    products = [
        (
            "原味海綿蛋糕",
            "蛋糕",
            320,
            "冷藏",
            "嚴選牧場新鮮雞蛋與日本低筋麵粉慢火烘焙，口感輕盈細緻、蛋香馥郁。",
            "/static/images/products/sponge_cake.jpg",
            1,
            1,
            now_str,
        ),
        (
            "巧克力戚風蛋糕",
            "蛋糕",
            380,
            "冷藏",
            "法國醇厚可可粉拌入雲朵般綿密戚風體，佐以微甜動物性鮮奶油。",
            "/static/images/products/choco_chiffon.jpg",
            1,
            1,
            now_str,
        ),
        (
            "奶油磅蛋糕",
            "點心",
            260,
            "常溫",
            "黃金比例法國無鹽奶油打發，扎實濕潤、每一口都散發濃郁奶香。",
            "/static/images/products/pound_cake.jpg",
            0,
            1,
            now_str,
        ),
        (
            "經典原味餅乾",
            "點心",
            180,
            "常溫",
            "手工擠花烘烤至金黃酥脆，純粹奶油與細砂糖交織的午後必備茶點。",
            "/static/images/products/butter_cookies.jpg",
            1,
            1,
            now_str,
        ),
        (
            "鮮奶油水果杯",
            "點心",
            145,
            "冷藏",
            "鬆軟海綿蛋糕層疊北海道風味鮮奶油與當季鮮果，清爽不膩口。",
            "/static/images/products/fruit_cup.jpg",
            1,
            1,
            now_str,
        ),
        (
            "奶油小餐包",
            "麵包",
            110,
            "常溫",
            "使用高筋麵粉與純鮮奶低溫發酵，內餡包裹微融奶油，出爐香氣撲鼻。",
            "/static/images/products/butter_rolls.jpg",
            0,
            1,
            now_str,
        ),
        (
            "濃厚鮮奶吐司",
            "麵包",
            150,
            "常溫",
            "100% 純鮮奶取代水分揉製，加入鮮奶油增添柔韌拉絲口感。",
            "/static/images/products/milk_toast.jpg",
            0,
            1,
            now_str,
        ),
        (
            "紫韻經典雙享禮盒",
            "禮盒",
            580,
            "常溫",
            "典雅紫色禮盒盛裝奶油磅蛋糕與雙色手工餅乾，送禮體面首選。",
            "/static/images/products/gift_box.jpg",
            1,
            1,
            now_str,
        ),
    ]
    cur.executemany(
        """
        INSERT OR IGNORE INTO products
            (name, category, price, temp_zone, description, image_url, is_featured, is_active, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        products,
    )

    prod_map = {
        row["name"]: row["id"]
        for row in cur.execute("SELECT id, name FROM products").fetchall()
    }

    # 4. 建立商品配方（高重疊使用 8 樣核心原物料）
    recipes_def = {
        "原味海綿蛋糕": [("低筋麵粉", 150), ("雞蛋", 4), ("細砂糖", 120), ("鮮奶", 60), ("無鹽奶油", 40)],
        "巧克力戚風蛋糕": [("低筋麵粉", 120), ("雞蛋", 4), ("細砂糖", 110), ("鮮奶", 70), ("可可粉", 45), ("動物性鮮奶油", 100)],
        "奶油磅蛋糕": [("低筋麵粉", 160), ("無鹽奶油", 140), ("細砂糖", 130), ("雞蛋", 3)],
        "經典原味餅乾": [("低筋麵粉", 140), ("無鹽奶油", 90), ("細砂糖", 65), ("雞蛋", 1)],
        "鮮奶油水果杯": [("低筋麵粉", 60), ("雞蛋", 2), ("細砂糖", 50), ("動物性鮮奶油", 120), ("鮮奶", 40)],
        "奶油小餐包": [("高筋麵粉", 220), ("無鹽奶油", 50), ("細砂糖", 30), ("鮮奶", 130), ("雞蛋", 1)],
        "濃厚鮮奶吐司": [("高筋麵粉", 280), ("鮮奶", 180), ("無鹽奶油", 45), ("細砂糖", 35), ("動物性鮮奶油", 40)],
        "紫韻經典雙享禮盒": [("低筋麵粉", 260), ("無鹽奶油", 180), ("細砂糖", 140), ("雞蛋", 3), ("可可粉", 35)],
    }
    for pname, items in recipes_def.items():
        pid = prod_map[pname]
        for iname, qty in items:
            cur.execute(
                """
                INSERT OR IGNORE INTO recipes (product_id, ingredient_id, quantity_needed)
                VALUES (?, ?, ?)
                """,
                (pid, ing_map[iname], qty),
            )

    # 取得各角色 user_id
    user_map = {
        row["username"]: row["id"]
        for row in cur.execute("SELECT id, username FROM users").fetchall()
    }

    # 5. 建立範例歷史與今日訂單（讓 Dashboard 圖表與店員今日備料表一開啟就有豐富數據）
    now = datetime.now()
    sample_orders = [
        # 本月已完成訂單（幾天前）
        (
            f"BM{(today - timedelta(days=5)).strftime('%Y%m%d')}001",
            user_map["user"],
            "王小美",
            "0912-345-678",
            "門市自取",
            "請附塑膠刀與蠟燭",
            1020,
            "已完成",
            1,
            0,
            1,
            "",
            (now - timedelta(days=5, hours=2)).strftime("%Y-%m-%d %H:%M:%S"),
            [("原味海綿蛋糕", 320, 2), ("巧克力戚風蛋糕", 380, 1)],
        ),
        (
            f"BM{(today - timedelta(days=3)).strftime('%Y%m%d')}002",
            user_map["user"],
            "林怡君",
            "0922-118-902",
            "門市自取",
            "公司下午茶",
            1450,
            "已完成",
            1,
            0,
            1,
            "",
            (now - timedelta(days=3, hours=1)).strftime("%Y-%m-%d %H:%M:%S"),
            [("經典原味餅乾", 180, 3), ("鮮奶油水果杯", 145, 4), ("奶油小餐包", 110, 3)],
        ),
        (
            f"BM{(today - timedelta(days=1)).strftime('%Y%m%d')}003",
            user_map["user"],
            "陳建宏",
            "0933-887-120",
            "門市自取",
            "拜訪客戶伴手禮",
            1740,
            "已完成",
            1,
            1,
            1,
            "",
            (now - timedelta(days=1, hours=3)).strftime("%Y-%m-%d %H:%M:%S"),
            [("紫韻經典雙享禮盒", 580, 3)],
        ),
        # 今日已完成訂單
        (
            f"BM{today.strftime('%Y%m%d')}001",
            user_map["user"],
            "王小美",
            "0912-345-678",
            "門市自取",
            "早餐外帶",
            560,
            "已完成",
            1,
            0,
            1,
            "",
            now.replace(hour=9, minute=15, second=0).strftime("%Y-%m-%d %H:%M:%S"),
            [("濃厚鮮奶吐司", 150, 2), ("奶油磅蛋糕", 260, 1)],
        ),
        # 今日製作中訂單（會出現在店員今日總備料表）
        (
            f"BM{today.strftime('%Y%m%d')}002",
            user_map["user"],
            "王小美",
            "0912-345-678",
            "門市自取",
            "下午 3 點取貨",
            670,
            "製作中",
            1,
            0,
            1,
            "",
            now.replace(hour=10, minute=30, second=0).strftime("%Y-%m-%d %H:%M:%S"),
            [("巧克力戚風蛋糕", 380, 1), ("鮮奶油水果杯", 145, 2)],
        ),
        # 今日待處理訂單（顧客可在「我的訂單」取消）
        (
            f"BM{today.strftime('%Y%m%d')}003",
            user_map["user"],
            "王小美",
            "0912-345-678",
            "門市自取",
            "請幫忙切塊",
            500,
            "待處理",
            1,
            0,
            1,
            "",
            now.replace(hour=11, minute=20, second=0).strftime("%Y-%m-%d %H:%M:%S"),
            [("原味海綿蛋糕", 320, 1), ("經典原味餅乾", 180, 1)],
        ),
        # 今日大額待核准訂單（讓主管測試「核准大額訂單」功能）
        (
            f"BM{today.strftime('%Y%m%d')}004",
            user_map["user"],
            "台大企管系學會",
            "0988-556-778",
            "門市自取",
            "系學會期末茶會訂購",
            1740,
            "待處理",
            1,
            1,
            0,
            "",
            now.replace(hour=11, minute=45, second=0).strftime("%Y-%m-%d %H:%M:%S"),
            [("紫韻經典雙享禮盒", 580, 3)],
        ),
    ]

    for o in sample_orders:
        (
            order_no, uid, cname, phone, ptype, note, total, status,
            deducted, needs_app, is_app, cancel_reason, created_at, items
        ) = o
        cur.execute(
            """
            INSERT OR IGNORE INTO orders
                (order_no, user_id, customer_name, phone, pickup_type, note, total_amount,
                 status, stock_deducted, needs_approval, is_approved, cancel_reason, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                order_no, uid, cname, phone, ptype, note, total, status,
                deducted, needs_app, is_app, cancel_reason, created_at, created_at,
            ),
        )
        order_id = cur.lastrowid
        if order_id:
            for pname, uprice, qty in items:
                cur.execute(
                    """
                    INSERT INTO order_items (order_id, product_id, product_name, unit_price, quantity, subtotal)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (order_id, prod_map[pname], pname, uprice, qty, uprice * qty),
                )

    # 6. 預設原物料異動紀錄（供老闆成本/消耗排行與主管稽核檢視）
    sample_inv_logs = [
        (ing_map["低筋麵粉"], 5000, "進貨", "每週常規採購補貨", user_map["manager"], (now - timedelta(days=4)).strftime("%Y-%m-%d %H:%M:%S")),
        (ing_map["無鹽奶油"], 3000, "進貨", "冷凍原料補庫存", user_map["manager"], (now - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")),
        (ing_map["低筋麵粉"], -1250, "訂單扣料", "近期訂單配方消耗", user_map["staff"], (now - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")),
        (ing_map["無鹽奶油"], -980, "訂單扣料", "近期訂單配方消耗", user_map["staff"], (now - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")),
        (ing_map["動物性鮮奶油"], -640, "訂單扣料", "蛋糕與水果杯製作消耗", user_map["staff"], (now - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")),
        (ing_map["雞蛋"], -28, "訂單扣料", "烘焙產品配方消耗", user_map["staff"], (now - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")),
        (ing_map["鮮奶"], -920, "現場銷售扣料", "門市現場烘焙消耗", user_map["staff"], (now - timedelta(hours=4)).strftime("%Y-%m-%d %H:%M:%S")),
        (ing_map["高筋麵粉"], -1100, "訂單扣料", "吐司與餐包製作消耗", user_map["staff"], (now - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S")),
        (ing_map["動物性鮮奶油"], -200, "報廢損耗", "開封逾時未用完報廢", user_map["manager"], (now - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S")),
        (ing_map["可可粉"], -180, "訂單扣料", "巧克力戚風與禮盒消耗", user_map["staff"], (now - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")),
    ]
    cur.executemany(
        """
        INSERT INTO inventory_logs (ingredient_id, change_amount, log_type, reason, operator_id, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        sample_inv_logs,
    )

    # 7. 預設系統審計操作紀錄 (Audit Log)
    sample_audits = [
        (user_map["admin"], "admin", "admin", "系統初始化", "BakeryMIS", "自動建立 SQLite3 資料表與初始營運資料", (now - timedelta(days=5)).strftime("%Y-%m-%d %H:%M:%S")),
        (user_map["manager"], "manager", "manager", "進貨補庫存", "低筋麵粉", "進貨 +5000 g（每週常規採購補貨）", (now - timedelta(days=4)).strftime("%Y-%m-%d %H:%M:%S")),
        (user_map["manager"], "manager", "manager", "核准大額訂單", f"BM{(today - timedelta(days=1)).strftime('%Y%m%d')}003", "核准金額 NT$ 1,740 企業禮盒訂單", (now - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")),
        (user_map["manager"], "manager", "manager", "報廢損耗登記", "動物性鮮奶油", "報廢 -200 ml，原因：開封逾時未用完報廢", (now - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S")),
        (user_map["staff"], "staff", "staff", "更新訂單狀態", f"BM{today.strftime('%Y%m%d')}002", "訂單狀態變更：待處理 → 製作中", (now - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")),
    ]
    cur.executemany(
        """
        INSERT INTO audit_logs (user_id, username, role, action, target, detail, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        sample_audits,
    )

    conn.commit()


def log_audit(conn, user, action, target="", detail=""):
    """寫入關鍵操作紀錄 (Audit Log)。"""
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    uid = user["id"] if user else None
    uname = user["username"] if user else "anonymous"
    role = user["role"] if user else "guest"
    conn.execute(
        """
        INSERT INTO audit_logs (user_id, username, role, action, target, detail, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (uid, uname, role, action, target, detail, now_str),
    )


def calculate_required_ingredients(conn, product_qty_list):
    """
    計算一組 (product_id, quantity) 所需的總原物料清單。
    回傳 dict: {ingredient_id: {name, unit, stock, needed}}
    """
    required = {}
    for product_id, qty in product_qty_list:
        if qty <= 0:
            continue
        rows = conn.execute(
            """
            SELECT r.ingredient_id, r.quantity_needed, i.name, i.unit, i.stock
            FROM recipes r
            JOIN ingredients i ON r.ingredient_id = i.id
            WHERE r.product_id = ?
            """,
            (product_id,),
        ).fetchall()
        for row in rows:
            iid = row["ingredient_id"]
            add_qty = row["quantity_needed"] * qty
            if iid not in required:
                required[iid] = {
                    "id": iid,
                    "name": row["name"],
                    "unit": row["unit"],
                    "stock": row["stock"],
                    "needed": 0.0,
                }
            required[iid]["needed"] += add_qty
    return required


def check_and_deduct_ingredients(conn, product_qty_list, log_type, reason, operator_id):
    """
    檢查庫存是否足夠並依配方扣除原物料。
    回傳 (success: bool, message: str)。
    """
    required = calculate_required_ingredients(conn, product_qty_list)
    shortages = []
    for info in required.values():
        if info["stock"] < info["needed"]:
            shortages.append(
                f"「{info['name']}」庫存不足（需要 {info['needed']:g} {info['unit']}，目前僅剩 {info['stock']:g} {info['unit']}）"
            )
    if shortages:
        return False, "原物料庫存不足，無法執行：" + "；".join(shortages)

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for iid, info in required.items():
        conn.execute(
            "UPDATE ingredients SET stock = ROUND(stock - ?, 2), updated_at = ? WHERE id = ?",
            (info["needed"], now_str, iid),
        )
        conn.execute(
            """
            INSERT INTO inventory_logs (ingredient_id, change_amount, log_type, reason, operator_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (iid, -round(info["needed"], 2), log_type, reason, operator_id, now_str),
        )
    return True, "庫存已依配方自動扣除。"


def restore_order_ingredients(conn, order_id, reason, operator_id):
    """當訂單取消時，將已扣除的原物料依配方回補庫存。"""
    items = conn.execute(
        "SELECT product_id, quantity FROM order_items WHERE order_id = ?",
        (order_id,),
    ).fetchall()
    product_qty_list = [(row["product_id"], row["quantity"]) for row in items]
    required = calculate_required_ingredients(conn, product_qty_list)

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for iid, info in required.items():
        conn.execute(
            "UPDATE ingredients SET stock = ROUND(stock + ?, 2), updated_at = ? WHERE id = ?",
            (info["needed"], now_str, iid),
        )
        conn.execute(
            """
            INSERT INTO inventory_logs (ingredient_id, change_amount, log_type, reason, operator_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (iid, round(info["needed"], 2), "取消訂單回補", reason, operator_id, now_str),
        )


def get_ingredient_alerts(conn):
    """
    計算每樣原物料的燈號狀態：
    - is_low_stock: stock <= safety_stock (紅燈 #D64550)
    - is_expiring: expiry_date <= today + 7 天 (黃燈 #E5A93C)
    - is_expired: expiry_date < today
    """
    today = date.today()
    warn_cutoff = today + timedelta(days=7)
    rows = conn.execute("SELECT * FROM ingredients ORDER BY id ASC").fetchall()
    result = []
    for row in rows:
        item = dict(row)
        try:
            exp_dt = date.fromisoformat(item["expiry_date"])
        except ValueError:
            exp_dt = today + timedelta(days=30)
        days_left = (exp_dt - today).days
        item["days_left"] = days_left
        item["is_low_stock"] = item["stock"] <= item["safety_stock"]
        item["is_expired"] = days_left < 0
        item["is_expiring"] = 0 <= days_left <= 7 or exp_dt <= warn_cutoff
        result.append(item)
    return result
