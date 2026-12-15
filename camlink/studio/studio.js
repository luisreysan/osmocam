"use strict";

const byId = (id) => document.getElementById(id);
const form = byId("session-form");
const fields = form.elements;
const scanButton = byId("scan-button");
const startButton = byId("start-button");
const stopButton = byId("stop-button");
const monitorStopButton = byId("monitor-stop-button");
const quitButton = byId("quit-button");
const changePassword = byId("change-password");
const fullscreenButton = byId("fullscreen-button");
const previewDisplay = byId("preview-display");
const status = byId("status-message");
const previewImage = byId("preview-image");
const previewPlaceholder = byId("preview-placeholder");
const logPanel = byId("session-logs");
const errorPanel = byId("action-error");

const phaseLabels = {
  idle: "Idle",
  scanning: "Scanning Bluetooth",
  starting: "Connecting",
  live: "Live",
  stopping: "Stopping",
  error: "Error",
  offline: "Server unavailable",
};
const previewCopy = {
  idle: ["No video signal", "Choose a stream mode, then start the session."],
  scanning: ["Scanning for cameras", "Keep your Osmo powered on and near your PC."],
  starting: ["Waiting for video", "Approve pairing on the camera if prompted."],
  live: ["Preview unavailable", "Reconnecting to the preview."],
  stopping: ["Stopping the session", "The camera is ending the stream."],
  error: ["No video signal", "Check the session status and log."],
  offline: ["Connection lost", "Reconnecting to the local server."],
};
const virtualCameraLabels = {
  disabled: "Disabled",
  pending: "Setting up",
  active: "Active",
  unavailable: "Unavailable",
};
const numberFormat = new Intl.NumberFormat("en-US", { maximumFractionDigits: 1 });
let state = { phase: "offline", logs: [], cameras: [], telemetry: {}, preview: false };
let connectionMessage = "Connecting to OsmoCam…";
let actionPending = false;
let closed = false;
let revision = 0;
let pollTimer;
let cameraSignature = "";
let liveViewNetwork = fields.network.value;
let previousMode = fields.mode.value;
let previewRetryAt = 0;
let profileLoaded = false;
let editingSavedPassword = false;

function showActionError(message = "") {
  errorPanel.textContent = message;
  errorPanel.hidden = !message;
}

function configureFields(locked) {
  const isRtmp = fields.mode.value === "rtmp";
  const directAvailable = state.direct_available !== false;
  if (fields.mode.value !== previousMode) {
    if (isRtmp) {
      liveViewNetwork = fields.network.value;
      fields.network.value = "lan";
    } else {
      fields.network.value = liveViewNetwork;
    }
    previousMode = fields.mode.value;
  }
  if (!directAvailable && fields.network.value === "direct") fields.network.value = "lan";
  const isLan = fields.network.value === "lan";
  for (const control of form.querySelectorAll("input, select, textarea")) {
    const lanOnly = control.closest("[data-show-lan]");
    const rtmpOnly = control.closest("[data-show-rtmp]");
    control.disabled = locked || Boolean(lanOnly && !isLan) || Boolean(rtmpOnly && !isRtmp);
  }
  const direct = fields.network.querySelector('option[value="direct"]');
  if (direct) direct.disabled = isRtmp || !directAvailable;
  byId("network-hint").textContent = directAvailable
    ? "If your PC uses Ethernet, select Local network."
    : "No Wi-Fi adapter is available on this PC. The camera will join your router’s Wi-Fi.";
  for (const section of form.querySelectorAll("[data-show-lan]")) section.hidden = !isLan;
  for (const section of form.querySelectorAll("[data-show-rtmp]")) section.hidden = !isRtmp;
  fields.ssid.required = isRtmp;
  fields.bitrate.required = isRtmp;
  const canDiscover = state.automatic_discovery !== false;
  const optionalIP = isRtmp || canDiscover;
  fields.camera_ip.required = isLan && !optionalIP;
  byId("camera-ip-optional").hidden = !optionalIP;
  const found = !fields.camera_ip.value && state.detected_ip
    && (!fields.address.value || fields.address.value === state.detected_camera);
  fields.camera_ip.placeholder = found ? state.detected_ip : optionalIP ? "Automatic" : "Camera IP address";
  byId("camera-ip-hint").textContent = found
    ? `Last detected address: ${state.detected_ip}. You can leave this field blank.`
    : isRtmp ? "You can leave this blank. The camera sends video to this PC."
      : canDiscover ? "You can leave this blank. Studio looks for your camera when you start the stream."
        : "Enter the camera’s IP address from your router’s connected devices list.";

  const savedPassword = Boolean(state.settings?.password_saved && fields.ssid.value === state.settings.ssid);
  const reusePassword = savedPassword && fields.remember_password.checked && !editingSavedPassword;
  fields.password.disabled ||= reusePassword;
  fields.password.required = isLan && savedPassword && fields.remember_password.checked && editingSavedPassword;
  fields.password.placeholder = reusePassword ? "Saved in system vault" : "";
  changePassword.hidden = !savedPassword || !fields.remember_password.checked;
  changePassword.disabled = locked;
  changePassword.textContent = editingSavedPassword ? "Use saved password" : "Use a different password";
  const passwordHint = byId("password-hint");
  if (reusePassword) {
    passwordHint.textContent = "Studio will use the saved password. Nothing to enter.";
  } else if (editingSavedPassword) {
    passwordHint.textContent = "Enter a new password to replace the saved one when you start.";
  } else if (!fields.remember_password.checked) {
    passwordHint.textContent = savedPassword
      ? "Starting with this option off removes the saved password for this network."
      : "Studio will use the password for this session only.";
  } else {
    passwordHint.textContent = "Enter your Wi-Fi password once to save it.";
  }
}

function loadProfile(settings) {
  for (const name of ["mode", "network", "address", "camera_ip", "ssid", "rtmp_address", "resolution", "bitrate"]) {
    if (settings[name] !== undefined) fields[name].value = settings[name];
  }
  if (typeof settings.virtual_camera === "boolean") fields.virtual_camera.checked = settings.virtual_camera;
  if (typeof settings.remember_password === "boolean") fields.remember_password.checked = settings.remember_password;
  previousMode = fields.mode.value;
  liveViewNetwork = fields.network.value;
}

function renderCameras(cameras) {
  // Keep the keyboard and any open select menu stable across identical polls.
  const signature = JSON.stringify(cameras);
  if (signature === cameraSignature) return;
  cameraSignature = signature;
  const address = fields.address;
  const selection = address.value;
  const previousOption = address.selectedOptions[0];
  const defaultOption = address.querySelector('option[value=""]');
  address.replaceChildren(defaultOption || new Option("Default camera", ""));
  for (const camera of cameras) {
    if (!camera.address) continue;
    const name = camera.name || camera.model || camera.address;
    const model = camera.model && !name.includes(camera.model) ? ` · ${camera.model}` : "";
    address.add(new Option(`${name}${model}`, camera.address));
  }
  if (selection && !Array.from(address.options).some((option) => option.value === selection)) {
    if (previousOption) address.add(previousOption);
  }
  address.value = selection;
}

function renderTelemetry() {
  const { width, height, codec, fps, mbps } = state.telemetry || {};
  const showSignal = state.preview && state.phase === "live";
  const values = {
    "signal-resolution": width && height ? `${width} × ${height}` : "—",
    "signal-codec": codec ? String(codec).toUpperCase() : "—",
    "signal-fps": Number.isFinite(fps) ? `${numberFormat.format(fps)} fps` : "—",
    "signal-bitrate": Number.isFinite(mbps) ? `${numberFormat.format(mbps)} Mbps` : "—",
  };
  for (const [id, value] of Object.entries(values)) {
    byId(id).textContent = showSignal ? value : "—";
  }
  const virtualCamera = byId("signal-vcam");
  if (virtualCamera) {
    virtualCamera.textContent = virtualCameraLabels[state.virtual_camera] || "—";
    virtualCamera.dataset.state = state.virtual_camera || "";
  }
}

function renderLogs() {
  const message = (state.logs || []).join("\n");
  if (logPanel.dataset.hasEntries === "true" && logPanel.textContent === message) return;
  if (!message && logPanel.dataset.hasEntries !== "true") return;
  const nearBottom = logPanel.scrollHeight - logPanel.scrollTop - logPanel.clientHeight < 24;
  logPanel.textContent = message || "No events for this session.";
  logPanel.dataset.hasEntries = String(Boolean(message));
  if (nearBottom) logPanel.scrollTop = logPanel.scrollHeight;
}

function renderPreview() {
  const available = state.preview && state.phase === "live";
  const retrying = Date.now() < previewRetryAt;
  const showImage = available && !retrying;
  if (showImage && !previewImage.hasAttribute("src")) {
    previewImage.src = "/preview.mjpg";
  } else if (!available) {
    previewImage.removeAttribute("src");
    previewRetryAt = 0;
  }
  previewImage.hidden = !showImage;
  previewPlaceholder.hidden = showImage;
  const [title, description] = previewCopy[state.phase] || previewCopy.idle;
  byId("preview-title").textContent = title;
  byId("preview-description").textContent = description;
  if (fullscreenButton) {
    fullscreenButton.disabled = !document.fullscreenElement && (!showImage || !document.fullscreenEnabled);
  }
}

function render() {
  const { phase, message } = state;
  const canConfigure = phase === "idle" || phase === "error";
  const canStop = phase === "starting" || phase === "live";
  document.documentElement.dataset.phase = phase;
  const phaseLabel = byId("phase-label");
  if (phaseLabel.textContent !== phaseLabels[phase]) phaseLabel.textContent = phaseLabels[phase] || phaseLabels.idle;
  const statusText = connectionMessage || message || phaseLabels[phase];
  if (status.textContent !== statusText) status.textContent = statusText;
  configureFields(!canConfigure || actionPending);
  scanButton.disabled = !canConfigure || actionPending;
  startButton.disabled = !canConfigure || actionPending;
  stopButton.disabled = !canStop || actionPending;
  monitorStopButton.hidden = !canStop;
  monitorStopButton.disabled = stopButton.disabled;
  quitButton.disabled = closed || phase === "offline" || actionPending;
  renderCameras(state.cameras || []);
  renderTelemetry();
  renderLogs();
  renderPreview();
}

async function request(path, options) {
  const controller = new AbortController();
  const timeout = window.setTimeout(() => controller.abort(), 5000);
  try {
    const response = await fetch(path, {
      ...options,
      signal: controller.signal,
      cache: "no-store",
    });
    const json = await response.json();
    if (!response.ok) throw new Error(json.error || "The command failed.");
    return json;
  } finally {
    window.clearTimeout(timeout);
  }
}

async function poll() {
  if (actionPending) return;
  const requestedRevision = revision;
  const wasStopping = state.phase === "stopping";
  try {
    const next = await request("/api/state");
    if (requestedRevision !== revision || actionPending) return;
    state = next;
    if (!profileLoaded) {
      renderCameras(state.cameras || []);
      loadProfile(state.settings || {});
      profileLoaded = true;
    }
    connectionMessage = "";
  } catch {
    if (requestedRevision !== revision || actionPending) return;
    state = { ...state, phase: "offline", preview: false, virtual_camera: null };
    connectionMessage = "Could not reach OsmoCam. Retrying.";
  }
  render();
  if (wasStopping && !startButton.disabled && document.activeElement === status) {
    startButton.focus();
  }
}

async function command(path, body = {}, onSuccess) {
  if (actionPending) return;
  const previousFocus = document.activeElement;
  window.clearTimeout(pollTimer);
  revision += 1;
  const commandRevision = revision;
  actionPending = true;
  showActionError();
  render();
  // Park focus while controls are locked, then restore it only if the user has left it there.
  const displacedFocus = previousFocus !== document.body && (
    document.activeElement === document.body ||
    (document.activeElement === previousFocus && previousFocus.matches(":disabled"))
  );
  const focusAnchor = document.fullscreenElement === previewDisplay ? fullscreenButton : status;
  if (displacedFocus) focusAnchor.focus({ preventScroll: true });
  try {
    await request(path, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-OsmoCam": "studio" },
      body: JSON.stringify(body),
    });
    if (onSuccess) onSuccess();
  } catch (error) {
    showActionError(error.name === "AbortError" || error instanceof TypeError
      ? "The command received no response. Check the session status."
      : error.message);
  } finally {
    actionPending = false;
    if (closed) render();
    else await schedulePoll();
    if (commandRevision === revision && displacedFocus && document.activeElement === focusAnchor) {
      if (previousFocus.getClientRects().length && !previousFocus.disabled) {
        previousFocus.focus();
      } else if (path === "/api/start" && !stopButton.disabled) {
        const nextControl = monitorStopButton.getClientRects().length ? monitorStopButton : stopButton;
        nextControl.focus();
      } else if (path === "/api/stop" && focusAnchor === status && !startButton.disabled) {
        startButton.focus();
      }
    }
  }
}

form.addEventListener("change", render);
fields.ssid.addEventListener("input", () => {
  editingSavedPassword = false;
  fields.password.value = "";
  render();
});
fields.remember_password.addEventListener("change", () => {
  editingSavedPassword = false;
});
changePassword.addEventListener("click", () => {
  editingSavedPassword = !editingSavedPassword;
  if (!editingSavedPassword) fields.password.value = "";
  render();
  if (editingSavedPassword) fields.password.focus();
});
form.addEventListener("submit", (event) => {
  event.preventDefault();
  if (startButton.disabled || !form.reportValidity()) return;
  const lan = fields.network.value === "lan";
  const rtmp = fields.mode.value === "rtmp";
  const ssid = lan ? fields.ssid.value : "";
  const payload = {
    mode: fields.mode.value,
    network: fields.network.value,
    address: fields.address.value,
    camera_ip: lan ? fields.camera_ip.value.trim() : "",
    ssid,
    ...(ssid && !fields.password.disabled ? { password: fields.password.value } : {}),
    remember_password: fields.remember_password.checked,
    rtmp_address: rtmp ? fields.rtmp_address.value.trim() : "",
    resolution: fields.resolution.value,
    bitrate: Number(fields.bitrate.value),
    virtual_camera: fields.virtual_camera.checked,
  };
  void command("/api/start", payload, () => {
    fields.password.value = "";
    editingSavedPassword = false;
  });
});
scanButton.addEventListener("click", () => { void command("/api/scan"); });
stopButton.addEventListener("click", () => { void command("/api/stop"); });
monitorStopButton.addEventListener("click", () => { void command("/api/stop"); });
quitButton.addEventListener("click", () => {
  const active = ["starting", "live", "stopping"].includes(state.phase);
  if (active && !window.confirm("Stop the camera session and quit Studio?")) return;
  void command("/api/quit", {}, () => {
    closed = true;
    state = { ...state, phase: "offline", preview: false, virtual_camera: null };
    connectionMessage = "Studio is closing. You can close this tab.";
  });
});

previewImage.addEventListener("error", () => {
  if (!previewImage.hasAttribute("src")) return;
  previewRetryAt = Date.now() + 2000;
  previewImage.removeAttribute("src");
  renderPreview();
});
if (fullscreenButton) {
  fullscreenButton.addEventListener("click", async () => {
    try {
      if (document.fullscreenElement) {
        await document.exitFullscreen();
      } else {
        await previewDisplay.requestFullscreen();
      }
    } catch {
      showActionError("Full screen is unavailable in this browser.");
    }
  });
  document.addEventListener("fullscreenchange", () => {
    const fullscreen = document.fullscreenElement === previewDisplay;
    const label = fullscreen ? "Exit full screen" : "Full screen";
    fullscreenButton.setAttribute("aria-label", label);
    fullscreenButton.title = label;
    renderPreview();
    if (fullscreenButton.disabled) status.focus();
    else fullscreenButton.focus();
  });
}

render();
async function schedulePoll() {
  const requestedRevision = revision;
  await poll();
  if (requestedRevision === revision && !actionPending) {
    pollTimer = window.setTimeout(schedulePoll, 800);
  }
}
void schedulePoll();
