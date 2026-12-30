/* ============================================================
   bridge.js — 统一前端桥接层 window.OCRApi
   与 STTMiniTool 的 bridge.js 同构：
     • web  : 本机 HTTP（桌面 = 本机 server + WebView2/Edge）
              方法打 /api/*，进度经 SSE /api/events 推回
     • mock : 纯展示（file:// 或无后端，回范例数据供设计预览）
   ============================================================ */
(function () {
  "use strict";
  // 自绘标题栏（js/windowControls.js）经 getWindowInfo / windowAction 走 /api/window；
  // 非原生窗口（浏览器 / mock）回 native=false，顶栏不显示窗口按钮。

  // 文案：I18N 语言包就绪时用之；file:// 预览取不到语言包时回退中文原句
  const tr = (k, params, fb) =>
    (window.I18N && window.I18N.has(k)) ? window.I18N.t(k, params) : fb;

  // ── event bus ───────────────────────────────────────────
  const listeners = {};
  function on(ev, fn) { (listeners[ev] ||= new Set()).add(fn); return () => off(ev, fn); }
  function off(ev, fn) { listeners[ev]?.delete(fn); }
  function emit(ev, payload) { listeners[ev]?.forEach(fn => { try { fn(payload); } catch (e) { console.error(e); } }); }

  let MODE = "mock";
  const isHttp = () => location.protocol === "http:" || location.protocol === "https:";

  async function probeHttp() {
    try {
      const ctrl = new AbortController();
      const t = setTimeout(() => ctrl.abort(), 1500);
      const r = await fetch("/health", { signal: ctrl.signal });
      clearTimeout(t);
      return r.ok;
    } catch { return false; }
  }

  const ready = new Promise(resolve => {
    async function settle() {
      MODE = (isHttp() && await probeHttp()) ? "web" : "mock";
      console.info("[OCRApi] transport =", MODE);
      if (MODE === "web") connectSSE();
      resolve(MODE);
    }
    // 不等 window load：DOM 就绪即可探测后端。挂到 load 上会被外部样式表
    // （旧版曾引 Google Fonts）拖住，网络受限时首屏长时间空白、状态全挂。
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", () => setTimeout(settle, 0), { once: true });
    } else {
      setTimeout(settle, 0);
    }
  });

  function connectSSE() {
    try {
      const es = new EventSource("/api/events");
      // 断线重连后补拉一次状态：SSE 只在建立时由服务端推首帧 status，
      // 若那次首帧丢了（连接被重置），界面会一直停在旧状态。
      es.onopen = () => {
        apiGet("/api/status")
          .then(s => { if (s) emit("status", s); })
          .catch(() => { /* 后端仍不可达：等下一次重连 */ });
      };
      es.onmessage = e => {
        try { const m = JSON.parse(e.data); if (m && m.event) emit(m.event, m.payload); }
        catch { /* 心跳/注释行 */ }
      };
      es.onerror = () => { /* EventSource 自动重连 */ };
    } catch (e) { console.warn("[OCRApi] SSE 无法建立", e); }
  }

  async function apiGet(path) {
    const r = await fetch(path);
    if (!r.ok) {
      // 与 apiPost 同口径：优先取后端 {"error":{"message"}}，否则回 "HTTP N"
      let msg = "HTTP " + r.status;
      try { msg = (await r.json()).error?.message || msg; } catch {}
      throw new Error(msg);
    }
    return r.json();
  }
  async function apiPost(path, body) {
    const r = await fetch(path, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body || {}),
    });
    if (!r.ok) {
      let msg = "HTTP " + r.status;
      try { msg = (await r.json()).error?.message || msg; } catch {}
      throw new Error(msg);
    }
    return r.json();
  }

  const api = {
    on, off, _emit: emit,
    get mode() { return MODE; },
    ready,

    async getStatus() {
      if (MODE === "web") return apiGet("/api/status");
      return MOCK.status;
    },
    async getSettings() {
      if (MODE === "web") return apiGet("/api/settings");
      return MOCK.settings;
    },
    async setSettings(patch) {
      if (MODE === "web") return apiPost("/api/settings", patch);
      Object.assign(MOCK.settings, patch); return MOCK.settings;
    },
    async browseFolder(start) {
      // 文件夹对话框标题用当前界面语言（后端缺省时按其后端语言兜底）
      const title = tr("dlg.pickFolder", null, "选择文件夹");
      if (MODE === "web") {
        try { return await apiPost("/api/browse-folder", { start, title }); }
        catch (e) { return { ok: false, path: "", error: String(e) }; }
      }
      return { ok: false, path: "" };
    },
    async browseFile(start) {
      const title = tr("dlg.pickPython", null, "选择 Python 解释器");
      if (MODE === "web") {
        try { return await apiPost("/api/browse-file", { start, title }); }
        catch (e) { return { ok: false, path: "", error: String(e) }; }
      }
      return { ok: false, path: "" };
    },
    // 目录识别：扫描目录下可识别的图片/PDF（后端直接读盘，避免上传）
    // opts: {path, recursive?, maxFiles?, maxDepth?}
    async scanDir(opts) {
      const body = {
        path: (opts && opts.path) || "",
        recursive: opts && opts.recursive !== false,
        maxFiles: (opts && opts.maxFiles) || 200,
        maxDepth: (opts && opts.maxDepth) || 4,
      };
      if (MODE === "web") {
        try { return await apiPost("/api/scan-dir", body); }
        catch (e) { return { ok: false, files: [], count: 0, truncated: false, error: String(e) }; }
      }
      return { ok: false, files: [], count: 0, truncated: false, error: "mock" };
    },
    async probePython(path) {
      if (MODE === "web") { try { return await apiPost("/api/probe-python", { path }); } catch (e) { return { ok: false, error: String(e) }; } }
      return { ok: true, path, version: "3.12.0", torch: "2.13.0+cu128", transformers: "4.52.1", pywebview: "6.0", cuda: true, cudaName: "NVIDIA GeForce RTX (mock)", vramGb: 8.0, depsOk: true };
    },
    async applyPython(path) {
      if (MODE === "web") { try { return await apiPost("/api/apply-python", { path }); } catch (e) { return { ok: false, error: String(e) }; } }
      return { ok: false, error: "mock" };
    },
    async openOutputDir() {
      if (MODE === "web") {
        try { return await apiPost("/api/open-output", {}); }
        catch (e) { return { ok: false, error: String(e) }; }
      }
      return { ok: false };
    },
    // E8：把后端缓存的本轮识别版面块（blocks）导出为可搜索 PDF。
    // 与前端编辑稿无关；失败按 apiPost 口径返回 {ok:false,error}。
    async exportPdf() {
      if (MODE === "web") {
        try { return await apiPost("/api/export-pdf", {}); }
        catch (e) { return { ok: false, error: String(e) }; }
      }
      return { ok: false, error: "mock" };
    },
    // E9/E10：Word / Excel 由后端按识别 blocks 生成，前端只接收 base64 再本地下载。
    // fmt: "docx" | "xlsx"；失败按 apiPost 口径返回 {ok:false,error}。
    async exportOffice(fmt) {
      if (MODE === "web") {
        try { return await apiPost("/api/export-office", { fmt }); }
        catch (e) { return { ok: false, error: String(e) }; }
      }
      return { ok: false, error: "mock" };
    },
    async startDownload() {
      if (MODE === "web") return apiPost("/api/download", {});
      mockDownload(); return { ok: true };
    },
    async startLoad() {
      if (MODE === "web") return apiPost("/api/load", {});
      setTimeout(() => { emit("load-progress", { pct: 1, status: tr("load.done", null, "模型就绪") }); emit("status", { modelState: "ready" }); }, 1200);
      return { ok: true };
    },
    async getEnv() {
      // 推理引擎组件状态（含硬件检测，后端按需缓存外的实时数据）
      if (MODE === "web") return apiGet("/api/env");
      return { ok: true, selected: "cpu", recommended: "cpu", reason: "", options: [], installed: null, envDownloading: false };
    },
    // 自绘标题栏（原生 WebView 窗口）：顶栏的最小化 / 最大化 / 关闭 / 拖动。
    // 浏览器与 mock 没有原生窗口 → native=false，调用一律回 ok=false（页面不显示按钮）。
    async getWindowInfo() {
      if (MODE === "web") { try { return await apiGet("/api/window"); } catch (e) {} }
      return { native: false, maximized: false };
    },
    async windowAction(action, extra) {
      if (MODE !== "web") return { ok: false, native: false };
      return apiPost("/api/window", Object.assign({ action }, extra || {}));
    },
    async setEnvFlavor(flavor) {
      if (MODE === "web") return apiPost("/api/env/set", { flavor });
      return { ok: true, flavor, message: "mock" };
    },
    async startEnvDownload(flavor) {
      if (MODE === "web") return apiPost("/api/env/download", { flavor });
      return { ok: true };
    },
    async cancelEnvDownload() {
      if (MODE === "web") {
        try { await apiPost("/api/env/cancel", {}); return true; }
        catch (e) { console.warn("[OCRApi] cancel env download failed", e); return false; }
      }
      return true;
    },
    async cancel() {
      if (MODE === "web") {
        try {
          await apiPost("/api/cancel", {});
          return true;
        } catch (e) {
          console.warn("[OCRApi] cancel failed", e);
          return false;
        }
      }
      MOCK.cancelled = true; return true;
    },
    async listHistory() {
      if (MODE === "web") {
        try { return await apiGet("/api/history"); }
        catch (e) { return { items: [], error: String(e) }; }
      }
      return { items: [] };
    },
    async readHistory(name) {
      if (MODE === "web") { try { return await apiPost("/api/history-read", { name }); } catch (e) { return { ok: false, error: String(e) }; } }
      return { ok: false };
    },
    async deleteHistory(name) {
      if (MODE === "web") { try { return await apiPost("/api/history-delete", { name }); } catch (e) { return { ok: false, error: String(e) }; } }
      return { ok: false };
    },
    // opts: {files: [File], prompt, mode: "merged"|"batch"}
    async recognize(opts) {
      if (MODE === "web") return webRecognize(opts);
      return mockRecognize(opts);
    },
  };

  async function webRecognize(opts) {
    const files = opts.files || [];
    const paths = opts.paths || [];
    if (!files.length && !paths.length) {
      throw new Error(tr("mock.pickImage", null, "请先选择图片"));
    }
    let r;
    if (files.length) {
      // 上传链路（保持不变）：浏览器里的 File 对象走 multipart
      const fd = new FormData();
      for (const f of files) fd.append("files", f, f.name);
      if (opts.prompt) fd.append("prompt", opts.prompt);
      if (opts.mode) fd.append("mode", opts.mode);
      emit("progress", { pct: 2, status: tr("prog.uploading", null, "上传中…") });
      r = await fetch("/api/recognize", { method: "POST", body: fd });
    } else {
      // 目录识别：只给路径，交后端直接读取（不落上传临时目录）
      emit("progress", { pct: 2, status: tr("prog.reading", null, "读取文件…") });
      r = await fetch("/api/recognize", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          paths,
          prompt: opts.prompt || "",
          name: opts.name || "",
          mode: opts.mode || "",
        }),
      });
    }
    if (!r.ok) {
      let msg = "HTTP " + r.status;
      try { msg = (await r.json()).error?.message || msg; } catch {}
      throw new Error(msg);
    }
    return r.json();   // {mode, text, pages?, items?, outPath, elapsed, cancelled,
                       //  truncated?, pagesMismatch?, finishReason?, groups?, droppedBlocks?}
  }

  // ════════════════════════════════════════════════════════
  // mock：纯展示（file:// 直接打开 index.html 时的设计预览）
  // ════════════════════════════════════════════════════════
  const MOCK = {
    cancelled: false,
    status: {
      appName: "OCR MiniTool", version: "1.1.1", modelState: "ready",
      modelDir: "D:/OCRMiniTool/models/Unlimited-OCR-2", outDir: "D:/OCRMiniTool/outputs",
      modelError: null, loadedDevice: "cpu", devicePref: "auto", mirror: "",
      torch: "2.13.0+cpu", transformers: "4.52.1", cuda: false,
      cudaName: "", vramGb: 0, busy: false, busyLabel: "",
    },
    settings: {
      modelDir: "", mirror: "", devicePref: "auto", theme: "dark", scale: 100, lang: "zh",
      maxPageTokens: 4096, maxMergedPages: 20, cropMode: "auto", dropHeaders: false,
      languages: window.I18N ? window.I18N.LANGUAGES.slice() : [],
    },
  };
  const sleep = ms => new Promise(r => setTimeout(r, ms));

  async function mockRecognize(opts) {
    MOCK.cancelled = false;
    const batch = opts?.mode === "batch";
    const steps = [
      [8, tr("mock.uploaded", null, "上传完成")],
      [30, batch ? tr("mock.batch1", null, "批量识别 第 1/2 个：示例.png，已用时 5 秒")
                 : tr("mock.merged1", null, "识别中（gundam 模式），已用时 5 秒（CPU 推理较慢属正常）")],
      [62, batch ? tr("mock.batch2", null, "批量识别 第 2/2 个：示例2.png，已用时 14 秒")
                 : tr("mock.merged2", null, "识别中（gundam 模式），已用时 14 秒（CPU 推理较慢属正常）")],
      [94, tr("prog.recognizeDone", null, "识别完成")], [100, tr("prog.done", null, "完成")],
    ];
    for (const [pct, status] of steps) {
      if (MOCK.cancelled) throw new Error(tr("mock.cancelled", null, "已取消"));
      await sleep(500);
      emit("progress", { pct, status });
    }
    if (batch) {
      return {
        mode: "batch", cancelled: false, total: 2, done: 2, elapsed: 18.2,
        text: tr("mock.mergedPage", null, "示例结果"),
        items: [
          { name: tr("mock.sampleFile", null, "示例.png"), ok: true, text: tr("mock.batchText1", null, "## 示例标题\n\n这是**展示模式**的批量结果。"), chars: 20, elapsed: 8.4 },
          { name: tr("mock.sampleFile2", null, "示例2.png"), ok: true, text: tr("mock.batchText2", null, "第二张图的识别结果。"), chars: 10, elapsed: 9.1 },
        ],
      };
    }
    return {
      mode: "merged",
      text: tr("mock.mergedText", null, "# 示例识别结果\n\n这是**展示模式**的示例输出。"),
      pages: [tr("mock.mergedPage", null, "示例识别结果")],
      outPath: "outputs/example.md", elapsed: 21.4, cancelled: false,
    };
  }
  async function mockDownload() {
    for (let p = 0; p <= 100; p += 4) {
      await sleep(160);
      emit("dl-progress", {
        pct: p / 100,
        status: tr("mock.dlProgress", { done: (p * 66).toFixed(0) },
          `下载 model-00001-of-00002.safetensors…  ${(p * 66).toFixed(0)} / 6600 MB`),
      });
    }
    emit("status", { modelState: "downloaded" });
  }

  window.OCRApi = api;
})();
