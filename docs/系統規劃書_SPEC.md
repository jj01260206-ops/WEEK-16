# BakeryMIS 烘焙點心店前後台資訊管理系統 — 系統規劃書（SPEC）

## 一、專案背景與系統目標

**BakeryMIS（紫韻手作烘焙資訊管理系統）** 為大學「系統應用管理」期末專題作品，旨在整合烘焙門市「前台線上訂購」與「後台備料、原物料溫層控管、營運決策」四大核心流程，解決傳統手工記帳容易漏單、原料盤點不即時、即期品報廢率高與權限混亂等痛點。

### 核心目標
1. **前台電商體驗**：參考「一之軒」清新烘焙電商版型，提供商品分類瀏覽（麵包／蛋糕／點心／禮盒）、即時庫存可製量檢核、購物車與模擬結帳、訂單進度追蹤與待處理訂單自助取消。
2. **配方連動自動扣庫存**：透過「商品—配方—核心高重疊原物料」關聯設計，顧客下單或店員登記現場銷售時自動檢查並依配方扣除原物料，訂單取消時自動回補，杜絕超賣與庫存失真。
3. **溫層與效期燈號預警**：將 8 大核心原料依「常溫／冷藏／冷凍」分層管理，並即時標示**低庫存紅燈**與**7 天內即期黃燈**。
4. **嚴格四角色權限隔離（RBAC）**：後端路由全面實作角色權限裝飾器，嚴格攔截越權存取（回傳 HTTP 403 並寫入稽核紀錄）。
5. **零門檻部署**：採用 Python Flask + SQLite3（單一 `bakery.db` 檔，啟動自動建表與寫入示範資料），搭配 `run.bat` 一鍵執行。

---

## 二、視覺風格與質感紫色系規範

全站嚴格鎖定以下色票，避免高飽和螢光色，呈現沉穩、優雅、久看不累的精品烘焙視覺：

| 色彩角色 | 色碼 (HEX) | 視覺名稱 | 使用範圍 |
| --- | --- | --- | --- |
| **主色（Primary）** | `#4A2C5E` | 深紫／葡萄紫 | 頂部導覽列、主要 CTA 按鈕、頁面主標題、主要圖表色 |
| **輔色（Secondary）** | `#8A6D9E` | 煙燻紫／薰衣草灰 | 次要按鈕、分類徽章、圖表輔助色、提示圖示 |
| **背景色（Background）** | `#F7F5F9` | 極淺霧紫白 | 網頁整體底色，柔和減壓 |
| **卡片底色（Surface）** | `#FFFFFF` | 純白 | 商品卡片、數據 KPI 卡片、表格容器 |
| **卡片邊框（Border）** | `#E6E0EC` | 淡紫細邊框 | 卡片外框、表格分隔線 |
| **警示紅（Danger）** | `#D64550` | 低庫存紅燈 | 庫存 ≤ 安全庫存、過期原料、報廢與越權警告 |
| **警示黃（Warning）** | `#E5A93C` | 即期黃燈 | 距保存期限 ≤ 7 天之即期原料、待處理／待核准訂單 |
| **正常綠（Success）** | `#3B8E6C` | 正常綠燈 | 庫存充足、效期正常、已完成訂單、進貨入庫 |

---

## 三、SQLite3 資料庫設計（`bakery.db`）

系統啟動時由 `database.py` 自動建立以下 8 張關聯式資料表並寫入初始示範資料：

### 1. `users`（使用者與員工帳號）
| 欄位名稱 | 型別 | 約束 | 說明 |
| --- | --- | --- | --- |
| `id` | INTEGER | PK, AUTOINCREMENT | 使用者主鍵 |
| `username` | TEXT | UNIQUE, NOT NULL | 登入帳號 |
| `password_hash` | TEXT | NOT NULL | Werkzeug 雜湊密碼 |
| `full_name` | TEXT | NOT NULL | 顯示姓名 |
| `role` | TEXT | CHECK (`customer`/`staff`/`manager`/`admin`) | 角色身分 |
| `is_active` | INTEGER | DEFAULT 1 | 啟用狀態（1=啟用, 0=停用） |
| `created_at` | TEXT | NOT NULL | 建立時間 |

### 2. `ingredients`（高重疊核心原物料）
| 欄位名稱 | 型別 | 約束 | 說明 |
| --- | --- | --- | --- |
| `id` | INTEGER | PK, AUTOINCREMENT | 原物料主鍵 |
| `name` | TEXT | UNIQUE, NOT NULL | 名稱（預設 8 樣：低筋麵粉、高筋麵粉、無鹽奶油、雞蛋、細砂糖、鮮奶、動物性鮮奶油、可可粉） |
| `temp_zone` | TEXT | CHECK (`常溫`/`冷藏`/`冷凍`) | 儲存溫層 |
| `stock` | REAL | DEFAULT 0 | 現有庫存量 |
| `unit` | TEXT | NOT NULL | 計量單位（g / ml / 顆） |
| `safety_stock` | REAL | DEFAULT 0 | 安全庫存警戒水位 |
| `expiry_date` | TEXT | NOT NULL | 保存期限（YYYY-MM-DD） |
| `cost_per_unit` | REAL | DEFAULT 0 | 每單位成本（用於老闆消耗成本排行） |
| `updated_at` | TEXT | NOT NULL | 最後異動時間 |

### 3. `products`（烘焙商品）
| 欄位名稱 | 型別 | 約束 | 說明 |
| --- | --- | --- | --- |
| `id` | INTEGER | PK, AUTOINCREMENT | 商品主鍵 |
| `name` | TEXT | UNIQUE, NOT NULL | 商品名稱（涵蓋指定 6 款＋吐司／禮盒共 8 款） |
| `category` | TEXT | CHECK (`麵包`/`蛋糕`/`點心`/`禮盒`) | 商品分類 |
| `price` | INTEGER | NOT NULL | 售價（NT$） |
| `temp_zone` | TEXT | CHECK (`常溫`/`冷藏`/`冷凍`) | 商品保存溫層 |
| `description` | TEXT | DEFAULT '' | 商品風味介紹 |
| `image_url` | TEXT | DEFAULT '' | 本地 SVG 商品圖路徑 |
| `is_featured` | INTEGER | DEFAULT 0 | 是否顯示於主廚人氣推薦 |
| `is_active` | INTEGER | DEFAULT 1 | 上下架狀態（1=上架, 0=下架） |
| `created_at` | TEXT | NOT NULL | 建立時間 |

### 4. `recipes`（商品與原物料配方對照）
| 欄位名稱 | 型別 | 約束 | 說明 |
| --- | --- | --- | --- |
| `id` | INTEGER | PK, AUTOINCREMENT | 配方明細主鍵 |
| `product_id` | INTEGER | FK -> `products.id` | 關聯商品 |
| `ingredient_id` | INTEGER | FK -> `ingredients.id` | 關聯原物料 |
| `quantity_needed` | REAL | NOT NULL | 製作 1 份商品所需原料量 |

### 5. `orders`（訂單主表）與 6. `order_items`（訂單明細）
- `orders`：`id`, `order_no`（唯一單號 `BMYYYYMMDDXXX`）, `user_id`, `customer_name`, `phone`, `pickup_type`, `note`, `total_amount`, `status`（`待處理` / `製作中` / `待取貨` / `已完成` / `已取消`）, `stock_deducted`, `needs_approval`（單筆 ≥ NT$ 1,500 標記為 1）, `is_approved`, `cancel_reason`, `created_at`, `updated_at`。
- `order_items`：`id`, `order_id`（FK）, `product_id`（FK）, `product_name`, `unit_price`, `quantity`, `subtotal`。

### 7. `inventory_logs`（原物料異動紀錄）
- `id`, `ingredient_id`（FK）, `change_amount`（正數為入庫／回補，負數為扣料／領料／報廢）, `log_type`（`進貨` / `訂單扣料` / `現場銷售扣料` / `現場領料` / `報廢損耗` / `取消訂單回補`）, `reason`, `operator_id`（FK）, `created_at`。

### 8. `audit_logs`（系統關鍵操作紀錄）
- `id`, `user_id`, `username`, `role`, `action`（如登入、建立訂單、更新訂單狀態、核准大額訂單、強制取消、進貨、報廢、員工帳號異動、越權存取攔截）, `target`, `detail`, `created_at`。

---

## 四、4 種角色權限矩陣（RBAC）

> 預設測試帳號：`user / user123`（顧客）、`staff / staff123`（店員）、`manager / manager123`（主管）、`admin / admin123`（老闆）

| 功能模組 / 路由 | 顧客 (`customer`) | 店員 (`staff`) | 主管 (`manager`) | 老闆 (`admin`) |
| --- | :---: | :---: | :---: | :---: |
| 前台商城瀏覽、分類篩選、購物車、模擬結帳 | ✅ | ✅ | ✅ | ✅ |
| 查詢個人訂單、取消「待處理」訂單 | ✅ | ✅ | ✅ | ✅ |
| 店員作業台（`/staff`）：訂單流轉（待處理→製作中→待取貨→已完成） | ❌ (403) | ✅ | ✅ | ✅ |
| 今日總備料表自動加總、登記現場銷售／領料扣庫存 | ❌ (403) | ✅ | ✅ | ✅ |
| 主管中心（`/manager`）：紅燈低庫存／黃燈即期警示、溫層管理 | ❌ (403) | ❌ (403) | ✅ | ✅ |
| 原物料 CRUD、進貨補庫存、報廢損耗（必填原因） | ❌ (403) | ❌ (403) | ✅ | ✅ |
| 商品上下架與售價調整、大額訂單核准、強制取消訂單 | ❌ (403) | ❌ (403) | ✅ | ✅ |
| 老闆決策中心（`/admin`）：今日／本月營收 KPI、Chart.js 圖表 | ❌ (403) | ❌ (403) | ❌ (403) | ✅ |
| 員工帳號新增與啟用／停用、關鍵 Audit Log 稽核 | ❌ (403) | ❌ (403) | ❌ (403) | ✅ |

---

## 五、關鍵防呆與商業邏輯說明

1. **配方自動扣料與防超賣**：下單結帳前系統自動彙總購物車所有商品的配方需求，只要任一原物料低於需求量即攔截交易並明確指出缺料品項與差額。
2. **訂單狀態鎖定**：顧客僅可在訂單狀態為「待處理」時取消，進入「製作中」後按鈕自動鎖定且後端同步驗證；取消時原物料自動依配方回補。
3. **大額訂單雙重把關**：單筆金額達 NT$ 1,500 以上自動標記待主管核准，未核准前店員端「轉為製作中」按鈕鎖定，避免大額惡意下單造成原料浪費。
4. **越權存取記錄**：若低權限帳號直接輸入高權限網址（如顧客輸入 `/admin`），後端直接回傳 HTTP `403 Forbidden` 並寫入 `audit_logs` 供老闆稽核。
