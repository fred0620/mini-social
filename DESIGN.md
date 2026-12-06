# Design notes (working log)

The graded design report is `docs/design.json` (fixed format) plus a 1-2 page `docs/design.pdf` (architecture diagram and data flow).
Check the JSON at any time with:  python tools/check_design.py .

This file is the working log of design decisions and known risks; it feeds `docs/design.json`, `docs/ai_log.md` and the Demo.

---

## 前提（已對照作業說明確認）

| 前提 | 依據 |
|---|---|
| 資料節點數由我們的 compose 決定（規定至少 3），我們用 3 台；grader 只調整 `--scale app=N` | 第 4 節 |
| 故障是 `docker kill -s KILL` 後**重啟同一個容器**（同一個 named volume），或 `docker pause` 5–10 秒 | 第 5 節、G5 |
| 一次只有一個故障，間隔 ≥ 30 秒；30 秒內須恢復 | 第 5 節 |
| 資源上限：app=3 時全部容器合計 6 vCPU / 4,096 MB | 第 4 節、`tools/check_repo.py` |
| perf 每次量測前 `docker compose down -v`，資料從空開始 | `perf/README.md` |

## Step 1｜資料層決策

### D1 資料庫：Redis
- 考慮過：PostgreSQL、Redis + PostgreSQL 混合
- 理由：
  - 作業沒有跨節點 ACID 交易需求。只有「發文」（request_id 紀錄 + 貼文）與「回覆」（request_id 紀錄 + 回覆 + reply_count）需要一起成功，兩者都能放同一台 Redis、用一段 Lua 腳本完成（A：整段執行；I：單執行緒；D：AOF）。
  - 按讚 = set（天生 idempotent、精確計數）、timeline = sorted set，資料結構直接對應。
  - 速度快，讓瓶頸落在 app 層，scale-out（ρ ≥ 1.6）較好達成。
  - 追蹤可跨節點：PUT/DELETE 本身 idempotent，grader 會重送，最終一致。author_seq 規格允許缺口，不需與貼文同交易。
- 代價：沒有 rollback、預設不持久化 → 見 D3 與風險清單。

### D2 拓樸：3 台分區，無 replica，不做自動 failover
- 考慮過：1 主 2 從（+ Sentinel）、Redis Cluster、parity / XOR 編碼（RAID 5 概念）
- 理由：
  - 主從：寫入全壓在單台 primary（約 0.6 vCPU），拖累 scale-out；讀 replica 會違反 G2（讀到舊資料）；非同步複製下 failover 可能丟掉已確認的寫入（違反 G5）。
  - parity：防的是硬碟永久損壞，但故障模型是程序被殺、volume 完好；每次寫入需跨兩台更新，引入 write hole（跨節點交易）；寫入容量降為 2 台。
  - 分區：寫入容量約 3 倍；單台故障只影響 1/3 資料；無複製延遲問題。
- 對照課程（W12 Bigtable）：tablet ≈ 分區、tablet server ≈ Redis 節點；Bigtable 的 master 是 control plane、不在資料路徑上；我們台數固定，連 master 都不需要。Bigtable 只有單一 row 內原子 ≈ 我們只有單台 Redis 內原子 → 需要一起成功的資料放同一台。Bigtable 能換台接手是因為資料在共享的 Colossus；我們沒有共享儲存，所以只能等原容器重啟。

### D3 耐久性與記憶體
- AOF 開啟，`appendfsync always`（回 2xx 前已寫入硬碟）；若 perf 顯示太慢再評估 `everysec`（程序被殺時仍不丟，只在主機斷電時可能丟最後 1 秒）。
- `maxmemory` 設為容器上限的 60–70%，`maxmemory-policy noeviction`（滿了拒絕寫入，絕不偷刪）。
- 記憶體估算：最大的 perf 階段約 5.4 萬筆寫入；fan-out 後約 150 MB，分 3 台；每台 700 MB 約有 5–10 倍餘裕。跑完 perf 用 `INFO memory` 驗證。

### D4 路由：一致性雜湊 + 虛擬節點（12/7 修訂，原為 `hash % 3`）
- 做法：每台實體節點在環上放 128 個虛擬位置；key 歸順時針第一個位置所屬的節點（W7–9 DHT 講義 p.12–15、p.29）。
- 雜湊函數用 MD5 或 CRC32 這類結果固定的函數，**不可用 Python 內建 `hash()`**（每個程序結果不同，3 台 app 會算出不同位置）。
- 節點名單來自設定（環境變數 `DATA_NODES=data-1,data-2,data-3`），所有 app 讀同一份 → 同一個環（講義 p.15 的 view 一致）。不存在 Redis 裡。
- 考慮過：`hash % N`（N 改變時約 (N−1)/N 的 key 要搬，講義 p.11）、Dynamo 固定分區（p.153 Strategy 3）。
- 理由：評分時資料節點數不會變（grader 只調 `--scale app=N`；有獨立 volume 的資料節點無法用 `--scale` 增加），但設計需易於擴充（Spec Change、Demo 情境題）。一致性雜湊在 3→4 台時只需搬約 1/4 的 key；只有 3 台時，每台 1 個位置會極不平均（p.16），故用虛擬節點，負載差異約 1/√v ≈ 9%（p.21）。
- 擴充方式：**停機搬移**（改名單 → 腳本搬移歸屬改變的 key → 重啟），不做線上動態搬移（搬移期間的所有權一致性屬於 datastore 層問題，講義 p.58；做錯會破壞 G2、G5）。
- 驗證：測試產生 1 萬個 key，檢查 3→4 台移動比例約 1/4、各節點負載差異在範圍內（partition 決策引用的測試）。

### D5 故障恢復：等原容器重啟
- 某台 Redis 被殺或暫停期間，落在該分區的請求回 503（作業允許，grader 會重試）；其餘 2/3 照常。
- app 端：連線用服務名稱（重啟後 IP 可能改變）、短逾時、自動重連。
- `restart: unless-stopped` 只處理我們程式自己崩潰的情況：**`docker kill` 不會觸發 restart policy**（12/7 demo 套件 `demo_server.py` 註明），被 kill 的容器由 grader／demo 負責 `docker start`。`make chaos` 照此以 `docker kill -s KILL` → `docker start` 模擬。
- fault_scope：app_instance = true、data_node = true、host = false、az = false。
- **環的成員只由設定名單決定，與「目前誰活著」無關。** 某台暫時連不到時不可把它的 key 改送別台（那台沒有資料，會讀到「不存在」並造成資料分裂，違反 G2、G3、G5）；一律回 503 等它恢復。講義 p.132：routing availability ≠ data durability。

### 資源分配草稿（之後依 perf 調整）

| 服務 | 台數 | 每台 CPU | 每台記憶體 | 小計 |
|---|---|---|---|---|
| entry（nginx） | 1 | 0.5 | 128 MB | 0.5 / 128 MB |
| app | 3 | 1.0 | 256 MB | 3.0 / 768 MB |
| Redis | 3 | 0.6 | 700 MB | 1.8 / 2,100 MB |
| worker（若需要） | 1 | 0.5 | 256 MB | 0.5 / 256 MB |
| 合計 | | | | 5.8 / 3,252 MB |

## Step 1b｜資料模型（12/6 確認）

設計順序：邏輯模型 → 每個 API 的存取模式 → Redis 結構 → 分區鍵。key 名稱中的 `{...}` 目前只代表 ID，分區鍵另見下一節。

### D6 取消 = 從 set 移除（不用狀態欄位）
- 考慮過：狀態欄位（軟刪除）+ 計數器、tombstone
- 理由：set 成員關係本身就是 boolean；`like_count = SCARD` 必定精確且不可能為負。tombstone 是為了「多份 replica 對帳時刪除被復活」而存在；我們每個 key 只有單一節點負責（D2），不需要。請求亂序由「同步處理、不排隊」避免（grader 對同一組會等回應或 15 秒才送下一個）。
- 對照課程：W12 Bigtable SSTable 的刪除標記（✕ t12）＝ tombstone；作業學習目標 2「CRDT 與 counter 的取捨」。

### Key 一覽

| Key | 型別 | 內容 | 說明 |
|---|---|---|---|
| `user:{u}` | Hash | `seq` | 存在 = 使用者存在；`seq` 是 author_seq 計數器 |
| `post:{p}` | Hash | `author`、`author_seq`、`text`、`ts` | `ts` = 伺服器確認時間（毫秒） |
| `post:{p}:likes` | Set | user_id | `like_count = SCARD`、`liked_by_me = SISMEMBER` |
| `post:{p}:replies` | List | reply_id（建立順序） | `reply_count = LLEN`；父回覆必先建立，故父在子前 |
| `reply:{r}` | Hash | `post_id`、`parent_reply_id`（null 存空字串）、`author`、`author_seq`、`text`、`ts` | 回覆本體 |
| `following:{u}` | Set | u 追蹤的人 | timeline 過濾用（G4(e)） |
| `followers:{v}` | Set | 追蹤 v 的人 | 扇出對象；`SCARD` ≥ 1,000 即 celebrity |
| `authored:{u}` | Sorted Set | `p:{id}`／`r:{id}`，分數 `ts` | u 自己的貼文與回覆 |
| `timeline:{u}` | Sorted Set | 同上 | 僅在採用寫入時扇出時存在（Step 4/5 決定） |
| `req:{u}:{rid}` | Hash | `fp`（操作種類 + 目標 + 內容）、`resp` | idempotency；同 rid 不同 fp → 409（跨端點重用也會 409） |

### API 對照

| API | 404 檢查 | 讀寫 | 原子 |
|---|---|---|---|
| `POST /admin/users:bulk` | — | 不存在才建立 `user:{u}`（seq = 0） | — |
| `POST /admin/reset` | — | 3 台 `FLUSHALL` | — |
| `POST /users/{u}/posts` | `user:{u}` | 查 `req` → seq+1 → `post:{p}` → `authored:{u}` → `req` | req + post |
| `POST /posts/{p}/replies` | user、`post:{p}`、父回覆（存在且屬於 p） | 查 `req` → seq+1 → `reply:{r}` → `RPUSH replies` → `authored:{u}` → `req` | req + reply + 回覆列表 |
| `PUT/DELETE following` | `user:{u}`、`user:{v}` | `SADD`/`SREM` 兩個 set；u = v → 400（先於 404） | 否（重送收斂） |
| `PUT/DELETE likes` | `user:{u}`、`post:{p}` | `SADD`/`SREM post:{p}:likes` | 單一指令 |
| `GET timeline` | `user:{u}` | 取項目 → 依 `following:{u}` 過濾 → 補每項的內容、讚數、回覆數、liked_by_me | — |
| `GET /posts/{p}` | user、`post:{p}` | post + 計數 + `LRANGE replies` → 各 `reply:{r}` | — |

檢查順序 400 → 403 → 404；`POST replies` 路徑無 user，故無 403。`limit` 範圍 [1,100]、無效 cursor → 400，cursor 格式須可驗證。

### Guarantee 檢核結果

| Guarantee | 由什麼保證 | 前提（→ 設計約束） |
|---|---|---|
| G1 讚數 | set：重複不增加、不可能為負、SCARD 精確 | — |
| G1 回覆數 | 與回覆在同一 Lua 內 `RPUSH`，`LLEN` 精確 | C2 |
| G1 idempotency | `req` 紀錄 + 指紋；重送回原回應，內容不同 409 | C1（檢查與寫入須原子，防兩個重複請求同時抵達） |
| G2(a) read-your-writes | 無 replica、無 cache，回 2xx 前已寫入；永遠讀最新 | C4 |
| G2(b) monotonic reads | 同上；項目除取消追蹤外不會消失 | C5 |
| G3 因果 | 回覆寫入前檢查貼文、父回覆存在；貼文與回覆不可刪 | C2、C4 |
| G4(b) 不重複 | sorted set 成員唯一；合併時以成員 id 去重 | — |
| G4(c) 排序 | 依 `ts`；同作者依 author_seq | C3 |
| G4(d) 翻頁 | cursor =（ts, 成員 id），不用 offset | C5 |
| G4(e) 取消追蹤 | 讀取時依 `following:{u}` 過濾 | — |
| G4(a) 新鮮度 | 待 Step 4/5 扇出設計 | — |
| G5 | AOF always；Lua 腳本整段寫入 AOF；重送 idempotent | C1；跨節點多步驟須可安全重做 |

### 設計約束（分區鍵與實作必須滿足）
- **C1**：發文的 `req` 紀錄必須和貼文寫在同一個原子操作；回覆的 `req` 紀錄與回覆亦同，或改用「每一步都可安全重做」的多步驟流程。
- **C2**：`reply:{r}`、`post:{p}:replies`、父回覆、`post:{p}` 必須在同一台（回覆寫入、父回覆檢查、回覆數一次完成）。
- **C3**：同一作者的 `seq` 與 `ts` 要一起配發，且 `ts` 對同一作者嚴格遞增；否則並行的兩則操作可能出現「seq 較大但 ts 較小」，timeline 排序違反 G4(c)。
- **C4**：寫入順序是「內容先、索引後」：先寫貼文／回覆本體，再寫 `authored`／`timeline`；全部完成才回 2xx。否則可能在 timeline 看到回覆，貼文頁卻找不到它（G3）。
- **C5**：某台資料節點連不到時，讀取要回 503，**不可回傳缺一部分的結果**；否則使用者看過的項目會「消失」（G2(b)）、翻頁會漏資料（G4(d)）。
- **C6**：按讚、追蹤及其取消一律同步處理，不進佇列（15 秒規則）。

## Step 1c｜分區鍵（12/7 確認）

### D7 分區鍵以「使用者」為中心，ID 自帶邏輯分區資訊
| 資料 | 分區鍵 |
|---|---|
| `user:{u}`、`authored:{u}`、`following:{u}`、`followers:{u}`、`timeline:{u}`、`req:{u}:*` | u |
| `post:{p}`、`post:{p}:likes`、`post:{p}:replies` | 貼文作者 |
| `reply:{r}` | 所屬貼文的作者（與貼文同台） |

- `post_id` = 作者 id + 作者 seq（例：`u_alice.7`）；`reply_id` = 貼文 id + 回覆者 id + 回覆者 seq（例：`u_alice.7~u_bob.3`）。由 ID 即可算出所在節點；ID 只含邏輯資訊、不含實體台號，節點數改變時 ID 不需改（與 D4 相容）。seq 對同一作者不重複，ID 必唯一。
- 考慮過：貼文以 `hash(post_id)` 分散。好處是 celebrity 的貼文分散到各台；代價是發文也要跨兩台、讀取時合併多一輪。熱點屬「單篇熱門貼文」層級，分區無法解決（講義 p.135）；20–25 位 celebrity 隨機分布，整體大致平均。
- 好處：發文在作者那台一段 Lua 完成（滿足 C1、C3）；讀取時合併時 `authored:{v}` 與 v 的貼文內容同台；貼文頁只問一台（C2）。

### D8 回覆跨兩台：三個可安全重做的步驟
回覆者 u 與貼文作者可能在不同台，無法一段 Lua 完成，改為：
1. **u 的節點**：登記 `req:{u}:{rid}`。首次：配發 seq 與 ts（同一作者嚴格遞增，C3）、決定 reply_id，記入 req，狀態「處理中」。重送：指紋不同 → 409；已完成 → 回原回應；處理中 → 沿用記下的 seq / reply_id 繼續。
2. **貼文作者的節點**：reply_id 已存在 → 不做事；否則檢查貼文與父回覆存在（不存在 → 404）、寫 `reply:{r}`、`RPUSH post:{p}:replies`。
3. **u 的節點**：加入 `authored:{u}`、req 改「完成」並存回應；回 201。
- 任何一步後當機，grader 以相同 request_id 重送即從中斷處接續；reply_id 在步驟 1 決定，重做步驟 2 不會產生第二則回覆。順序滿足 C4（內容先、索引後）。
- 這是以「可重做步驟 + 確定性 ID」取代跨節點交易的做法（Demo 題材：回覆跨兩台如何不重複、不遺失）。

## Spec Change（12/7）：`DELETE /posts/{p}` 的設計影響（草稿，待討論）

規格見 `spec_change/`；公告見 `../00_說明與公告/公告/1207_SpecChange_時程_Demo方式.md`。加分 3 分（語意／3 秒內消失／不復活與容錯，後兩部分須刪除確實生效才計分），核心 ≥ 70 才計入。

**公告確認的規則**
- 回應：作者刪除 204；作者重刪 204；**非作者刪除（含已被刪之後）403**；貼文或使用者不存在 404。沒有 request body。
- 刪除後該貼文的讀取、回覆、按讚、取消讚一律 404；作者**立刻**看不到貼文與其回覆，其他人 **3 秒內**在 `GET /posts/{p}` 與所有 timeline 看不到。
- **不可復活**：含 kill -9、pause 之後（已確認的刪除與寫入一樣受 G5 保護）；**同一貼文的 `request_id` 重送也不能讓它復活**；author_seq 不重用。
- **例外**：從 DELETE 送出到確認後 3 秒內，被刪貼文及其回覆不受 G3、G2(b) 檢查；其他貼文照舊。
- 正式檢查：多位讀者同時讀、刪除與回覆競爭、刪除後 kill 一個容器再驗證。
- 須在 design.json 的 guarantee table 加一列，並簡述改了哪些地方、花了多少時間。

**設計影響**
- **需要 tombstone**：「已刪除」須回 204／403，「從未存在」回 404，所以要留下「已刪除、作者是誰」的標記，且它和其他寫入一樣寫入 AOF（不復活、G5）。D6 的「不需要 tombstone」是針對讚／追蹤；貼文刪除是新需求，兩者不衝突。
- **同台原子刪除**：貼文本體、讚、回覆列表、回覆本體都在貼文作者那台（D7），一段 Lua 一次刪除並寫 tombstone；與回覆的步驟 2 在同一台，天然互斥 → 並行時回覆只會是 201（刪除前寫入，隨後一起刪）或 404。
- **`request_id` 重送不復活**：`req:{u}:{rid}` 紀錄保留，重送時直接回傳原回應，不重建貼文（現有設計自然滿足；實作時要確認不會因「貼文不存在」而走到建立流程）。
- **散在別台的索引延後清理**：`authored:{回覆者}`、`timeline:*` 中指向已刪貼文或其回覆的項目，讀取補內容時發現貼文已刪就跳過 → 作者與其他人都立刻看不到（優於 3 秒要求）。
- 設計原則回顧：Step 1 已提醒「不要寫死資料永遠不會消失」；目前唯一依賴此假設的是 G3 的檢查邏輯，例外規則已涵蓋。

## 已知風險與應對

| 風險 | 會破壞 | 應對 | 狀態 |
|---|---|---|---|
| 範本的 Redis 沒開 AOF，`kill -9` 會丟資料 | G5 | 開 AOF；先寫「寫入 → kill → 資料還在」測試，看它失敗再修（`fix_commit` 素材） | 待實作 |
| Redis 超過容器記憶體上限被 OOM kill | G5、可用性 | `maxmemory` < 容器上限 | 待實作 |
| 記憶體滿時自動刪資料（eviction） | G5 | `noeviction` | 待實作 |
| AOF 重寫時 fork 造成記憶體暫增 | 可用性 | `maxmemory` 留 30–40% 空間 | 待實作 |
| Lua 腳本中途出錯，已寫入的不會撤銷（例如記了 request_id 卻沒建貼文） | G1、G5 | 先做完所有檢查再開始寫，寫入階段不做會失敗的事 | 待實作 |
| 追蹤的兩個集合可能在不同節點，中途失敗會不一致 | G4(e) | 寫入 idempotent，grader 重送後收斂；寫入順序待 timeline 設計時決定 | 待設計 |
| 讀 replica 讀到舊資料 | G2 | 不使用 replica | 已決定 |
| failover 時遺失未複製的已確認寫入 | G5 | 不做自動 failover，等原容器重啟 | 已決定 |
| 容器重啟後 IP 改變 | 可用性 | 用服務名稱連線、client 自動重連 | 待實作 |
| 分區對應存在 Redis 裡，該台掛掉就失效 | 可用性 | 對應寫死在 app | 已決定 |
| timeline 為省記憶體而截斷，翻頁會漏資料 | G4(d) | timeline 設計時處理（舊頁改讀取時合併等） | 待設計（Step 4/5） |
| celebrity 發文的扇出寫入暴增（上千個 timeline） | 效能、G4(a) | hybrid 扇出：celebrity 的貼文不推送，讀取時合併（Step 5） | 待設計 |
| celebrity 所在節點被所有粉絲的 timeline 讀取集中打 | 效能 | 先量測；選項：app 快取**不可變**的貼文內容（安全）；不快取「最新項目清單」（不同 app 快取新舊不一會違反 G2(b)） | 待量測 |
| 熱門貼文頁每次讀最多 500 則回覆 | 效能 | 回覆不可修改 → 可在回覆列表中直接存完整內容，一個指令取回全部 | 待設計 |
| 熱門貼文的讚集中在單一 key | 效能 | `SADD`/`SREM` 為 O(1)，預期非瓶頸；以 perf 驗證 | 待量測 |
| 單台資料節點故障期間 1/3 寫入失敗 | 確認率 ≥ 95% | 回 503 讓 grader 重試；30 秒內恢復 | 已決定 |
| 某台連不到時回傳缺一部分的 timeline | G2(b)、G4(d) | 回 503，不回部分結果（C5） | 待實作 |
| 同一作者並行操作的 seq 與 ts 順序不一致 | G4(c) | seq 與 ts 一起配發、ts 對同作者嚴格遞增（C3） | 待設計 |
| 測試容器評分時沒有對外網路，執行時才下載套件會失敗 | M1（測試 8 分） | 套件在 `tests/Dockerfile` build 階段裝好；code freeze 前斷網實測 | 待實作 |
| `appendfsync always` 的效能成本未知 | 效能 | perf 實測後決定是否改 `everysec` | 待驗證 |

## 下一步
- Step 1 設計完成。接著：compose 設定（AOF、資源）＋第一個測試（寫入 → kill → 資料還在）。
