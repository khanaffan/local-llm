(() => {
  "use strict";

  const REASONING_INSTRUCTION =
    "Answer the question using the following format:\n" +
    "<think>\nYour step-by-step reasoning.\n</think>\n" +
    "Write your final answer immediately after the </think> tag.";

  const DEFAULT_SYSTEM_PROMPT =
    "You are NVIDIA Cosmos-Reason2, a physical-AI vision reasoning assistant. " +
    "Observe visual evidence carefully, reason about physical dynamics, spatial layout, " +
    "and temporal causality, and be honest when details are unclear.";

  const PRESETS = [
    {
      id: "physical",
      title: "Physical & Spatial",
      desc: "Analyze objects, geometry, physics, and stability",
      prompt: "Analyze the physical scene: identify the key objects, their spatial relationships, and any notable physical dynamics or stability constraints.",
    },
    {
      id: "video",
      title: "Video Action Timeline",
      desc: "Chronological events across extracted frames",
      prompt: "Describe what happens chronologically across these video frames, noting key actions, transitions, and cause-and-effect.",
    },
    {
      id: "grounding",
      title: "2D Object Grounding",
      desc: "Detect objects with bounding-box overlays",
      prompt:
        'Detect the main objects in the image and return a JSON array of objects with "label" and "bbox_2d" ([x1, y1, x2, y2] in 0-1000 normalized coordinates).',
    },
    {
      id: "robotics",
      title: "Robotics & Affordance",
      desc: "Grasp targets, obstacles, and next-step plan",
      prompt: "From a robotics manipulation perspective, identify graspable targets, obstacles, and propose a safe step-by-step action plan.",
    },
    {
      id: "safety",
      title: "Safety & Hazards",
      desc: "Spot collisions, unsafe states, or failure modes",
      prompt: "Evaluate this scene for physical safety hazards, potential failure modes, and recommended mitigations.",
    },
    {
      id: "general",
      title: "General Vision Chat",
      desc: "Open-ended multimodal conversation",
      prompt: "",
    },
  ];

  const BBOX_COLORS = [
    "#76b900", "#2dd4bf", "#f59e0b", "#38bdf8", "#f472b6", "#a78bfa", "#fb7185",
  ];

  const state = {
    modelId: "local-cosmos2",
    cosmosReady: false,
    activePreset: "physical",
    pendingMedia: [], // { id, dataUrl, label, width, height, kind }
    messages: [],     // { role, text, media: [...], reasoning, answer, usage, timings, error }
    streaming: false,
    abortController: null,
    webcamStream: null,
  };

  const $ = (id) => document.getElementById(id);
  const els = {
    sidebar: $("sidebar"),
    statusDot: $("status-dot"),
    statusText: $("status-text"),
    statusMeta: $("status-meta"),
    btnRefreshStatus: $("btn-refresh-status"),
    btnSwitchCosmos: $("btn-switch-cosmos"),
    chkReasoning: $("chk-reasoning"),
    presetList: $("preset-list"),
    emptyPresets: $("empty-presets"),
    selMaxDim: $("sel-max-dim"),
    selVideoFrames: $("sel-video-frames"),
    rngTemp: $("rng-temp"),
    valTemp: $("val-temp"),
    rngTopP: $("rng-top-p"),
    valTopP: $("val-top-p"),
    inpMaxTokens: $("inp-max-tokens"),
    txtSystem: $("txt-system"),
    badgeModel: $("badge-model"),
    badgeCtx: $("badge-ctx"),
    btnToggleSidebar: $("btn-toggle-sidebar"),
    btnExport: $("btn-export"),
    btnClear: $("btn-clear"),
    chatFeed: $("chat-feed"),
    emptyState: $("empty-state"),
    mediaTray: $("media-tray"),
    videoProgress: $("video-progress"),
    btnAddImage: $("btn-add-image"),
    btnAddVideo: $("btn-add-video"),
    btnWebcam: $("btn-webcam"),
    fileImage: $("file-image"),
    fileVideo: $("file-video"),
    promptInput: $("prompt-input"),
    btnSend: $("btn-send"),
    btnStop: $("btn-stop"),
    dropOverlay: $("drop-overlay"),
    lightbox: $("lightbox"),
    lightboxImg: $("lightbox-img"),
    lightboxCaption: $("lightbox-caption"),
    lightboxClose: $("lightbox-close"),
    webcamModal: $("webcam-modal"),
    webcamVideo: $("webcam-video"),
    webcamCapture: $("webcam-capture"),
    webcamClose: $("webcam-close"),
  };

  function escapeHtml(str) {
    return str
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function renderMarkdown(text) {
    if (!text) return "";
    const codeBlocks = [];
    let safe = escapeHtml(text).replace(/```([a-zA-Z0-9_-]*)\n([\s\S]*?)```/g, (_, lang, code) => {
      const idx = codeBlocks.length;
      codeBlocks.push(`<pre><code>${code.trimEnd()}</code></pre>`);
      return `\u0000CODEBLOCK_${idx}\u0000`;
    });

    const lines = safe.split("\n");
    const out = [];
    let inList = false;

    for (const rawLine of lines) {
      const line = rawLine.trimEnd();
      if (/^\u0000CODEBLOCK_\d+\u0000$/.test(line.trim())) {
        if (inList) { out.push("</ul>"); inList = false; }
        out.push(line.trim());
        continue;
      }
      const hMatch = line.match(/^(#{1,3})\s+(.+)$/);
      if (hMatch) {
        if (inList) { out.push("</ul>"); inList = false; }
        const lvl = hMatch[1].length;
        out.push(`<h${lvl}>${formatInline(hMatch[2])}</h${lvl}>`);
        continue;
      }
      const liMatch = line.match(/^[-*]\s+(.+)$/);
      if (liMatch) {
        if (!inList) { out.push("<ul>"); inList = true; }
        out.push(`<li>${formatInline(liMatch[1])}</li>`);
        continue;
      }
      if (inList) { out.push("</ul>"); inList = false; }
      if (line.trim() === "") {
        continue;
      }
      out.push(`<p>${formatInline(line)}</p>`);
    }
    if (inList) out.push("</ul>");

    let html = out.join("\n");
    codeBlocks.forEach((block, idx) => {
      html = html.replace(`\u0000CODEBLOCK_${idx}\u0000`, block);
    });
    return html;
  }

  function formatInline(s) {
    return s
      .replace(/`([^`]+)`/g, "<code>$1</code>")
      .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
      .replace(/\*([^*]+)\*/g, "<em>$1</em>");
  }

  function splitThinkTags(rawText) {
    if (!rawText) return { reasoning: "", answer: "", inThink: false };
    const openIdx = rawText.indexOf("<think>");
    if (openIdx === -1) {
      return { reasoning: "", answer: rawText, inThink: false };
    }
    const afterOpen = rawText.slice(openIdx + 7);
    const closeIdx = afterOpen.indexOf("</think>");
    if (closeIdx === -1) {
      return {
        reasoning: afterOpen.trimStart(),
        answer: rawText.slice(0, openIdx).trim(),
        inThink: true,
      };
    }
    const reasoning = afterOpen.slice(0, closeIdx).trim();
    const before = rawText.slice(0, openIdx).trim();
    const after = afterOpen.slice(closeIdx + 8).trim();
    const answer = [before, after].filter(Boolean).join("\n\n");
    return { reasoning, answer, inThink: false };
  }

  function extractBoundingBoxes(text) {
    if (!text) return [];
    const boxes = [];
    const jsonBlocks = [];
    const fenced = text.matchAll(/```(?:json)?\s*([\s\S]*?)```/gi);
    for (const m of fenced) jsonBlocks.push(m[1]);
    jsonBlocks.push(text);

    for (const candidate of jsonBlocks) {
      const start = candidate.indexOf("[");
      const end = candidate.lastIndexOf("]");
      if (start !== -1 && end > start) {
        try {
          const parsed = JSON.parse(candidate.slice(start, end + 1));
          if (Array.isArray(parsed)) {
            for (const item of parsed) {
              const coords = item && (item.bbox_2d || item.box_2d || item.bbox);
              if (Array.isArray(coords) && coords.length === 4 && coords.every((n) => typeof n === "number")) {
                boxes.push({
                  label: String(item.label || item.name || item.category || "object"),
                  coords,
                });
              }
            }
          }
          if (boxes.length > 0) return boxes;
        } catch {
          // fall through to regex parser
        }
      }
    }
    return boxes;
  }

  function renderBboxOverlay(imageDataUrl, boxes) {
    const wrap = document.createElement("div");
    wrap.className = "bbox-wrap";
    const canvas = document.createElement("canvas");
    const caption = document.createElement("div");
    caption.className = "bbox-caption";
    caption.textContent = `Detected ${boxes.length} region${boxes.length === 1 ? "" : "s"} (0-1000 normalized)`;

    const img = new Image();
    img.onload = () => {
      const maxW = 680;
      const scale = Math.min(1, maxW / img.width);
      canvas.width = Math.round(img.width * scale);
      canvas.height = Math.round(img.height * scale);
      const ctx = canvas.getContext("2d");
      ctx.drawImage(img, 0, 0, canvas.width, canvas.height);

      const maxCoord = Math.max(...boxes.flatMap((b) => b.coords));
      const norm = maxCoord <= 1.01 ? 1 : 1000;

      boxes.forEach((box, idx) => {
        const color = BBOX_COLORS[idx % BBOX_COLORS.length];
        const [x1, y1, x2, y2] = box.coords;
        const rx = (x1 / norm) * canvas.width;
        const ry = (y1 / norm) * canvas.height;
        const rw = ((x2 - x1) / norm) * canvas.width;
        const rh = ((y2 - y1) / norm) * canvas.height;

        ctx.strokeStyle = color;
        ctx.lineWidth = 2.5;
        ctx.strokeRect(rx, ry, rw, rh);

        ctx.font = "600 12px -apple-system, BlinkMacSystemFont, sans-serif";
        const textW = ctx.measureText(box.label).width + 10;
        const ly = Math.max(18, ry);
        ctx.fillStyle = color;
        ctx.fillRect(rx, ly - 18, textW, 18);
        ctx.fillStyle = "#08100a";
        ctx.fillText(box.label, rx + 5, ly - 5);
      });
    };
    img.src = imageDataUrl;

    canvas.addEventListener("click", () => {
      openLightbox(canvas.toDataURL("image/png"), caption.textContent);
    });

    wrap.appendChild(canvas);
    wrap.appendChild(caption);
    return wrap;
  }

  function resizeImageToDataUrl(imgOrVideo, width, height, maxDim) {
    const scale = Math.min(1, maxDim / Math.max(width, height));
    const w = Math.max(1, Math.round(width * scale));
    const h = Math.max(1, Math.round(height * scale));
    const canvas = document.createElement("canvas");
    canvas.width = w;
    canvas.height = h;
    const ctx = canvas.getContext("2d");
    ctx.drawImage(imgOrVideo, 0, 0, w, h);
    return { dataUrl: canvas.toDataURL("image/jpeg", 0.88), width: w, height: h };
  }

  async function addImageFile(file) {
    const maxDim = Number(els.selMaxDim.value) || 1024;
    const url = URL.createObjectURL(file);
    try {
      const img = await new Promise((resolve, reject) => {
        const el = new Image();
        el.onload = () => resolve(el);
        el.onerror = () => reject(new Error(`Could not decode image: ${file.name}`));
        el.src = url;
      });
      const { dataUrl, width, height } = resizeImageToDataUrl(img, img.naturalWidth, img.naturalHeight, maxDim);
      state.pendingMedia.push({
        id: `${Date.now()}-${Math.random().toString(36).slice(2, 7)}`,
        dataUrl,
        label: file.name || `${width}x${height}`,
        width,
        height,
        kind: "image",
      });
      renderMediaTray();
    } finally {
      URL.revokeObjectURL(url);
    }
  }

  async function addVideoFile(file) {
    const frameCount = Number(els.selVideoFrames.value) || 8;
    const maxDim = Number(els.selMaxDim.value) || 1024;
    const url = URL.createObjectURL(file);
    els.videoProgress.classList.remove("hidden");
    els.videoProgress.textContent = `Loading video "${file.name}"...`;

    const video = document.createElement("video");
    video.muted = true;
    video.playsInline = true;
    video.preload = "auto";
    video.src = url;

    try {
      await new Promise((resolve, reject) => {
        video.onloadedmetadata = () => resolve();
        video.onerror = () => reject(new Error(`Browser cannot decode video "${file.name}"`));
      });

      const duration = Number.isFinite(video.duration) && video.duration > 0 ? video.duration : 1;
      const timestamps = [];
      for (let i = 0; i < frameCount; i++) {
        const t = frameCount === 1 ? 0 : (i / (frameCount - 1)) * Math.max(0, duration - 0.05);
        timestamps.push(t);
      }

      for (let i = 0; i < timestamps.length; i++) {
        const t = timestamps[i];
        els.videoProgress.textContent = `Extracting frame ${i + 1}/${timestamps.length} (${t.toFixed(1)}s)...`;
        await new Promise((resolve, reject) => {
          const onSeeked = () => {
            video.removeEventListener("seeked", onSeeked);
            video.removeEventListener("error", onErr);
            resolve();
          };
          const onErr = () => {
            video.removeEventListener("seeked", onSeeked);
            video.removeEventListener("error", onErr);
            reject(new Error("Failed seeking video frame"));
          };
          video.addEventListener("seeked", onSeeked);
          video.addEventListener("error", onErr);
          video.currentTime = t;
        });

        const { dataUrl, width, height } = resizeImageToDataUrl(
          video,
          video.videoWidth || 640,
          video.videoHeight || 360,
          maxDim
        );
        state.pendingMedia.push({
          id: `${Date.now()}-${i}-${Math.random().toString(36).slice(2, 6)}`,
          dataUrl,
          label: `${t.toFixed(1)}s`,
          width,
          height,
          kind: "video-frame",
        });
      }
      renderMediaTray();
    } catch (err) {
      alert(err instanceof Error ? err.message : String(err));
    } finally {
      els.videoProgress.classList.add("hidden");
      els.videoProgress.textContent = "";
      URL.revokeObjectURL(url);
    }
  }

  function renderMediaTray() {
    els.mediaTray.innerHTML = "";
    if (state.pendingMedia.length === 0) {
      els.mediaTray.classList.add("hidden");
      return;
    }
    els.mediaTray.classList.remove("hidden");
    for (const item of state.pendingMedia) {
      const card = document.createElement("div");
      card.className = "tray-item";

      const img = document.createElement("img");
      img.src = item.dataUrl;
      img.alt = item.label;
      img.addEventListener("click", () => openLightbox(item.dataUrl, `${item.label} (${item.width}x${item.height})`));

      const tag = document.createElement("span");
      tag.className = "tray-item-tag";
      tag.textContent = item.label.length > 14 ? item.label.slice(0, 12) + "..." : item.label;

      const rm = document.createElement("button");
      rm.className = "tray-item-remove";
      rm.textContent = "×";
      rm.title = "Remove";
      rm.addEventListener("click", () => {
        state.pendingMedia = state.pendingMedia.filter((m) => m.id !== item.id);
        renderMediaTray();
      });

      card.appendChild(img);
      card.appendChild(tag);
      card.appendChild(rm);
      els.mediaTray.appendChild(card);
    }
  }

  function openLightbox(src, caption) {
    els.lightboxImg.src = src;
    els.lightboxCaption.textContent = caption || "";
    els.lightbox.classList.remove("hidden");
  }

  function closeLightbox() {
    els.lightbox.classList.add("hidden");
    els.lightboxImg.src = "";
  }

  async function refreshStatus() {
    els.statusDot.className = "status-dot unknown";
    els.statusText.textContent = "Checking...";
    try {
      const resp = await fetch("/api/status");
      const data = await resp.json();
      if (!data.reachable) {
        state.cosmosReady = false;
        els.statusDot.className = "status-dot err";
        els.statusText.textContent = "Server offline";
        els.statusMeta.textContent = data.error || `Cannot reach ${data.upstream}`;
        els.btnSwitchCosmos.textContent = "Start cosmos2";
        els.btnSwitchCosmos.classList.remove("hidden");
        return;
      }
      if (data.cosmos_ready) {
        state.cosmosReady = true;
        state.modelId = data.cosmos_model_id || "local-cosmos2";
        els.statusDot.className = "status-dot ok";
        els.statusText.textContent = "Cosmos-Reason2 ready";
        els.statusMeta.textContent = `${data.upstream}`;
        els.badgeModel.textContent = state.modelId;
        if (data.context_length) {
          els.badgeCtx.textContent = `${Math.round(data.context_length / 1024)}k ctx`;
          els.badgeCtx.classList.remove("hidden");
        }
        els.btnSwitchCosmos.classList.add("hidden");
      } else {
        state.cosmosReady = false;
        els.statusDot.className = "status-dot warn";
        els.statusText.textContent = "Other model loaded";
        els.statusMeta.textContent = `Active: ${(data.active_models || []).join(", ") || "none"}`;
        els.btnSwitchCosmos.textContent = "Switch to cosmos2";
        els.btnSwitchCosmos.classList.remove("hidden");
      }
    } catch (err) {
      state.cosmosReady = false;
      els.statusDot.className = "status-dot err";
      els.statusText.textContent = "UI backend error";
      els.statusMeta.textContent = String(err);
    }
  }

  async function switchToCosmos() {
    els.btnSwitchCosmos.disabled = true;
    const prevLabel = els.btnSwitchCosmos.textContent;
    els.btnSwitchCosmos.textContent = "Loading cosmos2...";
    try {
      const resp = await fetch("/api/switch-cosmos", { method: "POST" });
      const data = await resp.json();
      if (!resp.ok) {
        alert((data.error && data.error.message) || "Failed to switch to cosmos2");
      }
    } catch (err) {
      alert(String(err));
    } finally {
      els.btnSwitchCosmos.disabled = false;
      els.btnSwitchCosmos.textContent = prevLabel;
      await refreshStatus();
    }
  }

  function renderPresets() {
    els.presetList.innerHTML = "";
    els.emptyPresets.innerHTML = "";
    for (const preset of PRESETS) {
      const makeBtn = () => {
        const btn = document.createElement("button");
        btn.className = "preset-btn" + (state.activePreset === preset.id ? " active" : "");
        btn.innerHTML = `<div class="preset-btn-title">${escapeHtml(preset.title)}</div><div class="preset-btn-desc">${escapeHtml(preset.desc)}</div>`;
        btn.addEventListener("click", () => {
          state.activePreset = preset.id;
          if (preset.prompt) {
            els.promptInput.value = preset.prompt;
            autoGrowPrompt();
          }
          els.promptInput.focus();
          renderPresets();
          els.sidebar.classList.remove("open");
        });
        return btn;
      };
      els.presetList.appendChild(makeBtn());
      els.emptyPresets.appendChild(makeBtn());
    }
  }

  function buildApiMessages() {
    const apiMessages = [];
    const sysParts = [];
    const sysText = els.txtSystem.value.trim();
    if (sysText) sysParts.push(sysText);
    if (els.chkReasoning.checked) sysParts.push(REASONING_INSTRUCTION);
    if (sysParts.length > 0) {
      apiMessages.push({ role: "system", content: sysParts.join("\n\n") });
    }

    for (const msg of state.messages) {
      if (msg.role === "user") {
        if (msg.media && msg.media.length > 0) {
          const parts = [];
          const hasVideoFrames = msg.media.some((m) => m.kind === "video-frame");
          if (hasVideoFrames) {
            const labels = msg.media.map((m) => m.label).join(", ");
            parts.push({ type: "text", text: `Video frames sampled at timestamps: ${labels}` });
          }
          for (const m of msg.media) {
            parts.push({ type: "image_url", image_url: { url: m.dataUrl } });
          }
          if (msg.text) {
            parts.push({ type: "text", text: msg.text });
          }
          apiMessages.push({ role: "user", content: parts });
        } else {
          apiMessages.push({ role: "user", content: msg.text });
        }
      } else if (msg.role === "assistant" && !msg.error) {
        const content = msg.rawContent || msg.answer || "";
        if (content) {
          apiMessages.push({ role: "assistant", content });
        }
      }
    }
    return apiMessages;
  }

  function findLastUserImage(beforeIndex) {
    for (let i = beforeIndex; i >= 0; i--) {
      const m = state.messages[i];
      if (m.role === "user" && m.media && m.media.length > 0) {
        return m.media[m.media.length - 1].dataUrl;
      }
    }
    return null;
  }

  function renderChat() {
    const hasMessages = state.messages.length > 0;
    els.emptyState.classList.toggle("hidden", hasMessages);
    for (const node of Array.from(els.chatFeed.querySelectorAll(".msg"))) {
      node.remove();
    }

    state.messages.forEach((msg, idx) => {
      const wrapper = document.createElement("div");
      wrapper.className = `msg ${msg.role}` + (msg.error ? " error" : "");
      const bubble = document.createElement("div");
      bubble.className = "msg-bubble";

      if (msg.role === "user") {
        if (msg.media && msg.media.length > 0) {
          const mediaRow = document.createElement("div");
          mediaRow.className = "msg-media";
          for (const m of msg.media) {
            const wrap = document.createElement("div");
            wrap.className = "msg-thumb-wrap";
            const img = document.createElement("img");
            img.src = m.dataUrl;
            img.alt = m.label;
            const lbl = document.createElement("span");
            lbl.className = "msg-thumb-label";
            lbl.textContent = m.label;
            wrap.addEventListener("click", () => openLightbox(m.dataUrl, `${m.label} (${m.width}x${m.height})`));
            wrap.appendChild(img);
            wrap.appendChild(lbl);
            mediaRow.appendChild(wrap);
          }
          bubble.appendChild(mediaRow);
        }
        if (msg.text) {
          const textDiv = document.createElement("div");
          textDiv.className = "answer-content";
          textDiv.innerHTML = renderMarkdown(msg.text);
          bubble.appendChild(textDiv);
        }
      } else {
        if (msg.reasoning) {
          const details = document.createElement("details");
          details.className = "think-box" + (msg.isThinking ? " streaming" : "");
          if (msg.isThinking) details.open = true;
          const summary = document.createElement("summary");
          summary.textContent = msg.isThinking ? "Reasoning..." : "Reasoning";
          const content = document.createElement("div");
          content.className = "think-content";
          content.textContent = msg.reasoning;
          details.appendChild(summary);
          details.appendChild(content);
          bubble.appendChild(details);
        }

        const answerDiv = document.createElement("div");
        answerDiv.className = "answer-content";
        if (msg.answer) {
          answerDiv.innerHTML = renderMarkdown(msg.answer);
        } else if (msg.isStreaming && !msg.reasoning) {
          answerDiv.innerHTML = "<p><em>Waiting for Cosmos...</em></p>";
        }
        bubble.appendChild(answerDiv);

        if (!msg.isStreaming && msg.answer) {
          const boxes = extractBoundingBoxes(msg.answer);
          const refImg = boxes.length > 0 ? findLastUserImage(idx - 1) : null;
          if (boxes.length > 0 && refImg) {
            bubble.appendChild(renderBboxOverlay(refImg, boxes));
          }
        }

        if (!msg.isStreaming && (msg.usage || msg.timings || msg.answer)) {
          const meta = document.createElement("div");
          meta.className = "msg-meta";
          const parts = [];
          if (msg.usage) {
            parts.push(`prompt ${msg.usage.prompt_tokens ?? "?"}`);
            parts.push(`out ${msg.usage.completion_tokens ?? "?"}`);
          }
          if (msg.timings && typeof msg.timings.predicted_per_second === "number") {
            parts.push(`${msg.timings.predicted_per_second.toFixed(1)} tok/s`);
          }
          const left = document.createElement("span");
          left.textContent = parts.join(" · ");
          const copyBtn = document.createElement("button");
          copyBtn.className = "icon-btn";
          copyBtn.textContent = "Copy";
          copyBtn.addEventListener("click", () => {
            navigator.clipboard.writeText(msg.answer || msg.rawContent || "").then(() => {
              copyBtn.textContent = "Copied";
              setTimeout(() => { copyBtn.textContent = "Copy"; }, 1200);
            });
          });
          meta.appendChild(left);
          meta.appendChild(copyBtn);
          bubble.appendChild(meta);
        }
      }

      wrapper.appendChild(bubble);
      els.chatFeed.appendChild(wrapper);
    });

    els.chatFeed.scrollTop = els.chatFeed.scrollHeight;
  }

  async function sendMessage() {
    if (state.streaming) return;
    const text = els.promptInput.value.trim();
    const media = state.pendingMedia.slice();
    if (!text && media.length === 0) return;

    state.messages.push({ role: "user", text, media });
    state.pendingMedia = [];
    els.promptInput.value = "";
    autoGrowPrompt();
    renderMediaTray();

    const assistantMsg = {
      role: "assistant",
      reasoning: "",
      answer: "",
      rawContent: "",
      usage: null,
      timings: null,
      isStreaming: true,
      isThinking: false,
      error: false,
    };
    state.messages.push(assistantMsg);
    renderChat();

    state.streaming = true;
    els.btnSend.classList.add("hidden");
    els.btnStop.classList.remove("hidden");
    state.abortController = new AbortController();

    const payload = {
      model: state.modelId,
      messages: buildApiMessages(),
      temperature: Number(els.rngTemp.value),
      top_p: Number(els.rngTopP.value),
      max_tokens: Number(els.inpMaxTokens.value) || 2048,
      stream: true,
      stream_options: { include_usage: true },
    };

    let reasoningFieldAccum = "";
    let contentFieldAccum = "";

    try {
      const resp = await fetch("/api/v1/chat/completions", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
        signal: state.abortController.signal,
      });

      if (!resp.ok) {
        const errText = await resp.text();
        let errMsg = `HTTP ${resp.status}`;
        try {
          const parsed = JSON.parse(errText);
          errMsg = (parsed.error && parsed.error.message) || errText;
        } catch {
          if (errText) errMsg = errText;
        }
        throw new Error(errMsg);
      }

      const reader = resp.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";

      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        const lines = buffer.split("\n");
        buffer = lines.pop() || "";

        for (const rawLine of lines) {
          const line = rawLine.trim();
          if (!line.startsWith("data:")) continue;
          const dataStr = line.slice(5).trim();
          if (!dataStr || dataStr === "[DONE]") continue;
          let chunk;
          try {
            chunk = JSON.parse(dataStr);
          } catch {
            continue;
          }
          if (chunk.usage) assistantMsg.usage = chunk.usage;
          if (chunk.timings) assistantMsg.timings = chunk.timings;

          const choice = chunk.choices && chunk.choices[0];
          const delta = choice && choice.delta;
          if (!delta) continue;

          if (typeof delta.reasoning_content === "string" && delta.reasoning_content) {
            reasoningFieldAccum += delta.reasoning_content;
          }
          if (typeof delta.content === "string" && delta.content) {
            contentFieldAccum += delta.content;
          }

          if (reasoningFieldAccum) {
            assistantMsg.reasoning = reasoningFieldAccum;
            assistantMsg.answer = contentFieldAccum;
            assistantMsg.isThinking = !contentFieldAccum;
          } else {
            const split = splitThinkTags(contentFieldAccum);
            assistantMsg.reasoning = split.reasoning;
            assistantMsg.answer = split.answer;
            assistantMsg.isThinking = split.inThink;
          }
          assistantMsg.rawContent = contentFieldAccum;
          renderChat();
        }
      }
    } catch (err) {
      if (err && err.name === "AbortError") {
        if (!assistantMsg.answer && !assistantMsg.reasoning) {
          assistantMsg.answer = "_Generation stopped._";
        }
      } else {
        assistantMsg.error = true;
        assistantMsg.answer = `**Error:** ${err instanceof Error ? err.message : String(err)}`;
      }
    } finally {
      assistantMsg.isStreaming = false;
      assistantMsg.isThinking = false;
      state.streaming = false;
      state.abortController = null;
      els.btnSend.classList.remove("hidden");
      els.btnStop.classList.add("hidden");
      renderChat();
    }
  }

  function autoGrowPrompt() {
    els.promptInput.style.height = "auto";
    els.promptInput.style.height = Math.min(180, els.promptInput.scrollHeight) + "px";
  }

  async function handleFiles(fileList) {
    const files = Array.from(fileList || []);
    for (const file of files) {
      if (file.type.startsWith("video/")) {
        await addVideoFile(file);
      } else if (file.type.startsWith("image/")) {
        await addImageFile(file);
      }
    }
  }

  async function openWebcam() {
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      alert("Camera access is not available in this browser context.");
      return;
    }
    try {
      state.webcamStream = await navigator.mediaDevices.getUserMedia({ video: true });
      els.webcamVideo.srcObject = state.webcamStream;
      els.webcamModal.classList.remove("hidden");
    } catch (err) {
      alert(`Could not open camera: ${err instanceof Error ? err.message : String(err)}`);
    }
  }

  function closeWebcam() {
    if (state.webcamStream) {
      for (const track of state.webcamStream.getTracks()) track.stop();
      state.webcamStream = null;
    }
    els.webcamVideo.srcObject = null;
    els.webcamModal.classList.add("hidden");
  }

  function captureWebcam() {
    const v = els.webcamVideo;
    if (!v.videoWidth) return;
    const maxDim = Number(els.selMaxDim.value) || 1024;
    const { dataUrl, width, height } = resizeImageToDataUrl(v, v.videoWidth, v.videoHeight, maxDim);
    state.pendingMedia.push({
      id: `${Date.now()}-${Math.random().toString(36).slice(2, 6)}`,
      dataUrl,
      label: `camera ${width}x${height}`,
      width,
      height,
      kind: "image",
    });
    renderMediaTray();
    closeWebcam();
  }

  function exportChat() {
    const blob = new Blob([JSON.stringify({ model: state.modelId, messages: state.messages }, null, 2)], {
      type: "application/json",
    });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `cosmos-chat-${new Date().toISOString().slice(0, 19).replace(/[:T]/g, "-")}.json`;
    a.click();
    URL.revokeObjectURL(url);
  }

  function init() {
    els.txtSystem.value = DEFAULT_SYSTEM_PROMPT;
    renderPresets();
    refreshStatus();

    els.btnRefreshStatus.addEventListener("click", refreshStatus);
    els.btnSwitchCosmos.addEventListener("click", switchToCosmos);
    els.btnToggleSidebar.addEventListener("click", () => els.sidebar.classList.toggle("open"));

    els.rngTemp.addEventListener("input", () => { els.valTemp.textContent = els.rngTemp.value; });
    els.rngTopP.addEventListener("input", () => { els.valTopP.textContent = els.rngTopP.value; });

    els.btnAddImage.addEventListener("click", () => els.fileImage.click());
    els.btnAddVideo.addEventListener("click", () => els.fileVideo.click());
    els.btnWebcam.addEventListener("click", openWebcam);

    els.fileImage.addEventListener("change", async (e) => {
      await handleFiles(e.target.files);
      e.target.value = "";
    });
    els.fileVideo.addEventListener("change", async (e) => {
      await handleFiles(e.target.files);
      e.target.value = "";
    });

    els.promptInput.addEventListener("input", autoGrowPrompt);
    els.promptInput.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        sendMessage();
      }
    });
    els.promptInput.addEventListener("paste", async (e) => {
      const items = e.clipboardData && e.clipboardData.items;
      if (!items) return;
      const files = [];
      for (const item of items) {
        if (item.kind === "file") {
          const f = item.getAsFile();
          if (f) files.push(f);
        }
      }
      if (files.length > 0) {
        e.preventDefault();
        await handleFiles(files);
      }
    });

    els.btnSend.addEventListener("click", sendMessage);
    els.btnStop.addEventListener("click", () => {
      if (state.abortController) state.abortController.abort();
    });

    els.btnClear.addEventListener("click", () => {
      if (state.streaming && state.abortController) state.abortController.abort();
      state.messages = [];
      renderChat();
    });
    els.btnExport.addEventListener("click", exportChat);

    els.lightboxClose.addEventListener("click", closeLightbox);
    els.lightbox.addEventListener("click", (e) => {
      if (e.target === els.lightbox) closeLightbox();
    });

    els.webcamClose.addEventListener("click", closeWebcam);
    els.webcamCapture.addEventListener("click", captureWebcam);

    let dragDepth = 0;
    window.addEventListener("dragenter", (e) => {
      e.preventDefault();
      dragDepth++;
      els.dropOverlay.classList.remove("hidden");
    });
    window.addEventListener("dragover", (e) => e.preventDefault());
    window.addEventListener("dragleave", () => {
      dragDepth = Math.max(0, dragDepth - 1);
      if (dragDepth === 0) els.dropOverlay.classList.add("hidden");
    });
    window.addEventListener("drop", async (e) => {
      e.preventDefault();
      dragDepth = 0;
      els.dropOverlay.classList.add("hidden");
      if (e.dataTransfer && e.dataTransfer.files) {
        await handleFiles(e.dataTransfer.files);
      }
    });

    window.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        closeLightbox();
        closeWebcam();
      }
    });
  }

  init();
})();
