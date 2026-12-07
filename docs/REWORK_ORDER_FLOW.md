# 重做訂單（Rework）流程文檔

> **功能**：對已完成生產的 base card 訂單重新生產（整單或部分項目），用於售後補產
> **入口**：`POST /api/platform/orders/{order_id}/reorder`（JWT，editor 及以上）
> **前端集成文檔**：[PLATFORM_REORDER_API.md](PLATFORM_REORDER_API.md)（API 契約、錯誤碼、交互建議）
> **核心代碼**：[app/api/orders.py](../app/api/orders.py)、[app/services/order.py](../app/services/order.py)、[app/tasks/orders.py](../app/tasks/orders.py)、[app/tasks/notifications.py](../app/tasks/notifications.py)

---

## 1. 業務規則總覽

| 規則 | 內容 |
|---|---|
| 訂單類型 | `OrderType.REWORK`，DB/接口值 **`"rework"`**（2026-12-04 由 `reorder` 更名，未上線前完成，無生產數據遷移負擔） |
| 新單號 | **`RE-{重做次數}-{根單source_order_id}`**（前綴 2026-12-04 由 `OG-` 更名為 `RE-`），如 `RE-1-UAT202612011126220001` |
| 重做次數 | 同 store 同根單所有歷史重做單（**任意狀態、含軟刪除**）最大值 + 1 —— 已取消的重做單序號**永不回收** |
| 可重做原單 | 僅 `type = base_card` 且 `status ∈ {produced, shipped, returning, returncompleted}` |
| 不可重做 | `parallel_card`（自有版本鏈）、`rework`（**重做單不能再重做**）→ 400 |
| 整單/部分 | `items` 省略或空 = 整單（原數量）；部分重做按 `sourceItemId`（優先）或 0 基 `itemIndex` 選項，`quantity ∈ [1, 原項數量]` |
| 收貨地址 | 默認複製原單 DELIVERY/BILLING 地址行；可選 `shipTo` 覆蓋（`address1/town/postcode/isoCountry` 必填，僅替換 delivery） |
| 設計文件 | **複用原單已上傳 QPMN 文件庫的 `order.files` 條目**，不重新下載（原 `components[].path` 是 24h 過期的 OSS 預簽名 URL） |
| 通知 | **所有狀態變更均不通知 VFS / OMS**（任務層單點攔截，WebhookLog 標 `skipped` 留審計）；內部 email 通知照常，且額外派發 **`return_rework` 通知類型**郵件（見 §3.1） |
| 原單影響 | 無——原單數據、狀態、QPMN 訂單完全不變；重做是獨立新單 |
| 冪等性 | **無**——連續兩次調用會產生 `RE-1-...`、`RE-2-...` 兩張單（前端需防重複提交） |

---

## 2. 完整流程

```text
POST /api/platform/orders/{order_id}/reorder（JWT editor+，EDITOR 限本店）
    │
    ▼
前置校驗（端點層）
    ├ 404 get_order_by_id（store 隔離，is_active 過濾）
    ├ 400 parent.type == PARALLEL_CARD（平行卡走自身版本鏈）
    ├ 400 parent.type == REWORK（重做不可再重做，錯誤信息回指根單號）
    └ 409 parent.status ∉ REORDERABLE_PARENT_STATUSES
    │
    ▼
order_service.create_reorder_order()
    ① 類型守衛（service 層防禦，再拒一次非 base_card）
    ② SELECT ... FOR UPDATE 鎖根單行 → 序列化同根併發重做（鎖保持到 create_order 的 commit）
    ③ 次數 = LIKE 'RE-%'（同 store、含軟刪/任意狀態）→ 正則 ^RE-(\d+)-{root}$ 取 max + 1
    ④ items 子集構建（selector 精確匹配、去重、數量校驗；保持父項順序）
    ⑤ order_data 深拷貝：sourceOrderId=新單號、postbackAddress=None、
       items 子集、shipments（shipTo 覆蓋時同步 shipTo）、rework 元數據
    ⑥ 設計文件複用：resolve_design_files(parent.files, 父項, sku_id, 父下標)
                    → new_files[design_file_key(新項, sku_id, 新下標)]
                    （讀寫兩側對稱，無 sourceItemId 的 index 鍵正確重映射）
    ⑦ 地址行：shipTo 覆蓋 → 構建 DELIVERY 行 + 複製父 BILLING；否則複製父兩行
    ⑧ check_duplicate(新單號) → 殘餘競態 409
    ⑨ create_order(..., order_type=REWORK, files=預置, address_rows=預置)
       —— 訂單行 + files + 地址行單次原子 commit；寫 order_rework_created 日誌
    │
    ▼
publish_order（Celery，order_publishing 隊列）
    └ REWORK 分支：跳過整個下載/拆頁/轉檔/上傳塊
       （files 為空 → FAILED "Rework order has no reusable design files"；
        否則記 rework_files_reused 日誌，直接鏈 validate_order）
    │
    ▼
validate_order（order_validating 隊列）
    ├ REWORK 分支：跳過 OMS API-001 地址抓取，直接讀預置地址行
    │  （OMS 不認識 RE- 單號；無 delivery → FAILED）
    ├ dataready 的 OMS/VFS WebhookLog 派發保留（審計）→ 任務層 SKIPPED
    └ 冷靜期：PARALLEL_CARD 與 REWORK 均跳過（內部運維單無外部方持單）
    │
    ▼
push_order（order_pushing 隊列）
    └ 不變：externalOrderNumber = RE-{n}-{root}（version=1 無 -vN 後綴，
      序號嚴格遞增天然唯一）；地址取預置行；creation_payload 照常記錄
    │
    ▼
QPMN webhook 狀態回推（printready → printed → produced → shipped）
    └ 照常驅動狀態機；每次派發 notify_oms/notify_vfs 均被任務層攔截為 SKIPPED
```

---

## 3. 通知攔截機制（設計不變量）

全代碼庫對 VFS/OMS 的外發 HTTP 調用**僅存在兩個入口**（已 grep 驗證）：

- `notify_oms` → `oms_service.update_order_status`（[tasks/notifications.py](../app/tasks/notifications.py)）
- `notify_vfs` → `vfs_service.send_status_postback`（同文件）

兩個任務在載入 order 後、調用傳輸層前檢查 `order.type == OrderType.REWORK`：命中則把 outbound WebhookLog 標 `SKIPPED`（details: `"Rework orders never notify OMS/VFS"`）並返回。

**單點攔截覆蓋全部 14 個派發點**：validate 的 dataready 自推、QPMN webhook 回流（received/audited/produced/printed/shipped）、組件 printed、PRODUCED 聚合、取消、退貨、取消補投、任務自重試。`SKIPPED` 標記同時天然阻斷取消補投邏輯的 resurrect。

設計要點：
- **不在派發端攔截**——調用方照常建 WebhookLog 審計行，與 cancel-flag 先例一致（可追溯、可人工補投）
- **不依賴「無 postbackAddress」跳過 VFS**——那會走 failed+告警路徑而非乾淨 skip（重做單的 `order_data.postbackAddress` 顯式置 None 只是數據潔癖，非攔截手段）

### 3.1 `return_rework` 郵件通知類型

重做單的每個狀態變更除級別郵件外，還會派發一封 **`return_rework` 類型郵件**（與退貨申請/退貨完成共用一個訂閱頻道）：收件人來自該 client `notification_config.return_rework` 的獨立清單，主題帶 `[REWORK]` 標籤（如 `[REWORK] [ERROR] Order RE-1-X Failed`）。未配置該鍵的店不發（`notification_email_logs` 行標 `skipped`），級別郵件照常。詳見 [ORDER_STATUS_NOTIFICATION_SYSTEM.md](ORDER_STATUS_NOTIFICATION_SYSTEM.md) 的 return_rework 一節。

---

## 4. 存儲結構

### 4.1 orders 表

| 字段 | 重做單的值 |
|---|---|
| `type` | `rework`（枚舉 `('base_card','parallel_card','rework')`，遷移 d8e9f0a1b2c3） |
| `source_order_id` | `RE-{n}-{根單號}`；`version` 恆 1（新 id 無前驅） |
| `source_account` / `destination` | 沿用原單（destination 深拷貝） |
| `order_data.sourceOrderId` | `RE-{n}-{根單號}` |
| `order_data.postbackAddress` | `null` |
| `order_data.rework` | 見 4.2 |
| `order_data.items` | 原單 items 子集（深拷貝，quantity 替換；sku/sourceItemId/components 等原樣保留） |
| `order_data.shipments` | 原單深拷貝；shipTo 覆蓋時 `shipments[0].shipTo` 同步更新 |
| `files` | 建單時預置：原單 QPMN 文件庫條目按新 items 子集重映射鍵後複製 |
| `cooling_off_seconds` | 恆 null（重做跳過冷靜期） |

### 4.2 `order_data.rework` 元數據

```json
{
  "root": "UAT202612011126220001",
  "sequence": 1,
  "parent_order_id": "<被重做訂單內部UUID>",
  "parent_source_order_id": "UAT202612011126220001",
  "parent_store_order_id": "4935768626",
  "full": true,
  "created_by": "ops.username"
}
```

**讀取兼容**：`_parallel_parent_refs`（[api/orders.py](../app/api/orders.py)）與端點錯誤提示讀取時先取 `"rework"` 鍵、回退 `"reorder"` 鍵——兼容更名前創建的少量測試行。

### 4.3 addresses 表

建單時經 `create_order(address_rows=...)` 預置，keyed 新 `order_id`（內部 UUID）：
- 默認：複製原單 DELIVERY + BILLING 兩行（全部字段）
- shipTo 覆蓋：DELIVERY 行由請求構建（`country=isoCountry`、`city=town`、`first_name=name`、`company=companyName`）；BILLING 仍複製原單

validate_order 的 REWORK 分支直接讀這些行，不調 OMS。

---

## 5. 次數計算與併發（關鍵算法）

```python
# ② 併發序列化：鎖根單行（含其所有版本行），保持到 create_order commit
lock_query = select(Order).where(Order.source_order_id == root).with_for_update()

# ③ 次數：同 store 所有 RE-% 行 → 精確正則取 max + 1
chain_rows = session.exec(
    select(Order.source_order_id).where(
        Order.source_order_id.like("RE-%"), <store 過濾>
    )  # 不過濾 status / is_active —— 已取消、軟刪除的重做單序號永不回收
).all()
seq_pattern = re.compile(rf"^RE-(\d+)-{re.escape(root)}$")
sequence = max(match int(match.group(1)) ...) + 1
```

- 跨店同根碰撞：兩店存在相同 source_order_id 且同時重做時，QPMN `externalOrderNumber` 全局唯一會拒絕後者（訂單 FAILED 可見），接受此極端邊界
- `check_duplicate`（排除 CANCELLED/ERRORED/軟刪）作為殘餘競態的最後防線 → `ReorderConflictError`（409）

---

## 6. 遷移與部署

| 項 | 內容 |
|---|---|
| alembic 遷移 | [2026_12_04_1000-d8e9f0a1b2c3_add_rework_to_ordertype.py](../alembic/versions/2026_12_04_1000-d8e9f0a1b2c3_add_rework_to_ordertype.py)：`ALTER TABLE orders MODIFY COLUMN type ENUM('base_card','parallel_card','rework') NOT NULL DEFAULT 'base_card'`（down_revision = b1c2d3e4f5a9） |
| 遷移歷史說明 | revision 原為 `c3d4e5f6a7b8`，與 2026_07_10_1000 的 sku 遷移**撞號**導致 "Cycle is detected"，已重發為 `d8e9f0a1b2c3` |
| 對齊腳本 | [app/tmp/fix_reorder_ordertype.py](../app/tmp/fix_reorder_ordertype.py)：冪等。ENUM 三態兼容（未遷移 / 已含 `reorder` 舊值——先拓寬→`UPDATE type='rework'`→收窄 / 已是 `rework`）；alembic_version 修正（`b1c2d3e4f5a9` 或被舊腳本 stamp 成 `c3d4e5f6a7b8` 且已含 `partner_order_id` 列時 → stamp `d8e9f0a1b2c3`） |
| 後續遷移 | `2026_12_07_1000-f0a1b2c3d4e5_add_category_to_notification_email_logs.py`（down_revision = d8e9f0a1b2c3）：`notification_email_logs` 加可空 `category` 列，支撐 `return_rework` 通知類型（§3.1） |
| 部署順序 | ①跑對齊腳本（或 `alembic upgrade head`）②**同時重啟 uvicorn 與 Celery worker**（publish/validate/notify 都在 worker 進程，`--reload` 不會重啟 worker；舊進程的枚舉不認識 `rework` 會直接報錯）③回歸 `python -m pytest tests/test_reorder.py -v` |

---

## 7. 場景對照表

以根單 `X`（produced，2 個訂單項各 5/3 件）為例：

| # | 操作 | 結果 |
|---|---|---|
| 1 | 整單重做 `{}` | 新單 `RE-1-X`，type=rework，items 5/3，地址複製，files 複用 |
| 2 | 對 X 再次發起（部分，`itemIndex:0, quantity:2`） | 新單 `RE-2-X`，items 僅 1 項 2 件 |
| 3 | 對 `RE-1-X` 發起重做 | **400** "is itself a rework and cannot be reworked; place a new rework on the original base order ('X')" |
| 4 | X 為 processing 時發起 | **409**（僅 produced/shipped/returning/returncompleted） |
| 5 | X 為 parallel_card | **400** |
| 6 | quantity 超原項（6 > 5） | **400** "must be between 1 and the parent item's quantity (5)" |
| 7 | selector 用 sourceItemId 且同傳 itemIndex | **422**（pydantic 二選一校驗） |
| 8 | 已取消的 `RE-1-X` 後再重做 | `RE-2-X`（序號不回收） |
| 9 | 重做單全生命週期的 webhook_logs | OUTBOUND 全部 `skipped`，details "Rework orders never notify OMS/VFS" |
| 10 | 重做單推送失敗（failed） | 可走現有 republish；未被 QPMN 接單可走軟刪除 |
| 11 | 原單 X 之後被取消 | 重做單**不受影響**照常生產（無級聯取消——重做單創建時即要求原單已生產完成） |

---

## 8. 設計不變量

1. **`RE-` 前綴零衝突**：不匹配平行卡正則 `^(.+)[-_](\d+)_S(.+)$`（需 `_S` 徵綴）；計數用精確正則，真實 VFS 單號恰以 `RE-` 開頭也不干擾（最多保守跳號，永不碰撞）
2. **根提取不依賴正則**：僅 base_card 可作原單，root = `parent.source_order_id` 原樣（OMS 單號可能天然形如 `RE-2-FOO`，永不對 base id 套正則）
3. **文件複用讀寫對稱**：讀父側用 `resolve_design_files`（父單 push 實際消費的同一列表）、寫子側用 `design_file_key`（子單 push 實際查找的鍵），與既有 writer/reader helper 共用，多組件項天然正確
4. **原子創建**：訂單行 + files + 地址行一次 commit（create_order 擴展的 `files`/`address_rows` 可選參數，默認 None 時 VFS 路徑行為完全不變）
5. **size_of_deck 無需處理**：legacy SKU 的數量折疊在 push 時從 `item.quantity` 現算（attribute_values 每次深拷貝自 SKU 行），部分重做只需改 quantity
6. **通知攔截在任務層單點**：任何新增的 VFS/OMS 派發點天然被覆蓋，無需各自檢查

---

## 9. 代碼位置速查

| 內容 | 位置 |
|---|---|
| 端點 `POST /orders/{order_id}/reorder` | [api/orders.py](../app/api/orders.py) `platform_reorder_order()`（jwt_router，require_editor_or_above） |
| `OrderType.REWORK` 枚舉 | [models/order.py](../app/models/order.py) |
| `REORDERABLE_PARENT_STATUSES` / `ReorderValidationError` / `ReorderConflictError` | [services/order.py](../app/services/order.py) |
| `create_order(files=, address_rows=)` 擴展 | 同上 |
| `create_reorder_order()`（核心算法） | 同上 |
| publish REWORK 跳過下載分支 | [tasks/orders.py](../app/tasks/orders.py) `publish_order()` |
| validate 讀預置地址 / 跳過冷靜期 | 同上 `validate_order()` |
| notify_oms / notify_vfs SKIPPED 守衛 | [tasks/notifications.py](../app/tasks/notifications.py) |
| `_parallel_parent_refs` rework 分支（列表/詳情 parent 字段） | [api/orders.py](../app/api/orders.py) |
| 請求/響應 schema（ReorderItemSelector / ReorderShipTo / PlatformOrderReorder*） | [schemas/order.py](../app/schemas/order.py) |
| 遷移 d8e9f0a1b2c3 | [alembic/versions/](../alembic/versions/) |
| ENUM 對齊腳本 | [app/tmp/fix_reorder_ordertype.py](../app/tmp/fix_reorder_ordertype.py) |
| 測試（根/次數/文件/地址/校驗/通知守衛/端點） | [tests/test_reorder.py](../tests/test_reorder.py) |
