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

  const permBanner = document.getElementById("perm-banner");
  const permDevNote = document.getElementById("perm-dev-note");
  const btnPermReset = document.getElementById("btn-perm-reset");
  const btnPermOpen = document.getElementById("btn-perm-open");

  const updateBanner = document.getElementById("update-banner");
  const updateTitle = document.getElementById("update-title");
  const updateAsset = document.getElementById("update-asset");
  const btnDoUpdate = document.getElementById("btn-do-update");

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
    connected: "Подключено",
    paused: "Пауза",
    error: "Ошибка",
  };

  let currentState = null;
  let peers = [];
  let hasFrame = false;
  let lastFrameWidth = 0;
  let lastFrameHeight = 0;
  let localWs = null;
  let reconnectTimer = null;
  let hudPinned = true;
  let cachedCssW = 1;
  let cachedCssH = 1;
  let currentVersion = "0.1.4";
  let checkingUpdate = false;
  let installingUpdate = false;

  // Клиентский backpressure (drop-oldest), пока createImageBitmap декодирует кадр.
  let decoding = false;
  let pendingBlob = null;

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
    createImageBitmap(jpegBlob)
      .then((bitmap) => {
        try {
          drawBitmap(bitmap);
        } finally {
          if (typeof bitmap.close === "function") bitmap.close();
        }
      })
      .catch(() => {})
      .finally(() => {
        decoding = false;
        if (pendingBlob) {
          const next = pendingBlob;
          pendingBlob = null;
          scheduleDecode(next);
        }
      });
  }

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
    if (!state.ok) {
      showToast(state.error || "Ошибка проверки обновлений", true);
    } else {
      showToast(`У вас актуальная версия v${currentVersion}`);
    }
  }

  function renderPeers() {
    peerListEl.innerHTML = "";
    peerSection.classList.toggle("hidden", peers.length === 0);
    const myFp = currentState ? currentState.fingerprint : "";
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

      if (peer.fingerprint) {
        const match = myFp && peer.fingerprint === myFp;
        const keyBadge = document.createElement("span");
        keyBadge.className = match ? "peer-key peer-key-ok" : "peer-key peer-key-warn";
        keyBadge.textContent = match ? "✓" : "!";
        keyBadge.title = match ? "Ключи совпадают" : "Ключ не совпадает";
        badges.appendChild(keyBadge);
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
    if (typeof state.opacity === "number") {
      card.style.opacity = String(state.opacity);
    }
    if (typeof state.hud_pinned === "boolean") {
      hudPinned = state.hud_pinned;
    }
    if (state.version) {
      currentVersion = state.version;
      versionLabel.textContent = `v${currentVersion}`;
    }
    if (Array.isArray(state.peers)) {
      peers = state.peers;
      renderPeers();
    }

    const st = state.status || "disconnected";
    statusDot.className = "status-dot";
    if (st === "connected") statusDot.classList.add("dot-connected");
    else if (st === "connecting") statusDot.classList.add("dot-connecting");
    else if (st === "paused") statusDot.classList.add("dot-paused");
    else if (st === "error") statusDot.classList.add("dot-error");
    else statusDot.classList.add("dot-idle");
    statusDot.title = STATUS_TITLES[st] || st;

    peerNameEl.textContent = state.peer_name || "ScreenPeak";
    encBadge.classList.toggle("hidden", !state.encrypted);
    staticBadge.classList.toggle("hidden", !(st === "connected" && state.is_static));

    const fpsLabel = st === "connected" ? `${Number(state.fps || 0).toFixed(0)} fps` : "-- fps";
    const pingLabel = state.ping_ms > 0 ? `${Number(state.ping_ms).toFixed(1)} ms` : "-- ms";
    const encLabel = state.encode_ms > 0 ? `ENC ${Number(state.encode_ms).toFixed(1)} ms` : "ENC --";
    const backendLabel = shortBackendLabel(state.capture_backend);

    metricFps.textContent = st === "connected" ? `${Number(state.fps || 0).toFixed(0)} к/с` : "-- к/с";
    metricPing.textContent = state.ping_ms > 0 ? `${Number(state.ping_ms).toFixed(1)} мс` : "-- мс";
    metricEnc.textContent = state.encode_ms > 0 ? `enc ${Number(state.encode_ms).toFixed(1)}` : "enc --";
    metricRes.textContent = state.width && state.height ? `${state.width}×${state.height}` : "--";

    pillFps.textContent = fpsLabel;
    pillPing.textContent = pingLabel;
    pillEnc.textContent = encLabel;
    pillBackend.textContent = backendLabel;
    pillBackend.classList.toggle("is-fallback", backendLabel === "mss");
    statsPill.classList.toggle("hidden", st === "disconnected");
    statsPill.classList.toggle("is-pinned", hudPinned);
    btnPin.classList.toggle("is-active", hudPinned);
    btnPin.setAttribute("aria-pressed", String(hudPinned));

    iconPause.classList.toggle("hidden", Boolean(state.paused));
    iconPlay.classList.toggle("hidden", !state.paused);

    renderMonitors(state.monitors || [], state.monitor_idx || 0);

    if (state.hotkey_display) {
      hintHotkey.textContent = `${state.hotkey_display} · Esc — скрыть`;
    }
    const extras = [];
    if (state.capture_backend && state.capture_backend !== "idle") extras.push(shortBackendLabel(state.capture_backend));
    if (state.encoder_backend) extras.push(state.encoder_backend);
    if (state.bitrate_mbps > 0) extras.push(`${Number(state.bitrate_mbps).toFixed(2)} Мбит/с`);
    if (state.dropped_frames > 0) extras.push(`сброс ${state.dropped_frames}`);
    hintExtra.textContent = extras.join(" · ");

    footerStatus.textContent = state.enable_encryption === false
      ? "Локальная сеть · без шифрования"
      : "Локальная сеть · AES-256-GCM";

    const showOverlay = st === "disconnected" || st === "connecting" || st === "error";
    if (st === "disconnected") hasFrame = false;
    overlay.classList.toggle("visible", showOverlay || (!hasFrame && st !== "paused"));
    card.classList.toggle("force-hud", st === "paused" || st === "error");

    const errMsg = String(state.error_message || "").trim();
    const isPermErr = errMsg.toLowerCase().includes("запись экрана") || errMsg.toLowerCase().includes("screen recording");
    if (isPermErr) {
      permBanner.classList.remove("hidden");
    }

    const showErrBanner = Boolean(errMsg && !isPermErr);
    errorBanner.classList.toggle("hidden", !showErrBanner);
    errorText.textContent = showErrBanner ? errMsg : "";

    if (st === "connecting") {
      overlayTitle.textContent = "Подключение…";
      overlayMessage.textContent = state.peer_name || `${state.target_host}:${state.target_port}`;
    } else if (st === "error") {
      overlayTitle.textContent = "Ошибка потока";
      overlayMessage.textContent = isPermErr ? "Выдайте разрешение и повторите подключение." : "Проверьте адрес, порт и секретный ключ.";
    } else if (st === "connected" && !hasFrame) {
      overlayTitle.textContent = "Ожидание кадра…";
      overlayMessage.textContent = "Соединение установлено. Ожидаем первый кадр с экрана.";
    } else {
      overlayTitle.textContent = "ScreenPeak";
      overlayMessage.textContent = peers.length > 0
        ? "Выберите устройство в сети или введите IP вручную"
        : "Поиск устройств в сети… или введите IP:порт вручную";
    }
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
          } else if (msg.type === "permission" && msg.permission) {
            applyPermissionState(msg.permission);
          } else if (msg.type === "update" && msg.update_state) {
            applyUpdateState(msg.update_state, false);
          }
        } catch (_) {}
        return;
      }

      const buf = evt.data;
      if (buf && buf.byteLength > 12) {
        const jpegSlice = new Uint8Array(buf, 12);
        scheduleDecode(new Blob([jpegSlice], { type: "image/jpeg" }));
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

    ws.onerror = () => {
      try { ws.close(); } catch (_) {}
    };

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

  // Действия UI
  btnClose.addEventListener("click", () => {
    const a = api();
    if (a) a.hide_viewer();
  });

  btnPause.addEventListener("click", () => {
    const a = api();
    if (a) a.toggle_pause();
  });

  btnPin.addEventListener("click", togglePinHud);
  btnPillPin.addEventListener("click", togglePinHud);

  btnSettings.addEventListener("click", () => {
    const a = api();
    if (a) a.open_settings();
  });

  btnOverlaySettings.addEventListener("click", () => {
    const a = api();
    if (a) a.open_settings();
  });

  btnSelfView.addEventListener("click", () => {
    const a = api();
    if (a) a.connect_self();
  });

  btnFit.addEventListener("click", () => {
    const a = api();
    if (a && lastFrameWidth > 0 && lastFrameHeight > 0) {
      a.fit_aspect_ratio(lastFrameWidth, lastFrameHeight);
    }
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
      .then((res) => {
        if (res && !res.ok) showToast(res.error || "Не удалось открыть настройки", true);
      })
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
      .finally(() => {
        checkingUpdate = false;
        btnVersion.disabled = false;
      });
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
          if (res.mode === "restart") {
            showToast("Установка… приложение перезапустится");
          } else {
            showToast(res.message || "Готово");
            installingUpdate = false;
            btnDoUpdate.disabled = false;
            btnDoUpdate.textContent = "Обновить";
          }
        } else {
          showToast((res && res.error) || "Ошибка обновления", true);
          installingUpdate = false;
          btnDoUpdate.disabled = false;
          btnDoUpdate.textContent = "Обновить";
        }
      })
      .catch((err) => {
        showToast(`Ошибка обновления: ${err}`, true);
        installingUpdate = false;
        btnDoUpdate.disabled = false;
        btnDoUpdate.textContent = "Обновить";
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

  // Горячие клавиши при фокусе на окне
  window.addEventListener("keydown", (e) => {
    if (document.activeElement && document.activeElement.tagName === "INPUT") {
      if (e.key === "Escape") document.activeElement.blur();
      return;
    }
    if (e.key === "Escape") {
      e.preventDefault();
      const a = api();
      if (a) a.hide_viewer();
    } else if (e.code === "Space") {
      e.preventDefault();
      const a = api();
      if (a) a.toggle_pause();
    }
  });

  // Перепроверка разрешения 1 раз при возврате фокуса или видимости окна
  window.addEventListener("focus", recheckPermissionOnce);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) recheckPermissionOnce();
  });

  // Ручное изменение размера безрамочного окна
  let resizing = false;
  let resizeStartX = 0;
  let resizeStartY = 0;
  let resizeStartW = 0;
  let resizeStartH = 0;
  let resizeRaf = 0;

  resizeGrip.addEventListener("pointerdown", (e) => {
    e.preventDefault();
    e.stopPropagation();
    resizing = true;
    resizeStartX = e.screenX;
    resizeStartY = e.screenY;
    resizeStartW = window.outerWidth || window.innerWidth;
    resizeStartH = window.outerHeight || window.innerHeight;
    resizeGrip.setPointerCapture(e.pointerId);
  });

  resizeGrip.addEventListener("pointermove", (e) => {
    if (!resizing) return;
    const nextW = Math.max(260, Math.round(resizeStartW + (e.screenX - resizeStartX)));
    const nextH = Math.max(160, Math.round(resizeStartH + (e.screenY - resizeStartY)));
    if (resizeRaf) cancelAnimationFrame(resizeRaf);
    resizeRaf = requestAnimationFrame(() => {
      const a = api();
      if (a) a.resize_window(nextW, nextH);
    });
  });

  resizeGrip.addEventListener("pointerup", (e) => {
    if (!resizing) return;
    resizing = false;
    try { resizeGrip.releasePointerCapture(e.pointerId); } catch (_) {}
  });

  if (typeof ResizeObserver === "function") {
    new ResizeObserver(() => updateCachedCanvasSize()).observe(canvas);
  }
  window.addEventListener("resize", () => updateCachedCanvasSize());

  window.addEventListener("pywebviewready", () => {
    const a = api();
    if (!a) return;
    a.get_state().then(applyState).catch(() => {});
    if (typeof a.get_permission_state === "function") {
      a.get_permission_state().then(applyPermissionState).catch(() => {});
    }
    if (typeof a.get_update_state === "function") {
      a.get_update_state().then((st) => applyUpdateState(st, false)).catch(() => {});
    }
  });

  updateCachedCanvasSize();
  connectLocalBridge();
})();
