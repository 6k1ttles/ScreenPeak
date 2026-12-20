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

  let myFingerprint = "";

  function api() {
    return window.pywebview && window.pywebview.api ? window.pywebview.api : null;
  }

  function showToast(text, isErr = false) {
    toast.textContent = text;
    toast.className = isErr ? "toast err" : "toast";
    if (text) {
      setTimeout(() => {
        if (toast.textContent === text) toast.textContent = "";
      }, 3000);
    }
  }

  function syncLabels() {
    valFps.textContent = targetFps.value;
    valQuality.textContent = jpegQuality.value;
    valOpacity.textContent = `${Math.round(parseFloat(viewerOpacity.value) * 100)}%`;
    valRadius.textContent = `${cornerRadius.value}px`;
  }

  function populateConfig(cfg) {
    myFingerprint = cfg.fingerprint || "";
    fpBadge.textContent = `KEY ${myFingerprint || "--------"}`;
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
    if (cfg.last_target && !connectHost.value) {
      connectHost.value = cfg.last_target;
    }
    syncLabels();
  }

  function renderPeers(peers) {
    if (!Array.isArray(peers) || peers.length === 0) {
      peersBox.textContent = "No LAN peers discovered yet.";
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
        keySpan.textContent = match ? "key ✓" : "key mismatch";
        meta.appendChild(keySpan);
      }
      info.appendChild(title);
      info.appendChild(meta);

      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "btn-sm btn-accent";
      btn.textContent = "Connect";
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
    e.currentTarget.textContent = show ? "Hide" : "Show";
  });

  $("btn-copy-secret").addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(sharedSecret.value);
      showToast("Secret copied");
    } catch (_) {
      sharedSecret.select();
      document.execCommand("copy");
      showToast("Secret copied");
    }
  });

  $("btn-regen-secret").addEventListener("click", () => {
    const a = api();
    if (!a) return;
    a.regenerate_secret().then((res) => {
      if (res && res.shared_secret) {
        sharedSecret.value = res.shared_secret;
        sharedSecret.type = "text";
        $("btn-toggle-secret").textContent = "Hide";
        showToast("Generated new secret (Save to apply)");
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
        showToast("Saved & applied");
      } else {
        showToast((res && res.error) || "Save failed", true);
      }
    });
  });

  $("btn-close").addEventListener("click", () => {
    const a = api();
    if (a) a.close_settings();
  });

  window.addEventListener("pywebviewready", loadAll);
  if (api()) loadAll();
})();
