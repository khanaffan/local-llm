#!/usr/bin/env node
/**
 * Serve a built web app (or index.html) on localhost, open it in headless Chrome
 * with WebGL/Metal enabled, capture a default-UI PNG screenshot, and record
 * canvas + console/page error diagnostics to JSON.
 *
 * Usage:
 *   node capture_snapshot.mjs <app_dir> <out_png> <out_json> [--wait-ms 2500]
 */
import fs from "node:fs";
import http from "node:http";
import net from "node:net";
import os from "node:os";
import path from "node:path";
import { spawn } from "node:child_process";

const MIME = {
  ".html": "text/html; charset=utf-8",
  ".js": "application/javascript; charset=utf-8",
  ".mjs": "application/javascript; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".json": "application/json; charset=utf-8",
  ".svg": "image/svg+xml",
  ".png": "image/png",
  ".jpg": "image/jpeg",
  ".jpeg": "image/jpeg",
  ".webp": "image/webp",
  ".woff2": "font/woff2",
  ".wasm": "application/wasm",
};

function findChrome() {
  const candidates = [
    process.env.CHROME_BIN,
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
  ].filter(Boolean);
  for (const p of candidates) {
    if (fs.existsSync(p)) return p;
  }
  throw new Error("No supported Chrome/Chromium binary found (set CHROME_BIN)");
}

function getFreePort() {
  return new Promise((resolve, reject) => {
    const srv = net.createServer();
    srv.unref();
    srv.on("error", reject);
    srv.listen(0, "127.0.0.1", () => {
      const { port } = srv.address();
      srv.close(() => resolve(port));
    });
  });
}

function startStaticServer(rootDir) {
  return new Promise((resolve, reject) => {
    const server = http.createServer((req, res) => {
      const reqPath = decodeURIComponent((req.url || "/").split("?")[0]);
      let filePath = path.join(rootDir, reqPath === "/" ? "index.html" : reqPath);
      if (!filePath.startsWith(rootDir)) {
        res.writeHead(403);
        res.end("Forbidden");
        return;
      }
      if (fs.existsSync(filePath) && fs.statSync(filePath).isDirectory()) {
        filePath = path.join(filePath, "index.html");
      }
      if (!fs.existsSync(filePath)) {
        res.writeHead(404);
        res.end("Not found");
        return;
      }
      const ext = path.extname(filePath).toLowerCase();
      res.writeHead(200, { "Content-Type": MIME[ext] || "application/octet-stream" });
      fs.createReadStream(filePath).pipe(res);
    });
    server.on("error", reject);
    server.listen(0, "127.0.0.1", () => {
      const { port } = server.address();
      resolve({ server, url: `http://127.0.0.1:${port}/` });
    });
  });
}

async function waitForDevTools(port, timeoutMs = 15000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      const resp = await fetch(`http://127.0.0.1:${port}/json/list`);
      if (resp.ok) {
        const targets = await resp.json();
        const page = targets.find((t) => t.type === "page" && t.webSocketDebuggerUrl);
        if (page) return page.webSocketDebuggerUrl;
      }
    } catch {
      // retry
    }
    await new Promise((r) => setTimeout(r, 150));
  }
  throw new Error(`Timed out waiting for Chrome DevTools on port ${port}`);
}

class CDPClient {
  constructor(wsUrl) {
    this.ws = new WebSocket(wsUrl);
    this.nextId = 1;
    this.pending = new Map();
    this.listeners = new Map();
    this.ready = new Promise((resolve, reject) => {
      this.ws.addEventListener("open", resolve, { once: true });
      this.ws.addEventListener("error", reject, { once: true });
    });
    this.ws.addEventListener("message", (ev) => {
      const msg = JSON.parse(ev.data.toString());
      if (msg.id && this.pending.has(msg.id)) {
        const { resolve, reject } = this.pending.get(msg.id);
        this.pending.delete(msg.id);
        if (msg.error) reject(new Error(msg.error.message || JSON.stringify(msg.error)));
        else resolve(msg.result);
      } else if (msg.method && this.listeners.has(msg.method)) {
        for (const fn of this.listeners.get(msg.method)) fn(msg.params || {});
      }
    });
  }

  on(method, fn) {
    if (!this.listeners.has(method)) this.listeners.set(method, []);
    this.listeners.get(method).push(fn);
  }

  send(method, params = {}) {
    const id = this.nextId++;
    return new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject });
      this.ws.send(JSON.stringify({ id, method, params }));
    });
  }

  close() {
    try {
      this.ws.close();
    } catch {
      // ignore
    }
  }
}

async function main() {
  const args = process.argv.slice(2);
  if (args.length < 3) {
    console.error("Usage: capture_snapshot.mjs <app_dir> <out_png> <out_json> [--wait-ms 2500]");
    process.exit(2);
  }
  const appDir = path.resolve(args[0]);
  const outPng = path.resolve(args[1]);
  const outJson = path.resolve(args[2]);
  let waitMs = 2500;
  const waitIdx = args.indexOf("--wait-ms");
  if (waitIdx !== -1 && args[waitIdx + 1]) waitMs = Number(args[waitIdx + 1]) || 2500;

  const distDir = path.join(appDir, "dist");
  const serveDir = fs.existsSync(path.join(distDir, "index.html")) ? distDir : appDir;
  if (!fs.existsSync(path.join(serveDir, "index.html"))) {
    const diag = { ok: false, error: `No index.html found in ${distDir} or ${appDir}` };
    fs.writeFileSync(outJson, JSON.stringify(diag, null, 2) + "\n");
    process.exit(1);
  }

  const chromeBin = findChrome();
  const { server, url } = await startStaticServer(serveDir);
  const debugPort = await getFreePort();
  const userDataDir = fs.mkdtempSync(path.join(os.tmpdir(), "horse-chrome-"));

  const chrome = spawn(
    chromeBin,
    [
      "--headless=new",
      `--remote-debugging-port=${debugPort}`,
      `--user-data-dir=${userDataDir}`,
      "--window-size=1280,800",
      "--enable-webgl",
      "--ignore-gpu-blocklist",
      "--use-gl=angle",
      "--use-angle=metal",
      "--no-first-run",
      "--no-default-browser-check",
      "about:blank",
    ],
    { stdio: ["ignore", "ignore", "pipe"] }
  );

  const consoleErrors = [];
  const pageErrors = [];
  let cdp = null;

  try {
    const wsUrl = await waitForDevTools(debugPort);
    cdp = new CDPClient(wsUrl);
    await cdp.ready;
    await cdp.send("Page.enable");
    await cdp.send("Runtime.enable");
    await cdp.send("Log.enable");
    await cdp.send("Emulation.setDeviceMetricsOverride", {
      width: 1280,
      height: 800,
      deviceScaleFactor: 1,
      mobile: false,
    });

    cdp.on("Runtime.consoleAPICalled", (p) => {
      if (p.type === "error") {
        const text = (p.args || []).map((a) => a.value ?? a.description ?? "").join(" ");
        consoleErrors.push(text);
      }
    });
    cdp.on("Runtime.exceptionThrown", (p) => {
      const desc = p.exceptionDetails?.exception?.description || p.exceptionDetails?.text || "Unknown exception";
      pageErrors.push(desc);
    });
    cdp.on("Log.entryAdded", (p) => {
      if (p.entry?.level === "error") consoleErrors.push(p.entry.text || "Log error");
    });

    const loadDone = new Promise((resolve) => {
      cdp.on("Page.loadEventFired", resolve);
      setTimeout(resolve, 10000);
    });
    await cdp.send("Page.navigate", { url });
    await loadDone;
    await new Promise((r) => setTimeout(r, waitMs));

    const probe = await cdp.send("Runtime.evaluate", {
      returnByValue: true,
      expression: `(() => {
        const canvases = [...document.querySelectorAll('canvas')];
        const c = canvases[0];
        const controls = document.querySelectorAll('button, input, select').length;
        return {
          title: document.title,
          canvasCount: canvases.length,
          canvasWidth: c ? c.clientWidth : 0,
          canvasHeight: c ? c.clientHeight : 0,
          controlCount: controls,
          bodyTextLen: (document.body?.innerText || '').trim().length,
        };
      })()`,
    });
    const ui = probe?.result?.value || {};

    const shot = await cdp.send("Page.captureScreenshot", { format: "png" });
    fs.mkdirSync(path.dirname(outPng), { recursive: true });
    fs.writeFileSync(outPng, Buffer.from(shot.data, "base64"));

    const diag = {
      ok: ui.canvasCount > 0 && ui.canvasWidth > 0 && ui.canvasHeight > 0 && pageErrors.length === 0,
      servedFrom: serveDir,
      url,
      screenshot: outPng,
      ui,
      consoleErrors,
      pageErrors,
    };
    fs.mkdirSync(path.dirname(outJson), { recursive: true });
    fs.writeFileSync(outJson, JSON.stringify(diag, null, 2) + "\n");
    console.log(JSON.stringify(diag));
  } finally {
    if (cdp) cdp.close();
    chrome.kill("SIGTERM");
    await new Promise((r) => setTimeout(r, 300));
    try {
      chrome.kill("SIGKILL");
    } catch {
      // ignore
    }
    server.close();
    fs.rmSync(userDataDir, { recursive: true, force: true });
  }
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
