# 本机 HTTP API（docs/api.md）

| 项目 | 说明 |
|---|---|
| 适用版本 | **v1.10.0**（第七批 E18 起提供稳定接口说明；v1.10.0 新增自绘标题栏用的 `GET`/`POST /api/window`；更早版本只有 GUI 内部用的端点） |
| 协议 | 纯 HTTP/1.1 + JSON（stdlib `http.server`），SSE 推进度；无鉴权 |
| 绑定 | 只绑 `127.0.0.1`；端口默认**随机**（启动时打印），`--port N` / `OCRMT_PORT` 可固定 |
| 机器可读文档 | `GET /api/openapi.json`（OpenAPI 3.0.3，手写于 `openapi_schema.py`） |

> 同步识别用 `POST /api/recognize`；给自动化用 `POST /api/jobs` 异步任务更合适
> （请求立即返回，不会因一次几十秒的推理把 HTTP 连接挂死）。

---

## 1. 启动与发现

```bash
python app_webview.py --port 8770          # 固定端口
set OCRMT_PORT=8770 && python app_webview.py   # 或环境变量
curl -s http://127.0.0.1:8770/health            # {"status":"ok","modelReady":false}
```

- 端口被别的进程占用时**不会启动失败**：日志记一行并退回随机端口。真实端口看
  控制台输出的 `[OCR MiniTool] http://127.0.0.1:PORT/`，或 `logs/` 里的「服务已启动」一行。
- 单实例：已有实例在跑时新进程只会聚焦旧窗口并退出，`--port` 不生效。
- 只绑回环地址；所有 `/api/*` 请求校验 `Host`（必须是 `127.0.0.1:PORT` / `localhost:PORT`）
  与 `Origin`（同源），跨站请求 / DNS rebinding 一律 `403`。**没有 token / 登录**：
  能向本机发请求的进程等价于代码执行，加鉴权没有实际收益（见
  [拓展与优化探索报告](拓展与优化探索报告.md) §5.4）。

---

## 2. 同步识别：`POST /api/recognize`

两种请求体：

**① JSON 直读本机路径**（不复制文件；路径必须是绝对路径、存在、扩展名在白名单内）：

```bash
curl -s -X POST http://127.0.0.1:8770/api/recognize \
  -H "Content-Type: application/json" \
  -d '{"paths":["D:/docs/a.pdf","D:/docs/b.png"],"prompt":"","name":"合同","mode":"merged"}'
```

| 字段 | 说明 |
|---|---|
| `paths` | 必填，1–200 个绝对路径（`jpg jpeg png bmp webp tif tiff pdf`） |
| `prompt` | 可选；空 = 模型默认指令（`Multi page parsing.`） |
| `name` | 可选；结果主文件名（不含扩展名），缺省取首个文件名 |
| `mode` | `merged`（多页合并，默认）/ `batch`（逐文件独立） |

**② multipart/form-data 上传**：部件 `files`（可多个）+ `prompt` + `mode`。文件落到
临时目录，请求结束即清理。

响应：`merged` → `RecognizeResult`；`batch` → `BatchResult`。关键字段（**只增不改**）：

| 字段 | 含义 |
|---|---|
| `text` / `pages` | 合并文本（多页带 `<!-- page N -->`）/ 逐页 Markdown |
| `outPath` / `savedFormat` | 落盘路径与实际格式（docx/xlsx 失败会降级 md） |
| `truncated` / `pagesMismatch` / `expectedPages` / `actualPages` | 截断与页数不符 |
| `groups` / `tokens` / `tableWarnings` / `droppedBlocks` | 分组数、输出 token、表格告警、丢弃块 |
| `blocks` | 结构化页/块 `[{page, blocks:[{type,label,level,bbox,text,mergePrev}]}]` |
| `images` / `assetsDir` | **v1.9 新增**：提取的图片记录 `[{page,index,bbox,target}]` 与资源目录名（设置 `extractImages` 开启且 md 落盘时） |
| `cancelled` | 请求被取消时为 `true` |

错误：`400` 路径/参数不合法；`409` 已有任务在跑；`500` 推理失败（`logs/` 有堆栈）。

---

## 3. 异步任务（v1.9 新增，E18）

```
POST /api/jobs                 {"paths":[…], "prompt", "name", "mode"}   → 200 {"ok":true,"job":{…}}
GET  /api/jobs                 → {"jobs":[摘要…]}（不带 result 正文）
GET  /api/jobs/{id}            → 任务视图（running / done / error / cancelled）
POST /api/jobs/{id}/cancel     → {"ok":true}；不存在/已结束 → 404
```

```bash
JOB=$(curl -s -X POST http://127.0.0.1:8770/api/jobs -H "Content-Type: application/json" \
      -d '{"paths":["D:/docs/a.pdf"],"name":"a"}' | jq -r .job.id)
curl -s http://127.0.0.1:8770/api/jobs/$JOB | jq '{status, pages, outPath, error}'
```

任务视图字段：

| 字段 | 含义 |
|---|---|
| `id` | 12 位十六进制 |
| `status` | `running` / `done` / `error` / `cancelled` |
| `createdAt` / `startedAt` / `finishedAt` | Unix 秒（未发生的为 `null`） |
| `progress` | `{pct, status}` 最近一次进度（也经 SSE `job-progress` 事件推送，带 `jobId`） |
| `error` | `status == "error"` 时的文案 |
| `cancelRequested` | 已收到取消请求（`status` 仍可能短暂为 `running`，下一次进度回调后转 `cancelled`） |
| `resultAvailable` / `pages` / `outPath` / `done` / `total` | 结果摘要（`GET /api/jobs` 列表只有这些） |
| `result` | `done` / `cancelled` 时的完整 `RecognizeResult` / `BatchResult` |

语义：

- **同一时刻只有一个识别任务**（与 GUI 同一把锁）：已有任务在跑时 `POST /api/jobs`
  返回 `409`，**不排队**；调用方自行退避重试。
- 任务只接受 **JSON 直读路径**（不支持 multipart）：上传文件要落临时目录并在任务
  结束后清理，故意不做——需要上传就走同步接口。
- 进度经 SSE `/api/events` 的 `job-progress` 事件推送（`{"jobId","pct","status"}`）；
  GUI 不订阅该事件，后台任务不会点亮前端的进度条。
- 只保留最近 **16** 个已结束任务（结果含全文与 blocks，必须有界），更早的会被淘汰
  （再查 → 404）。

---

## 4. 结果图片与缩略图（v1.9 新增，E15 / E20）

设置 `extractImages` 开启且输出格式为 Markdown 时，图片/图表区域会裁到
`<输出目录>/<stem>_assets/page{p}_img{k}.png`，Markdown 里写相对链接
`<stem>_assets/page1_img1.png`。GUI 预览通过下面两条路由读取它们：

```
GET /api/output-asset?path=<stem>_assets/page1_img1.png     → 图片字节（png/jpg/webp/gif/bmp）
GET /api/history-thumb?name=<历史文件名>.md                  → 缩略图（jpeg / png）；没有 → 404
```

`path` 相对输出目录；`resolve()` 后必须仍在输出目录内（`..`、绝对路径越界、
目录联接/符号链接跳出、非图片后缀、单文件 > 32 MB 一律 `404`）。
`GET /api/history` 的每项带 `thumb: true|false`。

---

## 5. 其它端点（摘要）

| 方法 / 路径 | 用途 |
|---|---|
| `GET /api/status` | 模型状态机（absent/downloading/downloaded/loading/ready/error）+ 设备信息 + `busy` |
| `GET`/`POST /api/settings` | 读 / 改设置（JSON patch；任一键非法则整个补丁不落盘，`400`）。v1.9 新增 `extractImages`、`historyThumbs` |
| `GET /api/env` | 推理引擎组件（CPU / cu128）状态与推荐 |
| `POST /api/download` / `POST /api/load` / `POST /api/cancel` | 下载模型 / 加载 / 取消当前任务 |
| `POST /api/scan-dir` | 列目录下可识别文件（只回路径元数据） |
| `POST /api/export-pdf` / `POST /api/export-office` | 可搜索 PDF / docx·xlsx（字节 base64 随响应） |
| `GET /api/history` / `POST /api/history-read` / `POST /api/history-delete` | 历史列表 / 读取 / 删除（删除连带图片目录与缩略图） |
| `GET /api/events` | SSE：`dl-progress` / `load-progress` / `progress` / `status` / `job-progress` |
| `POST /api/browse-file` / `browse-folder` / `open-output` / `shutdown` | 原生对话框、打开输出目录、退出 |
| `GET`/`POST /api/window` | 自绘标题栏：`GET` 回 `{native, maximized}`（非原生窗口 `native=false`，页面不显示窗口按钮）；`POST {action}` 取 `drag-start{x,y}` / `move{dx,dy}` / `minimize` / `toggle-max` / `close`。关闭走 `WM_CLOSE`，「有任务在跑」的关窗拦截照常生效；没有窗口控制器（浏览器 / Edge fallback）时一律 `ok=false` |

完整字段以 `GET /api/openapi.json` 为准（`tests/test_jobs_api.py` 会卡「server 路由
⇄ 文档」的双向契约，改路由忘了改文档会直接红）。

---

## 6. 兼容性承诺

- 响应字段**只增不改**；新增字段在旧客户端里自然缺省，不会报错。
- HTTP API 契约版本写在 `openapi_schema.API_VERSION`（当前 `1.0`），只有破坏性变更
  才升；与应用版本（`version.py`）解耦。
- 新端点（`/api/jobs*`、`/api/openapi.json`、`/api/output-asset`、`/api/history-thumb`）
  与既有端点同一套 Host/Origin 校验。
