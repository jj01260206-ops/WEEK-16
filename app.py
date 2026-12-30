# -*- coding: utf-8 -*-
"""
BakeryMIS 烘焙點心店前後台資訊管理系統 (Flask 主程式)
支援 4 種角色權限（顧客 customer / 店員 staff / 主管 manager / 老闆 admin）
與後端嚴格越權攔截、配方自動扣庫存、溫層警示、營運決策儀表板。
"""

import os
import random
from datetime import date, datetime
from functools import wraps

from flask import (
    Flask,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash

from database import (
    LARGE_ORDER_THRESHOLD,
    calculate_required_ingredients,
    check_and_deduct_ingredients,
    get_db_connection,
    get_ingredient_alerts,
    init_db,
    log_audit,
    restore_order_ingredients,
)

app = Flask(__name__)
app.secret_key = os.environ.get("BAKERY_SECRET_KEY", "bakery-mis-purple-secret-2026")
app.config["TEMPLATES_AUTO_RELOAD"] = True

# 啟動時自動初始化 SQLite3 資料庫 (bakery.db)
init_db()

ROLE_LABELS = {
    "customer": "顧客會員",
    "staff": "門市店員",
    "manager": "門市主管",
    "admin": "品牌老闆",
}

ORDER_FLOW = {
    "待處理": "製作中",
    "製作中": "待取貨",
    "待取貨": "已完成",
}

CATEGORIES = ["麵包", "蛋糕", "點心", "禮盒"]
TEMP_ZONES = ["常溫", "冷藏", "冷凍"]


# ---------------------------------------------------------------------------
# 全域請求前處理與權限裝飾器（嚴格後端越權攔截）
# ---------------------------------------------------------------------------
@app.before_request
def load_logged_in_user():
    """每次請求載入目前登入者與購物車總件數。"""
    g.user = None
    user_id = session.get("user_id")
    if user_id is not None:
        conn = get_db_connection()
        user = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        conn.close()
        if user and user["is_active"] == 1:
            g.user = dict(user)
        else:
            session.pop("user_id", None)

    cart = session.get("cart", {})
    g.cart_count = sum(int(q) for q in cart.values())


@app.context_processor
def inject_globals():
    """注入共用變數至所有 Jinja2 模板。"""
    return {
        "current_user": g.user,
        "cart_count": g.cart_count,
        "role_labels": ROLE_LABELS,
        "categories": CATEGORIES,
        "temp_zones": TEMP_ZONES,
        "large_order_threshold": LARGE_ORDER_THRESHOLD,
        "today_str": date.today().isoformat(),
    }


def login_required(view):
    """要求必須登入才可存取。"""
    @wraps(view)
    def wrapped_view(*args, **kwargs):
        if g.user is None:
            flash("請先登入帳號後再繼續操作。", "warning")
            return redirect(url_for("login", next=request.path))
        return view(*args, **kwargs)
    return wrapped_view


def roles_required(*allowed_roles):
    """嚴格後端角色權限驗證：未授權角色一律回傳 HTTP 403 並寫入稽核紀錄。"""
    def decorator(view):
        @wraps(view)
        def wrapped_view(*args, **kwargs):
            if g.user is None:
                flash("請先登入帳號後再存取後台功能。", "warning")
                return redirect(url_for("login", next=request.path))
            if g.user["role"] not in allowed_roles:
                conn = get_db_connection()
                log_audit(
                    conn,
                    g.user,
                    "越權存取攔截",
                    request.path,
                    f"角色 {g.user['role']} 嘗試存取僅限 {', '.join(allowed_roles)} 之頁面",
                )
                conn.commit()
                conn.close()
                allowed_names = "、".join(ROLE_LABELS[r] for r in allowed_roles)
                return (
                    render_template(
                        "error.html",
                        code=403,
                        title="權限不足（403 Forbidden）",
                        message=f"您目前登入的身分為「{ROLE_LABELS.get(g.user['role'], g.user['role'])}」，此頁面僅開放給【{allowed_names}】存取。系統已記錄此次越權存取嘗試。",
                    ),
                    403,
                )
            return view(*args, **kwargs)
        return wrapped_view
    return decorator


def get_role_home(role):
    """依角色回傳預設首頁路徑。"""
    if role == "admin":
        return url_for("admin_dashboard")
    if role == "manager":
        return url_for("manager_dashboard")
    if role == "staff":
        return url_for("staff_dashboard")
    return url_for("index")


def generate_order_no(conn):
    """產生唯一訂單編號，格式：BMYYYYMMDDXXX。"""
    prefix = "BM" + date.today().strftime("%Y%m%d")
    count = conn.execute(
        "SELECT COUNT(*) FROM orders WHERE order_no LIKE ?",
        (prefix + "%",),
    ).fetchone()[0]
    for seq in range(count + 1, count + 100):
        candidate = f"{prefix}{seq:03d}"
        exists = conn.execute(
            "SELECT 1 FROM orders WHERE order_no = ?", (candidate,)
        ).fetchone()
        if not exists:
            return candidate
    return f"{prefix}{random.randint(100, 999)}"


def enrich_products_with_max_producible(conn, products_rows):
    """計算每款商品依目前原物料庫存最多可製作數量（用於前台防呆提示）。"""
    ingredients = {
        r["id"]: r["stock"]
        for r in conn.execute("SELECT id, stock FROM ingredients").fetchall()
    }
    recipes_rows = conn.execute("SELECT product_id, ingredient_id, quantity_needed FROM recipes").fetchall()
    recipe_map = {}
    for r in recipes_rows:
        recipe_map.setdefault(r["product_id"], []).append(
            (r["ingredient_id"], r["quantity_needed"])
        )

    enriched = []
    for p in products_rows:
        item = dict(p)
        reqs = recipe_map.get(item["id"], [])
        if not reqs:
            item["max_qty"] = 99
        else:
            possible = []
            for iid, needed in reqs:
                if needed > 0:
                    possible.append(int(ingredients.get(iid, 0) // needed))
            item["max_qty"] = min(possible) if possible else 99
        enriched.append(item)
    return enriched


# ---------------------------------------------------------------------------
# 一、驗證路由（登入 / 註冊 / 登出）
# ---------------------------------------------------------------------------
@app.route("/login", methods=["GET", "POST"])
def login():
    if g.user is not None:
        return redirect(get_role_home(g.user["role"]))

    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        next_url = request.form.get("next", "").strip()

        conn = get_db_connection()
        user = conn.execute(
            "SELECT * FROM users WHERE username = ?", (username,)
        ).fetchone()

        if user is None or not check_password_hash(user["password_hash"], password):
            conn.close()
            flash("帳號或密碼錯誤，請重新輸入。", "danger")
            return render_template("login.html", next_url=next_url)

        if user["is_active"] != 1:
            conn.close()
            flash("此帳號已被管理員停用，請聯繫門市老闆處理。", "danger")
            return render_template("login.html", next_url=next_url)

        session["user_id"] = user["id"]
        log_audit(conn, dict(user), "帳號登入", user["username"], f"角色 {ROLE_LABELS[user['role']]} 成功登入")
        conn.commit()
        conn.close()

        flash(f"歡迎回來，{user['full_name']}！", "success")
        if next_url and next_url.startswith("/"):
            return redirect(next_url)
        return redirect(get_role_home(user["role"]))

    return render_template("login.html", next_url=request.args.get("next", ""))


@app.route("/register", methods=["GET", "POST"])
def register():
    if g.user is not None:
        return redirect(get_role_home(g.user["role"]))

    if request.method == "POST":
        username = request.form.get("username", "").strip()
        full_name = request.form.get("full_name", "").strip()
        password = request.form.get("password", "")
        confirm_password = request.form.get("confirm_password", "")

        if not username or not full_name or not password:
            flash("請完整填寫所有必填欄位。", "danger")
            return render_template("register.html")
        if len(username) < 3:
            flash("帳號長度至少需 3 個字元。", "danger")
            return render_template("register.html")
        if len(password) < 6:
            flash("密碼長度至少需 6 個字元。", "danger")
            return render_template("register.html")
        if password != confirm_password:
            flash("兩次輸入的密碼不一致。", "danger")
            return render_template("register.html")

        conn = get_db_connection()
        existing = conn.execute(
            "SELECT id FROM users WHERE username = ?", (username,)
        ).fetchone()
        if existing:
            conn.close()
            flash("此帳號已被註冊，請換一個帳號名稱。", "danger")
            return render_template("register.html")

        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        cur = conn.execute(
            """
            INSERT INTO users (username, password_hash, full_name, role, is_active, created_at)
            VALUES (?, ?, ?, 'customer', 1, ?)
            """,
            (username, generate_password_hash(password), full_name, now_str),
        )
        new_uid = cur.lastrowid
        new_user = {"id": new_uid, "username": username, "role": "customer"}
        log_audit(conn, new_user, "顧客註冊", username, f"新註冊顧客會員：{full_name}")
        conn.commit()
        conn.close()

        session["user_id"] = new_uid
        flash("註冊成功！已為您自動登入，開始探索紫韻手作烘焙吧。", "success")
        return redirect(url_for("index"))

    return render_template("register.html")


@app.route("/logout")
def logout():
    if g.user:
        conn = get_db_connection()
        log_audit(conn, g.user, "帳號登出", g.user["username"], "使用者主動登出")
        conn.commit()
        conn.close()
    session.pop("user_id", None)
    flash("您已安全登出系統。", "info")
    return redirect(url_for("index"))


# ---------------------------------------------------------------------------
# 二、顧客前台購物路由（首頁、購物車、結帳、我的訂單）
# ---------------------------------------------------------------------------
@app.route("/")
def index():
    category = request.args.get("category", "全部").strip()
    keyword = request.args.get("q", "").strip()

    conn = get_db_connection()
    query = "SELECT * FROM products WHERE is_active = 1"
    params = []

    category_alias = {
        "伴手禮／禮盒": "禮盒",
        "餐盒點心": "點心",
    }
    mapped_cat = category_alias.get(category, category)

    if mapped_cat == "植蔬商品":
        query += " AND is_vegan = 1"
    elif mapped_cat == "熱門經典":
        query += " AND is_featured = 1"
    elif mapped_cat in CATEGORIES:
        query += " AND category = ?"
        params.append(mapped_cat)

    if keyword:
        query += " AND (name LIKE ? OR description LIKE ?)"
        params.extend([f"%{keyword}%", f"%{keyword}%"])
    query += " ORDER BY is_featured DESC, id ASC"

    products = enrich_products_with_max_producible(
        conn, conn.execute(query, params).fetchall()
    )
    featured_products = enrich_products_with_max_producible(
        conn,
        conn.execute(
            "SELECT * FROM products WHERE is_active = 1 AND is_featured = 1 ORDER BY id ASC LIMIT 6"
        ).fetchall(),
    )

    favorite_ids = set()
    if g.user:
        fav_rows = conn.execute(
            "SELECT product_id FROM favorites WHERE user_id = ?", (g.user["id"],)
        ).fetchall()
        favorite_ids = {r["product_id"] for r in fav_rows}

    conn.close()

    return render_template(
        "index.html",
        products=products,
        featured_products=featured_products,
        active_category=category,
        keyword=keyword,
        favorite_ids=favorite_ids,
    )


@app.route("/cart/add/<int:product_id>", methods=["POST"])
def add_to_cart(product_id):
    qty = request.form.get("quantity", 1, type=int)
    if qty < 1:
        qty = 1

    conn = get_db_connection()
    product = conn.execute(
        "SELECT * FROM products WHERE id = ? AND is_active = 1", (product_id,)
    ).fetchone()
    conn.close()

    if product is None:
        flash("此商品不存在或已下架。", "danger")
        return redirect(url_for("index"))

    cart = session.get("cart", {})
    key = str(product_id)
    cart[key] = int(cart.get(key, 0)) + qty
    session["cart"] = cart
    session.modified = True

    flash(f"已將「{product['name']}」x {qty} 加入購物車！", "success")
    return redirect(request.referrer or url_for("index"))


@app.route("/cart/update", methods=["POST"])
def update_cart():
    cart = session.get("cart", {})
    product_id = request.form.get("product_id", "")
    action = request.form.get("action", "set")

    if action == "clear":
        session["cart"] = {}
        session.modified = True
        flash("已清空購物車。", "info")
        return redirect(url_for("view_cart"))

    if product_id in cart:
        if action == "remove":
            cart.pop(product_id, None)
        else:
            new_qty = request.form.get("quantity", 1, type=int)
            if new_qty <= 0:
                cart.pop(product_id, None)
            else:
                cart[product_id] = new_qty
        session["cart"] = cart
        session.modified = True

    return redirect(url_for("view_cart"))


@app.route("/cart")
def view_cart():
    cart = session.get("cart", {})
    conn = get_db_connection()
    cart_items = []
    total_amount = 0
    product_qty_list = []

    for pid_str, qty in list(cart.items()):
        product = conn.execute(
            "SELECT * FROM products WHERE id = ? AND is_active = 1", (int(pid_str),)
        ).fetchone()
        if product and qty > 0:
            subtotal = product["price"] * qty
            total_amount += subtotal
            product_qty_list.append((product["id"], qty))
            cart_items.append(
                {
                    "product": dict(product),
                    "quantity": qty,
                    "subtotal": subtotal,
                }
            )

    # 即時檢查配方原物料庫存是否足夠（防呆提示）
    required_ingredients = calculate_required_ingredients(conn, product_qty_list)
    shortages = [
        info for info in required_ingredients.values() if info["stock"] < info["needed"]
    ]
    conn.close()

    return render_template(
        "cart.html",
        cart_items=cart_items,
        total_amount=total_amount,
        required_ingredients=list(required_ingredients.values()),
        shortages=shortages,
    )


@app.route("/checkout", methods=["POST"])
@login_required
def checkout():
    cart = session.get("cart", {})
    if not cart:
        flash("購物車目前是空的，請先挑選喜愛的烘焙點心。", "warning")
        return redirect(url_for("index"))

    customer_name = request.form.get("customer_name", "").strip() or g.user["full_name"]
    phone = request.form.get("phone", "").strip() or "0900-000-000"
    pickup_type = request.form.get("pickup_type", "門市自取").strip()
    note = request.form.get("note", "").strip()
    points_to_use = request.form.get("points_to_use", 0, type=int) or 0

    conn = get_db_connection()
    order_items_data = []
    product_qty_list = []
    subtotal_sum = 0

    for pid_str, qty in cart.items():
        qty = int(qty)
        if qty <= 0:
            continue
        product = conn.execute(
            "SELECT * FROM products WHERE id = ? AND is_active = 1", (int(pid_str),)
        ).fetchone()
        if not product:
            conn.close()
            flash("購物車中含有已下架商品，請重新確認購物車。", "danger")
            return redirect(url_for("view_cart"))
        subtotal = product["price"] * qty
        subtotal_sum += subtotal
        product_qty_list.append((product["id"], qty))
        order_items_data.append(
            (product["id"], product["name"], product["price"], qty, subtotal)
        )

    if not order_items_data:
        conn.close()
        flash("購物車無有效商品。", "warning")
        return redirect(url_for("index"))

    # 點數折抵防呆（1 點折抵 NT$ 1，不可為負數、不可超過現有點數或訂單總額）
    user_points = int(g.user.get("points", 0) or 0)
    if points_to_use < 0:
        conn.close()
        flash("折抵點數不可為負數。", "danger")
        return redirect(url_for("view_cart"))
    if points_to_use > user_points:
        conn.close()
        flash(f"您的可用點數僅有 {user_points} 點，無法折抵 {points_to_use} 點。", "danger")
        return redirect(url_for("view_cart"))
    if points_to_use > subtotal_sum:
        points_to_use = subtotal_sum

    discount_amount = points_to_use
    total_amount = max(0, subtotal_sum - discount_amount)

    order_no = generate_order_no(conn)

    # 核心防呆：依配方檢查並自動扣除對應原物料庫存
    ok, msg = check_and_deduct_ingredients(
        conn,
        product_qty_list,
        log_type="訂單扣料",
        reason=f"顧客下單 {order_no} 自動依配方扣料",
        operator_id=g.user["id"],
    )
    if not ok:
        conn.rollback()
        conn.close()
        flash(msg, "danger")
        return redirect(url_for("view_cart"))

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    needs_approval = 1 if total_amount >= LARGE_ORDER_THRESHOLD else 0
    is_approved = 0 if needs_approval else 1

    cur = conn.execute(
        """
        INSERT INTO orders
            (order_no, user_id, customer_name, phone, pickup_type, note, total_amount,
             points_used, discount_amount, status, stock_deducted, needs_approval, is_approved,
             cancel_reason, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '待處理', 1, ?, ?, '', ?, ?)
        """,
        (
            order_no,
            g.user["id"],
            customer_name,
            phone,
            pickup_type,
            note,
            total_amount,
            points_to_use,
            discount_amount,
            needs_approval,
            is_approved,
            now_str,
            now_str,
        ),
    )
    order_id = cur.lastrowid

    for pid, pname, uprice, qty, subtotal in order_items_data:
        conn.execute(
            """
            INSERT INTO order_items (order_id, product_id, product_name, unit_price, quantity, subtotal)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (order_id, pid, pname, uprice, qty, subtotal),
        )

    # 更新會員點數（扣除折抵點數並回饋實付金額每 30 元 1 點）
    earned_points = max(1, total_amount // 30) if total_amount > 0 else 0
    new_points = max(0, user_points - points_to_use + earned_points)
    conn.execute("UPDATE users SET points = ? WHERE id = ?", (new_points, g.user["id"]))

    log_audit(
        conn,
        g.user,
        "建立訂單",
        order_no,
        f"實付 NT$ {total_amount:,}（點數折抵 {points_to_use} 點，回饋 {earned_points} 點），已依配方自動扣除原物料庫存"
        + ("（大額訂單待主管核准）" if needs_approval else ""),
    )
    conn.commit()
    conn.close()

    session["cart"] = {}
    session.modified = True

    if needs_approval:
        flash(
            f"訂單 {order_no} 已建立！因金額達 NT$ {LARGE_ORDER_THRESHOLD:,} 以上，將由門市主管優先核准後安排製作。",
            "success",
        )
    else:
        flash(f"結帳成功！訂單編號 {order_no}（回饋 {earned_points} 點），原物料已為您保留。", "success")
    return redirect(url_for("member_center"))


@app.route("/favorites/toggle/<int:product_id>", methods=["POST"])
@login_required
def toggle_favorite(product_id):
    conn = get_db_connection()
    product = conn.execute(
        "SELECT id, name FROM products WHERE id = ? AND is_active = 1", (product_id,)
    ).fetchone()
    if not product:
        conn.close()
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return jsonify({"ok": False, "message": "商品不存在"}), 404
        flash("商品不存在。", "danger")
        return redirect(request.referrer or url_for("index"))

    existing = conn.execute(
        "SELECT id FROM favorites WHERE user_id = ? AND product_id = ?",
        (g.user["id"], product_id),
    ).fetchone()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if existing:
        conn.execute("DELETE FROM favorites WHERE id = ?", (existing["id"],))
        favorited = False
        msg = f"已將「{product['name']}」從收藏清單移除"
    else:
        conn.execute(
            "INSERT INTO favorites (user_id, product_id, created_at) VALUES (?, ?, ?)",
            (g.user["id"], product_id, now_str),
        )
        favorited = True
        msg = f"已收藏「{product['name']}」！"
    conn.commit()
    conn.close()

    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return jsonify({"ok": True, "favorited": favorited, "message": msg})
    flash(msg, "info" if not favorited else "success")
    return redirect(request.referrer or url_for("index"))


@app.route("/member")
@login_required
def member_center():
    conn = get_db_connection()
    orders_rows = conn.execute(
        "SELECT * FROM orders WHERE user_id = ? ORDER BY created_at DESC",
        (g.user["id"],),
    ).fetchall()

    orders = []
    for o in orders_rows:
        od = dict(o)
        od["items"] = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM order_items WHERE order_id = ?", (o["id"],)
            ).fetchall()
        ]
        orders.append(od)

    fav_rows = conn.execute(
        """
        SELECT p.* FROM favorites f
        JOIN products p ON f.product_id = p.id
        WHERE f.user_id = ? AND p.is_active = 1
        ORDER BY f.created_at DESC
        """,
        (g.user["id"],),
    ).fetchall()
    favorites = enrich_products_with_max_producible(conn, fav_rows)
    conn.close()

    is_birthday_month = int(g.user.get("birthday_month") or 0) == date.today().month
    return render_template(
        "member.html",
        orders=orders,
        favorites=favorites,
        is_birthday_month=is_birthday_month,
        current_month=date.today().month,
    )


@app.route("/member/profile", methods=["POST"])
@login_required
def update_member_profile():
    full_name = request.form.get("full_name", "").strip()
    phone = request.form.get("phone", "").strip()
    email = request.form.get("email", "").strip()
    birthday_month = request.form.get("birthday_month", type=int) or 1

    if not full_name:
        flash("姓名不可為空。", "danger")
        return redirect(url_for("member_center"))
    birthday_month = max(1, min(12, birthday_month))

    conn = get_db_connection()
    conn.execute(
        "UPDATE users SET full_name = ?, phone = ?, email = ?, birthday_month = ? WHERE id = ?",
        (full_name, phone, email, birthday_month, g.user["id"]),
    )
    log_audit(conn, g.user, "更新會員資料", g.user["username"], f"更新個人資料（生日月份：{birthday_month} 月）")
    conn.commit()
    conn.close()
    flash("會員基本資料已更新！", "success")
    return redirect(url_for("member_center"))


@app.route("/member/password", methods=["POST"])
@login_required
def update_member_password():
    current_pw = request.form.get("current_password", "")
    new_pw = request.form.get("new_password", "")
    confirm_pw = request.form.get("confirm_password", "")

    if not check_password_hash(g.user["password_hash"], current_pw):
        flash("目前密碼不正確。", "danger")
        return redirect(url_for("member_center"))
    if len(new_pw) < 6:
        flash("新密碼長度至少需 6 個字元。", "danger")
        return redirect(url_for("member_center"))
    if new_pw != confirm_pw:
        flash("兩次輸入的新密碼不一致。", "danger")
        return redirect(url_for("member_center"))

    conn = get_db_connection()
    conn.execute(
        "UPDATE users SET password_hash = ? WHERE id = ?",
        (generate_password_hash(new_pw), g.user["id"]),
    )
    log_audit(conn, g.user, "修改密碼", g.user["username"], "會員自行變更登入密碼")
    conn.commit()
    conn.close()
    flash("密碼已成功更新！", "success")
    return redirect(url_for("member_center"))


@app.route("/orders/<int:order_id>/reorder", methods=["POST"])
@login_required
def reorder(order_id):
    conn = get_db_connection()
    order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if not order or order["user_id"] != g.user["id"]:
        conn.close()
        flash("找不到該筆訂單。", "danger")
        return redirect(url_for("member_center"))

    items = conn.execute(
        """
        SELECT oi.product_id, oi.quantity, p.is_active, p.name
        FROM order_items oi
        LEFT JOIN products p ON oi.product_id = p.id
        WHERE oi.order_id = ?
        """,
        (order_id,),
    ).fetchall()
    conn.close()

    cart = session.get("cart", {})
    added = 0
    for item in items:
        if item["is_active"] == 1:
            key = str(item["product_id"])
            cart[key] = int(cart.get(key, 0)) + int(item["quantity"])
            added += 1
    session["cart"] = cart
    session.modified = True

    if added > 0:
        flash(f"已將訂單 {order['order_no']} 的 {added} 項商品重新加入購物車！", "success")
    else:
        flash("原訂單商品目前暫無販售。", "warning")
    return redirect(url_for("view_cart"))


@app.route("/my-orders")
@login_required
def my_orders():
    return redirect(url_for("member_center") + "#orders")


@app.route("/orders/<int:order_id>/cancel", methods=["POST"])
@login_required
def customer_cancel_order(order_id):
    conn = get_db_connection()
    order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if not order or order["user_id"] != g.user["id"]:
        conn.close()
        flash("找不到該筆訂單或您無權限操作。", "danger")
        return redirect(url_for("my_orders"))

    if order["status"] != "待處理":
        conn.close()
        flash("此訂單已進入製作流程或已完成，無法自行取消。", "warning")
        return redirect(url_for("my_orders"))

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        "UPDATE orders SET status = '已取消', cancel_reason = '顧客自行取消', updated_at = ? WHERE id = ?",
        (now_str, order_id),
    )
    if order["stock_deducted"] == 1:
        restore_order_ingredients(
            conn, order_id, f"顧客取消訂單 {order['order_no']} 回補原料", g.user["id"]
        )

    # 退還該筆訂單使用的折抵點數
    pts_used = int(order["points_used"] or 0) if "points_used" in order.keys() else 0
    if pts_used > 0:
        conn.execute(
            "UPDATE users SET points = points + ? WHERE id = ?",
            (pts_used, g.user["id"]),
        )

    log_audit(conn, g.user, "取消訂單", order["order_no"], "顧客於待處理階段取消訂單，已自動回補原物料")
    conn.commit()
    conn.close()

    flash(f"訂單 {order['order_no']} 已取消，原保留之原物料已自動回補。", "info")
    return redirect(url_for("member_center") + "#orders")


# ---------------------------------------------------------------------------
# 三、店員介面（訂單流轉、今日總備料表、現場銷售／領料扣庫存）
# ---------------------------------------------------------------------------
@app.route("/staff")
@roles_required("staff", "manager", "admin")
def staff_dashboard():
    conn = get_db_connection()
    today_prefix = date.today().isoformat()

    # 取得進行中與今日訂單
    orders_rows = conn.execute(
        """
        SELECT * FROM orders
        WHERE status IN ('待處理', '製作中', '待取貨')
           OR substr(created_at, 1, 10) = ?
        ORDER BY
            CASE status
                WHEN '待處理' THEN 1
                WHEN '製作中' THEN 2
                WHEN '待取貨' THEN 3
                WHEN '已完成' THEN 4
                ELSE 5
            END,
            created_at DESC
        """,
        (today_prefix,),
    ).fetchall()

    orders = []
    for o in orders_rows:
        od = dict(o)
        od["items"] = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM order_items WHERE order_id = ?", (o["id"],)
            ).fetchall()
        ]
        od["next_status"] = ORDER_FLOW.get(od["status"])
        orders.append(od)

    # 自動加總「今日總備料表」（彙總今日與進行中 待處理／製作中 訂單之商品數量與配方原料總量）
    prep_products = [
        dict(r)
        for r in conn.execute(
            """
            SELECT oi.product_id, oi.product_name, SUM(oi.quantity) AS total_qty
            FROM order_items oi
            JOIN orders o ON oi.order_id = o.id
            WHERE o.status IN ('待處理', '製作中')
              AND substr(o.created_at, 1, 10) = ?
            GROUP BY oi.product_id, oi.product_name
            ORDER BY total_qty DESC
            """,
            (today_prefix,),
        ).fetchall()
    ]

    prep_ingredients = [
        dict(r)
        for r in conn.execute(
            """
            SELECT i.id, i.name, i.temp_zone, i.unit, i.stock, i.safety_stock,
                   ROUND(SUM(r.quantity_needed * oi.quantity), 2) AS total_needed
            FROM order_items oi
            JOIN orders o ON oi.order_id = o.id
            JOIN recipes r ON r.product_id = oi.product_id
            JOIN ingredients i ON i.id = r.ingredient_id
            WHERE o.status IN ('待處理', '製作中')
              AND substr(o.created_at, 1, 10) = ?
            GROUP BY i.id, i.name, i.temp_zone, i.unit, i.stock, i.safety_stock
            ORDER BY i.temp_zone, total_needed DESC
            """,
            (today_prefix,),
        ).fetchall()
    ]

    products = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM products WHERE is_active = 1 ORDER BY category, id"
        ).fetchall()
    ]
    ingredients = get_ingredient_alerts(conn)

    recent_staff_logs = [
        dict(r)
        for r in conn.execute(
            """
            SELECT l.*, i.name AS ingredient_name, i.unit, u.full_name AS operator_name
            FROM inventory_logs l
            JOIN ingredients i ON l.ingredient_id = i.id
            LEFT JOIN users u ON l.operator_id = u.id
            WHERE l.log_type IN ('現場銷售扣料', '現場領料', '訂單扣料')
            ORDER BY l.created_at DESC
            LIMIT 12
            """
        ).fetchall()
    ]

    # 統計今日訂單狀態數字（店員僅看作業數量，不看營收報表）
    status_counts = {
        "待處理": sum(1 for o in orders if o["status"] == "待處理"),
        "製作中": sum(1 for o in orders if o["status"] == "製作中"),
        "待取貨": sum(1 for o in orders if o["status"] == "待取貨"),
        "已完成": sum(1 for o in orders if o["status"] == "已完成" and o["created_at"].startswith(today_prefix)),
    }

    conn.close()
    return render_template(
        "staff_dashboard.html",
        orders=orders,
        prep_products=prep_products,
        prep_ingredients=prep_ingredients,
        products=products,
        ingredients=ingredients,
        recent_staff_logs=recent_staff_logs,
        status_counts=status_counts,
    )


@app.route("/staff/orders/<int:order_id>/advance", methods=["POST"])
@roles_required("staff", "manager", "admin")
def staff_advance_order(order_id):
    conn = get_db_connection()
    order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if not order:
        conn.close()
        flash("找不到指定的訂單。", "danger")
        return redirect(url_for("staff_dashboard"))

    next_status = ORDER_FLOW.get(order["status"])
    if not next_status:
        conn.close()
        flash("此訂單目前狀態無法再往下一階段推進。", "warning")
        return redirect(url_for("staff_dashboard"))

    # 大額訂單需先經主管核准後才能進入製作
    if order["status"] == "待處理" and order["needs_approval"] == 1 and order["is_approved"] == 0:
        conn.close()
        flash(f"訂單 {order['order_no']} 為大額訂單（NT$ {order['total_amount']:,}），請通知門市主管核准後再開始製作。", "warning")
        return redirect(url_for("staff_dashboard"))

    # 若此訂單尚未扣除庫存，進入製作時自動依配方扣除原物料（雙重保險）
    if next_status == "製作中" and order["stock_deducted"] == 0:
        items = conn.execute(
            "SELECT product_id, quantity FROM order_items WHERE order_id = ?", (order_id,)
        ).fetchall()
        ok, msg = check_and_deduct_ingredients(
            conn,
            [(r["product_id"], r["quantity"]) for r in items],
            log_type="訂單扣料",
            reason=f"店員確認製作 {order['order_no']} 依配方扣料",
            operator_id=g.user["id"],
        )
        if not ok:
            conn.rollback()
            conn.close()
            flash(msg, "danger")
            return redirect(url_for("staff_dashboard"))
        conn.execute("UPDATE orders SET stock_deducted = 1 WHERE id = ?", (order_id,))

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        "UPDATE orders SET status = ?, updated_at = ? WHERE id = ?",
        (next_status, now_str, order_id),
    )
    log_audit(
        conn,
        g.user,
        "更新訂單狀態",
        order["order_no"],
        f"訂單狀態變更：{order['status']} → {next_status}",
    )
    conn.commit()
    conn.close()

    flash(f"訂單 {order['order_no']} 已更新為「{next_status}」。", "success")
    return redirect(url_for("staff_dashboard"))


@app.route("/staff/pos-sale", methods=["POST"])
@roles_required("staff", "manager", "admin")
def staff_pos_sale():
    """登記現場銷售：依商品配方扣除對應原物料庫存，並建立一筆現場已完成紀錄。"""
    product_id = request.form.get("product_id", type=int)
    qty = request.form.get("quantity", 1, type=int)
    note = request.form.get("note", "").strip() or "門市現場散客購買"

    if not product_id or qty <= 0:
        flash("請選擇有效的商品與數量。", "danger")
        return redirect(url_for("staff_dashboard"))

    conn = get_db_connection()
    product = conn.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
    if not product:
        conn.close()
        flash("找不到此商品。", "danger")
        return redirect(url_for("staff_dashboard"))

    order_no = generate_order_no(conn)
    ok, msg = check_and_deduct_ingredients(
        conn,
        [(product_id, qty)],
        log_type="現場銷售扣料",
        reason=f"現場銷售 {product['name']} x {qty}（{order_no}）",
        operator_id=g.user["id"],
    )
    if not ok:
        conn.rollback()
        conn.close()
        flash(msg, "danger")
        return redirect(url_for("staff_dashboard"))

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    subtotal = product["price"] * qty
    cur = conn.execute(
        """
        INSERT INTO orders
            (order_no, user_id, customer_name, phone, pickup_type, note, total_amount,
             status, stock_deducted, needs_approval, is_approved, cancel_reason, created_at, updated_at)
        VALUES (?, ?, '現場門市顧客', '-', '現場購買', ?, ?, '已完成', 1, 0, 1, '', ?, ?)
        """,
        (order_no, g.user["id"], note, subtotal, now_str, now_str),
    )
    conn.execute(
        """
        INSERT INTO order_items (order_id, product_id, product_name, unit_price, quantity, subtotal)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (cur.lastrowid, product["id"], product["name"], product["price"], qty, subtotal),
    )
    log_audit(
        conn,
        g.user,
        "現場銷售扣庫存",
        order_no,
        f"登記現場銷售「{product['name']}」x {qty}，已依配方扣除原物料",
    )
    conn.commit()
    conn.close()

    flash(f"已登記現場銷售「{product['name']}」x {qty}（單號 {order_no}），配方原物料已自動扣除！", "success")
    return redirect(url_for("staff_dashboard"))


@app.route("/staff/requisition", methods=["POST"])
@roles_required("staff", "manager", "admin")
def staff_requisition():
    """登記現場領料：直接依原料扣除庫存並防呆驗證。"""
    ingredient_id = request.form.get("ingredient_id", type=int)
    amount = request.form.get("amount", type=float)
    reason = request.form.get("reason", "").strip() or "烘焙廚房現場備料領用"

    if not ingredient_id or not amount or amount <= 0:
        flash("請輸入有效的領料原物料與正數數量。", "danger")
        return redirect(url_for("staff_dashboard"))

    conn = get_db_connection()
    ing = conn.execute("SELECT * FROM ingredients WHERE id = ?", (ingredient_id,)).fetchone()
    if not ing:
        conn.close()
        flash("找不到該原物料。", "danger")
        return redirect(url_for("staff_dashboard"))

    if ing["stock"] < amount:
        conn.close()
        flash(
            f"「{ing['name']}」庫存不足！欲領用 {amount:g} {ing['unit']}，目前僅剩 {ing['stock']:g} {ing['unit']}。",
            "danger",
        )
        return redirect(url_for("staff_dashboard"))

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        "UPDATE ingredients SET stock = ROUND(stock - ?, 2), updated_at = ? WHERE id = ?",
        (amount, now_str, ingredient_id),
    )
    conn.execute(
        """
        INSERT INTO inventory_logs (ingredient_id, change_amount, log_type, reason, operator_id, created_at)
        VALUES (?, ?, '現場領料', ?, ?, ?)
        """,
        (ingredient_id, -round(amount, 2), reason, g.user["id"], now_str),
    )
    log_audit(
        conn,
        g.user,
        "現場領料登記",
        ing["name"],
        f"領用 -{amount:g} {ing['unit']}，用途：{reason}",
    )
    conn.commit()
    conn.close()

    flash(f"已登記領料「{ing['name']}」{amount:g} {ing['unit']}。", "success")
    return redirect(url_for("staff_dashboard"))


# ---------------------------------------------------------------------------
# 四、主管（領導）介面（原物料 CRUD、溫層管理、進貨／報廢、上下架、核准／強制取消）
# ---------------------------------------------------------------------------
@app.route("/manager")
@roles_required("manager", "admin")
def manager_dashboard():
    temp_filter = request.args.get("temp_zone", "全部").strip()
    conn = get_db_connection()

    all_ingredients = get_ingredient_alerts(conn)
    if temp_filter in TEMP_ZONES:
        ingredients = [i for i in all_ingredients if i["temp_zone"] == temp_filter]
    else:
        ingredients = all_ingredients

    low_stock_alerts = [i for i in all_ingredients if i["is_low_stock"]]
    expiring_alerts = [i for i in all_ingredients if i["is_expiring"] or i["is_expired"]]

    temp_zone_counts = {
        z: sum(1 for i in all_ingredients if i["temp_zone"] == z) for z in TEMP_ZONES
    }

    products = [
        dict(r)
        for r in conn.execute("SELECT * FROM products ORDER BY is_active DESC, category, id").fetchall()
    ]

    # 檢視所有待核准／進行中訂單（主管可核准大額訂單或強制取消）
    manage_orders = []
    rows = conn.execute(
        """
        SELECT * FROM orders
        WHERE status != '已完成'
        ORDER BY (needs_approval = 1 AND is_approved = 0) DESC, created_at DESC
        LIMIT 25
        """
    ).fetchall()
    for o in rows:
        od = dict(o)
        od["items"] = [
            dict(r)
            for r in conn.execute("SELECT * FROM order_items WHERE order_id = ?", (o["id"],)).fetchall()
        ]
        manage_orders.append(od)

    inventory_logs = [
        dict(r)
        for r in conn.execute(
            """
            SELECT l.*, i.name AS ingredient_name, i.unit, u.full_name AS operator_name
            FROM inventory_logs l
            JOIN ingredients i ON l.ingredient_id = i.id
            LEFT JOIN users u ON l.operator_id = u.id
            ORDER BY l.created_at DESC
            LIMIT 25
            """
        ).fetchall()
    ]

    conn.close()
    return render_template(
        "manager_dashboard.html",
        ingredients=ingredients,
        all_ingredients=all_ingredients,
        low_stock_alerts=low_stock_alerts,
        expiring_alerts=expiring_alerts,
        temp_zone_counts=temp_zone_counts,
        active_temp=temp_filter,
        products=products,
        manage_orders=manage_orders,
        inventory_logs=inventory_logs,
    )


@app.route("/manager/ingredients/create", methods=["POST"])
@roles_required("manager", "admin")
def manager_create_ingredient():
    name = request.form.get("name", "").strip()
    temp_zone = request.form.get("temp_zone", "常溫").strip()
    stock = request.form.get("stock", 0, type=float)
    unit = request.form.get("unit", "g").strip()
    safety_stock = request.form.get("safety_stock", 0, type=float)
    expiry_date = request.form.get("expiry_date", "").strip()
    cost_per_unit = request.form.get("cost_per_unit", 0, type=float)

    if not name or temp_zone not in TEMP_ZONES or not unit or not expiry_date:
        flash("請完整填寫原物料名稱、溫層、單位與保存期限。", "danger")
        return redirect(url_for("manager_dashboard"))

    conn = get_db_connection()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        cur = conn.execute(
            """
            INSERT INTO ingredients
                (name, temp_zone, stock, unit, safety_stock, expiry_date, cost_per_unit, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (name, temp_zone, max(0.0, stock), unit, max(0.0, safety_stock), expiry_date, max(0.0, cost_per_unit), now_str),
        )
        if stock > 0:
            conn.execute(
                """
                INSERT INTO inventory_logs (ingredient_id, change_amount, log_type, reason, operator_id, created_at)
                VALUES (?, ?, '進貨', '新增原物料初始入庫', ?, ?)
                """,
                (cur.lastrowid, stock, g.user["id"], now_str),
            )
        log_audit(conn, g.user, "新增原物料", name, f"溫層：{temp_zone}，初始庫存：{stock:g} {unit}，效期：{expiry_date}")
        conn.commit()
        flash(f"已成功新增原物料「{name}」。", "success")
    except Exception:
        conn.rollback()
        flash(f"新增失敗：「{name}」可能已存在於原物料清單中。", "danger")
    finally:
        conn.close()

    return redirect(url_for("manager_dashboard"))


@app.route("/manager/ingredients/<int:ing_id>/edit", methods=["POST"])
@roles_required("manager", "admin")
def manager_edit_ingredient(ing_id):
    name = request.form.get("name", "").strip()
    temp_zone = request.form.get("temp_zone", "常溫").strip()
    unit = request.form.get("unit", "g").strip()
    safety_stock = request.form.get("safety_stock", 0, type=float)
    expiry_date = request.form.get("expiry_date", "").strip()
    cost_per_unit = request.form.get("cost_per_unit", 0, type=float)

    if not name or temp_zone not in TEMP_ZONES or not expiry_date:
        flash("欄位資料格式不正確。", "danger")
        return redirect(url_for("manager_dashboard"))

    conn = get_db_connection()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        conn.execute(
            """
            UPDATE ingredients
            SET name = ?, temp_zone = ?, unit = ?, safety_stock = ?, expiry_date = ?,
                cost_per_unit = ?, updated_at = ?
            WHERE id = ?
            """,
            (name, temp_zone, unit, max(0.0, safety_stock), expiry_date, max(0.0, cost_per_unit), now_str, ing_id),
        )
        log_audit(
            conn,
            g.user,
            "編輯原物料",
            name,
            f"更新溫層：{temp_zone}、安全庫存：{safety_stock:g} {unit}、保存期限：{expiry_date}",
        )
        conn.commit()
        flash(f"已更新原物料「{name}」設定。", "success")
    except Exception:
        conn.rollback()
        flash("更新原物料失敗，名稱可能與其他原料重複。", "danger")
    finally:
        conn.close()
    return redirect(url_for("manager_dashboard"))


@app.route("/manager/ingredients/<int:ing_id>/delete", methods=["POST"])
@roles_required("manager", "admin")
def manager_delete_ingredient(ing_id):
    conn = get_db_connection()
    ing = conn.execute("SELECT * FROM ingredients WHERE id = ?", (ing_id,)).fetchone()
    if not ing:
        conn.close()
        flash("找不到此原物料。", "danger")
        return redirect(url_for("manager_dashboard"))

    used = conn.execute(
        "SELECT COUNT(*) FROM recipes WHERE ingredient_id = ?", (ing_id,)
    ).fetchone()[0]
    if used > 0:
        conn.close()
        flash(f"「{ing['name']}」目前有 {used} 款商品配方正在使用，無法直接刪除。", "warning")
        return redirect(url_for("manager_dashboard"))

    conn.execute("DELETE FROM ingredients WHERE id = ?", (ing_id,))
    log_audit(conn, g.user, "刪除原物料", ing["name"], "刪除未使用之原物料品項")
    conn.commit()
    conn.close()
    flash(f"已刪除原物料「{ing['name']}」。", "info")
    return redirect(url_for("manager_dashboard"))


@app.route("/manager/ingredients/restock", methods=["POST"])
@roles_required("manager", "admin")
def manager_restock():
    ingredient_id = request.form.get("ingredient_id", type=int)
    amount = request.form.get("amount", type=float)
    new_expiry = request.form.get("new_expiry", "").strip()
    reason = request.form.get("reason", "").strip() or "門市進貨補庫存"

    if not ingredient_id or not amount or amount <= 0:
        flash("請輸入有效的進貨數量（須大於 0）。", "danger")
        return redirect(url_for("manager_dashboard"))

    conn = get_db_connection()
    ing = conn.execute("SELECT * FROM ingredients WHERE id = ?", (ingredient_id,)).fetchone()
    if not ing:
        conn.close()
        flash("找不到原物料。", "danger")
        return redirect(url_for("manager_dashboard"))

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if new_expiry:
        conn.execute(
            "UPDATE ingredients SET stock = ROUND(stock + ?, 2), expiry_date = ?, updated_at = ? WHERE id = ?",
            (amount, new_expiry, now_str, ingredient_id),
        )
    else:
        conn.execute(
            "UPDATE ingredients SET stock = ROUND(stock + ?, 2), updated_at = ? WHERE id = ?",
            (amount, now_str, ingredient_id),
        )

    conn.execute(
        """
        INSERT INTO inventory_logs (ingredient_id, change_amount, log_type, reason, operator_id, created_at)
        VALUES (?, ?, '進貨', ?, ?, ?)
        """,
        (ingredient_id, round(amount, 2), reason, g.user["id"], now_str),
    )
    detail = f"進貨 +{amount:g} {ing['unit']}（{reason}）" + (f"，更新效期至 {new_expiry}" if new_expiry else "")
    log_audit(conn, g.user, "進貨補庫存", ing["name"], detail)
    conn.commit()
    conn.close()

    flash(f"已為「{ing['name']}」進貨補庫存 +{amount:g} {ing['unit']}！", "success")
    return redirect(url_for("manager_dashboard"))


@app.route("/manager/ingredients/waste", methods=["POST"])
@roles_required("manager", "admin")
def manager_waste():
    ingredient_id = request.form.get("ingredient_id", type=int)
    amount = request.form.get("amount", type=float)
    reason = request.form.get("reason", "").strip()

    if not ingredient_id or not amount or amount <= 0:
        flash("請輸入有效的報廢數量（須大於 0）。", "danger")
        return redirect(url_for("manager_dashboard"))
    if not reason:
        flash("報廢損耗登記必須填寫報廢原因！", "danger")
        return redirect(url_for("manager_dashboard"))

    conn = get_db_connection()
    ing = conn.execute("SELECT * FROM ingredients WHERE id = ?", (ingredient_id,)).fetchone()
    if not ing:
        conn.close()
        flash("找不到原物料。", "danger")
        return redirect(url_for("manager_dashboard"))
    if ing["stock"] < amount:
        conn.close()
        flash(f"報廢量不可大於目前庫存（{ing['name']} 現有 {ing['stock']:g} {ing['unit']}）。", "danger")
        return redirect(url_for("manager_dashboard"))

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        "UPDATE ingredients SET stock = ROUND(stock - ?, 2), updated_at = ? WHERE id = ?",
        (amount, now_str, ingredient_id),
    )
    conn.execute(
        """
        INSERT INTO inventory_logs (ingredient_id, change_amount, log_type, reason, operator_id, created_at)
        VALUES (?, ?, '報廢損耗', ?, ?, ?)
        """,
        (ingredient_id, -round(amount, 2), reason, g.user["id"], now_str),
    )
    log_audit(
        conn,
        g.user,
        "報廢損耗登記",
        ing["name"],
        f"報廢 -{amount:g} {ing['unit']}，原因：{reason}",
    )
    conn.commit()
    conn.close()

    flash(f"已登記「{ing['name']}」報廢 -{amount:g} {ing['unit']}（原因：{reason}）。", "warning")
    return redirect(url_for("manager_dashboard"))


@app.route("/manager/products/<int:product_id>/toggle", methods=["POST"])
@roles_required("manager", "admin")
def manager_toggle_product(product_id):
    conn = get_db_connection()
    prod = conn.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
    if not prod:
        conn.close()
        flash("找不到該商品。", "danger")
        return redirect(url_for("manager_dashboard"))

    new_state = 0 if prod["is_active"] == 1 else 1
    conn.execute("UPDATE products SET is_active = ? WHERE id = ?", (new_state, product_id))
    state_label = "上架販售" if new_state == 1 else "下架停售"
    log_audit(conn, g.user, "商品上下架調整", prod["name"], f"商品狀態調整為：{state_label}")
    conn.commit()
    conn.close()

    flash(f"商品「{prod['name']}」已變更為「{state_label}」。", "success")
    return redirect(url_for("manager_dashboard"))


@app.route("/manager/products/<int:product_id>/update-price", methods=["POST"])
@roles_required("manager", "admin")
def manager_update_product_price(product_id):
    new_price = request.form.get("price", type=int)
    if not new_price or new_price <= 0:
        flash("售價必須為正整數。", "danger")
        return redirect(url_for("manager_dashboard"))

    conn = get_db_connection()
    prod = conn.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
    if prod:
        conn.execute("UPDATE products SET price = ? WHERE id = ?", (new_price, product_id))
        log_audit(
            conn,
            g.user,
            "調整商品售價",
            prod["name"],
            f"售價自 NT$ {prod['price']} 調整為 NT$ {new_price}",
        )
        conn.commit()
        flash(f"已更新「{prod['name']}」售價為 NT$ {new_price}。", "success")
    conn.close()
    return redirect(url_for("manager_dashboard"))


@app.route("/manager/orders/<int:order_id>/approve", methods=["POST"])
@roles_required("manager", "admin")
def manager_approve_order(order_id):
    conn = get_db_connection()
    order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if not order:
        conn.close()
        flash("找不到訂單。", "danger")
        return redirect(url_for("manager_dashboard"))

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        "UPDATE orders SET is_approved = 1, updated_at = ? WHERE id = ?",
        (now_str, order_id),
    )
    log_audit(
        conn,
        g.user,
        "核准大額訂單",
        order["order_no"],
        f"核准大額訂單（金額 NT$ {order['total_amount']:,}），開放店員進入製作流程",
    )
    conn.commit()
    conn.close()

    flash(f"已核准大額訂單 {order['order_no']}，店員現在可以開始製作！", "success")
    return redirect(url_for("manager_dashboard"))


@app.route("/manager/orders/<int:order_id>/force-cancel", methods=["POST"])
@roles_required("manager", "admin")
def manager_force_cancel(order_id):
    reason = request.form.get("cancel_reason", "").strip()
    if not reason:
        flash("主管強制取消訂單必須填寫取消原因！", "danger")
        return redirect(url_for("manager_dashboard"))

    conn = get_db_connection()
    order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if not order:
        conn.close()
        flash("找不到訂單。", "danger")
        return redirect(url_for("manager_dashboard"))

    if order["status"] in ("已完成", "已取消"):
        conn.close()
        flash("已完成或已取消之訂單無法再強制取消。", "warning")
        return redirect(url_for("manager_dashboard"))

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        "UPDATE orders SET status = '已取消', cancel_reason = ?, updated_at = ? WHERE id = ?",
        (f"主管強制取消：{reason}", now_str, order_id),
    )
    if order["stock_deducted"] == 1:
        restore_order_ingredients(
            conn, order_id, f"主管強制取消訂單 {order['order_no']}（{reason}）", g.user["id"]
        )

    log_audit(
        conn,
        g.user,
        "強制取消訂單",
        order["order_no"],
        f"強制取消原狀態「{order['status']}」訂單，原因：{reason}（已回補原料）",
    )
    conn.commit()
    conn.close()

    flash(f"已強制取消訂單 {order['order_no']}（原因：{reason}），原物料庫存已自動回補。", "warning")
    return redirect(url_for("manager_dashboard"))


# ---------------------------------------------------------------------------
# 五、老闆（管理員）介面（營收 Dashboard、Chart.js 圖表、員工帳號管理、Audit Log）
# ---------------------------------------------------------------------------
@app.route("/admin")
@roles_required("admin")
def admin_dashboard():
    conn = get_db_connection()
    today_prefix = date.today().isoformat()
    month_prefix = date.today().strftime("%Y-%m")

    # 1. 今日與本月營收／訂單數 KPI（排除已取消訂單）
    today_kpi = conn.execute(
        """
        SELECT COALESCE(SUM(total_amount), 0) AS revenue, COUNT(*) AS order_count
        FROM orders
        WHERE status != '已取消' AND substr(created_at, 1, 10) = ?
        """,
        (today_prefix,),
    ).fetchone()

    month_kpi = conn.execute(
        """
        SELECT COALESCE(SUM(total_amount), 0) AS revenue, COUNT(*) AS order_count
        FROM orders
        WHERE status != '已取消' AND substr(created_at, 1, 7) = ?
        """,
        (month_prefix,),
    ).fetchone()

    # 2. 熱銷商品排行（長條圖）
    top_products = [
        dict(r)
        for r in conn.execute(
            """
            SELECT oi.product_name, SUM(oi.quantity) AS total_qty, SUM(oi.subtotal) AS total_sales
            FROM order_items oi
            JOIN orders o ON oi.order_id = o.id
            WHERE o.status != '已取消'
            GROUP BY oi.product_name
            ORDER BY total_qty DESC, total_sales DESC
            LIMIT 8
            """
        ).fetchall()
    ]

    # 3. 原物料溫層佔比（圓餅圖）
    temp_rows = conn.execute(
        """
        SELECT temp_zone, COUNT(*) AS item_count,
               ROUND(SUM(stock * cost_per_unit), 0) AS inventory_value
        FROM ingredients
        GROUP BY temp_zone
        """
    ).fetchall()
    temp_map = {r["temp_zone"]: dict(r) for r in temp_rows}
    temp_chart_labels = TEMP_ZONES
    temp_chart_counts = [temp_map.get(z, {}).get("item_count", 0) for z in TEMP_ZONES]
    temp_chart_values = [temp_map.get(z, {}).get("inventory_value", 0) for z in TEMP_ZONES]

    # 4. 原物料成本／消耗排行
    material_consumption = [
        dict(r)
        for r in conn.execute(
            """
            SELECT i.name, i.unit, i.temp_zone, i.cost_per_unit,
                   ROUND(SUM(ABS(l.change_amount)), 2) AS total_consumed,
                   ROUND(SUM(ABS(l.change_amount)) * i.cost_per_unit, 0) AS est_cost
            FROM inventory_logs l
            JOIN ingredients i ON l.ingredient_id = i.id
            WHERE l.change_amount < 0
            GROUP BY i.id, i.name, i.unit, i.temp_zone, i.cost_per_unit
            ORDER BY est_cost DESC, total_consumed DESC
            LIMIT 8
            """
        ).fetchall()
    ]

    # 5. 警示摘要
    all_ingredients = get_ingredient_alerts(conn)
    low_stock_count = sum(1 for i in all_ingredients if i["is_low_stock"])
    expiring_count = sum(1 for i in all_ingredients if i["is_expiring"] or i["is_expired"])

    # 6. 所有帳號清單（員工管理）
    users = [
        dict(r)
        for r in conn.execute(
            """
            SELECT id, username, full_name, role, is_active, created_at
            FROM users
            ORDER BY
                CASE role
                    WHEN 'admin' THEN 1
                    WHEN 'manager' THEN 2
                    WHEN 'staff' THEN 3
                    ELSE 4
                END,
                id ASC
            """
        ).fetchall()
    ]

    # 7. 操作紀錄 Audit Log
    audit_logs = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM audit_logs ORDER BY id DESC LIMIT 40"
        ).fetchall()
    ]

    conn.close()

    chart_payload = {
        "top_products_labels": [p["product_name"] for p in top_products],
        "top_products_qty": [p["total_qty"] for p in top_products],
        "top_products_sales": [p["total_sales"] for p in top_products],
        "temp_labels": temp_chart_labels,
        "temp_counts": temp_chart_counts,
        "temp_values": temp_chart_values,
        "cost_labels": [m["name"] for m in material_consumption],
        "cost_values": [m["est_cost"] for m in material_consumption],
    }

    return render_template(
        "admin_dashboard.html",
        today_revenue=today_kpi["revenue"],
        today_orders=today_kpi["order_count"],
        month_revenue=month_kpi["revenue"],
        month_orders=month_kpi["order_count"],
        low_stock_count=low_stock_count,
        expiring_count=expiring_count,
        top_products=top_products,
        material_consumption=material_consumption,
        users=users,
        audit_logs=audit_logs,
        chart_payload=chart_payload,
    )


@app.route("/admin/users/create", methods=["POST"])
@roles_required("admin")
def admin_create_user():
    username = request.form.get("username", "").strip()
    full_name = request.form.get("full_name", "").strip()
    password = request.form.get("password", "")
    role = request.form.get("role", "staff").strip()

    if role not in ("staff", "manager", "admin"):
        flash("僅可由此建立店員、主管或管理員帳號。", "danger")
        return redirect(url_for("admin_dashboard"))
    if not username or not full_name or len(password) < 6:
        flash("請填寫帳號、姓名與至少 6 碼之密碼。", "danger")
        return redirect(url_for("admin_dashboard"))

    conn = get_db_connection()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        conn.execute(
            """
            INSERT INTO users (username, password_hash, full_name, role, is_active, created_at)
            VALUES (?, ?, ?, ?, 1, ?)
            """,
            (username, generate_password_hash(password), full_name, role, now_str),
        )
        log_audit(
            conn,
            g.user,
            "新增員工帳號",
            username,
            f"建立 {ROLE_LABELS[role]} 帳號：{full_name} ({username})",
        )
        conn.commit()
        flash(f"已成功建立 {ROLE_LABELS[role]} 帳號「{username}」！", "success")
    except Exception:
        conn.rollback()
        flash(f"建立失敗：帳號「{username}」已存在。", "danger")
    finally:
        conn.close()

    return redirect(url_for("admin_dashboard"))


@app.route("/admin/users/<int:user_id>/toggle", methods=["POST"])
@roles_required("admin")
def admin_toggle_user(user_id):
    if user_id == g.user["id"]:
        flash("無法停用目前登入中的老闆自身帳號。", "warning")
        return redirect(url_for("admin_dashboard"))

    conn = get_db_connection()
    target = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if not target:
        conn.close()
        flash("找不到目標帳號。", "danger")
        return redirect(url_for("admin_dashboard"))

    new_status = 0 if target["is_active"] == 1 else 1
    conn.execute("UPDATE users SET is_active = ? WHERE id = ?", (new_status, user_id))
    label = "啟用" if new_status == 1 else "停用"
    log_audit(
        conn,
        g.user,
        "變更帳號狀態",
        target["username"],
        f"將 {ROLE_LABELS[target['role']]}「{target['full_name']}」帳號狀態設為：{label}",
    )
    conn.commit()
    conn.close()

    flash(f"已將帳號「{target['username']}」設為{label}。", "info")
    return redirect(url_for("admin_dashboard"))


# ---------------------------------------------------------------------------
# 六、健康檢查與友善錯誤處理
# ---------------------------------------------------------------------------
@app.route("/api/health")
def health_check():
    return jsonify({"status": "ok", "app": "BakeryMIS"})


@app.errorhandler(404)
def page_not_found(_err):
    return (
        render_template(
            "error.html",
            code=404,
            title="找不到頁面（404 Not Found）",
            message="您輸入的網址不存在，請返回紫韻烘焙首頁重新瀏覽。",
        ),
        404,
    )


if __name__ == "__main__":
    print("==============================================")
    print("  BakeryMIS 烘焙點心店前後台資訊管理系統啟動中")
    print("  網址：http://127.0.0.1:5000")
    print("==============================================")
    app.run(host="127.0.0.1", port=5000, debug=False)
