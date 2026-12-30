# VFS 提交 sourceOrderId 處理規則

> **適用範圍**：VFS（SiteFlow）經 `POST /api/order` / `POST /api/order/validate` / `PUT /api/order/{source_account}/{source_order_id}/cancel` 等端點提交的 `orderData.sourceOrderId`
> **核心代碼**：[`app/api/orders.py`](../app/api/orders.py)、[`app/services/order.py`](../app/services/order.py)、[`app/services/client.py`](../app/services/client.py)
> **相關文檔**：[SITEFLOW_ORDER_SUBMISSION_DIFF.md](SITEFLOW_ORDER_SUBMISSION_DIFF.md)、[SITEFLOW_ORDER_CANCEL_FLOW.md](SITEFLOW_ORDER_CANCEL_FLOW.md)、[TI-93_CODE_CHANGE_SUMMARY.md](TI-93_CODE_CHANGE_SUMMARY.md)

---

## 1. sourceOrderId 的形態與識別

VFS 提交的 `sourceOrderId` 共有四種形態：

| 形態 | 格式 | 範例 | 判定規則 |
|------|------|------|----------|
| **Base card（帶 shipment 尾碼）** | `<OMS 單號>_S<shipment>` | `UAT202612011126220001_S1000008` | 匹配 `^(.+)_S(\d+)$` 且**不**匹配 parallel-card 格式，且無 packType 識別碼 |
| **Parallel card（舊規則）** | `<base>[-_]<version>_S<shipment>` | `CN-TEST20260811-1_S1055552`、`IVAN-TEST-0004_1_S10098923` | `parse_parallel_card_id()`（[`app/services/order.py`](../app/services/order.py)）匹配 `^(.+)[-_](\d+)_S(.+)$` |
| **Parallel card（新規則，2026-12 起）** | `<base>_S<shipment>`（與 base card 同形態，**中間不帶 `-{version}`**） | `CN-TEST20260811_S1055552` | id 無版本段 + `items[].components[].attributes.packType` 等於 `PARALLEL_CARD_PACK_TYPE`（默認 `P99`，環境變量）→ 存儲時構造 `{base}-{version}_S{shipment}`（version = 母單平行卡序號） |
| **無尾碼** | 任意字串（無 `_S<數字>` 結尾） | `UAT202612011126220001` | 兩個正則都不匹配，直通不變 |

識別要點（[`app/api/orders.py`](../app/api/orders.py)）：

- **判定順序**：`_strip_vfs_shipment_suffix()` 先檢查 parallel-card 舊格式，**再**檢查 `_S` 尾碼 — parallel card 的 `_S` 尾碼是「承重」結構（version + shipping 段不可剝離），必須整體保留
- **無歧義保證**：OMS 單號本身保證不含 `-<數字>` / `_<數字>` 結尾，因此 `_S<數字>` 尾碼不會與主單號的合法字元衝突
- **Parallel-card 版本段**必須是純數字（`base-v1_S123` 不匹配 — `v1` 非數字）、shipping 段必須非空（`base-1_S` 不匹配）；版本分隔符 `-` 與 `_` 均接受（兩種在真實數據中都出現過）
- **新舊規則共存**：帶版本段的舊格式提交仍走原邏輯（含版本鏈校驗）；新規則僅對「無版本段 + packType 識別碼」的提交生效。新規則構造的存儲 id 與舊格式**完全同形**，因此平行卡的所有下游規則（parent 查找、級聯取消、退款警示、OMS orderNo 尾碼）對兩種來源行為一致
- **新規則的 version 序號**：母單平行卡的最大既有版本 + 1（含已取消/軟刪除的卡，序號單調不復用）；重試同一提交（同 base + 同 shipment）按 duplicate 400 拒絕，不會產生新序號

---

## 2. 提交入口處理流水線（`POST /api/order`）

```text
VFS 提交 orderData.sourceOrderId
    │
    ▼
① Release marker 路由（可選，stage 測試用）
    │  sourceOrderId 含配置標記 → 整單路由到模擬生產 client
    ▼
② 新規則平行卡判定（packType；id 無版本段時）
    │  packType == PARALLEL_CARD_PACK_TYPE（P99）
    │  → 剝 _S 得 base + shipment，查母卡（必須存在）、
    │    冪等校驗（同 base+shipment 活躍卡 → 400 duplicate）、
    │    分配 version 序號 → 存儲 id = {base}-{N}_S{shipment}
    ▼
③ 尾碼剝離（正規化；非平行卡）
    │  parallel card（舊格式）→ 保留完整 id
    │  base card     → 剝掉 _S<shipment>，取主單號
    ▼
④ 重複檢測（以正規化後的 id 為鍵）
    │  命中活躍訂單 → 400 拒絕（code 208）
    ▼
⑤ Parallel card 偵測（舊格式：以「提交的完整 id」解析）
    │  base 部分命中同店活躍訂單 → type=PARALLEL_CARD，跳過 items/shipments 驗證
    │  version ≥ 2 → 版本鏈校驗（前一版本必須存在且已取消；新規則跳過 — 序號非重做語義）
    ▼
⑥ 建單（create_order）
    │  source_order_id = 正規化後的主單號（base）/ 完整 id（舊格式 parallel）
    │                     / 構造 id {base}-{N}_S{ship}（新規則 parallel）
    │  order_data.sourceOrderId = 原始提交 id（未動）
    │  version = 前任最大版本 + 1
    ▼
⑦ 響應（SiteFlow 相容格式）
```

### 2.1 Release marker 路由（[`app/services/client.py:134`](../app/services/client.py)）

- **僅 stage 測試用**：當 `sourceOrderId` 字串中包含配置的 `QPMN_RELEASE_ORDER_MARKER` 且四個環境變量齊全時，訂單改掛到模擬生產 client（`QPMN_RELEASE_STORE_ID`），後續上傳、推送、取消、退貨全部走 release 平台 URL
- 標記命中但配置不全 → 回退到原 client 的 store 並記 WARNING
- 標記命中、配置齊全、但目標 client 缺失/停用/無 store_key → **400 拒絕**（不靜默回退）
- 未配置此功能（預設）→ 完全不生效

### 2.2 尾碼剝離（正規化）— `_strip_vfs_shipment_suffix()`

[`app/api/orders.py:95-109`](../app/api/orders.py)：

| 輸入 | 輸出 | 說明 |
|------|------|------|
| `UAT202612011126220001_S1000008` | `UAT202612011126220001` | base card 剝尾碼 |
| `CN-TEST20260811-1_S1055552` | `CN-TEST20260811-1_S1055552` | parallel card 原樣保留 |
| `UAT202612011126220001` | `UAT202612011126220001` | 無尾碼直通 |

**設計意圖**：設計變更（design change）時 VFS 會以**同一 OMS 單號 + 新 shipment 尾碼**重提訂單；剝尾碼後新舊提交落在同一個 `source_order_id` 上，重複檢測才能正確攔截，同時保證「舊單未取消時拒絕新設計」的雙重生產保護。

### 2.3 重複檢測（`check_duplicate()`，[`app/services/order.py:444-471`](../app/services/order.py)）

以正規化後的 id 為鍵（可選按 `store_id` 限定範圍），**排除**三類行：

- `status ∈ {CANCELLED, ERRORED}` — 這兩個狀態把 `source_order_id` 釋放給重複使用（例如設計變更流程「先取消後馬上重建同 id 訂單」）
- `is_active = false` — 平台 API 軟刪除的訂單同樣釋放 id
- 其他 store 的訂單（多租戶隔離）

命中活躍行 → 提交被拒（400，驗證信息 `Source Order ID already exists`）。**因此「重提同號訂單」只有在前任已進入 CANCELLED/ERRORED 或被軟刪除時才會被接受。**

### 2.4 Parallel card 偵測與版本鏈（[`app/api/orders.py`](../app/api/orders.py)）

**舊格式**（提交 id 帶版本段）：

- 用**提交的完整 id** 經 `parse_parallel_card_id()` 解析出 `(base, version, shipping_no)`
- `find_parallel_card_parent()`（[`app/services/order.py`](../app/services/order.py)）以 base 部分（可選 store 限定）查找 base card 訂單（**軟刪除行不可見；設計變更多版本家族中活躍行優先（新→舊），全家族已取消時回退最新取消行** — 狀態檢查/地址/barcode 繼承均指向**當前**母卡）：
  - **命中** → 該訂單 `type=PARALLEL_CARD`，items/shipments 驗證整體跳過（payload 仍需攜帶至少一個 item）
  - **未命中**（格式像 parallel card 但 base card 不存在）→ **400 拒絕**（防止產生永遠無法解析 parent 的孤兒訂單 — barcode / 地址繼承都依賴 parent）
- **版本鏈規則**（`version ≥ 2` 時）：前一版本（`{base}-{N-1}_S{shipping}` 或 `{base}_{N-1}_S{shipping}` 兩種分隔符都查）必須**存在**且**已 CANCELLED**：
  - 前一版本不存在 → 400（「永不會被取消的缺失前版本」）
  - 前一版本仍活躍 → 400（要求先取消，防止雙重生產）

**新格式**（2026-12 規則；id 無版本段 + packType 識別碼，`resolve_packtype_parallel_card()` [`app/services/order.py`](../app/services/order.py)）：

- 提交 id 必須帶 `_S<shipment>` 尾碼（否則 400 — 無法構造可解析的存儲 id）
- 剝尾碼得 base，查找同 store 活躍 base card 訂單（活躍版本優先）→ 不存在則 400
- **冪等**：該 base 下同 shipment 的**活躍**平行卡已存在（CANCELLED/ERRORED 除外 — 與舊規則「終態釋放 id」語義一致）→ 400 duplicate（code 208），重試不會產生新序號
- **version 序號** = 該母單平行卡最大既有版本 + 1（計數含已取消/軟刪除 — 序號單調，構造 id 恆新；舊格式卡的版本同樣計入）
- 存儲 id = `{base}-{version}_S{shipment}`，**跳過版本鏈校驗**（序號是平行卡計數而非「重做前一版」，前一版活躍是合法共存）
- `parallel_card_detected` log 與所有下游（parent/級聯/退款警示/OMS orderNo 尾碼）以**存儲 id** 解析 — 與舊格式行為完全一致
- **description 後綴剝離**（兩種規則的平行卡均適用）：VFS 在 `items[].description` 尾部附加平行卡標記（`"<pack ref>-P99"`，與 packType 同碼）— 入庫時移除尾部 `-{PARALLEL_CARD_PACK_TYPE}`，存儲的 description 保持純產品 ref，貼紙標籤、退貨郵件與 QPMN payload 均顯示乾淨單號。僅剝**尾部**後綴（ref 中間的 `-P99-` 是名稱一部分，不動）；基卡訂單的 description 原樣保留

### 2.5 建單（`create_order()`，[`app/services/order.py:500-580`](../app/services/order.py)）

- `source_order_id`：正規化後的主單號（base card）／完整 id（parallel card）
- `order_data`：整體原樣存儲，**`order_data.sourceOrderId` 保持 VFS 原始提交值（含尾碼）** — 這是後續取消端點一致性校驗的依據（見 §5.2）
- `version` 種子規則（`version=None` 時自動推導）：取同 `source_order_id`、同 store、**任意狀態**的前任中最大版本 + 1；首次提交為 1。設計變更重提（前任已取消）自動落在 N+1

---

## 3. 存儲結果對照

| 字段 | 存儲值 | 位置 |
|------|--------|------|
| `Order.source_order_id` | 正規化主單號（base）／完整 id（parallel） | 業務鍵：重複檢測、OMS 地址抓取、取消查找 |
| `Order.order_data["sourceOrderId"]` | **VFS 原始提交 id**（含 `_S` 尾碼） | 取消端點一致性校驗 |
| `Order.version` | 首提 1；重提（前任取消/出錯）自動 N+1；parallel card 的版本另嵌在 id 本身 | 決定 QPMN 單號尾碼 |
| `Order.type` | `BASE_CARD` / `PARALLEL_CARD` | 分支整個下游行為 |
| QPMN `externalOrderNumber`（open API）/ `thirdOrderNumber`（legacy API） | `qpmn_external_order_number()`（[`app/services/order.py:1635`](../app/services/order.py)）：`version > 1` 時為 `{source_order_id}-v{N}`，否則為 `source_order_id` | QPMN 跨**所有**訂單（含已取消）強制唯一 |

**例外路徑 — 內容更新重建**（`PUT /api/order/{order_id}`，[`app/api/orders.py:1296-1354`](../app/api/orders.py)）：原訂單取消後以新內容重建，`source_order_id` 與 `version`（+1）沿用原單；但重建單的 `order_data["sourceOrderId"]` 被顯式設定為**存儲後的主單號**（`old_source_order_id`，無尾碼），不是原始 VFS 提交 id。

### 3.1 VFS 店鋪前綴與 OMS 單號（`oms_order_no()`，[`app/services/order.py`](../app/services/order.py)）

VFS 提交的 sourceOrderId 帶有**店鋪前綴**：`{前綴}-{OMS 單號}`（如 `CN-db98038c-UAT202612011140210001`）。入庫（`Order.source_order_id`）連前綴一起存儲——提交側所有鍵（重複檢測、平行卡 parent 查找）用完整 id；但 **OMS 只認自己的裸單號**（不含連字號），因此 OG → OMS 的所有出站呼叫（API-001 地址抓取、API-002 狀態推送）經 `oms_order_no()` 換算：

| 輸入（存儲 id） | OMS orderNo | 說明 |
|------|------|------|
| `CN-db98038c-UAT202612011140210001` | `UAT202612011140210001` | 剝到**最後一個連字號**之後（前綴可含多段） |
| `CN-db98038c-UAT202612011140210001-1_S1305593` | `UAT202612011140210001` | 平行卡先取 base，再剝前綴 |
| `UAT202612011126220001` | `UAT202612011126220001` | 無連字號直通 |
| `TEST-STAGE-AL-261103-091955` | `091955` | 規則一律適用（多段 id 取最後一段） |

**入站方向**：OMS 回呼 OG（`POST /api/oms/order/{source_order_id}/cancel`、`/return`）只帶**裸單號**——`_find_active_orders_by_source_order_id()`（[`app/api/oms.py`](../app/api/oms.py)）先精確匹配，未命中則回退為後綴匹配（`-{裸單號}` 結尾），跨前綴找到存儲訂單；pending cancel 的消費同樣雙形式匹配。

---

## 4. 驗證端點（`POST /api/order/validate`）

與提交端點共用同一套規則以**預測提交結果**（[`app/api/orders.py`](../app/api/orders.py)）：

- 重複檢測用 `_strip_vfs_shipment_suffix()` 剝尾碼後的主單號（與 `submit_order` 完全同一條規則）；packType 平行卡以**構造後的存儲 id** 為鍵
- release marker 路由同樣生效（驗證也對 release 平台的 SKU / 重複命名空間進行）
- parallel card 偵測同樣生效（兩種規則：舊格式命中 base card、或新規則 packType P99 判定成功 → 跳過 items/shipments 驗證；packType 判定失敗時報對應的 sourceOrderId 錯誤（無 `_S` 尾 / 母卡不存在 / 重複提交）且**不再**跑 SKU 校驗——平行卡提交的 SKU 錯誤只會誤導）

---

## 5. 下游消費規則

### 5.1 OMS 地址抓取（`validate_order` 任務，[`app/tasks/orders.py:670-684`](../app/tasks/orders.py)）

OMS 以 `orderNo`（= 平台的 source order id）識別訂單，網關內部 `order_id`（UUID）對 OMS 不可見：

- **Base card**：以存儲的 `source_order_id`（主單號）調用 OMS 地址 API
- **Parallel card**：優先**復用 base card 訂單已存地址**；base 訂單無地址時以 **base 前綴**作為 orderNo 調用 OMS（OMS 只認 base 單號，不認 parallel card 的完整 id）

### 5.2 VFS 取消端點（`PUT /api/order/{source_account}/{source_order_id}/cancel`）

目標解析 `_find_order_for_vfs_cancel()`（[`app/api/orders.py:112-165`](../app/api/orders.py)），**兩步查找、每步 live 優先**：

```text
① 以提交 id 精確查找：live 行（status ≠ CANCELLED）→ 已取消行
    │ 未命中
    ▼
② 剝尾碼以主單號重試：live 行 → 已取消行
    │ 命中後校驗 order_data["sourceOrderId"] == 提交 id
    │   不一致 → 視為不同 shipment → 404（不誤傷他人）
```

| 場景 | 行為 |
|------|------|
| 前任已取消 + 活躍新單，`order_data.sourceOrderId` 一致 | 解析到活躍新單 → 執行取消（200） |
| 主單號命中但 `sourceOrderId` 不一致（設計變更產生的新 shipment） | 404 — 活躍新單不受觸碰 |
| 重試「已取消訂單」的取消（id 一致） | 400 + code 215「Order already cancelled or shipped」（2026-12 起與 cancel-by-order-id 統一，原 409 已廢棄） |
| 完全無匹配 | 404 NotFound |

已取消行保留為第二候選的原因：讓「取消一個已取消訂單」維持 400/215 拒絕語義而非 404。live 優先是 TI-93 修復 — 修復前 `.first()` 的命中順序取決於資料庫行序，已取消前任可能贏得匹配。

### 5.3 OMS 取消 / 退貨（[`app/api/oms.py:118-133`](../app/api/oms.py)）

OMS 側以 `source_order_id` 查找時同樣**排除 CANCELLED 與軟刪除行**：重投遞的 id（前任已取消 + 後繼活躍）解析到後繼訂單，而非引發 409「多活躍訂單」歧義。OMS 取消先於訂單入庫到達時，會記錄 `OrderCancelRecord`（PENDING），待訂單入庫後立即取消（見 [`app/tasks/orders.py:219-254`](../app/tasks/orders.py)）。

### 5.4 內容更新（`PUT /api/order/{order_id}` — 取消 + 重建）

- 必須同時攜帶完整 `destination` 與 `orderData`（無法從部分 payload 重建）
- 原單先走 QPMN 取消；不可取消（409）或 QPMN 失敗（502）則整體失敗
- 重建：`source_order_id` 不變、`version = 原版本 + 1`、`type` 沿用、`order_data["sourceOrderId"] = 存儲主單號`；QPMN 側新單號帶 `-v{N}` 尾碼保證唯一

### 5.5 狀態查詢與 QPMN 推送

- **`GET /api/order/details/{order_id}`**：以網關內部 UUID（建單響應的 `_id`）查詢，**不**用 sourceOrderId；parallel card 訂單響應中 `orderData.items[].barcode` 回填 QPMN supplierStockNo（`barcode + 補零 + item 序號`，固定 15 位）
- **QPMN 推送**：`externalOrderNumber`（open）/ `thirdOrderNumber`（legacy）= `qpmn_external_order_number(order)`；parallel card 的 `supplierStockNo` 使用 base card 的 `store_order_id` 派生 barcode
- **QPMN 入站 webhook**：按 `store_order_id` / `x-qpmn-event-id` 匹配，不涉及 sourceOrderId 解析
- **VFS 狀態 postback**（`send_status_postback`，[`app/services/vfs.py`](../app/services/vfs.py)）：payload 的 `orderId` 使用**網關內部 `order.order_id` UUID**——即建單響應返回給 VFS 的 SiteFlow `_id`（VFS 按該 id 鍵控狀態數據，見 `docs/examples/siteflow_data_examples.md`：Creation Response `_id` == Status Response `orderId`），**與 sourceOrderId 的任何形態（存儲主單號或原始提交 id）無關**。詳見 `_vfs_order_id()` helper。

---

## 6. 版本（`Order.version`）規則匯總

| 路徑 | version |
|------|---------|
| 首次提交（無前任） | 1 |
| 設計變更重提（前任 CANCELLED/ERRORED 釋放 id） | 前任最大版本 + 1（自動推導） |
| 內容更新重建（PUT /order/{order_id}） | 原版本 + 1（顯式傳入） |
| Parallel card | `Order.version` **等於 id 中的版本段 N**（`{base}-{N}_S{ship}`）— 新規則為母單平行卡序號、舊規則為提交 id 自帶段；第 2 張起 QPMN 單號因此帶 `-v{N}` 尾碼（id 本身已唯一，尾碼僅加強）；舊格式受 §2.4 版本鏈校驗約束 |

`version > 1` 時 QPMN 單號帶 `-v{N}` 尾碼 — QPMN 對 `externalOrderNumber` 的唯一性約束覆蓋**已取消訂單**，故重建/重提單必須換號。

---

## 7. 場景對照總表

以 `UAT202612021334050001` 為 OMS 主單號：

| # | 場景 | 提交的 sourceOrderId | 存儲 source_order_id | 結果 |
|---|------|---------------------|---------------------|------|
| 1 | 首次提交 | `...001_S0000001` | `...001` | 建單，version=1，`order_data` 保留原始 id |
| 2 | 設計變更重提（舊單已取消） | `...001_S1000021`（新尾碼） | `...001` | 建新單，version=2，QPMN 單號 `...001-v2` |
| 3 | 舊單未取消時重提 | `...001_S1000021` | — | 400 重複（`check_duplicate` 命中活躍行） |
| 4 | 取消舊 shipment（id 一致） | `...001_S0000001` | 命中 `...001` 活躍新單且 `order_data.sourceOrderId` 一致 | 取消活躍新單 |
| 5 | 取消舊 shipment（id 不一致） | `...001_S0000001` | 命中 `...001` 活躍新單但 `order_data.sourceOrderId = ...001_S1000021` | 404 — 新 shipment 訂單不受觸碰 |
| 6 | 重試已取消訂單的取消 | `...001_S0000001` | 命中已取消行（id 一致） | 400 + code 215 |
| 7 | 內容更新重建 | —（PUT by UUID） | `...001` 不變 | 原單取消、新單 version+1，`order_data.sourceOrderId` = 主單號 |
| 8 | Parallel card 提交（舊規則） | `CN-...-2_S1055552` | 完整 id 原樣 | 需 `CN-...-1_S1055552` 已存在且已取消，否則 400 |
| 9 | 無尾碼 id 提交 | `...001` | `...001` | 直通（與 #1 落在同一存儲鍵上） |
| 10 | Parallel card 提交（新規則，packType=P99） | `CN-..._S1055552`（無版本段） | `CN-...-{N}_S1055552`（N=母單平行卡序號） | 建單 type=PARALLEL_CARD；母卡須存在；狀態通知 orderNo 帶完整尾碼（與舊規則一致） |
| 11 | 新規則重試（同 base+shipment） | `CN-..._S1055552` | — | 400 duplicate（code 208），不分配新序號 |
| 12 | packType 非 P99 的 base 形態 id | `CN-..._S1055552` | `CN-...` | 當作 base card 處理（剝尾碼；與 #1 同規則） |

---

## 8. 設計不變量

1. **`_S<shipment>` 尾碼只是傳輸態**：存儲鍵（`source_order_id`）永遠是主單號（base card）；原始提交 id 完整保存在 `order_data.sourceOrderId`
2. **CANCELLED / ERRORED / 軟刪除釋放 `source_order_id`**：配合「先取消後重建」的設計變更語義；但 QPMN 側單號（`-vN`）仍保持跨取消唯一
3. **取消查找 live 優先**：任何時候以 sourceOrderId 反查訂單，活躍行優先於已取消行；已取消行僅用於維持 400/215 拒絕語義（而非 404）
4. **一致性校驗防誤傷**：主單號命中後必須核對 `order_data.sourceOrderId`，確保取消請求指向的 shipment 與命中的訂單是同一個
5. **Parallel card 自成體系**：完整 id（`{base}-{N}_S{ship}`）既是存儲鍵也是版本鏈載體；所有跨訂單繼承（地址、barcode、parent store_order_id）都通過 base 部分解析。**新規則（packType）提交的卡在入庫時即被構造成同一形態**，下游對兩種來源一視同仁；狀態通知（OMS orderNo）一律帶完整尾碼
