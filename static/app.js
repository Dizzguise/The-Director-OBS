"use strict";

const $ = (id) => document.getElementById(id);
const sessionKey = "director.dock.session";
const sessionPattern = /^[A-Za-z0-9_-]{43}$/;
const dockSession = (() => {
  const fragment = new URLSearchParams(window.location.hash.slice(1));
  if (fragment.has("session")) {
    const token = fragment.get("session");
    history.replaceState(null, "", window.location.pathname + window.location.search);
    try {
      if (sessionPattern.test(token)) sessionStorage.setItem(sessionKey, token);
      else sessionStorage.removeItem(sessionKey);
    } catch (_) { /* The active page can keep its token without browser storage. */ }
    return sessionPattern.test(token) ? token : "";
  }
  try {
    const token = sessionStorage.getItem(sessionKey);
    return sessionPattern.test(token) ? token : "";
  } catch (_) {
    return "";
  }
})();
window.addEventListener("hashchange", () => {
  if (new URLSearchParams(window.location.hash.slice(1)).has("session")) window.location.reload();
});
let enabled = false;
let emergencyLatched = false;
let emergencyId = null;
let controllerGeneration = null;
let configurationLoaded = false;
let dirty = false;
let saving = false;
let statusBusy = false;
let controlBusy = false;
let enableRequest = null;
let stopRequested = false;
let stopping = false;
let audioDevices = [];
let devicesError = "";
const settingsControls = () => [...$("config-form").querySelectorAll("input, select, button")];

let chosenSource = null;
let devicesRequest = 0;
let loadingMode = null;
let scenes = null;
let sceneUuids = {};
let sceneCollection = null;
let editingCollection = null;
let collectionChanging = false;
let latestSceneState = null;
let configRevision = 0;
let sceneListStatus = "Loading OBS scenes.";
let savedMappings = [];
let mappingsDirty = false;
const mappingDrafts = new Map();
const quickTriggers = ["intro", "camera", "wide", "guest", "share", "screen", "game", "break", "finish"];

function renderSceneOptions(select, current, uuid) {
  select.replaceChildren(new Option("Choose an OBS scene", ""));
  let selected = null;
  for (const name of scenes || []) {
    const option = new Option(name, name);
    option.dataset.uuid = Object.hasOwn(sceneUuids, name) ? sceneUuids[name] : "";
    select.add(option);
    if (uuid ? uuid === option.dataset.uuid : name === current) selected = option;
  }
  if (current && !selected) {
    const missing = new Option(current + (scenes ? " (unavailable)" : " (saved)"), current);
    missing.disabled = true;
    missing.dataset.uuid = uuid || "";
    select.add(missing);
    selected = missing;
  }
  // A new scene may reuse the name of an unavailable saved scene.
  select.selectedIndex = selected?.index ?? 0;
}

function updateSceneList(next, message, uuids = {}, refreshSelections = true) {
  const changed = JSON.stringify([scenes, sceneUuids]) !== JSON.stringify([next, uuids]);
  scenes = next;
  sceneUuids = uuids;
  sceneListStatus = message || "";
  if (changed && refreshSelections) refreshSceneSelections();
  $("scene-list-state").textContent = sceneListStatus;
}

function refreshSceneSelections() {
  for (const select of $("mappings").querySelectorAll('[data-key="scene"]')) {
    renderSceneOptions(select, select.value, select.selectedOptions[0]?.dataset.uuid);
  }
}

function updateExample() {
  const phrase = $("mappings").querySelector('[data-key="phrase"]')?.value.trim();
  const wake = $("wake-phrase").value.trim();
  const requireWake = $("require-wake-phrase").checked;
  const prefix = requireWake ? `${wake}, ` : "";
  $("command-example").textContent = phrase && (!requireWake || wake) ? `Say “${prefix}${phrase}”.` : "";
}

function updateListeningControls() {
  const requireWake = $("require-wake-phrase").checked;
  $("wake-phrase").disabled = !configurationLoaded || saving || !requireWake;
  $("wake-help").textContent = requireWake
    ? "Single words work best with a wake phrase. Say “Director, guest” for the trigger “guest” with the default wake phrase."
    : "Use at least two words, preferably three or more, like “our guest tonight”. A single word can switch scenes during ordinary conversation.";
  const obs = $("capture-mode").value === "obs";
  const selected = audioDevices.find(device => deviceKey(device) === deviceKey(chosenSource));
  $("capture-mode").disabled = !configurationLoaded || saving;
  $("input-channel").disabled = !configurationLoaded || saving || !selected;
  $("input-channel").max = obs ? 8 : Math.min(64, selected?.max_input_channels || 64);
  $("device-label").textContent = obs ? "Active OBS microphone" : "Microphone";
  $("capture-help").textContent = obs
    ? "The plugin receives audio directly from the active, unmuted OBS source."
    : "The Director listens locally across scenes. This choice adds no audio to OBS.";
}

function deviceKey(source) {
  if (source?.mode === "obs") return source.uuid;
  if (source?.mode === "device" && source.hostapi) {
    return JSON.stringify([source.hostapi, source.endpoint_id || source.name]);
  }
  return "";
}

function renderDevices() {
  const select = $("input-device");
  const obs = $("capture-mode").value === "obs";
  const selected = audioDevices.find((device) => deviceKey(device) === deviceKey(chosenSource));
  select.replaceChildren(new Option("Choose a microphone", ""));
  for (const device of audioDevices) {
    let label = device.name + (device.muted ? " (muted)" : "");
    if (!obs && audioDevices.some(other => other !== device && other.name === device.name)) {
      label += " (" + (device.endpoint_id?.replace(/}$/, "").slice(-8) || device.hostapi) + ")";
    }
    select.add(new Option(label, deviceKey(device)));
  }
  select.value = deviceKey(selected);
  $("clear-input").hidden = !chosenSource || Boolean(selected);
  let missing = "";
  if (chosenSource && !selected) {
    if ((chosenSource.mode || "device") !== $("capture-mode").value) {
      missing = "Choose a microphone for this capture method.";
    } else if (!deviceKey(chosenSource)) {
      missing = `Previous selection: ${chosenSource.name}. Choose the physical microphone once for direct capture.`;
    } else {
      missing = `Saved microphone "${chosenSource.name}" is unavailable.`;
    }
  }
  const empty = obs ? "No active OBS microphones found." : "No direct microphone inputs found.";
  $("device-state").textContent = [missing, devicesError || (!audioDevices.length ? empty : "")].filter(Boolean).join(" ");
  updateListeningControls();
}

async function loadDevices() {
  const mode = $("capture-mode").value;
  if (loadingMode === mode) return;
  const request = ++devicesRequest;
  loadingMode = mode;
  try {
    const result = await api(mode === "obs" ? "/api/devices" : "/api/microphones");
    if (request !== devicesRequest) return;
    const devices = (result.devices || []).map(device => ({...device, mode}));
    if (devicesError !== (result.message || "") || JSON.stringify(devices) !== JSON.stringify(audioDevices)) {
      audioDevices = devices;
      devicesError = result.message || "";
      renderDevices();
    }
  } catch (error) {
    if (request !== devicesRequest) return;
    audioDevices = [];
    devicesError = `Microphone list unavailable. ${error.message}`;
    renderDevices();
  } finally {
    if (request === devicesRequest) loadingMode = null;
  }
}

async function api(path, body) {
  const options = {
    cache: "no-store",
    mode: "same-origin",
    redirect: "error",
    headers: {Authorization: `Bearer ${dockSession}`},
  };
  if (body !== undefined) {
    options.method = "POST";
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  const abort = new AbortController();
  const timeout = setTimeout(() => abort.abort(), 8000);
  try {
    const response = await fetch(path, {...options, signal: abort.signal});
    if (!response.ok) {
      let message = `Request failed (${response.status}).`;
      try {
        const details = await response.json();
        if (typeof details.detail === "string") message = details.detail;
        else if (typeof details.error === "string") message = details.error;
      } catch (_) { /* Fall back to the HTTP status. */ }
      throw new Error(message);
    }
    if (response.status === 204) return null;
    const bodyText = await response.text();
    return bodyText ? JSON.parse(bodyText) : null;
  } finally {
    clearTimeout(timeout);
  }
}

function notice(message = "") {
  $("notice").textContent = message;
  $("notice").hidden = !message;
}

function setDirty() {
  dirty = true;
  showUnsavedChanges();
}

function setMappingsDirty() {
  mappingsDirty = true;
  showUnsavedChanges();
}

function showUnsavedChanges() {
  updateExample();
  $("save-state").textContent = "Unsaved changes";
}

function addMapping(mapping = {phrase: "", scene: ""}) {
  const row = document.createElement("div");
  row.className = "mapping";
  const triggerLabel = document.createElement("label");
  triggerLabel.textContent = "WHEN I SAY";
  const preset = document.createElement("select");
  preset.setAttribute("aria-label", "Voice trigger");
  preset.add(new Option("Choose a trigger", ""));
  for (const word of quickTriggers) preset.add(new Option(word, word));
  preset.add(new Option("Custom phrase…", "__custom__"));
  preset.required = true;
  preset.value = quickTriggers.includes(mapping.phrase) ? mapping.phrase : mapping.phrase ? "__custom__" : "";
  triggerLabel.append(preset);

  const customLabel = document.createElement("label");
  customLabel.textContent = "CUSTOM PHRASE";
  const phrase = document.createElement("input");
  phrase.setAttribute("aria-label", "Custom phrase");
  phrase.dataset.key = "phrase";
  phrase.value = mapping.phrase;
  phrase.maxLength = 120;
  phrase.autocomplete = "off";
  customLabel.append(phrase);
  let customDraft = preset.value === "__custom__" ? mapping.phrase : "";
  function showPhrase() {
    customLabel.hidden = preset.value !== "__custom__";
    phrase.required = !customLabel.hidden;
    phrase.value = customLabel.hidden ? preset.value : customDraft;
  }
  showPhrase();
  preset.addEventListener("change", () => {
    showPhrase();
    setMappingsDirty();
    if (!customLabel.hidden) phrase.focus();
  });
  phrase.addEventListener("input", () => { customDraft = phrase.value; setMappingsDirty(); });
  const trigger = document.createElement("div");
  trigger.append(triggerLabel, customLabel);
  const sceneLabel = document.createElement("label");
  sceneLabel.textContent = "GO TO SCENE";
  const scene = document.createElement("select");
  scene.setAttribute("aria-label", "Target OBS scene");
  scene.dataset.key = "scene";
  scene.required = true;
  renderSceneOptions(scene, mapping.scene, mapping.scene_uuid);
  scene.addEventListener("change", setMappingsDirty);
  sceneLabel.append(scene);
  row.append(trigger, sceneLabel);
  const remove = document.createElement("button");
  remove.type = "button";
  remove.className = "remove";
  remove.textContent = "×";
  remove.setAttribute("aria-label", "Remove trigger");
  remove.addEventListener("click", () => {
    row.remove();
    $("empty-mappings").hidden = $("mappings").children.length > 0;
    setMappingsDirty();
  });
  row.append(remove);
  $("mappings").append(row);
  $("empty-mappings").hidden = true;
  return row;
}

function syncMappings(collection, mappings) {
  const switched = editingCollection !== collection;
  const baselineChanged = JSON.stringify(savedMappings) !== JSON.stringify(mappings);
  if (switched && mappingsDirty) {
    mappingDrafts.set(editingCollection, [...$("mappings").children]);
  }
  savedMappings = mappings;
  editingCollection = collection;
  if (!switched && (mappingsDirty || !baselineChanged)) return;
  const draft = mappingDrafts.get(collection);
  if (draft) {
    $("mappings").replaceChildren(...draft);
    mappingDrafts.delete(collection);
    refreshSceneSelections();
  } else {
    $("mappings").replaceChildren();
    for (const mapping of mappings) addMapping(mapping);
  }
  mappingsDirty = Boolean(draft);
  $("empty-mappings").hidden = $("mappings").children.length > 0;
  updateExample();
  $("save-state").textContent = dirty || mappingsDirty ? "Unsaved changes" : "Settings loaded";
}

function eventText(value) {
  if (typeof value === "string") return value;
  if (!value) return "No events yet.";
  if (typeof value === "object") return value.message || value.description || JSON.stringify(value);
  return String(value);
}

let diagnosticsBusy = false;
async function loadDiagnostics() {
  if (diagnosticsBusy || !$("diagnostics").open) return;
  diagnosticsBusy = true;
  try {
    const details = await api("/api/diagnostics");
    const level = Number.isFinite(details.rms_db) ? ` · Input ${details.rms_db} dBFS` : "";
    const threshold = Number.isFinite(details.threshold_db) ? ` · Voice threshold ${details.threshold_db} dBFS` : "";
    $("capture-phase").textContent = `${details.phase}${level}${threshold}`;
    const log = details.entries.slice().reverse().map((entry) => {
      const time = new Date(entry.time * 1000).toLocaleTimeString();
      return `${time}  [${entry.stage}] ${entry.message}`;
    }).join("\n");
    if ($("debug-log").textContent !== log) $("debug-log").textContent = log || "No events yet.";
    $("log-file").textContent = details.file_error || `Local log: ${details.log_path}`;
  } catch (error) {
    $("capture-phase").textContent = `Diagnostics unavailable. ${error.message}`;
  } finally {
    diagnosticsBusy = false;
  }
}
$("diagnostics").addEventListener("toggle", loadDiagnostics);
$("copy-log").addEventListener("click", async () => {
  try {
    await navigator.clipboard.writeText($("debug-log").textContent);
    $("copy-state").textContent = "Copied.";
  } catch (_) {
    const range = document.createRange();
    range.selectNodeContents($("debug-log"));
    const selection = window.getSelection();
    selection.removeAllRanges();
    selection.addRange(range);
    $("copy-state").textContent = "Events selected. Use Copy.";
  }
});

async function pollStatus() {
  if (statusBusy) return;
  statusBusy = true;
  const observedRevision = configRevision;
  try {
    const state = await api("/api/status");
    if (observedRevision !== configRevision) return;
    collectionChanging = Boolean(state.collection_changing);
    const liveScenes = Array.isArray(state.scenes) ? state.scenes : null;
    sceneCollection = liveScenes && !collectionChanging ? state.scene_collection || null : null;
    const sync = sceneCollection && Array.isArray(state.mappings) && !saving && observedRevision === configRevision;
    latestSceneState = sync ? state : null;
    updateSceneList(liveScenes, state.scene_list_status, sceneCollection ? state.scene_uuids || {} : {},
      !sceneCollection || sceneCollection === editingCollection);
    if (sync) syncMappings(sceneCollection, state.mappings);
    enabled = Boolean(state.enabled || state.resuming);
    emergencyLatched = Boolean(state.emergency_latched);
    const emergencyPending = emergencyLatched && state.emergency_confirmed === false;
    emergencyId = state.emergency_id || null;
    controllerGeneration = state.generation;
    $("connection").textContent = state.connected ? "OBS connected" : "OBS offline";
    $("connection").className = `badge ${state.connected ? "connected" : "disconnected"}`;
    $("enabled-description").textContent = emergencyPending ? "Voice paused. Waiting for OBS to confirm the emergency stop." :
      emergencyLatched ? "Emergency stop is active" :
      state.collection_changing ? "Wait for OBS to finish changing scene collections." :
      state.resuming ? "Checking the new input. Switching will resume when audio is ready." :
      enabled ? "Listening for your voice triggers" : "Voice switching is paused";
    $("enable").textContent = emergencyLatched ? "Reset stop" : enabled ? "Disable" : "Enable";
    const ready = state.connected && !state.collection_changing && state.model_status === "Listening" && state.source_status === "Ready";
    $("enable").disabled = controlBusy || stopping || emergencyPending || (!enabled && !emergencyLatched && !ready);
    $("enable").setAttribute("aria-pressed", String(enabled));
    $("scene").textContent = (state.connected && state.scene) || "Waiting for OBS";
    $("latency").textContent = typeof state.latency_ms === "number" ? `${Math.round(state.latency_ms)} ms` : "— ms";
    $("model-status").textContent = state.model_status || "Unknown";
    $("source-status").textContent = state.source_status || "Unknown";
    $("mic-permission").hidden = !state.microphone_access_needed;
    if (!state.microphone_access_needed) $("permission-result").textContent = "";
    $("capture-detail").hidden = !state.capture_detail;
    $("capture-detail").textContent = state.capture_detail
      ? `${state.capture_detail} · ${state.voice_signal ? "Voice-level signal" : "Waiting for voice"}` : "";
    const remaining = Number(state.override_remaining);
    $("override-status").textContent = remaining > 0 ? `${Math.ceil(remaining)}s remaining` : "Ready";
    $("last-event").textContent = eventText(state.last_event);
    $("transcript").textContent = typeof state.transcript === "string" && state.transcript ? state.transcript : "No speech recognized yet.";
    $("controller-error").textContent = state.error || "";
    $("controller-error").hidden = !state.error;
    $("hotkey-status").textContent = typeof state.hotkey_status === "string" && state.hotkey_status.trim()
      ? state.hotkey_status : "Emergency hotkey status unavailable. Use Emergency stop in the dock.";
    $("hotkey-error").textContent = state.hotkey_error ? `Emergency hotkey: ${state.hotkey_error}` : "";
    $("hotkey-error").hidden = !state.hotkey_error;
  } catch (error) {
    sceneCollection = null;
    latestSceneState = null;
    updateSceneList(null, "Connect to the controller to load OBS scenes.");
    $("connection").textContent = "Controller offline";
    $("connection").className = "badge disconnected";
    $("enabled-description").textContent = "Cannot reach the controller";
    $("scene").textContent = "Program unavailable";
    $("latency").textContent = "— ms";
    $("model-status").textContent = "Unknown";
    $("source-status").textContent = "Unknown";
    $("override-status").textContent = "Unknown";
    $("mic-permission").hidden = true;
    $("enable").disabled = true;
    $("capture-detail").hidden = true;
    $("hotkey-status").textContent = "Emergency hotkey status unavailable while the controller is offline";
    $("controller-error").textContent = error.message;
    $("controller-error").hidden = false;
  } finally {
    statusBusy = false;
  }
}

$("allow-microphone").addEventListener("click", async () => {
  const button = $("allow-microphone");
  button.disabled = true;
  try {
    const result = await api("/api/microphone-access", {});
    $("permission-result").textContent = result.message;
  } catch (error) {
    $("permission-result").textContent = error.message;
  } finally {
    button.disabled = false;
  }
});

async function loadConfig() {
  try {
    const config = await api("/api/config");
    // Preserve any edits made while the first request was in flight.
    if (dirty || mappingsDirty) return;
    const cueConfig = latestSceneState || config;
    syncMappings(cueConfig.scene_collection || null, cueConfig.mappings || []);
    $("empty-mappings").hidden = $("mappings").children.length > 0;
    $("cooldown").value = config.cooldown_seconds ?? 3;
    $("override").value = config.override_seconds ?? 10;
    $("wake-phrase").value = config.wake_phrase ?? "director";
    $("require-wake-phrase").checked = config.require_wake_phrase ?? true;
    updateExample();
    $("min-logprob").value = config.min_avg_logprob ?? -0.8;
    $("max-no-speech").value = config.max_no_speech_prob ?? 0.5;
    chosenSource = config.input_device;
    $("input-channel").value = (chosenSource?.channel ?? 0) + 1;
    $("capture-mode").value = chosenSource?.mode || "device";
    await loadDevices();
    configurationLoaded = true;
    renderDevices();
    $("settings").open = !deviceKey(chosenSource);
    $("save").disabled = false;
    $("save-state").textContent = "Settings loaded";
  } catch (error) {
    $("save-state").textContent = "Settings unavailable";
    notice(`Could not load settings. ${error.message} Reload this dock to try again.`);
  }
}

$("add-mapping").addEventListener("click", () => {
  const row = addMapping();
  setMappingsDirty();
  row.querySelector("select").focus();
});
$("cooldown").addEventListener("input", setDirty);
$("override").addEventListener("input", setDirty);
for (const id of ["wake-phrase", "min-logprob", "max-no-speech", "input-channel"]) {
  $(id).addEventListener("input", setDirty);
}
$("require-wake-phrase").addEventListener("change", () => {
  updateListeningControls();
  setDirty();
});
$("input-device").addEventListener("change", () => {
  const selected = audioDevices.find((item) => deviceKey(item) === $("input-device").value);
  const previousChannel = chosenSource && !deviceKey(chosenSource) ? chosenSource.channel + 1 : 1;
  if (selected) {
    const {max_input_channels, muted, ...identity} = selected;
    chosenSource = identity;
  } else {
    chosenSource = null;
  }
  $("input-channel").value = selected?.mode === "device" && previousChannel <= selected.max_input_channels
    ? previousChannel : 1;
  renderDevices();
  setDirty();
});
$("clear-input").addEventListener("click", () => {
  chosenSource = null;
  renderDevices();
  setDirty();
});
$("capture-mode").addEventListener("change", () => {
  audioDevices = [];
  devicesError = "Checking microphones…";
  renderDevices();
  loadDevices();
  setDirty();
});

$("config-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (!configurationLoaded || saving) return;
  if (collectionChanging || sceneCollection !== editingCollection) {
    notice("Wait for OBS to load the active scene collection before saving.");
    return;
  }
  if (!$("config-form").reportValidity()) return;
  const mappings = [...$("mappings").children].map((row) => {
    const select = row.querySelector('[data-key="scene"]');
    const mapping = {phrase: row.querySelector('[data-key="phrase"]').value.trim(), scene: select.value.trim()};
    const uuid = select.selectedOptions[0]?.dataset.uuid;
    if (uuid) mapping.scene_uuid = uuid;
    return mapping;
  });
  if (mappings.some((mapping) => !mapping.phrase || !mapping.scene)) {
    notice("Each trigger needs a phrase and a scene name.");
    return;
  }
  if (mappings.some((row) => !(scenes?.includes(row.scene) &&
      (!row.scene_uuid || sceneUuids[row.scene] === row.scene_uuid)) &&
      !savedMappings.some((saved) => saved.scene === row.scene && saved.phrase === row.phrase &&
        saved.scene_uuid === row.scene_uuid))) {
    notice("Choose an available OBS scene for each changed trigger. Check the OBS connection and scene collection.");
    return;
  }
  const phrases = mappings.map((mapping) => mapping.phrase.toLocaleLowerCase());
  if (new Set(phrases).size !== phrases.length) {
    notice("Use a different phrase for each trigger.");
    return;
  }
  const wakePhrase = $("wake-phrase").value.trim();
  const requireWake = $("require-wake-phrase").checked;
  if (requireWake && (wakePhrase.length > 80 || !/[\p{L}\p{N}]/u.test(wakePhrase.normalize("NFKC")))) {
    notice("Enter a wake phrase with at least one letter or number, up to 80 characters.");
    $("wake-phrase").focus();
    return;
  }
  const cooldown = Number($("cooldown").value);
  const override = Number($("override").value);
  const minLogprob = Number($("min-logprob").value);
  const maxNoSpeech = Number($("max-no-speech").value);
  if (!Number.isFinite(cooldown) || cooldown < 0 || cooldown > 120 ||
      !Number.isFinite(override) || override < 0 || override > 3600 ||
      !Number.isFinite(minLogprob) || minLogprob < -5 || minLogprob > 0 ||
      !Number.isFinite(maxNoSpeech) || maxNoSpeech < 0 || maxNoSpeech > 1) {
    notice("Use timing and confidence values within the displayed limits.");
    return;
  }
  let inputDevice = chosenSource;
  if (chosenSource && (chosenSource.mode || "device") !== $("capture-mode").value) {
    notice("Choose a microphone for this capture method, or clear the saved input.");
    return;
  }
  if (deviceKey(chosenSource)) {
    const channel = Number($("input-channel").value);
    if (!Number.isSafeInteger(channel) || channel < 1 || channel > Number($("input-channel").max)) {
      notice("Choose a whole input channel number available on the selected device.");
      $("input-channel").focus();
      return;
    }
    inputDevice = {...chosenSource, mode: $("capture-mode").value, channel: channel - 1};
  }
  saving = true;
  $("save").disabled = true;
  $("save-state").textContent = "Saving…";
  const fields = settingsControls();
  fields.forEach((field) => { field.disabled = true; });
  try {
    const applied = await api("/api/config", {
      mappings,
      scene_collection: editingCollection,
      cooldown_seconds: cooldown,
      override_seconds: override,
      wake_phrase: wakePhrase,
      require_wake_phrase: requireWake,
      min_avg_logprob: minLogprob,
      max_no_speech_prob: maxNoSpeech,
      input_device: inputDevice,
    });
    dirty = false;
    mappingsDirty = false;
    savedMappings = mappings;
    configRevision += 1;
    controllerGeneration = applied.generation;
    $("cue-check-result").textContent = "";
    notice();
    $("save-state").textContent = "All changes saved";
    chosenSource = inputDevice;
    $("settings").open = false;
    $("settings-toggle").focus();
  } catch (error) {
    $("settings").open = true;
    notice(`Could not save settings. ${error.message}`);
    $("save-state").textContent = "Changes not saved";
  } finally {
    saving = false;
    fields.forEach((field) => { field.disabled = false; });
    updateListeningControls();
    await pollStatus();
  }
});

$("cue-check-phrase").addEventListener("input", () => {
  $("cue-check-result").textContent = "";
});

$("cue-check-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const field = $("cue-check-phrase");
  const submit = $("cue-check-submit");
  const status = $("cue-check-result");
  if (submit.disabled) return;
  submit.disabled = true;
  field.readOnly = true;
  status.textContent = "Checking saved triggers…";
  try {
    const result = await api("/api/voice-cue-check", {phrase: field.value});
    if (!result.scene) {
      status.textContent = "No saved trigger matches this phrase.";
    } else if (result.available === false) {
      status.textContent = `Matches “${result.scene}”, which is missing from the current OBS scene collection.`;
    } else if (result.available === null) {
      status.textContent = `Matches “${result.scene}”. Waiting for the OBS scene list to verify the target.`;
    } else {
      status.textContent = `Matches “${result.scene}” in the current OBS scene collection.`;
    }
  } catch (error) {
    status.textContent = `Could not check the phrase. ${error.message}`;
  } finally {
    field.readOnly = false;
    submit.disabled = false;
  }
});

$("enable").addEventListener("click", async () => {
  if (controlBusy || stopping) return;
  controlBusy = true;
  $("enable").disabled = true;
  try {
    enableRequest = emergencyLatched ? api("/api/rearm", {emergency_id: emergencyId}) : api("/api/enabled", {enabled: !enabled, generation: controllerGeneration});
    await enableRequest;
    if (!stopRequested) notice();
  } catch (error) {
    notice(`Could not change direction mode. ${error.message}`);
  } finally {
    controlBusy = false;
    enableRequest = null;
    await pollStatus();
  }
});

$("stop").addEventListener("click", async () => {
  // Stop remains available even if status polling fails or another action is pending.
  if (stopping) return;
  stopping = true;
  stopRequested = true;
  const pendingEnable = enableRequest;
  $("stop").disabled = true;
  $("enable").disabled = true;
  try {
    let firstStopError = null;
    let state = await api("/api/stop", {}).catch((error) => { firstStopError = error; });
    if (pendingEnable) {
      // Reassert stop after a previously submitted enable request has settled.
      await pendingEnable.catch(() => {});
      state = await api("/api/stop", {});
    } else if (firstStopError) throw firstStopError;
    enabled = false;
    if (state?.emergency_confirmed !== false) notice("Emergency stop applied. Automatic scene switching is disabled.");
    else notice();
  } catch (error) {
    notice(`Emergency stop could not reach the controller. ${error.message} Disable the controller directly.`);
  } finally {
    stopping = false;
    stopRequested = false;
    $("stop").disabled = false;
    await pollStatus();
  }
});

// Keep editing disabled until the initial settings are available.
settingsControls().forEach((field) => { field.disabled = true; });
loadConfig().then(() => {
  if (configurationLoaded) {
    settingsControls().forEach((field) => { field.disabled = false; });
    updateListeningControls();
  }
});
pollStatus();
setInterval(pollStatus, 1000);
setInterval(loadDiagnostics, 1000);
$("settings").addEventListener("toggle", () => {
  if (configurationLoaded && $("settings").open) loadDevices();
});
setInterval(() => {
  if (configurationLoaded && $("settings").open) loadDevices();
}, 3000);
