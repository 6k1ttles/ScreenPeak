(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);

  const fpBadge = $("fp-badge");
  const deviceName = $("device_name");
  const sharedSecret = $("shared_secret");
  const port = $("port");
  const enableEncryption = $("enable_encryption");
  const enableDiscovery = $("enable_discovery");
  const targetFps = $("target_fps");
  const jpegQuality = $("jpeg_quality");
  const scale = $("scale");
  const selectedMonitor = $("selected_monitor");
  const showCursor = $("show_cursor");
  const hotkey = $("hotkey");
  const viewerOpacity = $("viewer_opacity");
  const cornerRadius = $("window_corner_radius");
  const hudPinned = $("hud_pinned");

  const valFps = $("val-fps");
  const valQuality = $("val-quality");
  const valOpacity = $("val-opacity");
  const valRadius = $("val-radius");
  const peersBox = $("peers-box");
  const connectHost = $("connect-host");
  const toast = $("toast");
  const btnVersion = $("btn-version");
  const versionLabel = $("version-label");
  const updateIndicator = $("update-indicator");
  const updateBanner = $("update-banner");
  const updateTitle = $("update-title");
  const updateAsset = $("update-asset");
  const btnDoUpdate = $("btn-do-update");

  let myFingerprint = "";
  let currentVersion = "0.1.5";
  let checkingUpdate = false;
  let installingUpdate = false;

  function api() {
    return window.pywebview && window.pywebview.api ? window.pywebview.api : null;
  }

  function showToast(text, kind = "ok") {
    toast.textContent = text || "Локальная сеть";
    toast.className = text ? `toast ${kind}` : "toast";
    if (text) {
      setTimeout(() => {
        if (toast.textContent === text) {
          toast.textContent = "Локальная сеть";
          toast.className = "toast";
        }
      }, 3200);
    }
  }

  function syncLabels() {
    valFps.textContent = targetFps.value;
    valQuality.textContent = jpegQuality.value;
    valOpacity.textContent = `${Math.round(parseFloat(viewerOpacity.value) * 100)}%`;
    valRadius.textContent = `${cornerRadius.value}px`;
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
      if (showFeedback) showToast(`Найдено обновление ${ver}`, "ok");
      return;
    }

    if (!showFeedback) return;
    if (!state.ok) {
      showToast(state.error || "Ошибка проверки обновлений", "err");
    } else {
      showToast(`У вас актуальная версия v${currentVersion}`, "ok");
    }
  }

  function populateConfig(cfg) {
    myFingerprint = cfg.fingerprint || "";
    fpBadge.textContent = `КЛЮЧ ${myFingerprint || "--------"}`;
    deviceName.value = cfg.device_name || "";
    sharedSecret.value = cfg.shared_secret || "";
    port.value = cfg.port || 47821;
    enableEncryption.checked = Boolean(cfg.enable_encryption);
    enableDiscovery.checked = Boolean(cfg.enable_discovery);
    targetFps.value = cfg.target_fps || 30;
    jpegQuality.value = cfg.jpeg_quality || 80;
    scale.value = String(cfg.scale || 1);
    selectedMonitor.value = cfg.selected_monitor || 0;
    showCursor.checked = Boolean(cfg.show_cursor);
    hotkey.value = cfg.hotkey || "";
    viewerOpacity.value = cfg.viewer_opacity ?? 1;
    cornerRadius.value = cfg.window_corner_radius ?? 14;
    hudPinned.checked = cfg.hud_pinned !== false;
    if (cfg.last_target && !connectHost.value) connectHost.value = cfg.last_target;
    if (cfg.version) {
      currentVersion = cfg.version;
      versionLabel.textContent = `v${currentVersion}`;
    }
    if (cfg.update_state) applyUpdateState(cfg.update_state, false);
    syncLabels();
  }

  function renderPeers(peers) {
    if (!Array.isArray(peers) || peers.length === 0) {
      peersBox.textContent = "Устройства в сети пока не найдены.";
      return;
    }
    peersBox.innerHTML = "";
    for (const p of peers) {
      const row = document.createElement("div");
      row.className = "peer-row";
      const info = document.createElement("div");
      const title = document.createElement("div");
      title.textContent = p.device_name || p.host;
      const meta = document.createElement("div");
      meta.className = "peer-meta";
      meta.appendChild(document.createTextNode(`${p.host}:${p.port} · ${p.platform || "lan"} `));
      if (p.fingerprint) {
        const match = myFingerprint && p.fingerprint === myFingerprint;
        const keySpan = document.createElement("span");
        keySpan.className = match ? "match-ok" : "match-warn";
        keySpan.textContent = match ? "ключ ✓" : "ключ !";
        meta.appendChild(keySpan);
      }
      info.appendChild(title);
      info.appendChild(meta);

      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "btn-sm btn-accent";
      btn.textContent = "Подключить";
      btn.addEventListener("click", () => {
        const a = api();
        if (a) a.connect_target(p.host, p.port, false);
      });

      row.appendChild(info);
      row.appendChild(btn);
      peersBox.appendChild(row);
    }
  }

  function loadAll() {
    const a = api();
    if (!a) return;
    a.get_config().then(populateConfig).catch(() => {});
    a.get_peers().then(renderPeers).catch(() => {});
  }

  targetFps.addEventListener("input", syncLabels);
  jpegQuality.addEventListener("input", syncLabels);
  viewerOpacity.addEventListener("input", syncLabels);
  cornerRadius.addEventListener("input", syncLabels);

  $("btn-toggle-secret").addEventListener("click", (e) => {
    const show = sharedSecret.type === "password";
    sharedSecret.type = show ? "text" : "password";
    e.currentTarget.textContent = show ? "Скрыть" : "Показать";
  });

  $("btn-copy-secret").addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(sharedSecret.value);
      showToast("Ключ скопирован", "ok");
    } catch (_) {
      sharedSecret.select();
      document.execCommand("copy");
      showToast("Ключ скопирован", "ok");
    }
  });

  $("btn-regen-secret").addEventListener("click", () => {
    const a = api();
    if (!a) return;
    a.regenerate_secret().then((res) => {
      if (res && res.shared_secret) {
        sharedSecret.value = res.shared_secret;
        sharedSecret.type = "text";
        $("btn-toggle-secret").textContent = "Скрыть";
        showToast("Новый ключ создан — нажмите «Сохранить»", "ok");
      }
    });
  });

  $("btn-self").addEventListener("click", () => {
    const a = api();
    if (a) a.connect_self();
  });

  $("btn-connect").addEventListener("click", () => {
    const raw = connectHost.value.trim();
    if (!raw) return;
    let host = raw;
    let targetPort = parseInt(port.value, 10) || 47821;
    const colon = raw.lastIndexOf(":");
    if (colon > 0 && !raw.endsWith("]")) {
      host = raw.slice(0, colon).trim();
      targetPort = parseInt(raw.slice(colon + 1), 10) || targetPort;
    }
    const a = api();
    if (a) a.connect_target(host, targetPort, host === "127.0.0.1" || host === "localhost");
  });

  $("btn-save").addEventListener("click", () => {
    const a = api();
    if (!a) return;
    const patch = {
      device_name: deviceName.value.trim(),
      shared_secret: sharedSecret.value.trim(),
      port: parseInt(port.value, 10) || 47821,
      enable_encryption: enableEncryption.checked,
      enable_discovery: enableDiscovery.checked,
      target_fps: parseInt(targetFps.value, 10) || 30,
      jpeg_quality: parseInt(jpegQuality.value, 10) || 80,
      scale: parseFloat(scale.value) || 1.0,
      selected_monitor: parseInt(selectedMonitor.value, 10) || 0,
      show_cursor: showCursor.checked,
      hotkey: hotkey.value.trim(),
      viewer_opacity: parseFloat(viewerOpacity.value) || 1.0,
      window_corner_radius: parseInt(cornerRadius.value, 10) || 14,
      hud_pinned: hudPinned.checked,
    };
    a.save_config(patch).then((res) => {
      if (res && res.ok) {
        populateConfig(res.config);
        showToast("Сохранено и применено", "ok");
      } else {
        showToast((res && res.error) || "Не удалось сохранить", "err");
      }
    });
  });

  $("btn-close").addEventListener("click", () => {
    const a = api();
    if (a) a.close_settings();
  });

  $("btn-open-log").addEventListener("click", () => {
    const a = api();
    if (!a || typeof a.open_log_file !== "function") return;
    a.open_log_file()
      .then((res) => {
        if (res && res.ok) showToast("Файл лога открыт", "ok");
        else showToast((res && res.error) || "Не удалось открыть лог", "err");
      })
      .catch((err) => showToast(`Ошибка: ${err}`, "err"));
  });

  btnVersion.addEventListener("click", () => {
    const a = api();
    if (!a || checkingUpdate || installingUpdate) return;
    checkingUpdate = true;
    btnVersion.disabled = true;
    showToast("Проверка обновлений…", "ok");
    a.check_for_updates()
      .then((res) => applyUpdateState(res, true))
      .catch((err) => showToast(`Ошибка проверки: ${err}`, "err"))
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
            showToast("Установка… приложение перезапустится", "ok");
          } else {
            showToast(res.message || "Готово", "ok");
            installingUpdate = false;
            btnDoUpdate.disabled = false;
            btnDoUpdate.textContent = "Обновить";
          }
        } else {
          showToast((res && res.error) || "Ошибка обновления", "err");
          installingUpdate = false;
          btnDoUpdate.disabled = false;
          btnDoUpdate.textContent = "Обновить";
        }
      })
      .catch((err) => {
        showToast(`Ошибка обновления: ${err}`, "err");
        installingUpdate = false;
        btnDoUpdate.disabled = false;
        btnDoUpdate.textContent = "Обновить";
      });
  });

  window.addEventListener("focus", () => {
    const a = api();
    if (a && typeof a.get_update_state === "function") {
      a.get_update_state().then((st) => applyUpdateState(st, false)).catch(() => {});
    }
  });

  window.addEventListener("pywebviewready", loadAll);
  if (api()) loadAll();
})();
