# -*- coding: utf-8 -*-
"""openapi_schema.py — 本机 HTTP API 的 OpenAPI 3.0 文档（E18，手写、零依赖）

`GET /api/openapi.json` 返回 `build_openapi()` 的结果；Swagger UI /
openapi-generator 都能直接吃。手写而不是从代码生成：本仓是纯标准库 HTTP
服务器，没有框架可反射，而手写静态 schema 只要 200 行、还能顺手把「哪些字段
只增不改」的契约写进 description。

维护规则（tests/test_openapi_schema.py 会卡）：
  • webview_server.py 里每条 `path == "/api/…"`、`path.startswith("/api/…")`
    的路由都必须出现在 `paths` 里（反向也要求 schema 不凭空多出路由）；
  • 所有 `$ref` 必须能在 components.schemas 里找到；
  • 每个 operation 至少有 responses["200"]（或 SSE 的 200 描述）与错误响应。
"""
from __future__ import annotations

API_VERSION = "1.0"        # HTTP API 契约版本（与应用版本解耦，破坏性变更才升）


def _ref(name: str) -> dict:
    return {"$ref": f"#/components/schemas/{name}"}


def _obj(properties: dict, *, required: tuple = (), **extra) -> dict:
    out = {"type": "object", "properties": properties}
    if required:
        out["required"] = list(required)
    out.update(extra)
    return out


def _err(desc: str = "业务错误") -> dict:
    return {"description": desc,
            "content": {"application/json": {"schema": _ref("Error")}}}


def _ok(schema, desc: str = "OK") -> dict:
    if isinstance(schema, str):
        schema = _ref(schema)
    return {"description": desc,
            "content": {"application/json": {"schema": schema}}}


def _op(op_id: str, summary: str, *, responses: dict, body=None,
        tags=("ocr",), params=None, desc: str = "") -> dict:
    out = {"operationId": op_id, "summary": summary, "tags": list(tags),
           "responses": responses}
    if desc:
        out["description"] = desc
    if params:
        out["parameters"] = params
    if body is not None:
        out["requestBody"] = {"required": True, "content": {
            "application/json": {"schema": body if isinstance(body, dict)
                                 else _ref(body)}}}
    return out


def _q(name: str, schema="string", desc: str = "", required: bool = True) -> dict:
    return {"name": name, "in": "query", "required": required,
            "description": desc, "schema": {"type": schema}}


def _schemas() -> dict:
    page_block = _obj({"type": {"type": "string"}, "label": {"type": "string"},
                       "level": {"type": "integer", "nullable": True},
                       "bbox": {"type": "array", "items": {"type": "integer"},
                                "nullable": True},
                       "text": {"type": "string"}, "mergePrev": {"type": "boolean"}})
    image_record = _obj({"page": {"type": "integer"}, "index": {"type": "integer"},
                         "bbox": {"type": "array", "items": {"type": "integer"}},
                         "target": {"type": "string"}})
    recognize_result = _obj({
        "mode": {"type": "string", "enum": ["merged"]},
        "text": {"type": "string", "description": "全部页合并文本（多页含 <!-- page N --> 标记）"},
        "pages": {"type": "array", "items": {"type": "string"}},
        "outPath": {"type": "string"},
        "savedFormat": {"type": "string"},
        "elapsed": {"type": "number"},
        "cancelled": {"type": "boolean"},
        "truncated": {"type": "boolean"}, "pagesMismatch": {"type": "boolean"},
        "finishReason": {"type": "string", "nullable": True},
        "groups": {"type": "integer"}, "droppedBlocks": {"type": "integer"},
        "tokens": {"type": "integer", "nullable": True},
        "tableWarnings": {"type": "integer"},
        "blocks": {"type": "array", "items": _ref("PageEnvelope")},
        "images": {"type": "array", "items": image_record,
                   "description": "E15 提取的图片（page/index/bbox/相对链接）"},
        "assetsDir": {"type": "string", "description": "图片资源目录名（有提取时才有）"},
        "expectedPages": {"type": "integer"}, "actualPages": {"type": "integer"},
        "pdfAvailable": {"type": "boolean"}, "pdfSource": {"type": "string"},
    })
    batch_item = _obj({
        "name": {"type": "string"}, "ok": {"type": "boolean"},
        "skipped": {"type": "boolean"}, "text": {"type": "string"},
        "pages": {"type": "array", "items": {"type": "string"}},
        "outPath": {"type": "string"}, "savedFormat": {"type": "string"},
        "elapsed": {"type": "number"}, "chars": {"type": "integer"},
        "error": {"type": "string"}, "truncated": {"type": "boolean"},
        "pagesMismatch": {"type": "boolean"}, "tableWarnings": {"type": "integer"},
        "blocks": {"type": "array", "items": _ref("PageEnvelope")},
        "images": {"type": "array", "items": image_record},
        "assetsDir": {"type": "string"},
    })
    batch_result = _obj({"mode": {"type": "string", "enum": ["batch"]},
                         "items": {"type": "array", "items": batch_item},
                         "text": {"type": "string"}, "elapsed": {"type": "number"},
                         "cancelled": {"type": "boolean"},
                         "total": {"type": "integer"}, "done": {"type": "integer"}})
    job = _obj({
        "id": {"type": "string"},
        "status": {"type": "string",
                   "enum": ["running", "done", "error", "cancelled"]},
        "name": {"type": "string"},
        "createdAt": {"type": "number", "description": "Unix 秒"},
        "startedAt": {"type": "number", "nullable": True},
        "finishedAt": {"type": "number", "nullable": True},
        "progress": _obj({"pct": {"type": "number"}, "status": {"type": "string"}}),
        "error": {"type": "string", "nullable": True},
        "cancelRequested": {"type": "boolean",
                            "description": "已收到取消请求（status 仍可能短暂为 running）"},
        "resultAvailable": {"type": "boolean"},
        "pages": {"type": "integer"}, "outPath": {"type": "string"},
        "done": {"type": "integer"}, "total": {"type": "integer"},
        "result": {"description": "done / cancelled 时为 RecognizeResult 或 BatchResult",
                   "oneOf": [_ref("RecognizeResult"), _ref("BatchResult")]},
    })
    return {
        "Error": _obj({"error": _obj({"message": {"type": "string"}})}, required=("error",)),
        "Ok": _obj({"ok": {"type": "boolean"},
                    "error": {"type": "string", "description": "ok=false 时的原因"},
                    "message": {"type": "string"}}),
        "PageEnvelope": _obj({"page": {"type": "integer"},
                              "blocks": {"type": "array", "items": page_block}}),
        "HistoryItem": _obj({"name": {"type": "string"}, "path": {"type": "string"},
                             "mtime": {"type": "integer"}, "size": {"type": "integer"},
                             "thumb": {"type": "boolean", "description": "E20：有缩略图"}}),
        "HistoryList": _obj({"items": {"type": "array", "items": _ref("HistoryItem")}}),
        "HistoryRead": _obj({"ok": {"type": "boolean"}, "name": {"type": "string"},
                             "text": {"type": "string"},
                             "assetsDir": {"type": "string", "description": "E15：带图片时为目录名，否则空串"},
                             "error": {"type": "string"}}),
        "ScanDir": _obj({"ok": {"type": "boolean"},
                         "files": {"type": "array", "items": _obj(
                             {"path": {"type": "string"}, "name": {"type": "string"},
                              "size": {"type": "integer"}, "ext": {"type": "string"}})},
                         "count": {"type": "integer"}, "truncated": {"type": "boolean"},
                         "error": {"type": "string"}}),
        "RecognizeResult": recognize_result,
        "BatchResult": batch_result,
        "Job": job,
        "JobList": _obj({"jobs": {"type": "array", "items": _ref("Job")}}),
        "JobCreated": _obj({"ok": {"type": "boolean"}, "job": _ref("Job")}, required=("ok", "job")),
        "RecognizePathsRequest": _obj(
            {"paths": {"type": "array", "items": {"type": "string"},
                       "description": "本机绝对路径（图片/PDF 白名单扩展名）"},
             "prompt": {"type": "string", "description": "空 = 模型默认指令"},
             "name": {"type": "string", "description": "结果主文件名（不含扩展名）"},
             "mode": {"type": "string", "enum": ["merged", "batch"]}},
            required=("paths",)),
        "SettingsPatch": _obj({
            "modelDir": {"type": "string"}, "mirror": {"type": "string"},
            "devicePref": {"type": "string", "enum": ["auto", "cuda", "cpu"]},
            "torchFlavor": {"type": "string"},
            "outFormat": {"type": "string",
                          "enum": ["md", "txt", "json", "docx", "xlsx"]},
            "theme": {"type": "string", "enum": ["light", "dark", "system"]},
            "scale": {"type": "integer", "minimum": 25, "maximum": 200},
            "lang": {"type": "string"},
            "maxPageTokens": {"type": "integer"}, "maxMergedPages": {"type": "integer"},
            "cropMode": {"type": "string", "enum": ["auto", "gundam", "base"]},
            "dropHeaders": {"type": "boolean"},
            "pdfPageRange": {"type": "string"},
            "joinLines": {"type": "boolean"}, "cjkSpacing": {"type": "boolean"},
            "outputDir": {"type": "string"},
            "extractImages": {"type": "boolean", "description": "E15：图片区域提取（仅 md 输出）"},
            "historyThumbs": {"type": "boolean", "description": "E20：历史缩略图"},
        }),
        "ScanDirRequest": _obj({"path": {"type": "string"},
                                "recursive": {"type": "boolean", "default": True},
                                "maxFiles": {"type": "integer", "default": 500},
                                "maxDepth": {"type": "integer", "default": 8}},
                               required=("path",)),
        "ExportOfficeRequest": _obj({"fmt": {"type": "string", "enum": ["docx", "xlsx"]}},
                                    required=("fmt",)),
        "ExportOfficeResponse": _obj({"ok": {"type": "boolean"},
                                      "name": {"type": "string"},
                                      "data_b64": {"type": "string"},
                                      "error": {"type": "string"}}),
        "WindowInfo": _obj({"native": {"type": "boolean",
                                       "description": "true = 原生 WebView 窗口（无系统标题栏，顶栏兼作标题栏）；"
                                                      "浏览器 / Edge fallback 为 false，页面不显示窗口按钮"},
                            "maximized": {"type": "boolean"}},
                           required=("native", "maximized")),
        "WindowAction": _obj(
            {"action": {"type": "string",
                        "enum": ["drag-start", "move", "minimize", "toggle-max", "close"]},
             "x": {"type": "number", "description": "drag-start：指针屏幕坐标（CSS px）"},
             "y": {"type": "number"},
             "dx": {"type": "number", "description": "move：拖动增量（CSS px）"},
             "dy": {"type": "number"}},
            required=("action",)),
        "WindowActionResult": _obj(
            {"ok": {"type": "boolean"}, "native": {"type": "boolean"},
             "maximized": {"type": "boolean", "description": "toggle-max 后的是否最大化"},
             "restored": {"type": "boolean",
                          "description": "drag-start：窗口原为最大化、已还原并挪到指针下（页面需重设拖动基准）"},
             "error": {"type": "string"}}),
    }


def build_openapi(app_version: str) -> dict:
    """生成 OpenAPI 3.0.3 文档（纯函数、无副作用；server 直接 json.dumps）。"""
    busy = {"409": _err("已有任务在跑（BusyError）——稍后重试，不排队")}
    bad = {"400": _err("参数/输入错误（JSON body 里 error.message 说明原因）")}
    forbidden = {"403": _err("Host/Origin 校验失败（只接受 127.0.0.1 / localhost 同源）")}
    not_found = {"404": _err("未知路由 / 资源不存在")}
    base_errors = {**bad, **forbidden, **not_found}
    paths = {
        "/health": {"get": _op(
            "health", "存活探测（WebView 启动前探活用）",
            tags=("meta",), responses={"200": _ok(
                _obj({"status": {"type": "string"}, "modelReady": {"type": "boolean"}}))})},
        "/api/openapi.json": {"get": _op(
            "openapi", "本文档", tags=("meta",),
            responses={"200": {"description": "OpenAPI 3.0.3 JSON"}})},
        "/api/status": {"get": _op(
            "getStatus", "后端状态（模型状态机 + 设备信息）", tags=("meta",),
            responses={"200": _ok(_obj({
                "appName": {"type": "string"}, "version": {"type": "string"},
                "modelState": {"type": "string", "enum": [
                    "absent", "downloading", "downloaded", "loading", "ready", "error"]},
                "modelDir": {"type": "string"}, "outDir": {"type": "string"},
                "modelError": {"type": "string", "nullable": True},
                "loadedDevice": {"type": "string", "nullable": True},
                "torch": {"type": "string", "nullable": True},
                "transformers": {"type": "string", "nullable": True},
                "cuda": {"type": "boolean"}, "cudaBuild": {"type": "string"},
                "cudaName": {"type": "string"}, "vramGb": {"type": "number"},
                "busy": {"type": "boolean"}, "busyLabel": {"type": "string"}}))})},
        "/api/settings": {
            "get": _op("getSettings", "读取设置", tags=("settings",),
                       responses={"200": _ok(_ref("SettingsPatch"))}),
            "post": _op("patchSettings", "改设置（JSON patch；任一键非法则整个补丁不落盘）",
                        tags=("settings",), body=_ref("SettingsPatch"),
                        responses={"200": _ok(_ref("SettingsPatch"), "返回更新后的完整设置"),
                                   "400": _err("取值非法（err.badValue）")}),
        },
        "/api/history": {"get": _op(
            "listHistory", "输出目录里最近的 .md/.txt 结果（含 E20 缩略图标记）",
            tags=("history",), responses={"200": _ok(_ref("HistoryList"))})},
        "/api/history-thumb": {"get": _op(
            "historyThumb", "历史条目的源图缩略图（E20）", tags=("history",),
            params=[_q("name", desc="历史文件名，如 报告.md")],
            responses={"200": {"description": "图片字节（image/jpeg 或 image/png）"},
                       "404": not_found["404"]})},
        "/api/output-asset": {"get": _op(
            "outputAsset", "结果里引用的提取图片（E15；只认输出目录内的图片后缀）",
            tags=("history",),
            params=[_q("path", desc="相对输出目录的路径，如 报告_assets/page1_img1.png")],
            responses={"200": {"description": "图片字节"},
                       "404": not_found["404"]})},
        "/api/events": {"get": _op(
            "events", "SSE：进度/状态推送（data: {event, payload}；含 job-progress）",
            tags=("meta",),
            responses={"200": {"description": "text/event-stream",
                               "content": {"text/event-stream": {"schema": {"type": "string"}}}}})},
        "/api/recognize": {"post": _op(
            "recognize", "识别（同步；multipart 上传 或 JSON {paths} 直读）",
            body=None, desc=(
                "两种请求体：① multipart/form-data，部件 files（可多）、prompt、mode；"
                "② application/json：{paths:[…], prompt, name, mode}（直读本机文件，不复制）。"
                "结果字段只增不改；长文档请在服务端设置 maxMergedPages。"),
            responses={"200": _ok({"oneOf": [_ref("RecognizeResult"), _ref("BatchResult")]},
                                  "merged → RecognizeResult；batch → BatchResult"),
                       **base_errors, **busy,
                       "500": _err("推理失败（见 logs/）")},
        )},
        "/api/jobs": {
            "get": _op("listJobs", "异步识别任务列表（摘要，不含结果正文）",
                       tags=("jobs",), responses={"200": _ok(_ref("JobList"))}),
            "post": _op("createJob", "创建异步识别任务（立即返回 jobId；忙时 409 不排队）",
                        tags=("jobs",), body=_ref("RecognizePathsRequest"),
                        desc=("与 /api/recognize 的 JSON 直读形式同构；识别在后台线程跑，"
                              "用 GET /api/jobs/{id} 轮询。同一时刻只有一个任务在跑。"),
                        responses={"200": _ok(_ref("JobCreated")), **base_errors, **busy}),
        },
        "/api/jobs/{id}": {"get": _op(
            "getJob", "任务状态/结果", tags=("jobs",),
            params=[{"name": "id", "in": "path", "required": True,
                     "schema": {"type": "string"}}],
            responses={"200": _ok(_ref("Job")), "404": not_found["404"]})},
        "/api/jobs/{id}/cancel": {"post": _op(
            "cancelJob", "取消任务（与 GUI 取消同一事件）", tags=("jobs",),
            params=[{"name": "id", "in": "path", "required": True,
                     "schema": {"type": "string"}}],
            responses={"200": _ok(_ref("Ok"), "已请求取消"), "404": not_found["404"]})},
        "/api/cancel": {"post": _op(
            "cancel", "取消当前任务", responses={"200": _ok(_ref("Ok"))})},
        "/api/scan-dir": {"post": _op(
            "scanDir", "列目录下可识别的文件（只回路径）", body=_ref("ScanDirRequest"),
            responses={"200": _ok(_ref("ScanDir")), "400": bad["400"]})},
        "/api/export-pdf": {"post": _op(
            "exportPdf", "导出可搜索 PDF（最近一次单 PDF 识别）",
            responses={"200": _ok(_ref("Ok")), "400": bad["400"]})},
        "/api/export-office": {"post": _op(
            "exportOffice", "导出 docx/xlsx（字节随响应返回，不写盘）",
            body=_ref("ExportOfficeRequest"),
            responses={"200": _ok(_ref("ExportOfficeResponse")), "400": bad["400"]})},
        "/api/download": {"post": _op(
            "startDownload", "开始下载模型（进度走 SSE dl-progress）",
            tags=("model",), responses={"200": _ok(_ref("Ok"))})},
        "/api/load": {"post": _op(
            "startLoad", "加载模型（进度走 SSE load-progress）", tags=("model",),
            responses={"200": _ok(_ref("Ok"))})},
        "/api/env": {"get": _op(
            "getEnv", "推理引擎组件状态（硬件检测 + 菜单）", tags=("model",),
            responses={"200": _ok(_obj({"ok": {"type": "boolean"},
                                        "selected": {"type": "string"},
                                        "recommended": {"type": "string"},
                                        "reason": {"type": "string"},
                                        "options": {"type": "array", "items": {"type": "object"}},
                                        "installed": {"type": "object", "nullable": True},
                                        "freeGb": {"type": "number", "nullable": True}}))})},
        "/api/env/download": {"post": _op(
            "downloadEnv", "下载并安装推理引擎组件", tags=("model",),
            body=_obj({"flavor": {"type": "string"}}, required=("flavor",)),
            responses={"200": _ok(_ref("Ok")), **busy})},
        "/api/env/set": {"post": _op(
            "setEnvFlavor", "记住选中的组件 flavor", tags=("model",),
            body=_obj({"flavor": {"type": "string"}}, required=("flavor",)),
            responses={"200": _ok(_ref("Ok"))})},
        "/api/env/cancel": {"post": _op(
            "cancelEnvDownload", "取消组件下载", tags=("model",),
            responses={"200": _ok(_ref("Ok"))})},
        "/api/history-read": {"post": _op(
            "readHistory", "读一条历史结果", tags=("history",),
            body=_obj({"name": {"type": "string"}}, required=("name",)),
            responses={"200": _ok(_ref("HistoryRead"))})},
        "/api/history-delete": {"post": _op(
            "deleteHistory", "删一条历史（连带删除其提取图片目录与缩略图）",
            tags=("history",),
            body=_obj({"name": {"type": "string"}}, required=("name",)),
            responses={"200": _ok(_ref("Ok"), "ok + recycled + removed")})},
        "/api/browse-folder": {"post": _op(
            "browseFolder", "原生「选择文件夹」对话框", tags=("desktop",),
            body=_obj({"start": {"type": "string"}, "title": {"type": "string"}}),
            responses={"200": _ok(_ref("Ok"))})},
        "/api/browse-file": {"post": _op(
            "browseFile", "原生「选择文件」对话框", tags=("desktop",),
            body=_obj({"start": {"type": "string"}, "title": {"type": "string"}}),
            responses={"200": _ok(_ref("Ok"))})},
        "/api/probe-python": {"post": _op(
            "probePython", "探测解释器的 torch/CUDA/transformers", tags=("desktop",),
            body=_obj({"path": {"type": "string"}}),
            responses={"200": _ok(_obj({"ok": {"type": "boolean"},
                                        "error": {"type": "string"}}))})},
        "/api/apply-python": {"post": _op(
            "applyPython", "保存 pythonPath 并以新解释器重启", tags=("desktop",),
            body=_obj({"path": {"type": "string"}}),
            responses={"200": _ok(_ref("Ok"))})},
        "/api/open-output": {"post": _op(
            "openOutputDir", "在资源管理器打开输出目录", tags=("desktop",),
            responses={"200": _ok(_ref("Ok"))})},
        "/api/shutdown": {"post": _op(
            "shutdown", "结束进程（取消任务、最多等 2s、硬退出）", tags=("desktop",),
            responses={"200": _ok(_ref("Ok"))})},
        "/api/window": {
            "get": _op("getWindowInfo", "自绘标题栏：是不是原生窗口 / 是否最大化", tags=("desktop",),
                       responses={"200": _ok(_ref("WindowInfo"))}),
            "post": _op("windowAction", "自绘标题栏：拖动 / 最小化 / 最大化 / 关闭（仅原生窗口；关闭走 WM_CLOSE，关窗拦截照常生效）",
                        tags=("desktop",), body=_ref("WindowAction"),
                        responses={"200": _ok(_ref("WindowActionResult"))}),
        },
    }
    return {
        "openapi": "3.0.3",
        "info": {
            "title": "OCRMiniTool local HTTP API",
            "version": API_VERSION,
            "description": (
                "OCRMiniTool 的本机接口。只绑定 127.0.0.1；所有 /api/* 请求校验 "
                "Host（127.0.0.1:PORT / localhost:PORT）与 Origin（同源），跨站"
                "请求与 DNS rebinding 一律 403。无鉴权：能发请求的本机进程等价于"
                "代码执行，加 token 没有实际收益（见 docs/拓展与优化探索报告.md §5.4）。"
                f"\n\n应用版本：{app_version}"),
            "license": {"name": "MIT"},
        },
        "servers": [{"url": "http://127.0.0.1:{port}/",
                     "description": "端口默认随机（启动时打印 / --port 固定）",
                     "variables": {"port": {"default": "8770"}}}],
        "tags": [
            {"name": "ocr"}, {"name": "jobs", "description": "E18 异步识别"},
            {"name": "settings"}, {"name": "history"}, {"name": "model"},
            {"name": "desktop"}, {"name": "meta"},
        ],
        "paths": paths,
        "components": {"schemas": _schemas()},
    }
