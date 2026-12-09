# Mini Social — 設計文件

> 版本：v1（12/10 pre-check 版）。本文件是設計決策與證據的完整紀錄，`docs/design.json`、`docs/design.pdf`、`docs/ai_log.md` 與 Demo 投影片都由此整理。
> 報告格式檢查：`python tools/check_design.py .`

## 目錄
1. 系統總覽與資料流
2. 前提（已對照作業說明確認）
3. 設計決策（依 design.json 六類主題）
4. 資料模型
5. Guarantee 如何成立
6. 容錯範圍（fault_scope）
7. 資源配置
8. 驗證與證據（測試、fix_commit）
9. Spec Change（`DELETE /posts/{p}`，未實作）
10. 已知風險
11. 待討論與待辦

---

## 1. 系統總覽與資料流

```
            client（grader / perf / demo）
                        │ :8080
                 ┌──────▼──────┐
                 │ entry nginx │  role=other（entry=true），輪流分配給 app，每 2 秒重新解析 app
                 └──────┬──────┘
           ┌────────────┼────────────┐
      ┌────▼───┐   ┌────▼───┐   ┌────▼───┐
      │ app-1  │   │ app-2  │   │ app-3  │   role=app，無狀態（FastAPI）
      └────┬───┘   └────┬───┘   └────┬───┘   每台都算同一個一致性雜湊環，直接連到負責的 Redis
           └────────────┼────────────┘
       ┌────────────────┼────────────────┐
  ┌────▼────┐      ┌────▼────┐      ┌────▼────┐
  │ data-1  │      │ data-2  │      │ data-3  │  role=data，Redis 7，各自負責約 1/3 的 key
  │ AOF     │      │ AOF     │      │ AOF     │  appendfsync always，named volume
  └─────────┘      └─────────┘      └─────────┘
```

**三條主要資料流**

| 操作 | 經過的元件 |
|---|---|
| 發文 `POST /users/{u}/posts` | entry → 任一 app → **u 所在的 Redis**（一段 Lua：檢查 request_id、配發 seq/ts、寫貼文、加入 u 的 authored）→ 201 |
| 讀 timeline `GET /users/{u}/timeline` | entry → 任一 app → u 所在的 Redis（讀 following）→ **每位來源使用者所在的 Redis**（讀各自最新項目，依節點批次並行）→ 合併排序取一頁 → 各貼文作者所在的 Redis（補內容、讚數、回覆數）→ 200 |
| 按讚 `PUT /posts/{p}/likes/{u}` | entry → 任一 app → u 所在的 Redis（確認使用者存在）→ **貼文作者所在的 Redis**（一段 Lua：確認貼文存在、`SADD`）→ 204 |

回覆 `POST /posts/{p}/replies` 跨兩台：回覆者所在的 Redis（登記）→ 貼文作者所在的 Redis（寫入）→ 回覆者所在的 Redis（收尾），見 D8。

## 2. 前提（已對照作業說明確認）

| 前提 | 依據 |
|---|---|
| 資料節點數由我們的 compose 決定（規定至少 3），我們用 3 台；grader 只調整 `--scale app=N` | 第 4 節 |
| 規定允許「分區、replica，或兩者」；我們採分區，不是「單一節點存放全部資料」 | 第 4 節 |
| 故障是 `docker kill -s KILL` 後**重啟同一個容器**（同一個 named volume），或 `docker pause` 5–10 秒；`docker kill` 不觸發 restart policy，由外部負責 `docker start` | 第 5 節、G5、12/7 demo 套件 |
| 一次只有一個故障，間隔 ≥ 30 秒；30 秒內須恢復；各場景請求最終確認率須 ≥ 95%（含重試） | 第 5、6 節 |
| 資源上限：app=3 時全部容器合計 6 vCPU / 4,096 MB | 第 4 節、`tools/check_repo.py` |
| perf 每次量測前 `docker compose down -v`，資料從空開始 | `perf/README.md` |

## 3. 設計決策

依 `design.json` 要求的六類主題整理。每項含：考慮過的選項、選擇、取捨、驗證測試、`fix_commit`。

### partition（資料分區與 replica）

**D1 資料庫：Redis**
- 選項：PostgreSQL、Redis、兩者混合
- 選擇：Redis
- 取捨：作業沒有跨節點 ACID 需求；需要原子的只有「發文」與「回覆」，兩者都能放在同一台 Redis 以 Lua 腳本完成（A：整段執行；I：單執行緒；D：AOF）。set／sorted set 直接對應按讚與 timeline。速度快，瓶頸會落在 app 層，有利 scale-out。代價：預設不持久化（→ D3）、Lua 出錯不會 rollback（→ 先檢查後寫入）。

**D2 拓樸：3 台分區，無 replica，不做自動 failover**
- 選項：1 主 2 從（+ Sentinel）、分區 + replica + Sentinel、Redis Cluster、parity／XOR（RAID 5 概念）、3 台分區
- 選擇：3 台分區、無 replica
- 取捨：主從使寫入壓在單台 primary、拖累 scale-out，讀 replica 會違反 G2；非同步複製在切換時可能遺失已確認寫入（G5），暫停 5–10 秒的故障又容易造成腦裂。grader 的故障是原地重啟，AOF + named volume 約 0.2 秒即可恢復且不丟資料，比 Sentinel 偵測與切換更快。parity 防的是硬碟永久損壞（不在故障模型內），且每次寫入要跨兩台更新（write hole）。代價：某台故障期間其負責的約 1/3 請求回 503。
- 課程對照：Bigtable（W12）以 tablet 分區、master 不在資料路徑上；只有單一 row 內原子 → 我們只有單台 Redis 內原子，需要一起成功的資料放同一台。Bigtable 能換台接手是因為資料在共享的 Colossus；我們沒有共享儲存，所以等原容器重啟。

**D4 路由：一致性雜湊 + 每台 128 個虛擬節點**
- 選項：`hash(key) mod N`、Dynamo 固定分區（講義 W7–9 p.153）、一致性雜湊 + 虛擬節點
- 選擇：一致性雜湊 + 虛擬節點（`app/ring.py`）
- 取捨：評分時節點數不變，但設計須易於擴充。實測 3→4 台時，取模需搬移 **75.1%** 的 key（且在舊節點間亂搬），一致性雜湊只搬 **19.7%**、且只搬到新節點。只有 3 台時每台 1 個位置會極不均（實測 12%～56%），128 個虛擬節點後負載差異 9.4%（講義 p.21 估算 1/√128 ≈ 8.8%）。雜湊用 MD5（各程序結果一致），**不可用 Python 內建 `hash()`**。節點名單來自 `DATA_NODES` 設定，所有 app 讀同一份。擴充採停機搬移，不做線上動態搬移。
- 測試：`tests/test_ring.py::test_add_node_moves_few_keys`
- fix_commit：`96e295c`（失敗的測試在 `d8966df`）

**D7 分區鍵以使用者為中心，ID 自帶分區資訊**
- 選項：貼文以 `hash(post_id)` 分散；貼文跟著作者
- 選擇：使用者的資料以使用者 id 分區；貼文及其讚、回覆以**作者** id 分區
- 取捨：發文在作者那台一段 Lua 完成；讀取時合併時，某位作者的 authored 與其貼文內容同台；貼文頁只問一台。代價是同一作者的貼文集中在一台，但熱點屬「單篇熱門貼文」層級，分區解決不了（講義 p.135），20–25 位 celebrity 隨機分布，整體大致平均。
- ID 格式：`post_id = p{seq}.{author}`（例 `p7.u_alice`）、`reply_id = r{seq}.{replier}`（例 `r3.u_bob`）。拿到 post_id 就算得出所在節點；ID 只含邏輯資訊，節點數改變時不需改。回覆一律在其貼文內查找（`parent_reply_id` 隨路徑的貼文；timeline 成員帶著 post_id），所以 reply_id 不必帶貼文。

### counter（計數與冪等）

**D6 讚 = set 成員關係；取消 = 從 set 移除**
- 選項：狀態欄位（軟刪除）+ 計數器、tombstone、set 成員關係
- 選擇：set；`like_count = SCARD`、`liked_by_me = SISMEMBER`；回覆數 = 回覆列表長度 `LLEN`
- 取捨：計數與名單是同一份資料，不可能不一致、不可能為負、重複按讚天生不增加。tombstone 是為了多份 replica 對帳時「刪除被復活」，我們每個 key 只有一台負責，不需要（貼文刪除另需 tombstone，見第 9 節）。對照：學習目標 2「CRDT 與 counter 的取捨」、W12 Bigtable 的刪除標記。
- 測試：public suite G1（20 人同時按讚、60 則回覆、16 個並行重複 request_id）全數通過；自己的 G1 checker 待補。
- fix_commit：待補

**D9 冪等：request_id 紀錄與寫入在同一段 Lua（`CREATE_POST`）**
- 選項：Python 先查後寫（兩次往返）；Lua 原子檢查並寫入
- 選擇：Lua；指紋 = 操作種類 + 目標 + 內容，同 request_id 指紋不同 → 409（跨端點重用也會 409）
- 取捨：先查後寫在兩個重複請求同時抵達時會都查到「沒處理過」而建立兩篇；Lua 腳本執行中不會被插隊。紀錄寫在腳本**最後**：中途出錯時紀錄不存在，重送會從頭做，不會回傳一篇不存在的貼文。
- 程式：`app/store.py` `CREATE_POST`（投影片第 2 頁素材，G1）

### ordering（排序與因果）

**D10 排序鍵 = (ts, 成員)；ts 與 seq 一起配發、對同作者嚴格遞增**
- 選項：各 app 自己取時間；Redis 端配發 ts
- 選擇：在作者所在 Redis 的同一段 Lua 中配發 seq 與 ts，`ts = max(現在, 上次 + 1 ms)`（`_ALLOC`）
- 取捨：保證同作者「seq 大則 ts 大」，timeline 依 ts 排序與 author_seq 不會矛盾（G4(c)、約束 C3）。跨作者依伺服器時間，規格允許 1 秒誤差。

**D11 翻頁用 cursor =（ts, 成員），不用 offset**
- 選項：offset（第幾筆）；keyset cursor
- 選擇：cursor 為上一頁最後一筆的（ts, 成員），base64 編碼；無效 cursor → 400
- 取捨：新項目從最上方插入時，offset 會讓後面的頁數重複或遺漏；cursor 只往「更舊」的方向取，不受新項目影響（G4(d)）。
- 測試：`tests/run.py::check_pagination`
- fix_commit：`76f69ec`（失敗的測試在 `e37537e`）。bug：每個來源只取 `limit + 1` 筆，但範圍查詢包含 cursor 本身，第 2 頁起少了判斷「還有下一頁」的那一筆；改為 `limit + 2`。此為 `ai_log.md` 案例 1。

**D12 因果（G3）：內容先、索引後**
- 回覆先寫入貼文底下（D8 第 2 步），再加入回覆者的 authored（第 3 步），全部完成才回 201。任何讀取看到回覆時，它一定已在貼文頁中。父回覆必須已存在於同一貼文才能回覆，回覆列表依建立順序，父必在子前。

### timeline（扇出策略）

**D13 baseline：讀取時合併（fan-out on read）**
- 選項：寫入時扇出、讀取時合併、hybrid（一般帳號寫入時扇出，celebrity 讀取時合併）
- 選擇（v1 / baseline）：讀取時合併。讀 timeline 時取「自己 + 目前追蹤的每個人」各自最新的 `limit + 2` 筆，依節點批次並行讀取後合併排序。
- 取捨：寫入最輕（發文只寫作者自己那台）；新鮮度最佳（確認後立刻可見，G4(a)）；取消追蹤立刻生效（只讀目前的 following，G4(e)）；沒有 worker 與佇列，不必處理 worker 被殺。代價是讀取成本隨追蹤人數增加，且 celebrity 所在節點會被大量讀取。
- 待討論：是否在 final 改為 hybrid 作為效能改進（見第 11 節）。
- 測試：public suite G4（翻頁、取消追蹤、3 秒新鮮度）通過；自己的 G4 新鮮度 checker 待補。

### cache（快取與 read-your-writes）

**D14 v1 不使用快取**
- 選項：app 內快取 timeline 清單；快取不可變的貼文內容；不快取
- 選擇：不快取；所有讀取直接讀負責的 Redis（無 replica，永遠是最新值）
- 取捨：3 台 app 各有自己的快取，新舊不一：使用者先在 app-1 看到新貼文 X，下一次請求落到 app-2 的舊快取，X 消失 → 違反 G2(b)。所以「最新項目清單」與 `liked_by_me` 不可快取；只有建立後不會改變的貼文文字、作者、author_seq 可以安全快取。v1 先不快取，若 perf 顯示瓶頸再加入「只快取不可變內容」。
- G2(a) read-your-writes：寫入在回 2xx 前已進入唯一負責的 Redis，之後任何 app 讀取都讀同一份。

### fault（故障與重試）

**D3 耐久性：AOF `appendfsync always`、`maxmemory 450mb`、`noeviction`**
- 選項：無持久化（範本原狀）、RDB 快照、AOF `everysec`、AOF `always`
- 選擇：AOF `always`；`--save ""` 關閉 RDB；`maxmemory` 為容器上限 700M 的 64%；`noeviction`；healthcheck `redis-cli ping`
- 取捨：回覆 2xx 前資料已寫入硬碟，kill -9 不丟。`everysec` 在程序被殺時其實也不丟（資料已交給作業系統），只在主機斷電時可能丟最後 1 秒；`always` 較直白、較慢，待 perf 實測。`maxmemory` 防止被 Docker OOM kill；`noeviction` 確保記憶體滿時拒絕寫入而不是偷刪資料。
- 測試：`tests/test_durability.py::test_redis_survives_kill`（3 台皆保留資料，重啟 0.1–0.2 秒）
- fix_commit：`d30ac80`（失敗的測試在 `8ac63fb`）

**D5 故障時：回 503、等原容器重啟、絕不改送別台**
- 某台 Redis 連不到（被殺或暫停）：該請求回 503，grader 會重試；其餘約 2/3 照常。
- **讀取不回傳部分結果**（約束 C5）：timeline 少一台的資料，看過的項目會消失（G2(b)）、翻頁會漏（G4(d)）。
- **環的成員只由設定決定**：暫時連不到的節點不可把 key 改送別台（那台沒有資料，會讀成「不存在」並造成資料分裂）。講義 p.132：routing availability ≠ data durability。
- app 端：Redis 連線逾時 2 秒、連線逾時 1 秒；用服務名稱連線（重啟後 IP 可能改變）；redis-py 斷線後自動重連；Lua 腳本以 EVALSHA 執行，節點重啟後自動重新載入。
- nginx：上游錯誤、逾時、502、503 時改送下一台 app（最多 3 次）；POST 不自動重送（nginx 預設），由 grader 以相同 request_id 重試。

**D8 回覆跨兩台：三個可安全重做的步驟**
1. **回覆者的節點**（`CLAIM_REPLY`）：登記 request_id。首次：配發 seq、ts，決定 reply_id，記入紀錄（處理中）。重送：指紋不同 → 409；已完成 → 回原回應；處理中 → 沿用記下的值繼續。
2. **貼文作者的節點**（`ADD_REPLY`）：reply_id 已存在 → 不做事；否則檢查貼文與父回覆存在（否則 404），寫入回覆並加入回覆列表。
3. **回覆者的節點**（`FINISH_REPLY`）：加入 authored（`ZADD` 本身冪等），標記完成，回 201。
- 任一步之後當機，以相同 request_id 重送都會從中斷處接續，最後剛好一則回覆、一筆 timeline 項目、相同回應。關鍵是 reply_id 在第 1 步決定並記下。
- 這是以「可重做步驟 + 確定性 ID」取代跨節點交易的做法。

**追蹤（跨兩台、非原子）**
- `PUT/DELETE following` 寫兩個 set（u 的 following、v 的 followers），可能在不同台。兩者皆冪等，中途失敗時 grader 重送即收斂。先寫 following：timeline 依它決定看到什麼，取消追蹤立刻生效。
- 按讚、追蹤及其取消一律同步完成，不進佇列（15 秒規則，約束 C6）。

## 4. 資料模型

### Key 一覽（實作版）

| 所在節點 | Key | 型別 | 內容 |
|---|---|---|---|
| 使用者 u | `u:{u}` | Hash | `seq`（author_seq 計數器）、`lastts`（上次配發的 ts）。**存在 = 使用者存在** |
| 使用者 u | `u:{u}:following` | Set | u 追蹤的人 |
| 使用者 u | `u:{u}:followers` | Set | 追蹤 u 的人（hybrid 扇出與 celebrity 判斷用） |
| 使用者 u | `u:{u}:authored` | Sorted Set | u 的貼文與回覆；分數 = ts（毫秒）；成員 = `P{post_id}` 或 `R{reply_id}␟{post_id}` |
| 使用者 u | `u:{u}:req:{rid}` | Hash | 冪等紀錄：`fp`（指紋）、`pid` 或 `rid`、`seq`、`ts`、`done` |
| 貼文作者 | `p:{pid}` | Hash | `author`、`seq`、`text`、`ts`（Spec Change 後另有 `deleted`） |
| 貼文作者 | `p:{pid}:likes` | Set | 按讚的使用者 |
| 貼文作者 | `p:{pid}:replies` | List | reply_id，依建立順序 |
| 貼文作者 | `p:{pid}:rh` | Hash | reply_id → 回覆 JSON（`reply_id`、`author`、`author_seq`、`parent_reply_id`、`text`） |

### Lua 腳本（每段在單一節點上原子執行，`app/store.py`）

| 腳本 | 節點 | 用途 | 對應 |
|---|---|---|---|
| `CREATE_POST` | 作者 | 冪等檢查、配發 seq/ts、寫貼文、加入 authored、最後寫紀錄 | G1、C1、C3 |
| `CLAIM_REPLY` | 回覆者 | 回覆第 1 步 | D8、C3 |
| `ADD_REPLY` | 貼文作者 | 回覆第 2 步；回覆與回覆數一起寫 | G1、C2 |
| `FINISH_REPLY` | 回覆者 | 回覆第 3 步；內容先、索引後 | G3、C4 |
| `LIKE` | 貼文作者 | 確認貼文存在並 `SADD`／`SREM` | G1、D6 |
| `READ_POST` | 貼文作者 | 貼文頁的一致快照（回覆數 = 回傳的回覆數） | G1 |

### API 對照

| API | 檢查（400 → 403 → 404） | 讀寫 |
|---|---|---|
| `POST /admin/users:bulk` | body 格式 → token | 每個使用者 `HSETNX u:{u} seq 0`（已存在忽略），依節點批次 |
| `POST /admin/reset` | token | 3 台 `FLUSHALL` |
| `POST /users/{u}/posts` | 標頭、body、文字長度 → 身分 → 使用者 | `CREATE_POST` |
| `POST /posts/{p}/replies` | 標頭、body → 使用者、貼文、父回覆（無 403） | D8 三步驟 |
| `PUT /users/{u}/following/{v}` | 標頭、u = v → 身分 → u、v 存在 | `SADD` following、followers |
| `DELETE /users/{u}/following/{v}` | 標頭 → 身分 → u、v 存在 | `SREM` 兩邊 |
| `PUT/DELETE /posts/{p}/likes/{u}` | 標頭 → 身分 → 使用者、貼文 | `LIKE` |
| `GET /users/{u}/timeline` | 標頭、limit ∈ [1,100]、cursor → 身分 → 使用者 | D13 讀取時合併 → 補內容（已刪除者略過） |
| `GET /posts/{p}` | 標頭 → 使用者、貼文 | `READ_POST` |

## 5. Guarantee 如何成立

### design.json 的 consistency guarantee table（草稿）

| operation | consistency | mechanism | verified_by |
|---|---|---|---|
| post | strong | 寫入唯一負責的 Redis（AOF always）後才回 201；冪等紀錄與貼文在同一段 Lua | public suite G1、S1；待補 `tests/run.py` |
| reply | strong | 三步驟可重做，第 2 步在貼文所在節點原子寫入回覆與回覆列表 | 同上 |
| like | strong | 單一 `SADD`/`SREM`，與貼文存在檢查同一段 Lua | public suite G1 |
| follow | strong | 兩個 set 皆在回 204 前寫入；timeline 讀 following 即時生效 | public suite G4 取消追蹤 |
| read_timeline | read_your_writes | 每次讀取都讀各來源的最新資料（無快取、無 replica）；不宣稱 strong，因一頁合併多個節點、沒有共同快照 | `tests/run.py::check_pagination`、public suite G2 |
| read_post | strong | 一段 Lua 在貼文所在節點讀出快照 | public suite S1、G1 |

（若 final 改為 hybrid 扇出，read_timeline 對一般帳號的貼文會變成 eventual，max_staleness ≤ 3 秒。）

### G1～G5 對照

| Guarantee | 由什麼保證 | 約束 |
|---|---|---|
| G1 讚數 | set：重複不增加、不可能為負、`SCARD` 精確 | — |
| G1 回覆數 | 與回覆在同一段 Lua `RPUSH`，`LLEN` 精確；讀取為一致快照 | C2 |
| G1 冪等 | 紀錄 + 指紋，與寫入同一段 Lua；回覆用可重做三步驟 | C1 |
| G2(a) | 無 replica、無快取，回 2xx 前已寫入 | C4 |
| G2(b) | 同上；項目除取消追蹤外不消失；讀取不回部分結果 | C5 |
| G3 | 內容先、索引後；回覆前檢查貼文與父回覆 | C2、C4 |
| G4(a) | 讀取時合併，確認後立即可見 | — |
| G4(b) | sorted set 成員唯一 | — |
| G4(c) | 依 ts；同作者 ts 嚴格遞增且與 seq 同步 | C3 |
| G4(d) | keyset cursor | C5 |
| G4(e) | 讀取時只取目前的 following | — |
| G5 | AOF always；Lua 腳本整段寫入 AOF；重送冪等；故障回 503 不改送別台 | C1、C5 |

### 設計約束
- **C1**：冪等紀錄與寫入在同一個原子操作；跨節點時改用可安全重做的步驟。
- **C2**：回覆、回覆列表、父回覆、貼文在同一台。
- **C3**：同作者的 seq 與 ts 一起配發，ts 嚴格遞增。
- **C4**：內容先、索引後；全部完成才回 2xx。
- **C5**：任一節點連不到時讀取回 503，不回部分結果。
- **C6**：按讚、追蹤及其取消同步處理，不進佇列。

## 6. 容錯範圍（fault_scope）

| 層級 | 宣稱 | 說明 |
|---|---|---|
| app_instance | true | app 無狀態，任一台被殺時 nginx 改送其他台；demo 第 5 步驗證 |
| data_node | true | 單一 Redis 被 kill 或暫停時，已確認寫入不遺失（AOF），恢復後 30 秒內完整服務；**故障期間該節點負責的約 1/3 請求回 503** |
| host | false | 所有容器在同一台主機，不宣稱跨主機容錯 |
| az | false | 同上 |

## 7. 資源配置（v1）

| 服務 | 台數 | 每台 CPU | 每台記憶體 | 小計 |
|---|---|---|---|---|
| entry（nginx） | 1 | 0.5 | 128 MB | 0.5 / 128 MB |
| app | 3 | 1.0 | 256 MB | 3.0 / 768 MB |
| data（Redis） | 3 | 0.6 | 700 MB（maxmemory 450 MB） | 1.8 / 2,100 MB |
| **合計** | | | | **5.3 vCPU / 2,996 MB**（上限 6 / 4,096） |

剩餘 0.7 vCPU、約 1.1 GB，保留給可能的 worker（hybrid 扇出）或調整。記憶體估算：最大的 perf 階段約 5.4 萬筆寫入，讀取時合併不複製 timeline，遠低於 3 × 450 MB；跑完 perf 以 `INFO memory` 驗證。

## 8. 驗證與證據

### 測試

| 測試 | 驗證什麼 | 執行 |
|---|---|---|
| `tests/test_durability.py::test_redis_survives_kill` | 每台 Redis 被 kill -9 後重啟，已確認的寫入仍在，恢復 < 30 秒 | `make durability`（需 Docker） |
| `tests/test_ring.py` | 路由一致、3 台平衡、3→4 台只搬約 1/4 且只搬到新節點 | `python3 tests/test_ring.py` |
| `tests/run.py::check_pagination` | 翻頁完整、不重複、新到舊（G4(c)(d)） | `make test`（測試容器，只用標準函式庫） |
| `public_suite/run.py` | 官方 API 規格與基本 G1–G4 | `BASE_URL=http://localhost:8080 ADMIN_TOKEN=dev python3 public_suite/run.py` |

v1 結果：public suite **53/53** 通過（S1 38、G1 5、G2 2、G3 2、G4 6）；`make test`、`make durability` 通過。

### fix_commit（測試先失敗、後修正）

| 主題 | 測試 | 失敗的 commit | fix_commit |
|---|---|---|---|
| fault | `tests/test_durability.py::test_redis_survives_kill` | `8ac63fb` | `d30ac80` |
| partition | `tests/test_ring.py::test_add_node_moves_few_keys` | `d8966df` | `96e295c` |
| ordering | `tests/run.py::check_pagination` | `e37537e` | `76f69ec` |
| counter | 待補 | | |
| timeline | 待補 | | |
| cache | 待補 | | |

## 9. Spec Change：`DELETE /posts/{p}`（未實作）

規格見 `spec_change/`；公告見 `../00_說明與公告/公告/1207_SpecChange_時程_Demo方式.md`。加分 3 分，核心 ≥ 70 才計入。

**規則**：作者刪除 204、作者重刪 204、非作者（含已刪之後）403、貼文或使用者不存在 404；刪除後讀取、回覆、按讚、取消讚皆 404；作者立刻、其他人 3 秒內看不到貼文與其回覆；kill／pause 後不可復活；同一貼文的 request_id 重送不可讓它復活；例外：DELETE 送出到確認後 3 秒內，該貼文及其回覆不受 G3、G2(b) 檢查。

**設計（v1 已預留）**
- 需要 tombstone：在 `p:{pid}` 寫 `deleted=1` 並保留 `author`，才能區分「已刪除（204／403）」與「從未存在（404）」；它和其他寫入一樣寫入 AOF。v1 的 `ADD_REPLY`、`LIKE`、`READ_POST` 與 timeline 補內容**已檢查 `deleted`**。
- 一段 Lua 在貼文作者那台刪除讚、回覆列表、回覆內容並寫 tombstone；與回覆第 2 步在同一台，天然互斥 → 並行回覆只會是 201 或 404。
- 散在別台的 authored 項目不必清：補內容時發現已刪就略過，作者與其他人都立刻看不到。
- request_id 重送：紀錄仍在，直接回原回應、不重建。

## 10. 已知風險

| 風險 | 會破壞 | 應對 | 狀態 |
|---|---|---|---|
| Redis 沒開 AOF，kill -9 丟資料 | G5 | AOF always | ✅ 已完成（`d30ac80`） |
| Redis 超過容器上限被 OOM kill | G5、可用性 | `maxmemory 450mb` | ✅ 已完成 |
| 記憶體滿時自動刪資料 | G5 | `noeviction` | ✅ 已完成 |
| AOF 重寫 fork 時記憶體暫增 | 可用性 | maxmemory 只用 64%，關閉 RDB | ✅ 已完成 |
| Lua 中途出錯不 rollback | G1、G5 | 先檢查後寫入，紀錄最後寫 | ✅ 已完成 |
| 同作者並行操作 seq 與 ts 不一致 | G4(c) | `_ALLOC` 同時配發、嚴格遞增 | ✅ 已完成 |
| 某台連不到時回傳部分 timeline | G2(b)、G4(d) | 任何 Redis 錯誤 → 503 | ✅ 已完成 |
| 重啟後 IP 改變 | 可用性 | 服務名稱連線、自動重連 | ✅ 已完成（待 chaos 實測） |
| Python `hash()` 各程序不同 | 全部 | MD5 | ✅ 已完成 |
| 讀 replica 讀到舊資料、failover 丟資料 | G2、G5 | 不用 replica、不做 failover | ✅ 已決定 |
| 追蹤兩個 set 跨節點、中途失敗 | G4(e) | 冪等，重送收斂；先寫 following | ✅ 已完成 |
| 資料節點暫停期間 1/3 請求失敗 | 確認率 ≥ 95% | 回 503 讓 grader 重試 | ⏳ 待 chaos 量測 |
| celebrity 所在節點被大量讀取 | 效能、celebrity hotspot | 先量測；可快取不可變內容（不可快取清單） | ⏳ 待量測 |
| 追蹤人數多時 timeline 讀取成本高 | 效能 | 候選改進：hybrid 扇出 | ⏳ 待量測 |
| 熱門貼文頁讀 500 則回覆 | 效能 | 已用一段 Lua + `HMGET` 一次取回 | ✅ 已完成 |
| 測試容器評分時沒有網路 | M1 | `tests/run.py` 只用標準函式庫 | ✅ 已完成（待斷網實測） |
| `appendfsync always` 的效能成本 | 效能 | perf 實測後決定 | ⏳ 待量測 |
| 每台 app 只有 1 個 uvicorn 程序 | 效能、scale-out | perf 後調整 worker 數 | ⏳ 待量測 |

## 11. 待討論與待辦

### pre-check（12/10）前
- [x] API 全部實作（刪除貼文除外），public suite 53/53
- [ ] **push 到 GitHub**（目前遠端只有範本）
- [ ] 乾淨環境實測：fresh clone → `docker compose up -d` → `/health` → public suite → `tools/check_repo.py --docker`

### 之後要一起討論的設計
1. **timeline 改進**：維持讀取時合併，或改為 hybrid 扇出（需要 worker、佇列、worker 被殺時的處理、celebrity 門檻）。這很可能就是 baseline → final 的改進題目。
2. **快取**：是否快取不可變的貼文內容；回覆列表是否反正規化。
3. **效能調整**：uvicorn worker 數、資源分配（ρ ≥ 1.6）、`appendfsync always` vs `everysec`。
4. **`make chaos`**：注入哪些故障、怎麼計算 `acked_writes` 與 `lost_acked_writes`、產生 `results/chaos.json`。
5. **`tests/run.py` 的 G1～G4 checker**：怎麼製造並行、重送、亂序，又不對正確實作誤報（M1 8 分）。
6. **Spec Change**：實作 `DELETE /posts/{p}`。

### 之後要一起讀懂的程式（Demo 與投影片需要）
- [x] `CREATE_POST`（G1 冪等，投影片第 2 頁）
- [x] `LIKE`、`ADD_REPLY`、`READ_POST`（G1 計數）
- [ ] `create_reply` 三步驟（進行中：兩個小問題未回答）
- [ ] `timeline` 與翻頁 bug
- [ ] `main.py` 的檢查順序

### 繳交前
- [ ] 打 `baseline` tag，跑 `perf.py run --tag baseline`
- [ ] 找出瓶頸、做改進、打 `final` tag、跑完整 perf
- [ ] `docs/design.json`、`docs/design.pdf`、README 架構說明、`ai_log.md` 補滿 3 個案例
- [ ] counter、timeline、cache 三類各補一組「測試失敗 → 修正」
