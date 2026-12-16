# v1.9.0 — 图片区域提取 · 历史缩略图 · HTTP API 稳定化 · PDF 内存渲染

> 第七批：把路线图里剩下的四项（A8 / E15 / E18 / E20）一次做完，顺手修掉
> 体检脚本 848 条噪声与 Windows「端口被占」的误判。**零新增运行时依赖**
> （Pillow / pymupdf 都是既有依赖）。
> 状态：**未打包未发布**（源码就位；打包版待下一次出包）。

## 亮点

- **图片区域提取（E15）**：识别结果里的图片 / 图表 / 截图不再是「*［图片区域…］*」占位符——
  按版面块 bbox（0–999 归一，与上游 `draw_bounding_boxes` 同口径）裁成 PNG 存到
  `<结果名>_assets/page{p}_img{k}.png`，Markdown 里换成可点开的相对链接，预览直接显示。
  设置页开关（默认关）；识别失败 / 取消 / 中途改成非 md 输出时**自动回滚**；删除历史连带删。
  CLI：`--extract-images`。
- **历史缩略图（E20）**：每份结果保存一张源图首页的小预览（`outputs/.thumbs/`，最长边
  160 px；图片按 EXIF 转正、PDF 用 36 dpi 渲染首页），「最近识别」列表里一眼认出是哪份。
  默认开启，可关；任何失败都不影响识别。
- **HTTP API 稳定化（E18）**：`--port N` / `OCRMT_PORT` 固定端口（被占时退回随机端口而不是
  起不来）；`POST /api/jobs` **异步识别**（立即返回 jobId，`GET /api/jobs/{id}` 轮询，
  可取消；忙时 409 不排队；只留最近 16 个）；`GET /api/openapi.json` **OpenAPI 3.0 文档**
  （`openapi_schema.py`，测试卡「路由 ⇄ 文档」双向契约）；`docs/api.md`。
- **PDF 内存渲染（A8）**：PDF 页在**该组进入推理前**才光栅化成内存图像，不再写
  `_ocr_page_*.png` 临时文件——省每页 PNG 编解码与 100 页 200–400 MB 临时盘；峰值内存只与
  **本组页数**相关（默认 ≤20 页），不是整本 PDF。像素与旧路径落盘的 PNG **逐字节一致**
  （真 PyMuPDF 三档 dpi × RGB/灰度/带 alpha 比对）。
- **体检脚本去噪（O1）**：`tools/check.py` 之前把 `build_venv/` 里 800+ 个第三方文件的 CRLF
  全报成告警；现在按 `.gitignore` 口径在目录层剪枝——**23 s → 0.3 s**，告警 848 → 0。

## 行为变化（升级前请知悉）

| 变化 | 说明 |
|---|---|
| 设置 | 新增 `extractImages`（默认 `false`）、`historyThumbs`（默认 `true`）；旧 `settings.json` 无需迁移 |
| 输出目录 | 开启缩略图后多一个隐藏目录 `.thumbs/`（每份结果 5–30 KB）；开启图片提取后多 `<stem>_assets/` |
| 识别响应 / 批量 item / CLI JSON | 新增 `images`（未开启为 `[]`）与 `assetsDir`（有提取时才有）；**只增不改** |
| 删除历史 | 连带回收 `<stem>_assets/` 与 `.thumbs/<stem>.*`（进回收站，失败回退直接删） |
| 新路由 | `GET /api/jobs`、`GET /api/jobs/{id}`、`POST /api/jobs`、`POST /api/jobs/{id}/cancel`、`GET /api/openapi.json`、`GET /api/output-asset`、`GET /api/history-thumb` |
| 启动参数 | `app_webview.py --port N`（或 `--port=N`）/ 环境变量 `OCRMT_PORT`；0 或不传 = 随机端口（旧行为） |

## 修复

- **Windows「端口被占」误判**：对方套接字带独占语义时 `bind` 报的是 `WSAEACCES(10013)`，
  Python 把它映射成 `errno=13` 的 `PermissionError`——只认 `EADDRINUSE` 会漏掉。
  `webview_server._is_port_busy_error()` 同时看 `winerror` 与 `errno`（实测用例覆盖）。
- **`--port` 的回退从未真正生效**（评审实测）：`HTTPServer.allow_reuse_address` 默认开着，
  Windows 上 `SO_REUSEADDR` 允许第二个进程绑到已在监听的端口——残留一个旧实例时，新实例
  会静默绑上并驱动旧后端。现在 `_QuietServer.allow_reuse_address = False`，用例同时覆盖
  「普通占用」与「对方也设了 SO_REUSEADDR」两种情况。
- **资源目录名冲突**（评审发现）：`asset_dir_name` 是有损映射（`scan (1)` 与 `scan_1` 同为
  `scan_1_assets/`），第二次识别会把图片写进另一份结果的目录、回滚时还会删掉对方的图。
  现在：预留主文件名时同时避开已存在的资源目录（`reserve_asset_stem`，GUI/CLI 共用）；
  `AssetSink` **绝不覆盖**已存在的图片；删除历史只在没有别的结果共用该目录/同名缩略图时
  才连带清理。
- **缩略图开关对已有条目无效**：关掉 `historyThumbs` 后列表仍显示、路由仍返回。现在
  `thumb` 标记与 `/api/history-thumb` 都跟随设置（文件保留，重开即恢复）。
- **异步任务的三个边角**：线程起不来时 `_job_running` 永不清空（之后永远 409）；取消请求落在
  `recognize()` 进门 `clear()` 之前会被吞掉；`BaseException` 会让任务永远 `running`。现在
  起线程失败即回滚登记、`cancelRequested` 标记在进度回调里重新置位、收尾在锁内原子完成。
- **`/api/output-asset` 的 UNC/绝对路径**：`resolve()` 会先去碰网络再谈边界（NTLM 外泄面）。
  现在绝对路径 / 盘符 / UNC 在 `resolve` **之前**拒绝；读不了的文件（被锁/刚删）与
  `resolve` 的 `RuntimeError` 一律 404 而不是 500。
- **组内空页错位**（评审发现，既有缺陷）：`<PAGE><PAGE>` 的空页被过滤后，后面所有页的页号
  都提前一位，与 `blocks` 对不上。现在保留中间空页，只去掉首尾的空段。
- **回收站兜底的永久删除**：`_recycle_dir` 回收失败时原样 `rmtree`；现在只有目录里全是本程序
  生成 的 `pageN_imgK.png` 才兜底删除，有用户文件就留着。
- 批量识别里非 `EngineError` 的异常（写盘 `OSError` 等）现在同样回滚图片再上抛；CLI 的
  Ctrl+C 也回滚。
- 三处**过期文案**（A6 长截图降级早已撤销，但引擎 `recognize` / CLI `--crop-mode` 帮助 /
  `docs/cli.md` 还在说 "auto 按长宽比"）：统一改成上游语义「单页 gundam、多页 base」。
- PDF 打不开（不存在 / 损坏）现在是带文件名的 `EngineError(err.pdfOpenFailed)`，
  不再是裸 `RuntimeError`。
- `tools/check.py` 把 README 里的 `127.0.0.1` 当成版本号（告警误报）：版本正则排除 IPv4。

## 已知限制

- 图片提取的**配对规则**是「占位符坐标 == 块 bbox 精确配对，否则按阅读序补配」；模型把
  image 块内容写成别的格式时该页保留占位符（不会产生孤儿图片）。
- 预览图片经 `/api/output-asset` 读取；把 `.md` 拷到别处而没带上 `_assets/` 目录，图片就
  打不开（这是相对链接的固有语义）。
- 批量「导出全部（合并）」里的图片链接仍是各文件自己的相对路径，合并后不保证可打开。
- 异步任务只收 JSON 直读路径（不收 multipart）；结果保留最近 16 个。
- cu129 组件档仍未做（需要构建机与 3.3 GB 下载）。
- 本批**未跑真实模型推理**（本机无 torch 组件）：引擎侧 A8/E15 用真 PyMuPDF + 真 PIL +
  假模型验证；真机冒烟待出包时补做。

## 验证

- `tests/run_tests.py` → **1102/1102**（956 → 1102，净增 146 条；带 pymupdf 的解释器上
  另有 16 条真 fitz 用例由 skip 转为执行）：体检 10 + A8 21 + E15 引擎 20 + E15 后端 28 +
  E15 CLI 9 + 前端 11 + E20 15 + E18 29 = 143 条落在新模块里，另改写了
  `test_engine_recognize` / `test_engine_batch2` 的接缝用例
- 独立评审（只读）给出 14 条发现：3 条中等、11 条轻微，**全部整改并各补用例**
  （见上「修复」）；评审确认无误的区域：页图坐标系（模型与裁图都不做 EXIF 转正）、
  取消/进度语义、`blocks_cursor` 对齐、`_pixmap_to_image` 兜底、Host 校验覆盖全部新路由、
  前端 `it.name` 转义、`_history_path` 净化
- `tools/check.py` → 0 错误 0 告警（0.3 s）；`node tools/frontend_sanitize_check.js` 22+20 全过
- headless Edge（真 WebView2 内核 + 真后端）→ **7/7**：设置开关回填与 PATCH 往返、相对图片
  链接改走 `/api/output-asset`（外链不动）、缩略图经 `/api/history-thumb` 真加载、结果徽标
  「图片 N 张」、预览图真加载、无 console 错误 / CSP 违规
- 截图：`docs/images/real-test/15-settings-images.png`、`16-history-thumbs.png`

## 升级提示

- 直接替换程序目录即可；`settings.json` / `models/` / `outputs/` 不受影响。
- 想要图片：设置页打开「提取图片区域」且输出格式保持 Markdown；不想留缩略图就关掉
  「最近识别显示缩略图」。
- 要给脚本调用：`python app_webview.py --port 8770`，然后照 [docs/api.md](api.md) 走
  `/api/jobs`。
