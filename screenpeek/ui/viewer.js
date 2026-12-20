(() => {
  "use strict";

  const params = new URLSearchParams(window.location.search);
  const sid = params.get("sid") || "";

  const canvas = document.getElementById("screen");
  const ctx = canvas.getContext("2d", { alpha: false, desynchronized: true });
  const card = document.getElementById("card");
  const overlay = document.getElementById("overlay");
  const overlayTitle = document.getElementById("overlay-title");
  const overlayMessage = document.getElementById("overlay-message");

  const btnOpenDevices = document.getElementById("btn-open-devices");
  const btnDevicesBack = document.getElementById("btn-devices-back");
  const devicesCount = document.getElementById("devices-count");
  const btnOverlayClose = document.getElementById("btn-overlay-close");
  const paneScreen = document.getElementById("pane-screen");
  const paneDevices = document.getElementById("pane-devices");

  const requestListEl = document.getElementById("request-list");
  const floatingRequestsEl = document.getElementById("floating-requests");
  const activeSessionsEl = document.getElementById("active-sessions");
  const floatingHostBarEl = document.getElementById("floating-host-bar");
  const devicesListEl = document.getElementById("devices-list");

  const permBanner = document.getElementById("perm-banner");
  const permDevNote = document.getElementById("perm-dev-note");
  const btnPermReset = document.getElementById("btn-perm-reset");
  const btnPermOpen = document.getElementById("btn-perm-open");

  const updateBanner = document.getElementById("update-banner");
  const updateTitle = document.getElementById("update-title");
  const updateAsset = document.getElementById("update-asset");
  const btnDoUpdate = document.getElementById("btn-do-update");

  const endedBanner = document.getElementById("ended-banner");
  const endedText = document.getElementById("ended-text");
  const errorBanner = document.getElementById("error-banner");
  const errorText = document.getElementById("error-text");

  const peerSection = document.getElementById("peer-section");
  const peerListEl = document.getElementById("peer-list");
  const quickForm = document.getElementById("quick-connect-form");
  const manualTargetInput = document.getElementById("manual-target");
  const btnSelfView = document.getElementById("btn-self-view");
  const btnOverlaySettings = document.getElementById("btn-overlay-settings");

  const footerStatus = document.getElementById("footer-status");
  const viewerToast = document.getElementById("viewer-toast");
  const btnVersion = document.getElementById("btn-version");
  const versionLabel = document.getElementById("version-label");
  const updateIndicator = document.getElementById("update-indicator");

  const statusDot = document.getElementById("status-dot");
  const peerNameEl = document.getElementById("peer-name");
  const encBadge = document.getElementById("enc-badge");
  const staticBadge = document.getElementById("static-badge");
  const metricFps = document.getElementById("metric-fps");
  const metricPing = document.getElementById("metric-ping");
  const metricEnc = document.getElementById("metric-enc");
  const metricRes = document.getElementById("metric-res");
  const monitorSelect = document.getElementById("monitor-select");
  const btnPin = document.getElementById("btn-pin");
  const btnPillPin = document.getElementById("btn-pill-pin");
  const btnFit = document.getElementById("btn-fit");
  const btnPause = document.getElementById("btn-pause");
  const iconPause = document.getElementById("icon-pause");
  const iconPlay = document.getElementById("icon-play");
  const btnSettings = document.getElementById("btn-settings");
  const btnClose = document.getElementById("btn-close");
  const statsPill = document.getElementById("stats-pill");
  const pillFps = document.getElementById("pill-fps");
  const pillPing = document.getElementById("pill-ping");
  const pillEnc = document.getElementById("pill-enc");
  const pillBackend = document.getElementById("pill-backend");
  const hintHotkey = document.getElementById("hint-hotkey");
  const hintExtra = document.getElementById("hint-extra");
  const resizeGrip = document.getElementById("resize-grip");

  const STATUS_TITLES = {
    disconnected: "Отключено",
    connecting: "Подключение",
    awaiting_approval: "Ожидание подтверждения",
    connected: "Подключено",
    paused: "Пауза",
    ended: "Сессия завершена",
    error: "Ошибка",
  };

  let currentState = null;
  let peers = [];
  let hostState = { pending_requests: [], active_sessions: [], devices: [] };
  let activeTab = "screen";
  let hasFrame = false;
  let lastFrameWidth = 0;
  let lastFrameHeight = 0;
  let localWs = null;
  let reconnectTimer = null;
  let hudPinned = true;
  let cachedCssW = 1;
  let cachedCssH = 1;
  let currentVersion = "0.1.7";
  let checkingUpdate = false;
  let installingUpdate = false;

  let decoding = false;
  let pendingBlob = null;
  let renderSessionId = 0;

  function api() {
    return window.pywebview && window.pywebview.api ? window.pywebview.api : null;
  }

  function showToast(text, isErr = false) {
    viewerToast.textContent = text || "";
    viewerToast.className = isErr ? "viewer-toast err" : "viewer-toast";
    if (text) {
      setTimeout(() => {
        if (viewerToast.textContent === text) viewerToast.textContent = "";
      }, 3200);
    }
  }

  function formatDuration(connectedAtSec) {
    const secs = Math.max(0, Math.floor(Date.now() / 1000 - Number(connectedAtSec || 0)));
    const h = Math.floor(secs / 3600);
    const m = Math.floor((secs % 3600) / 60);
    const s = secs % 60;
    const pad = (n) => String(n).padStart(2, "0");
    return h > 0 ? `${h}:${pad(m)}:${pad(s)}` : `${pad(m)}:${pad(s)}`;
  }

  function switchTab(tab) {
    activeTab = tab;
    const isScreen = tab === "screen";
    paneScreen.classList.toggle("hidden", !isScreen);
    paneDevices.classList.toggle("hidden", isScreen);
  }

  btnOpenDevices.addEventListener("click", () => switchTab("devices"));
  btnDevicesBack.addEventListener("click", () => switchTab("screen"));
  btnOverlayClose.addEventListener("click", () => {
    const a = api();
    if (a) a.hide_viewer();
  });

  function validateBlockMinutes(rawValue) {
    const parsed = Number(rawValue);
    if (!Number.isFinite(parsed) || parsed < 1 || parsed > 43200 || Math.floor(parsed) !== parsed) {
      showToast("Введите целое число от 1 до 43200 мин.", true);
      return null;
    }
    return parsed;
  }

  function clearFrame() {
    renderSessionId += 1;
    pendingBlob = null;
    hasFrame = false;
    lastFrameWidth = 0;
    lastFrameHeight = 0;
    resizeCanvasBuffer();
    ctx.fillStyle = "#05080f";
    ctx.fillRect(0, 0, canvas.width, canvas.height);

    metricFps.textContent = "-- к/с";
    metricPing.textContent = "-- мс";
    metricEnc.textContent = "enc --";
    metricRes.textContent = "--";
    pillFps.textContent = "-- fps";
    pillPing.textContent = "-- ms";
    pillEnc.textContent = "ENC --";
    pillBackend.textContent = "--";
    pillBackend.classList.remove("is-fallback");
    encBadge.classList.add("hidden");
    staticBadge.classList.add("hidden");
    monitorSelect.classList.add("hidden");
    monitorSelect.innerHTML = "";
    hintExtra.textContent = "";
    statsPill.classList.add("hidden");
  }

  function updateCachedCanvasSize() {
    const rect = canvas.getBoundingClientRect();
    cachedCssW = Math.max(1, rect.width);
    cachedCssH = Math.max(1, rect.height);
    resizeCanvasBuffer();
  }

  function resizeCanvasBuffer() {
    const dpr = Math.max(1, window.devicePixelRatio || 1);
    const w = Math.max(1, Math.round(cachedCssW * dpr));
    const h = Math.max(1, Math.round(cachedCssH * dpr));
    if (canvas.width !== w || canvas.height !== h) {
      canvas.width = w;
      canvas.height = h;
    }
  }

  function shortBackendLabel(backend) {
    const b = String(backend || "").toLowerCase();
    if (b === "screencapturekit") return "sck";
    if (!b || b === "idle") return "--";
    return b;
  }

  function drawBitmap(bitmap) {
    resizeCanvasBuffer();
    const cw = canvas.width;
    const ch = canvas.height;
    const bw = bitmap.width;
    const bh = bitmap.height;

    ctx.fillStyle = "#05080f";
    ctx.fillRect(0, 0, cw, ch);
    if (bw <= 0 || bh <= 0) return;

    const scale = Math.min(cw / bw, ch / bh);
    const dw = Math.round(bw * scale);
    const dh = Math.round(bh * scale);
    const dx = Math.floor((cw - dw) / 2);
    const dy = Math.floor((ch - dh) / 2);

    ctx.imageSmoothingEnabled = true;
    ctx.imageSmoothingQuality = "high";
    ctx.drawImage(bitmap, dx, dy, dw, dh);
    lastFrameWidth = bw;
    lastFrameHeight = bh;
    hasFrame = true;
  }

  function scheduleDecode(jpegBlob) {
    if (decoding) {
      pendingBlob = jpegBlob;
      return;
    }
    decoding = true;
    const mySid = renderSessionId;
    createImageBitmap(jpegBlob)
      .then((bitmap) => {
        try {
          if (mySid === renderSessionId) {
            drawBitmap(bitmap);
          }
        } finally {
          if (typeof bitmap.close === "function") bitmap.close();
        }
      })
      .catch(() => {})
      .finally(() => {
        decoding = false;
        if (pendingBlob && mySid === renderSessionId) {
          const next = pendingBlob;
          pendingBlob = null;
          scheduleDecode(next);
        } else {
          pendingBlob = null;
        }
      });
  }

  // ---------------- Incoming Requests & Active Host Sessions ----------------
  function buildRequestCard(req) {
    const cardEl = document.createElement("div");
    cardEl.className = "req-card";

    const head = document.createElement("div");
    head.className = "req-head";
    const info = document.createElement("div");
    const title = document.createElement("div");
    title.className = "req-title";
    title.textContent = `Запрос на просмотр: ${req.device_name || req.ip}`;
    const meta = document.createElement("div");
    meta.className = "req-meta";
    meta.textContent = `IP: ${req.ip || "—"}`;
    info.appendChild(title);
    info.appendChild(meta);

    const sessionsBadge = document.createElement("span");
    sessionsBadge.className = "req-sessions";
    sessionsBadge.textContent = `Общих сессий: ${req.session_count || 0}`;
    head.appendChild(info);
    head.appendChild(sessionsBadge);

    const trustRow = document.createElement("div");
    trustRow.className = "req-trust-row";
    const trustLabel = document.createElement("span");
    trustLabel.textContent = "Доверять:";
    const trustSelect = document.createElement("select");
    trustSelect.className = "req-select";
    for (const [val, label] of [
      ["0", "только сейчас"],
      ["15", "15 минут"],
      ["60", "1 час"],
      ["240", "4 часа"],
      ["1440", "24 часа"],
      ["custom", "вручную (мин)"],
    ]) {
      const opt = document.createElement("option");
      opt.value = val;
      opt.textContent = label;
      trustSelect.appendChild(opt);
    }
    const trustCustom = document.createElement("input");
    trustCustom.type = "number";
    trustCustom.min = "1";
    trustCustom.max = "43200";
    trustCustom.value = "60";
    trustCustom.className = "mini-num hidden";
    trustCustom.title = "Минут доверия";
    trustSelect.addEventListener("change", () => {
      trustCustom.classList.toggle("hidden", trustSelect.value !== "custom");
    });
    trustRow.appendChild(trustLabel);
    trustRow.appendChild(trustSelect);
    trustRow.appendChild(trustCustom);

    const actions = document.createElement("div");
    actions.className = "req-actions";

    const leftBtns = document.createElement("div");
    leftBtns.className = "req-btns-left";
    const btnApprove = document.createElement("button");
    btnApprove.type = "button";
    btnApprove.className = "btn btn-ok btn-compact";
    btnApprove.textContent = "Принять";
    btnApprove.addEventListener("click", () => {
      const mins = trustSelect.value === "custom"
        ? Math.max(0, parseFloat(trustCustom.value) || 0)
        : parseFloat(trustSelect.value) || 0;
      const a = api();
      if (a) a.approve_request(req.request_id, mins);
    });

    const btnDecline = document.createElement("button");
    btnDecline.type = "button";
    btnDecline.className = "btn btn-ghost btn-compact";
    btnDecline.textContent = "Отклонить";
    btnDecline.addEventListener("click", () => {
      const a = api();
      if (a) a.decline_request(req.request_id);
    });
    leftBtns.appendChild(btnApprove);
    leftBtns.appendChild(btnDecline);

    const blockGroup = document.createElement("div");
    blockGroup.className = "req-block-group";
    const blockLabel = document.createElement("span");
    blockLabel.className = "block-label";
    blockLabel.textContent = "Блокировка на:";
    const blockMins = document.createElement("input");
    blockMins.type = "number";
    blockMins.min = "1";
    blockMins.max = "43200";
    blockMins.step = "1";
    blockMins.value = "60";
    blockMins.className = "mini-num";
    blockMins.title = "Длительность блокировки в минутах (1–43200)";
    const blockUnit = document.createElement("span");
    blockUnit.className = "block-unit";
    blockUnit.textContent = "мин.";
    const btnBlock = document.createElement("button");
    btnBlock.type = "button";
    btnBlock.className = "btn btn-danger btn-compact";
    btnBlock.textContent = "Заблокировать";
    btnBlock.addEventListener("click", () => {
      const mins = validateBlockMinutes(blockMins.value);
      if (mins === null) return;
      const a = api();
      if (a) a.block_request(req.request_id, mins);
    });
    blockGroup.appendChild(blockLabel);
    blockGroup.appendChild(blockMins);
    blockGroup.appendChild(blockUnit);
    blockGroup.appendChild(btnBlock);

    actions.appendChild(leftBtns);

    cardEl.appendChild(head);
    cardEl.appendChild(trustRow);
    cardEl.appendChild(actions);
    cardEl.appendChild(blockGroup);
    return cardEl;
  }

  function buildActiveCard(session) {
    const row = document.createElement("div");
    row.className = "active-card";

    const info = document.createElement("div");
    info.className = "active-card-info";
    const dot = document.createElement("span");
    dot.className = "active-dot";
    const textWrap = document.createElement("div");
    const title = document.createElement("div");
    title.className = "active-title";
    title.textContent = `Подключён: ${session.device_name || "Клиент"} (${session.ip || "—"})`;
    const meta = document.createElement("div");
    meta.className = "active-meta";
    meta.dataset.connectedAt = String(session.connected_at || 0);
    meta.textContent = `Сессия: ${formatDuration(session.connected_at)}${session.paused ? " · пауза" : ""}`;
    textWrap.appendChild(title);
    textWrap.appendChild(meta);
    info.appendChild(dot);
    info.appendChild(textWrap);

    const btnDisconnect = document.createElement("button");
    btnDisconnect.type = "button";
    btnDisconnect.className = "btn btn-danger btn-compact";
    btnDisconnect.textContent = "Отключить";
    btnDisconnect.addEventListener("click", () => {
      const a = api();
      if (a) a.disconnect_client(session.client_id);
    });

    row.appendChild(info);
    row.appendChild(btnDisconnect);
    return row;
  }

  function renderHostState() {
    const pending = Array.isArray(hostState.pending_requests) ? hostState.pending_requests : [];
    const active = Array.isArray(hostState.active_sessions) ? hostState.active_sessions : [];
    const devices = Array.isArray(hostState.devices) ? hostState.devices : [];

    // Devices button count badge
    devicesCount.textContent = String(devices.length);
    devicesCount.classList.toggle("hidden", devices.length === 0);

    // Incoming requests (inside screen tab AND floating above video if overlay hidden)
    requestListEl.innerHTML = "";
    floatingRequestsEl.innerHTML = "";
    requestListEl.classList.toggle("hidden", pending.length === 0);
    const overlayShown = overlay.classList.contains("visible");
    floatingRequestsEl.classList.toggle("hidden", pending.length === 0 || overlayShown);
    for (const req of pending) {
      if (overlayShown) {
        requestListEl.appendChild(buildRequestCard(req));
      } else {
        floatingRequestsEl.appendChild(buildRequestCard(req));
      }
    }

    // Active sessions connected to THIS host
    activeSessionsEl.innerHTML = "";
    floatingHostBarEl.innerHTML = "";
    activeSessionsEl.classList.toggle("hidden", active.length === 0);
    floatingHostBarEl.classList.toggle("hidden", active.length === 0 || overlayShown);
    const targetActive = overlayShown ? activeSessionsEl : floatingHostBarEl;
    if (active.length > 1) {
      const hdr = document.createElement("div");
      hdr.className = "device-controls";
      const lbl = document.createElement("span");
      lbl.className = "section-label";
      lbl.textContent = `Активных подключений: ${active.length}`;
      const btnAll = document.createElement("button");
      btnAll.type = "button";
      btnAll.className = "btn btn-danger btn-compact";
      btnAll.textContent = "Отключить всех";
      btnAll.addEventListener("click", () => {
        const a = api();
        if (a) a.disconnect_all_clients();
      });
      hdr.appendChild(lbl);
      hdr.appendChild(btnAll);
      targetActive.appendChild(hdr);
    }
    for (const sess of active) {
      targetActive.appendChild(buildActiveCard(sess));
    }

    // Devices history tab
    devicesListEl.innerHTML = "";
    if (devices.length === 0) {
      const empty = document.createElement("div");
      empty.className = "devices-empty";
      empty.textContent = "Пока нет истории подключений. После первого запроса устройства появятся здесь.";
      devicesListEl.appendChild(empty);
      return;
    }

    for (const dev of devices) {
      const dCard = document.createElement("div");
      dCard.className = "device-card";

      const top = document.createElement("div");
      top.className = "device-top";
      const left = document.createElement("div");
      const name = document.createElement("div");
      name.className = "device-name";
      name.textContent = dev.device_name || dev.device_id;
      const meta = document.createElement("div");
      meta.className = "device-meta";
      meta.textContent = `${dev.last_ip || "—"} · Общих сессий: ${dev.session_count || 0}`;
      left.appendChild(name);
      left.appendChild(meta);

      const badge = document.createElement("span");
      badge.className = "status-badge";
      if (dev.status === "blocked") badge.classList.add("st-blocked");
      else if (dev.status === "trusted") badge.classList.add("st-trusted");
      else badge.classList.add("st-normal");
      badge.textContent = dev.status_label || "Обычный";
      top.appendChild(left);
      top.appendChild(badge);

      const controls = document.createElement("div");
      controls.className = "device-controls";

      if (dev.status === "blocked") {
        const btnUnblock = document.createElement("button");
        btnUnblock.type = "button";
        btnUnblock.className = "btn btn-ok btn-compact";
        btnUnblock.textContent = "Разблокировать";
        btnUnblock.addEventListener("click", () => {
          const a = api();
          if (a) a.unblock_device(dev.device_id);
        });
        controls.appendChild(btnUnblock);
      } else {
        const blockRow = document.createElement("div");
        blockRow.className = "device-block-row";
        const lbl = document.createElement("span");
        lbl.className = "block-label";
        lbl.textContent = "Блокировка на:";
        const minsInput = document.createElement("input");
        minsInput.type = "number";
        minsInput.min = "1";
        minsInput.max = "43200";
        minsInput.step = "1";
        minsInput.value = "60";
        minsInput.className = "mini-num";
        minsInput.title = "Длительность блокировки в минутах (1–43200)";
        const unit = document.createElement("span");
        unit.className = "block-unit";
        unit.textContent = "мин.";
        const btnBlock = document.createElement("button");
        btnBlock.type = "button";
        btnBlock.className = "btn btn-danger btn-compact";
        btnBlock.textContent = "Заблокировать";
        btnBlock.addEventListener("click", () => {
          const mins = validateBlockMinutes(minsInput.value);
          if (mins === null) return;
          const a = api();
          if (a) a.block_device(dev.device_id, mins);
        });
        blockRow.appendChild(lbl);
        blockRow.appendChild(minsInput);
        blockRow.appendChild(unit);
        blockRow.appendChild(btnBlock);
        controls.appendChild(blockRow);
      }

      if (dev.status === "trusted") {
        const btnUntrust = document.createElement("button");
        btnUntrust.type = "button";
        btnUntrust.className = "btn btn-ghost btn-compact";
        btnUntrust.textContent = "Сбросить доверие";
        btnUntrust.addEventListener("click", () => {
          const a = api();
          if (a) a.clear_trust(dev.device_id);
        });
        controls.appendChild(btnUntrust);
      }

      dCard.appendChild(top);
      dCard.appendChild(controls);
      devicesListEl.appendChild(dCard);
    }
  }

  // Живой таймер длительности активных сессий
  setInterval(() => {
    document.querySelectorAll(".active-meta[data-connected-at]").forEach((el) => {
      const ts = parseFloat(el.dataset.connectedAt || "0");
      if (ts > 0) {
        const paused = el.textContent.includes("пауза");
        el.textContent = `Сессия: ${formatDuration(ts)}${paused ? " · пауза" : ""}`;
      }
    });
  }, 1000);

  function applyPermissionState(perm) {
    if (!perm) return;
    const needsPerm = Boolean(perm.is_macos && !perm.granted);
    permBanner.classList.toggle("hidden", !needsPerm);
    permDevNote.classList.toggle("hidden", !(needsPerm && !perm.is_app_bundle));
  }

  function applyUpdateState(state, showFeedback) {
    if (!state) return;
    if (state.current_version) {
      currentVersion = state.current_version;
      versionLabel.textContent = `v${currentVersion}`;
    }
    const available = Boolean(state.ok && state.update_available && state.release);
    updateIndicator.classList.toggle("hidden", !available);
    updateBanner.classList.toggle("hidden", !available);

    if (available) {
      const rel = state.release;
      const ver = rel.display_version || rel.tag_name || "";
      updateTitle.textContent = `Доступна версия ${ver}`;
      updateAsset.textContent = rel.asset && rel.asset.name
        ? rel.asset.name
        : "Откроется страница релиза в браузере";
      if (showFeedback) showToast(`Найдено обновление ${ver}`);
      return;
    }

    if (!showFeedback) return;
    if (!state.ok) showToast(state.error || "Ошибка проверки обновлений", true);
    else showToast(`У вас актуальная версия v${currentVersion}`);
  }

  function renderPeers() {
    peerListEl.innerHTML = "";
    peerSection.classList.toggle("hidden", peers.length === 0);
    for (const peer of peers) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "peer-chip";

      const name = document.createElement("span");
      name.className = "peer-chip-name";
      name.textContent = peer.device_name || peer.host;

      const badges = document.createElement("span");
      badges.className = "peer-chip-badges";

      const addr = document.createElement("span");
      addr.className = "peer-addr";
      addr.textContent = `${peer.host}:${peer.port}`;
      badges.appendChild(addr);

      if (peer.platform) {
        const plat = document.createElement("span");
        plat.className = "peer-plat";
        plat.textContent = peer.platform;
        badges.appendChild(plat);
      }

      btn.appendChild(name);
      btn.appendChild(badges);
      btn.addEventListener("click", () => {
        const a = api();
        if (a) a.connect_target(peer.host, peer.port, false);
      });
      peerListEl.appendChild(btn);
    }
  }

  function renderMonitors(monitors, activeIdx) {
    if (!Array.isArray(monitors) || monitors.length <= 1) {
      monitorSelect.classList.add("hidden");
      return;
    }
    const existing = Array.from(monitorSelect.options).map((o) => `${o.value}:${o.text}`).join("|");
    const nextKey = monitors.map((m) => `${m.index}:${m.name}`).join("|");
    if (existing !== nextKey) {
      monitorSelect.innerHTML = "";
      for (const mon of monitors) {
        const opt = document.createElement("option");
        opt.value = String(mon.index);
        opt.textContent = mon.name || `Экран ${mon.index + 1}`;
        monitorSelect.appendChild(opt);
      }
    }
    monitorSelect.value = String(activeIdx || 0);
    monitorSelect.classList.remove("hidden");
  }

  function applyState(state) {
    currentState = state;
    if (typeof state.corner_radius === "number") {
      document.documentElement.style.setProperty("--corner-radius", `${state.corner_radius}px`);
    }
    if (typeof state.opacity === "number") card.style.opacity = String(state.opacity);
    if (typeof state.hud_pinned === "boolean") hudPinned = state.hud_pinned;
    if (state.version) {
      currentVersion = state.version;
      versionLabel.textContent = `v${currentVersion}`;
    }
    if (Array.isArray(state.peers)) {
      peers = state.peers;
      renderPeers();
    }
    if (state.host_state) {
      hostState = state.host_state;
    }

    const st = state.status || "disconnected";
    const sessionInactive = st === "disconnected" || st === "connecting" || st === "awaiting_approval" || st === "ended" || st === "error";
    if (sessionInactive && hasFrame) {
      clearFrame();
    }

    statusDot.className = "status-dot";
    if (st === "connected") statusDot.classList.add("dot-connected");
    else if (st === "connecting" || st === "awaiting_approval") statusDot.classList.add("dot-connecting");
    else if (st === "paused") statusDot.classList.add("dot-paused");
    else if (st === "error") statusDot.classList.add("dot-error");
    else statusDot.classList.add("dot-idle");
    statusDot.title = STATUS_TITLES[st] || st;

    peerNameEl.textContent = state.peer_name || "ScreenPeak";
    encBadge.classList.toggle("hidden", !state.encrypted || sessionInactive);
    staticBadge.classList.toggle("hidden", !(st === "connected" && state.is_static));

    const fpsLabel = st === "connected" ? `${Number(state.fps || 0).toFixed(0)} fps` : "-- fps";
    const pingLabel = st === "connected" && state.ping_ms > 0 ? `${Number(state.ping_ms).toFixed(1)} ms` : "-- ms";
    const encLabel = st === "connected" && state.encode_ms > 0 ? `ENC ${Number(state.encode_ms).toFixed(1)} ms` : "ENC --";
    const backendLabel = st === "connected" ? shortBackendLabel(state.capture_backend) : "--";

    metricFps.textContent = st === "connected" ? `${Number(state.fps || 0).toFixed(0)} к/с` : "-- к/с";
    metricPing.textContent = st === "connected" && state.ping_ms > 0 ? `${Number(state.ping_ms).toFixed(1)} мс` : "-- мс";
    metricEnc.textContent = st === "connected" && state.encode_ms > 0 ? `enc ${Number(state.encode_ms).toFixed(1)}` : "enc --";
    metricRes.textContent = st === "connected" && state.width && state.height ? `${state.width}×${state.height}` : "--";

    pillFps.textContent = fpsLabel;
    pillPing.textContent = pingLabel;
    pillEnc.textContent = encLabel;
    pillBackend.textContent = backendLabel;
    pillBackend.classList.toggle("is-fallback", backendLabel === "mss");
    statsPill.classList.toggle("hidden", sessionInactive);
    statsPill.classList.toggle("is-pinned", hudPinned);
    btnPin.classList.toggle("is-active", hudPinned);
    btnPin.setAttribute("aria-pressed", String(hudPinned));

    iconPause.classList.toggle("hidden", Boolean(state.paused));
    iconPlay.classList.toggle("hidden", !state.paused);

    renderMonitors(sessionInactive ? [] : (state.monitors || []), state.monitor_idx || 0);

    if (state.hotkey_display) {
      hintHotkey.textContent = `${state.hotkey_display} · Esc — скрыть`;
    }
    const extras = [];
    if (!sessionInactive) {
      if (state.capture_backend && state.capture_backend !== "idle") extras.push(shortBackendLabel(state.capture_backend));
      if (state.encoder_backend) extras.push(state.encoder_backend);
      if (state.bitrate_mbps > 0) extras.push(`${Number(state.bitrate_mbps).toFixed(2)} Мбит/с`);
      if (state.dropped_frames > 0) extras.push(`сброс ${state.dropped_frames}`);
    }
    hintExtra.textContent = extras.join(" · ");

    footerStatus.textContent = state.enable_encryption === false
      ? "Локальная сеть · без шифрования"
      : "Локальная сеть · X25519 + AES-256-GCM";

    overlay.classList.toggle("visible", sessionInactive || (!hasFrame && st !== "paused"));
    card.classList.toggle("force-hud", st === "paused");

    const errMsg = String(state.error_message || "").trim();
    const isPermErr = errMsg.toLowerCase().includes("запись экрана") || errMsg.toLowerCase().includes("screen recording");
    if (isPermErr) permBanner.classList.remove("hidden");

    const showEndedBanner = st === "ended";
    endedBanner.classList.toggle("hidden", !showEndedBanner);
    endedText.textContent = showEndedBanner ? (errMsg || "Сессия завершена принимающим компьютером.") : "";

    const showErrBanner = Boolean(errMsg && !isPermErr && st === "error");
    errorBanner.classList.toggle("hidden", !showErrBanner);
    errorText.textContent = showErrBanner ? errMsg : "";

    if (st === "awaiting_approval") {
      overlayTitle.textContent = "Ожидание подтверждения…";
      overlayMessage.textContent = `На ${state.peer_name || "удалённом ПК"} нужно нажать «Принять».`;
    } else if (st === "connecting") {
      overlayTitle.textContent = "Подключение…";
      overlayMessage.textContent = errMsg || state.peer_name || `${state.target_host}:${state.target_port}`;
    } else if (st === "ended") {
      overlayTitle.textContent = "Сессия завершена";
      overlayMessage.textContent = "Выберите устройство для нового подключения.";
    } else if (st === "error") {
      overlayTitle.textContent = "Подключение не выполнено";
      overlayMessage.textContent = isPermErr ? "Выдайте разрешение и повторите попытку." : "Попробуйте снова или проверьте устройство.";
    } else if (st === "connected" && !hasFrame) {
      overlayTitle.textContent = "Ожидание кадра…";
      overlayMessage.textContent = "Соединение установлено. Ожидаем первый кадр с экрана.";
    } else {
      overlayTitle.textContent = "ScreenPeak";
      overlayMessage.textContent = peers.length > 0
        ? "Выберите устройство в сети или введите IP вручную"
        : "Поиск устройств в сети… или введите IP:порт вручную";
    }

    renderHostState();
  }

  function connectLocalBridge() {
    if (localWs) {
      try { localWs.close(); } catch (_) {}
      localWs = null;
    }
    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const url = `${proto}//${window.location.host}/local-stream?sid=${encodeURIComponent(sid)}`;
    const ws = new WebSocket(url);
    ws.binaryType = "arraybuffer";

    ws.onmessage = (evt) => {
      if (typeof evt.data === "string") {
        try {
          const msg = JSON.parse(evt.data);
          if (msg.type === "state" && msg.state) {
            applyState(msg.state);
          } else if (msg.type === "peers" && Array.isArray(msg.peers)) {
            peers = msg.peers;
            renderPeers();
          } else if (msg.type === "host_state" && msg.host_state) {
            hostState = msg.host_state;
            renderHostState();
          } else if (msg.type === "permission" && msg.permission) {
            applyPermissionState(msg.permission);
          } else if (msg.type === "update" && msg.update_state) {
            applyUpdateState(msg.update_state, false);
          } else if (msg.type === "clear_frame") {
            clearFrame();
          }
        } catch (_) {}
        return;
      }

      const buf = evt.data;
      if (buf && buf.byteLength > 12) {
        const st = currentState ? currentState.status : "disconnected";
        if (st === "connected" || st === "paused") {
          const jpegSlice = new Uint8Array(buf, 12);
          scheduleDecode(new Blob([jpegSlice], { type: "image/jpeg" }));
        }
      }
    };

    ws.onclose = () => {
      if (!reconnectTimer) {
        reconnectTimer = setTimeout(() => {
          reconnectTimer = null;
          connectLocalBridge();
        }, 600);
      }
    };
    ws.onerror = () => { try { ws.close(); } catch (_) {} };
    localWs = ws;
  }

  function togglePinHud() {
    hudPinned = !hudPinned;
    statsPill.classList.toggle("is-pinned", hudPinned);
    btnPin.classList.toggle("is-active", hudPinned);
    btnPin.setAttribute("aria-pressed", String(hudPinned));
    const a = api();
    if (a) a.set_hud_pinned(hudPinned);
  }

  function recheckPermissionOnce() {
    const a = api();
    if (a && typeof a.check_screen_recording === "function") {
      a.check_screen_recording().then(applyPermissionState).catch(() => {});
    }
  }

  btnClose.addEventListener("click", () => { const a = api(); if (a) a.hide_viewer(); });
  btnPause.addEventListener("click", () => { const a = api(); if (a) a.toggle_pause(); });
  btnPin.addEventListener("click", togglePinHud);
  btnPillPin.addEventListener("click", togglePinHud);
  btnSettings.addEventListener("click", () => { const a = api(); if (a) a.open_settings(); });
  btnOverlaySettings.addEventListener("click", () => { const a = api(); if (a) a.open_settings(); });
  btnSelfView.addEventListener("click", () => { const a = api(); if (a) a.connect_self(); });
  btnFit.addEventListener("click", () => {
    const a = api();
    if (a && lastFrameWidth > 0 && lastFrameHeight > 0) a.fit_aspect_ratio(lastFrameWidth, lastFrameHeight);
  });

  btnPermReset.addEventListener("click", () => {
    const a = api();
    if (!a) return;
    btnPermReset.disabled = true;
    a.reset_and_request_screen_recording()
      .then((res) => {
        if (res && !res.ok) showToast(res.error || "Ошибка запроса доступа", true);
        else showToast("Запрос разрешения отправлен");
      })
      .catch((err) => showToast(`Ошибка: ${err}`, true))
      .finally(() => { btnPermReset.disabled = false; });
  });

  btnPermOpen.addEventListener("click", () => {
    const a = api();
    if (!a) return;
    a.open_screen_recording_settings()
      .then((res) => { if (res && !res.ok) showToast(res.error || "Не удалось открыть настройки", true); })
      .catch((err) => showToast(`Ошибка: ${err}`, true));
  });

  btnVersion.addEventListener("click", () => {
    const a = api();
    if (!a || checkingUpdate || installingUpdate) return;
    checkingUpdate = true;
    btnVersion.disabled = true;
    showToast("Проверка обновлений…");
    a.check_for_updates()
      .then((res) => applyUpdateState(res, true))
      .catch((err) => showToast(`Ошибка проверки: ${err}`, true))
      .finally(() => { checkingUpdate = false; btnVersion.disabled = false; });
  });

  btnDoUpdate.addEventListener("click", () => {
    const a = api();
    if (!a || installingUpdate) return;
    installingUpdate = true;
    btnDoUpdate.disabled = true;
    btnDoUpdate.textContent = "Загрузка…";
    a.install_update()
      .then((res) => {
        if (res && res.ok) {
          if (res.mode === "restart") showToast("Установка… приложение перезапустится");
          else {
            showToast(res.message || "Готово");
            installingUpdate = false; btnDoUpdate.disabled = false; btnDoUpdate.textContent = "Обновить";
          }
        } else {
          showToast((res && res.error) || "Ошибка обновления", true);
          installingUpdate = false; btnDoUpdate.disabled = false; btnDoUpdate.textContent = "Обновить";
        }
      })
      .catch((err) => {
        showToast(`Ошибка обновления: ${err}`, true);
        installingUpdate = false; btnDoUpdate.disabled = false; btnDoUpdate.textContent = "Обновить";
      });
  });

  monitorSelect.addEventListener("change", () => {
    const a = api();
    if (a) a.select_monitor(parseInt(monitorSelect.value, 10) || 0);
  });

  quickForm.addEventListener("submit", (e) => {
    e.preventDefault();
    const raw = manualTargetInput.value.trim();
    if (!raw) return;
    let host = raw;
    let port = 47821;
    const colon = raw.lastIndexOf(":");
    if (colon > 0 && !raw.endsWith("]")) {
      host = raw.slice(0, colon).trim();
      port = parseInt(raw.slice(colon + 1), 10) || 47821;
    }
    const a = api();
    if (a) a.connect_target(host, port, host === "127.0.0.1" || host === "localhost");
  });

  window.addEventListener("keydown", (e) => {
    if (document.activeElement && (document.activeElement.tagName === "INPUT" || document.activeElement.tagName === "SELECT")) {
      if (e.key === "Escape") document.activeElement.blur();
      return;
    }
    if (e.key === "Escape") { e.preventDefault(); const a = api(); if (a) a.hide_viewer(); }
    else if (e.code === "Space") { e.preventDefault(); const a = api(); if (a) a.toggle_pause(); }
  });

  window.addEventListener("focus", recheckPermissionOnce);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) recheckPermissionOnce(); });

  let resizing = false, resizeStartX = 0, resizeStartY = 0, resizeStartW = 0, resizeStartH = 0, resizeRaf = 0;
  resizeGrip.addEventListener("pointerdown", (e) => {
    e.preventDefault(); e.stopPropagation();
    resizing = true; resizeStartX = e.screenX; resizeStartY = e.screenY;
    resizeStartW = window.outerWidth || window.innerWidth; resizeStartH = window.outerHeight || window.innerHeight;
    resizeGrip.setPointerCapture(e.pointerId);
  });
  resizeGrip.addEventListener("pointermove", (e) => {
    if (!resizing) return;
    const nextW = Math.max(260, Math.round(resizeStartW + (e.screenX - resizeStartX)));
    const nextH = Math.max(160, Math.round(resizeStartH + (e.screenY - resizeStartY)));
    if (resizeRaf) cancelAnimationFrame(resizeRaf);
    resizeRaf = requestAnimationFrame(() => { const a = api(); if (a) a.resize_window(nextW, nextH); });
  });
  resizeGrip.addEventListener("pointerup", (e) => {
    if (!resizing) return; resizing = false;
    try { resizeGrip.releasePointerCapture(e.pointerId); } catch (_) {}
  });

  if (typeof ResizeObserver === "function") new ResizeObserver(() => updateCachedCanvasSize()).observe(canvas);
  window.addEventListener("resize", () => updateCachedCanvasSize());

  window.addEventListener("pywebviewready", () => {
    const a = api();
    if (!a) return;
    a.get_state().then(applyState).catch(() => {});
    if (typeof a.get_host_state === "function") {
      a.get_host_state().then((hs) => { hostState = hs; renderHostState(); }).catch(() => {});
    }
    if (typeof a.get_permission_state === "function") a.get_permission_state().then(applyPermissionState).catch(() => {});
    if (typeof a.get_update_state === "function") a.get_update_state().then((st) => applyUpdateState(st, false)).catch(() => {});
  });

  updateCachedCanvasSize();
  connectLocalBridge();
})();
