(() => {
  "use strict";

  const state = {
    slots: [],
    nextId: 1,
    target: { path: null, info: null },
    busy: false,
    busyAction: null, // "merge" | "check" | "target" | null
    position: "end",
    merged: false,
    lastReport: null,
    showResult: false,
    actionError: null,
    mappingDialog: null,
    selectedSlotId: null,
  };

  const $ = (id) => document.getElementById(id);
  const numberFmt = new Intl.NumberFormat("en-US");
  const isMac = /Mac/i.test(navigator.platform || navigator.userAgent || "");
  const RECENTS_KEY = "gigset.recentSets.v1";
  const MAX_RECENTS = 8;

  function getRecents() {
    try {
      const parsed = JSON.parse(localStorage.getItem(RECENTS_KEY) || "[]");
      return Array.isArray(parsed) ? parsed.filter((item) => item && item.path) : [];
    } catch (error) {
      return [];
    }
  }

  function saveLocalRecents(list) {
    try {
      localStorage.setItem(RECENTS_KEY, JSON.stringify(list.slice(0, MAX_RECENTS)));
    } catch (error) {
      // Storage may be unavailable; recents are a convenience only.
    }
  }

  function rememberSet(info) {
    if (!info || !info.path) return;
    const list = getRecents().filter((item) => item.path !== info.path);
    list.unshift(info);
    saveLocalRecents(list);
    if (apiAvailable() && typeof window.pywebview.api.add_recent === "function") {
      window.pywebview.api.add_recent(info).catch(() => {});
    }
  }

  function forgetSet(path) {
    const list = getRecents().filter((item) => item.path !== path);
    saveLocalRecents(list);
    if (apiAvailable() && typeof window.pywebview.api.remove_recent === "function") {
      window.pywebview.api.remove_recent(path).catch(() => {});
    }
  }

  async function syncRecents() {
    if (!apiAvailable() || typeof window.pywebview.api.get_recents !== "function") return;
    try {
      const response = await window.pywebview.api.get_recents();
      if (response && response.ok && Array.isArray(response.recents)) {
        saveLocalRecents(response.recents);
        render();
      }
    } catch (error) {
      // Keep whatever is in localStorage.
    }
  }

  function recentSelectMarkup(disabled) {
    const recents = getRecents();
    const options = recents
      .map(
        (item) =>
          `<button type="button" class="recent-option" role="option" data-recent-path="${esc(item.path)}">${esc(item.name)}</button>`
      )
      .join("");
    return `<div class="recent-dropdown">
      <button type="button" class="recent-trigger" aria-haspopup="listbox" aria-expanded="false" aria-label="Choose a recently used set" ${disabled}>
        <span>Recent…</span><span class="recent-arrow" aria-hidden="true"></span>
      </button>
      <div class="recent-menu" role="listbox" hidden>
        ${options || '<div class="recent-empty">No recent sets</div>'}
      </div>
    </div>`;
  }

  function closeRecentMenus(except) {
    document.querySelectorAll(".recent-menu").forEach((menu) => {
      if (menu === except) return;
      menu.hidden = true;
      const trigger = menu.closest(".recent-dropdown")?.querySelector(".recent-trigger");
      if (trigger) trigger.setAttribute("aria-expanded", "false");
    });
  }

  function handleRecentHostClick(event, kind) {
    const trigger = event.target.closest(".recent-trigger");
    if (trigger) {
      const dropdown = trigger.closest(".recent-dropdown");
      const menu = dropdown.querySelector(".recent-menu");
      const willOpen = menu.hidden;
      closeRecentMenus(menu);
      menu.hidden = !willOpen;
      trigger.setAttribute("aria-expanded", String(willOpen));
      return;
    }
    const option = event.target.closest(".recent-option");
    if (option) {
      closeRecentMenus();
      const path = option.dataset.recentPath;
      if (kind === "source") chooseRecentForSource(path);
      else chooseRecentForTarget(path);
    }
  }

  async function resolveRecent(path) {
    const entry = getRecents().find((item) => item.path === path);
    if (apiAvailable() && typeof window.pywebview.api.get_info === "function") {
      try {
        return await window.pywebview.api.get_info(path);
      } catch (error) {
        return { ok: false, error: String(error) };
      }
    }
    return entry
      ? { ok: true, info: entry }
      : { ok: false, error: "The set could not be read." };
  }
  const MIN_TRANSPOSE = -12;
  const MAX_TRANSPOSE = 12;
  const FOLDER_ICON =
    '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3.5 7.2A1.7 1.7 0 0 1 5.2 5.5h4.3l1.8 2h7.5a1.7 1.7 0 0 1 1.7 1.7v7.6a1.7 1.7 0 0 1-1.7 1.7H5.2a1.7 1.7 0 0 1-1.7-1.7V7.2Z"/><path d="M3.8 9.8h16.4"/></svg>';

  // ------------------------------------------------------------------
  // Helpers
  // ------------------------------------------------------------------

  function esc(value) {
    return String(value ?? "").replace(/[&<>"']/g, (char) => {
      const map = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
      return map[char];
    });
  }

  function fmt(value) {
    const number = Number(value);
    return Number.isFinite(number) ? numberFmt.format(number) : String(value ?? "");
  }

  function plural(count, one, many) {
    return Number(count) === 1 ? one : many;
  }

  function pad2(value) {
    return String(value).padStart(2, "0");
  }

  function trackDepth(track, tracksById) {
    let depth = 0;
    let current = track;
    let guard = 0;
    while (current && current.group_id > 0) {
      const parent = tracksById.get(current.group_id);
      if (!parent || guard++ > 20) break;
      depth += 1;
      current = parent;
    }
    return depth;
  }

  function trackDescendants(groupId, tracks) {
    const ids = [];
    const walk = (parentId) => {
      for (const track of tracks) {
        if (track.group_id === parentId) {
          ids.push(track.id);
          walk(track.id);
        }
      }
    };
    walk(groupId);
    return ids;
  }

  function formatSigned(value) {
    const number = Number(value) || 0;
    return number > 0 ? `+${number}` : String(number);
  }

  function clampTranspose(value) {
    return Math.max(MIN_TRANSPOSE, Math.min(MAX_TRANSPOSE, value));
  }

  function parseTransposeInput(raw) {
    const text = String(raw ?? "")
      .trim()
      .replace(/[−–—]/g, "-")
      .replace(/\s+/g, "");
    if (!/^[+-]?\d+$/.test(text)) return { ok: false };
    let value = parseInt(text, 10);
    if (!Number.isFinite(value)) return { ok: false };
    let clamped = false;
    if (value < MIN_TRANSPOSE) {
      value = MIN_TRANSPOSE;
      clamped = true;
    } else if (value > MAX_TRANSPOSE) {
      value = MAX_TRANSPOSE;
      clamped = true;
    }
    return { ok: true, value, clamped };
  }

  function apiAvailable() {
    return !!(
      window.pywebview &&
      window.pywebview.api &&
      typeof window.pywebview.api.choose_source === "function" &&
      typeof window.pywebview.api.choose_target === "function" &&
      typeof window.pywebview.api.merge === "function"
    );
  }

  function filledSlots() {
    return state.slots.filter((slot) => slot.path && slot.info);
  }

  function anySlotLoading() {
    return state.slots.some((slot) => slot.loading);
  }

  function liveFamily(info) {
    // "12.2" and "12.2.1" are the same Live 12.2 family; 12.2 vs 12.3 is not.
    return String(info.live_short || "")
      .split(".")
      .slice(0, 2)
      .join(".");
  }

  function compute() {
    const filled = filledSlots();
    const targetInfo = state.target.info;
    // Every imported song is followed by one empty separator scene.
    const newScenes =
      filled.reduce((sum, slot) => sum + Number(slot.info.scene_count || 0), 0) + filled.length;
    const newClips = filled.reduce((sum, slot) => sum + Number(slot.info.clip_count || 0), 0);
    let totalScenes = targetInfo ? Number(targetInfo.scene_count || 0) + newScenes : null;
    if (
      state.merged &&
      state.lastReport &&
      state.lastReport.summary &&
      state.lastReport.summary.target_scenes_after !== undefined
    ) {
      // The displayed songs are already in the target – don't count them twice.
      totalScenes = Number(state.lastReport.summary.target_scenes_after);
    }
    const majorMismatch =
      !!targetInfo && filled.some((slot) => slot.info.live_major !== targetInfo.live_major);
    const versionMismatch =
      !!targetInfo &&
      !majorMismatch &&
      filled.some((slot) => liveFamily(slot.info) !== liveFamily(targetInfo));
    return { filled, targetInfo, newScenes, newClips, totalScenes, majorMismatch, versionMismatch };
  }

  function newSetlist() {
    if (state.busy || anySlotLoading()) return;
    state.slots = [];
    state.nextId = 1;
    state.target = { path: null, info: null };
    state.position = "end";
    state.mappingDialog = null;
    state.selectedSlotId = null;
    invalidateResult();
    document
      .querySelectorAll('input[name="insert-position"]')
      .forEach((input) => (input.checked = input.value === "end"));
    addEmptySlot();
    render();
  }

  function invalidateResult() {
    state.merged = false;
    state.lastReport = null;
    state.showResult = false;
    state.actionError = null;
  }

  function toast(message, type = "info", timeout = 4200) {
    const stack = $("toast-stack");
    if (!stack) return;
    const node = document.createElement("div");
    node.className = `toast ${type}`;
    node.setAttribute("role", type === "error" ? "alert" : "status");
    node.textContent = message;
    stack.appendChild(node);
    while (stack.children.length > 4) {
      stack.removeChild(stack.firstElementChild);
    }
    const ttl = type === "error" ? Math.max(timeout, 6800) : timeout;
    let timer = null;
    const dismiss = () => {
      node.style.opacity = "0";
      window.setTimeout(() => node.remove(), 200);
    };
    const arm = () => {
      timer = window.setTimeout(dismiss, ttl);
    };
    arm();
    node.addEventListener("mouseenter", () => window.clearTimeout(timer));
    node.addEventListener("mouseleave", arm);
    node.addEventListener("focusin", () => window.clearTimeout(timer));
    node.addEventListener("focusout", arm);
  }

  function checkBridge() {
    const warning = $("bridge-warning");
    if (!warning) return;
    warning.classList.toggle("hidden", apiAvailable());
  }

  async function openPath(path) {
    if (!path) return;
    if (!apiAvailable() || typeof window.pywebview.api.open_path !== "function") {
      toast("The open-file feature is only available in the app.", "error");
      return;
    }
    try {
      const response = await window.pywebview.api.open_path(path);
      if (response && !response.ok) {
        toast(response.error || "The file could not be opened.", "error");
      }
    } catch (error) {
      toast(String(error), "error");
    }
  }

  async function revealPath(path) {
    if (!path) return;
    if (!apiAvailable() || typeof window.pywebview.api.reveal !== "function") {
      toast("The reveal-folder feature is only available in the app.", "error");
      return;
    }
    try {
      const response = await window.pywebview.api.reveal(path);
      if (response && !response.ok) {
        toast(response.error || "The folder could not be opened.", "error");
      }
    } catch (error) {
      toast(String(error), "error");
    }
  }

  function metaMarkup(info) {
    const parts = [
      `<span class="meta-item meta-version">Live ${esc(info.live_short)}</span>`,
      `<span class="meta-item">${fmt(info.scene_count)} ${plural(info.scene_count, "scene", "scenes")}</span>`,
      `<span class="meta-item">${fmt(info.track_count)} ${plural(info.track_count, "track", "tracks")}</span>`,
      `<span class="meta-item">${fmt(info.clip_count)} ${plural(info.clip_count, "clip", "clips")}</span>`,
    ];
    return parts.join("");
  }

  // ------------------------------------------------------------------
  // Source slots
  // ------------------------------------------------------------------

  function addEmptySlot() {
    const slot = {
      id: state.nextId++,
      path: null,
      info: null,
      loading: false,
      transpose: 0,
      excludedTracks: new Set(),
    };
    state.slots.push(slot);
    return slot;
  }

  function renderSources() {
    const list = $("source-list");
    const locked = state.busy || anySlotLoading();
    const recentHost = $("source-recent");
    if (recentHost) recentHost.innerHTML = recentSelectMarkup(locked ? "disabled" : "");
    list.innerHTML = state.slots
      .map((slot, index) => {
        const num = pad2(index + 1);
        const disabled = state.busy || slot.loading ? "disabled" : "";
        const showRemove = !!slot.path || state.slots.length > 1;
        const removeDisabled = locked ? "disabled" : "";

        if (slot.path && slot.info) {
          const transpose = Number(slot.transpose) || 0;
          const tracks = Array.isArray(slot.info.tracks) ? slot.info.tracks : [];
          const includedCount = tracks.filter(
            (track) => !slot.excludedTracks.has(track.id)
          ).length;
          const pickerLabel =
            slot.excludedTracks.size === 0
              ? `All ${tracks.length} ${plural(tracks.length, "track", "tracks")} included`
              : `${includedCount} of ${tracks.length} tracks included`;
          const tracksById = new Map(tracks.map((track) => [track.id, track]));
          const trackPicker = tracks.length
            ? `
                <details class="track-picker">
                  <summary><span>${pickerLabel}</span></summary>
                  <div class="track-picker-list">
                    ${tracks
                      .map((track) => {
                        const depth = trackDepth(track, tracksById);
                        const descendants = trackDescendants(track.id, tracks);
                        const allChecked =
                          !slot.excludedTracks.has(track.id) &&
                          descendants.every((id) => !slot.excludedTracks.has(id));
                        return `
                          <label class="track-picker-row${track.kind === "group" ? " is-group" : ""}" style="padding-left:${depth * 14}px">
                            <input type="checkbox" data-track-toggle data-track-id="${esc(track.id)}" data-track-kind="${esc(track.kind || "")}" data-group-id="${esc(track.group_id ?? -1)}" ${allChecked ? "checked" : ""} ${disabled} />
                            <span class="track-picker-type">${esc(track.kind_label || track.kind || "")}</span>
                            <span class="track-picker-name">${esc(track.name)}</span>
                          </label>`;
                      })
                      .join("")}
                  </div>
                </details>`
            : "";
          return `
            <div class="slot filled${state.selectedSlotId === slot.id ? " selected" : ""}" data-slot-id="${slot.id}">
              <div class="slot-title-row" draggable="true" title="Drag to reorder">
                <span class="slot-index">${num}</span>
                <span class="file-name" title="${esc(slot.path)}">${esc(slot.info.name)}</span>
              </div>
              <div class="slot-main">
                <div class="slot-body">
                  <div class="slot-meta">${metaMarkup(slot.info)}</div>
                  <div class="transpose-row">
                    <span class="transpose-label" title="Transposition in semitones, e.g. +5: F becomes Bb. 0 = original key.">Transpose</span>
                    <div class="transpose-stepper" role="group" aria-label="Transposition in semitones">
                      <button class="transpose-btn" type="button" data-action="transpose-down" title="One semitone down" aria-label="One semitone down" ${disabled}>−</button>
                      <input class="transpose-input" type="text" inputmode="numeric" autocomplete="off" spellcheck="false" data-transpose-input value="${esc(formatSigned(transpose))}" aria-label="Transposition in semitones (${MIN_TRANSPOSE} to +${MAX_TRANSPOSE})" ${disabled} />
                      <button class="transpose-btn" type="button" data-action="transpose-up" title="One semitone up" aria-label="One semitone up" ${disabled}>+</button>
                    </div>
                    <span class="transpose-unit">semitones</span>
                  </div>
                  ${trackPicker}
                </div>
                <div class="slot-actions">
                  <button class="btn small ghost" type="button" data-action="choose" title="Choose a different source set" ${disabled}>
                    ${slot.loading ? '<span class="spinner"></span>' : "Change set…"}
                  </button>
                  <button class="icon-btn folder" type="button" data-action="reveal" title="Reveal in Finder" aria-label="Reveal source set in Finder" ${disabled}>${FOLDER_ICON}</button>
                  <button class="icon-btn danger" type="button" data-action="remove" title="Remove" aria-label="Remove source set" ${removeDisabled}>×</button>
                </div>
              </div>
            </div>`;
        }

        return `
          <div class="slot empty${slot.loading ? " loading" : ""}" data-slot-id="${slot.id}">
            <div class="slot-index">${num}</div>
            <div class="slot-body">
              <span class="empty-label">${slot.loading ? "Reading file…" : "No source set selected"}</span>
            </div>
            <div class="slot-actions">
              <button class="btn small outline-accent" type="button" data-action="choose" ${disabled}>
                ${slot.loading ? '<span class="spinner"></span> Please wait' : "Choose set…"}
              </button>
              ${
                showRemove
                  ? `<button class="icon-btn danger" type="button" data-action="remove" title="Remove empty slot" aria-label="Remove empty slot" ${removeDisabled}>×</button>`
                  : ""
              }
            </div>
          </div>`;
      })
      .join("");

    $("add-source").disabled = locked;
  }

  async function chooseForSlot(id) {
    if (state.busy || anySlotLoading()) return;
    const slot = state.slots.find((item) => item.id === id);
    if (!slot) return;
    if (!apiAvailable()) {
      checkBridge();
      toast("Please launch the app via run.command or run.bat — file dialogs are not available in the browser.", "error");
      return;
    }

    slot.loading = true;
    state.actionError = null;
    render();

    let response;
    try {
      response = await window.pywebview.api.choose_source();
    } catch (error) {
      response = { ok: false, error: String(error) };
    }
    slot.loading = false;
    applySourceResponse(slot, response);
  }

  function applySourceResponse(slot, response) {
    if (!state.slots.includes(slot)) {
      render();
      return;
    }
    if (!response || response.cancelled) {
      render();
      return;
    }
    if (!response.ok) {
      toast(response.error || "The file could not be read.", "error");
      render();
      return;
    }

    const duplicate = state.slots.some(
      (item) => item.id !== slot.id && item.path === response.path
    );
    if (duplicate) {
      toast(`"${response.info.name}" is already selected as a source set.`, "error");
      render();
      return;
    }
    if (state.target.path === response.path) {
      toast(
        `"${response.info.name}" is already the target set. Please choose a different source set.`,
        "error"
      );
      render();
      return;
    }

    const wasFilled = !!slot.path;
    slot.path = response.path;
    slot.info = response.info;
    if (wasFilled) slot.transpose = 0;
    slot.excludedTracks = new Set();
    rememberSet(response.info);
    invalidateResult();
    render();
    toast(
      wasFilled
        ? `"${response.info.name}" was replaced.`
        : `"${response.info.name}" was added to the setlist.`,
      "success",
      2400
    );
  }

  async function chooseRecentForSlot(id, path) {
    if (state.busy || anySlotLoading() || !path) return;
    const slot = state.slots.find((item) => item.id === id);
    if (!slot) return;
    const response = await resolveRecent(path);
    if (!response || !response.ok || !response.info) {
      forgetSet(path);
      toast((response && response.error) || "The set could not be read.", "error");
      render();
      return;
    }
    response.path = response.info.path || path;
    applySourceResponse(slot, response);
  }

  async function addSourceAndChoose() {
    if (state.busy || anySlotLoading()) return;
    let empty = state.slots.find((slot) => !slot.path);
    if (!empty) {
      empty = addEmptySlot();
      render();
    }
    await chooseForSlot(empty.id);
  }

  async function chooseRecentForSource(path) {
    if (!path || state.busy || anySlotLoading()) return;
    let empty = state.slots.find((slot) => !slot.path);
    if (!empty) {
      empty = addEmptySlot();
      render();
    }
    await chooseRecentForSlot(empty.id, path);
  }

  function removeSlot(id) {
    if (state.busy || anySlotLoading()) return;
    state.slots = state.slots.filter((slot) => slot.id !== id);
    if (state.selectedSlotId === id) state.selectedSlotId = null;
    if (state.slots.length === 0) {
      addEmptySlot();
    }
    invalidateResult();
    render();
  }

  function changeTranspose(id, delta) {
    if (state.busy || anySlotLoading()) return;
    const slot = state.slots.find((item) => item.id === id);
    if (!slot) return;
    const next = clampTranspose((Number(slot.transpose) || 0) + delta);
    if (next === (Number(slot.transpose) || 0)) return;
    slot.transpose = next;
    invalidateResult();
    render();
  }

  function commitTranspose(id, rawValue) {
    if (state.busy || anySlotLoading()) return;
    const slot = state.slots.find((item) => item.id === id);
    if (!slot) return;
    const parsed = parseTransposeInput(rawValue);
    if (!parsed.ok) {
      toast(
        `Please enter a whole number between ${MIN_TRANSPOSE} and +${MAX_TRANSPOSE} semitones.`,
        "error"
      );
      render();
      return;
    }
    if (parsed.clamped) {
      toast(
        `Transposition limited to ${MIN_TRANSPOSE} to +${MAX_TRANSPOSE} semitones.`,
        "info",
        3600
      );
    }
    if ((Number(slot.transpose) || 0) === parsed.value) {
      render();
      return;
    }
    slot.transpose = parsed.value;
    invalidateResult();
    render();
  }

  // ------------------------------------------------------------------
  // Target slot
  // ------------------------------------------------------------------

  function renderTarget() {
    const container = $("target-slot");
    const loading = state.busyAction === "target";
    const disabled = state.busy || loading ? "disabled" : "";
    const recentHost = $("target-recent");
    if (recentHost) recentHost.innerHTML = recentSelectMarkup(disabled);
    const info = state.target.info;

    if (info) {
      container.innerHTML = `
        <div class="slot filled target-slot">
          <div class="slot-title-row">
            <span class="file-name" title="${esc(state.target.path)}">${esc(info.name)}</span>
          </div>
          <div class="slot-body">
            <div class="slot-meta">
              <span class="meta-item meta-version">Live ${esc(info.live_short)}</span>
              <span class="meta-item">${fmt(info.scene_count)} ${plural(info.scene_count, "scene", "scenes")}</span>
              <span class="meta-item">${fmt(info.track_count)} ${plural(info.track_count, "track", "tracks")}</span>
            </div>
            <div class="slot-actions">
              <button class="btn small ghost" type="button" data-target-action="choose" title="Choose a different target set" ${disabled}>
                ${loading ? '<span class="spinner"></span>' : "Change target"}
              </button>
              <button class="icon-btn folder" type="button" data-target-action="reveal" title="Reveal in Finder" aria-label="Reveal target set in Finder" ${disabled}>${FOLDER_ICON}</button>
              <button class="icon-btn danger" type="button" data-target-action="clear" title="Remove target" aria-label="Remove target set" ${disabled}>×</button>
            </div>
          </div>
        </div>`;
    } else {
      container.innerHTML = `
        <div class="slot empty empty-target${loading ? " loading" : ""}">
          <div class="slot-body">
            <span class="empty-label">${loading ? "Reading file…" : "No target set selected"}</span>
          </div>
          <div class="slot-actions">
            <button class="btn small outline-accent" type="button" data-target-action="choose" ${disabled}>
              ${loading ? '<span class="spinner"></span> Please wait' : "Choose target set…"}
            </button>
          </div>
        </div>`;
    }

    const note = $("target-note");
    const computed = compute();
    note.className = "target-note hidden";
    if (!info) return;

    if (computed.majorMismatch) {
      note.classList.remove("hidden");
      note.classList.add("danger");
      note.innerHTML =
        "<span><strong>Different Live major versions.</strong> Sources and target must be saved with the same Live major version. Please open and save the sets in a shared Live version.</span>";
    } else if (computed.versionMismatch) {
      note.classList.remove("hidden");
      note.innerHTML =
        "<span><strong>Different Live versions.</strong> Sources and target were saved with different Live versions. Merging is possible — please check the result in Live afterwards.</span>";
    } else if (state.merged) {
      note.classList.remove("hidden");
      note.classList.add("info");
      note.innerHTML = `<span><strong>Applied.</strong> The target now contains ${fmt(info.scene_count)} ${plural(info.scene_count, "scene", "scenes")} and ${fmt(info.track_count)} ${plural(info.track_count, "track", "tracks")}. Change the selection to add more songs.</span>`;
    }
  }

  async function chooseTarget() {
    if (state.busy || anySlotLoading()) return;
    if (!apiAvailable()) {
      checkBridge();
      toast("Please launch the app via run.command or run.bat — file dialogs are not available in the browser.", "error");
      return;
    }
    state.busy = true;
    state.busyAction = "target";
    state.actionError = null;
    render();

    let response;
    try {
      response = await window.pywebview.api.choose_target();
    } catch (error) {
      response = { ok: false, error: String(error) };
    }
    state.busy = false;
    state.busyAction = null;

    if (!response || response.cancelled) {
      render();
      return;
    }
    if (!response.ok) {
      render();
      toast(response.error || "The file could not be read.", "error");
      return;
    }
    if (state.slots.some((slot) => slot.path === response.path)) {
      render();
      toast(
        `"${response.info.name}" is already selected as a source set. Please choose a different set as the target.`,
        "error"
      );
      return;
    }
    state.target = { path: response.path, info: response.info };
    rememberSet(response.info);
    invalidateResult();
    render();
  }

  async function chooseRecentForTarget(path) {
    if (state.busy || anySlotLoading() || !path) return;
    const response = await resolveRecent(path);
    if (!response || !response.ok || !response.info) {
      forgetSet(path);
      toast((response && response.error) || "The set could not be read.", "error");
      render();
      return;
    }
    response.path = response.info.path || path;
    if (state.slots.some((slot) => slot.path === response.path)) {
      toast(
        `"${response.info.name}" is already selected as a source set. Please choose a different set as the target.`,
        "error"
      );
      render();
      return;
    }
    state.target = { path: response.path, info: response.info };
    rememberSet(response.info);
    invalidateResult();
    render();
  }

  function clearTarget() {
    if (state.busy || anySlotLoading()) return;
    state.target = { path: null, info: null };
    invalidateResult();
    render();
  }

  // ------------------------------------------------------------------
  // Setlist preview and actions
  // ------------------------------------------------------------------

  function renderAction() {
    const computed = compute();
    const { filled, newScenes, newClips, totalScenes, majorMismatch } = computed;
    const anyLoading = anySlotLoading();

    $("song-count").textContent = `${filled.length} ${plural(filled.length, "song", "songs")}`;

    const playlist = $("playlist");
    if (filled.length === 0) {
      playlist.innerHTML = '<p class="playlist-empty">No songs selected yet.</p>';
    } else {
      playlist.innerHTML = filled
        .map(
          (slot, index) => `
            <div class="playlist-item">
              <span class="playlist-num">${index + 1}</span>
              <span class="playlist-name" title="${esc(slot.path)}">${esc(slot.info.name)}</span>
              ${
                Number(slot.transpose) !== 0
                  ? `<span class="playlist-transpose">${esc(formatSigned(slot.transpose))} st</span>`
                  : ""
              }
              <span class="playlist-scenes">${fmt(slot.info.scene_count)} scenes</span>
            </div>`
        )
        .join("");
    }

    $("sum-new-scenes").textContent = `+${fmt(newScenes)}`;
    $("sum-new-clips").textContent = `+${fmt(newClips)}`;
    $("sum-total-scenes").textContent =
      totalScenes === null ? "–" : fmt(totalScenes);

    const canRun =
      filled.length > 0 &&
      !!state.target.path &&
      !!state.target.info &&
      !state.busy &&
      !anyLoading &&
      !state.merged &&
      !majorMismatch;

    const mergeBtn = $("merge-btn");
    mergeBtn.disabled = !canRun;

    if (state.busyAction === "check") {
      mergeBtn.innerHTML = '<span class="spinner"></span><span>Checking…</span>';
    } else if (state.busyAction === "merge") {
      mergeBtn.innerHTML = '<span class="spinner"></span><span>Adding…</span>';
    } else if (state.merged) {
      mergeBtn.innerHTML = "<span>✓ Applied</span>";
    } else {
      mergeBtn.innerHTML = "<span>Add to target set</span>";
    }

    const errorBox = $("action-error");
    if (state.actionError) {
      errorBox.textContent = state.actionError;
      errorBox.classList.remove("hidden");
    } else {
      errorBox.textContent = "";
      errorBox.classList.add("hidden");
    }
  }

  // ------------------------------------------------------------------
  // Result card
  // ------------------------------------------------------------------

  function trackPillsMarkup(row, set) {
    const pills = [];
    const semitones = Number(set.transpose) || 0;
    const pitchedTrack = row.source_kind === "audio" || row.source_kind === "midi";
    if (pitchedTrack && semitones !== 0) {
      if (row.transpose === "excluded") {
        pills.push('<span class="pill pill-muted">Transpose off</span>');
      } else {
        pills.push(`<span class="pill pill-transpose">${esc(formatSigned(semitones))} st</span>`);
      }
    }
    if (row.warp_mode) {
      const warpClass = /unchanged/i.test(row.warp_mode) ? "pill-muted" : "pill-warp";
      pills.push(`<span class="pill ${warpClass}">${esc(row.warp_mode)}</span>`);
    }
    if (Number(row.source_clips) > 0) {
      pills.push(
        `<span class="clip-pill">${fmt(row.clips_copied)} ${plural(row.clips_copied, "clip", "clips")}</span>`
      );
    }
    return pills.length ? `<span class="track-pills">${pills.join("")}</span>` : "";
  }

  function trackRowMarkup(row, set) {
    const mapped = row.action === "mapped";
    const badge = mapped
      ? '<span class="badge mapped">mapped</span>'
      : '<span class="badge created">new</span>';
    const targetPart = mapped
      ? `<span class="track-arrow" aria-hidden="true">→</span><span class="track-target" title="${esc(row.target_name)}">${esc(row.target_name)}</span>`
      : "";
    const notePart = row.note
      ? `<span class="track-row-note">${esc(row.note)}</span>`
      : "";
    return `
      <div class="track-row ${mapped ? "is-mapped" : "is-created"}">
        ${badge}
        <span class="track-type">${esc(row.source_type)}</span>
        <span class="track-name" title="${esc(row.source_name)}">${esc(row.source_name)}</span>
        ${targetPart}
        ${trackPillsMarkup(row, set)}
        ${notePart}
      </div>`;
  }

  function setMarkup(set, index) {
    const rows = (set.tracks || []).map((row) => trackRowMarkup(row, set)).join("");
    const notes = (set.notes || [])
      .map((note) => `<p class="set-note">Note: ${esc(note)}</p>`)
      .join("");
    const trackWord = set.tracks.length === 1 ? "track" : "tracks";
    const semitones = Number(set.transpose) || 0;
    const transposeLabel =
      semitones === 0 ? "no transposition" : `transposition ${formatSigned(semitones)} st`;
    const meta = `${esc(set.live_version || "Ableton Live")} · ${fmt(set.tracks.length)} ${trackWord} · ${esc(transposeLabel)}`;
    return `
      <div class="result-set">
        <div class="set-head">
          <span class="set-num">${pad2(index + 1)}</span>
          <div class="set-head-text">
            <h4 class="set-name" title="${esc(set.path || set.name)}">${esc(set.name)}</h4>
            <p class="set-meta">${meta}</p>
          </div>
          <span class="set-add">+${fmt(set.scenes_added)} scenes · +${fmt(set.clips_added)} clips</span>
        </div>
        <div class="track-rows">${rows || '<p class="set-note">No tracks in this set.</p>'}</div>
        ${notes ? `<div class="set-notes">${notes}</div>` : ""}
      </div>`;
  }

  function renderResult() {
    const card = $("result-card");
    const report = state.lastReport;
    if (!report || !state.showResult) {
      card.classList.add("hidden");
      card.innerHTML = "";
      return;
    }

    const summary = report.summary || {};
    const warnings = report.warnings || [];
    const sets = report.sets || [];

    card.classList.remove("hidden");

    const title = `${fmt(summary.sources)} ${plural(summary.sources, "song", "songs")} · +${fmt(summary.scenes_added)} ${plural(summary.scenes_added, "scene", "scenes")} · +${fmt(summary.clips_added)} ${plural(summary.clips_added, "clip", "clips")}`;
    const sub = `"${report.target_name}" was saved (${fmt(summary.target_scenes_before)} → ${fmt(summary.target_scenes_after)} scenes, ${fmt(summary.target_tracks_before)} → ${fmt(summary.target_tracks_after)} tracks).`;

    const backupMarkup =
      report.backup_path
        ? `
          <div class="backup-box">
            <div class="backup-text">
              <span class="backup-label">Original backup</span>
              <span class="backup-path" title="${esc(report.backup_path)}">${esc(report.backup_path)}</span>
            </div>
            <button class="btn small ghost" type="button" data-result-action="reveal" data-path="${esc(report.backup_path)}">
              ${isMac ? "Reveal in Finder" : "Reveal in Explorer"}
            </button>
          </div>`
        : "";

    const warningMarkup = warnings.length
      ? `<div class="warning-list">${warnings
          .map((warning) => `<div class="warning-item"><span>${esc(warning)}</span></div>`)
          .join("")}</div>`
      : "";

    card.innerHTML = `
      <div class="result-head">
        <div class="result-icon" aria-hidden="true">✓</div>
        <div class="result-head-text">
          <p class="eyebrow">Applied</p>
          <h2>${title}</h2>
          <p class="result-sub">${esc(sub)}</p>
        </div>
        <button class="icon-btn result-close" type="button" data-result-action="close" title="Close report" aria-label="Close report">×</button>
      </div>

      <div class="action-buttons">
        <button class="btn primary" type="button" data-result-action="open-target" data-path="${esc(report.target || "")}">Open Target Set</button>
        <button class="btn ghost" type="button" data-result-action="new-setlist">Create new setlist</button>
      </div>

      <div class="stat-grid">
        <div class="stat accent"><strong>+${fmt(summary.scenes_added)}</strong><span>Scenes</span></div>
        <div class="stat accent"><strong>+${fmt(summary.clips_added)}</strong><span>Clips</span></div>
        <div class="stat"><strong>${fmt(summary.tracks_created)}</strong><span>new tracks</span></div>
        <div class="stat"><strong>${fmt(summary.tracks_mapped)}</strong><span>mapped tracks</span></div>
      </div>

      ${backupMarkup}
      ${warningMarkup}

      <div class="result-sets">${sets.map(setMarkup).join("")}</div>`;
  }

  // ------------------------------------------------------------------
  // Running the merge
  // ------------------------------------------------------------------

  function mergeInputs() {
    const computed = compute();
    if (computed.filled.length === 0) {
      toast("Please select at least one source set.", "error");
      return null;
    }
    if (!state.target.path) {
      toast("Please select a target set.", "error");
      return null;
    }
    if (computed.majorMismatch) {
      toast("Sources and target must be saved with the same Live major version.", "error");
      return null;
    }
    if (!apiAvailable()) {
      checkBridge();
      toast("The app is not connected to the interface. Please launch via run.command or run.bat.", "error");
      return null;
    }
    return computed.filled.map((slot) => ({
      path: slot.path,
      transpose: Number(slot.transpose) || 0,
      exclude_tracks: Array.from(slot.excludedTracks),
    }));
  }

  async function runMergeCheck() {
    if (state.busy || anySlotLoading()) return;
    const sources = mergeInputs();
    if (!sources) return;

    state.busy = true;
    state.busyAction = "check";
    state.actionError = null;
    state.showResult = false;
    state.lastReport = null;
    render();

    let response;
    try {
      response = await window.pywebview.api.preflight(
        sources,
        state.target.path,
        state.position
      );
    } catch (error) {
      response = { ok: false, error: String(error) };
    }
    state.busy = false;
    state.busyAction = null;

    if (!response || !response.ok) {
      const message = (response && response.error) || "An error occurred while checking.";
      state.actionError = message;
      render();
      toast(message, "error", 7000);
      return;
    }

    const report = response.report;
    const rows = [];
    for (const set of report.sets || []) {
      const mappedTargets = new Set(
        (set.tracks || [])
          .filter((row) => row.action === "mapped")
          .map((row) => row.target_id)
      );
      for (const row of set.tracks || []) {
        if (row.action === "mapped") continue;
        rows.push({
          setPath: set.path,
          setName: set.name,
          sourceId: row.source_id,
          sourceName: row.source_name,
          sourceType: row.source_type,
          sourceKind: row.source_kind,
          mappedTargets,
          targetId: "",
        });
      }
    }

    if (rows.length === 0) {
      performMerge(sources, {});
      return;
    }

    state.mappingDialog = {
      rows,
      targetTracks: report.target_tracks || [],
      sources,
    };
    render();
    renderMappingDialog();
  }

  function renderMappingDialog() {
    const backdrop = $("mapping-modal");
    const dialog = state.mappingDialog;
    if (!backdrop) return;
    if (!dialog) {
      backdrop.classList.add("hidden");
      $("mapping-list").innerHTML = "";
      return;
    }
    document.querySelector(".app").inert = true;

    $("mapping-summary").textContent =
      `${dialog.rows.length} ${plural(dialog.rows.length, "track was", "tracks were")} not mapped automatically. ` +
      "Please choose a target track from the target set for each track, or create a new track.";

    $("mapping-list").innerHTML = dialog.rows
      .map((row) => {
        const taken = new Set(row.mappedTargets);
        for (const other of dialog.rows) {
          if (other !== row && other.setPath === row.setPath && other.targetId) {
            taken.add(Number(other.targetId));
          }
        }
        const options = dialog.targetTracks
          .filter((track) => track.kind === row.sourceKind && !taken.has(track.id))
          .map((track) => {
            const selected = String(track.id) === String(row.targetId) ? " selected" : "";
            return `<option value="${track.id}"${selected}>${esc(track.name)} (${esc(track.kind_label)})</option>`;
          })
          .join("");
        return `
          <div class="mapping-row">
            <div class="mapping-source">
              <span class="mapping-set" title="${esc(row.setPath)}">${esc(row.setName)}</span>
              <span class="mapping-track"><span class="track-type">${esc(row.sourceType)}</span><span class="track-name">${esc(row.sourceName)}</span></span>
              <button class="icon-btn mapping-exclude" type="button" data-mapping-action="exclude" data-row-index="${dialog.rows.indexOf(row)}" title="Do not transfer this track" aria-label="Do not transfer ${esc(row.sourceName)}">×</button>
            </div>
            <select data-mapping-select data-set="${esc(row.setPath)}" data-source-id="${esc(row.sourceId)}" data-row-index="${dialog.rows.indexOf(row)}" aria-label="Target track for ${esc(row.sourceName)}">
              <option value="">Create new track</option>
              ${options}
            </select>
          </div>`;
      })
      .join("");

    $("mapping-list")
      .querySelectorAll("select[data-mapping-select]")
      .forEach((select) => {
        select.addEventListener("change", (event) => {
          const row = dialog.rows[Number(event.target.dataset.rowIndex)];
          if (!row) return;
          row.targetId = event.target.value;
          renderMappingDialog();
        });
      });

    backdrop.classList.remove("hidden");
    const first = $("mapping-list").querySelector("select");
    if (first) first.focus();
  }

  function closeMappingDialog() {
    if (!state.mappingDialog) return;
    state.mappingDialog = null;
    document.querySelector(".app").inert = false;
    renderMappingDialog();
    $("merge-btn").focus();
  }

  function excludeMappingRow(index) {
    const dialog = state.mappingDialog;
    if (!dialog) return;
    const row = dialog.rows[index];
    if (!row) return;
    const source = dialog.sources.find((entry) => entry.path === row.setPath);
    if (source && !source.exclude_tracks.includes(row.sourceId)) {
      source.exclude_tracks.push(row.sourceId);
    }
    dialog.rows.splice(index, 1);
    if (dialog.rows.length === 0) {
      state.mappingDialog = null;
      document.querySelector(".app").inert = false;
      renderMappingDialog();
      performMerge(dialog.sources, {});
      return;
    }
    renderMappingDialog();
  }

  function confirmMapping() {
    const dialog = state.mappingDialog;
    if (!dialog) return;
    const trackMap = {};
    for (const row of dialog.rows) {
      if (!row.targetId) continue;
      const targetId = Number(row.targetId);
      if (!trackMap[row.setPath]) trackMap[row.setPath] = {};
      trackMap[row.setPath][row.sourceId] = targetId;
    }
    state.mappingDialog = null;
    renderMappingDialog();
    performMerge(dialog.sources, trackMap);
  }

  async function performMerge(sources, trackMap) {
    if (state.busy || anySlotLoading()) return;
    state.busy = true;
    state.busyAction = "merge";
    state.actionError = null;
    state.showResult = false;
    state.lastReport = null;
    render();

    let response;
    try {
      response = await window.pywebview.api.merge(
        sources,
        state.target.path,
        state.position,
        trackMap
      );
    } catch (error) {
      response = { ok: false, error: String(error) };
    }
    state.busy = false;
    state.busyAction = null;

    if (!response || !response.ok) {
      const message = (response && response.error) || "An error occurred while merging.";
      state.actionError = message;
      render();
      toast(message, "error", 7000);
      return;
    }

    state.lastReport = response.report;
    state.showResult = true;
    state.merged = true;
    // The target's scene/track counts changed; refresh its metadata.
    try {
      if (typeof window.pywebview.api.get_info === "function") {
        const refreshed = await window.pywebview.api.get_info(response.report.target);
        if (refreshed && refreshed.ok && refreshed.info) {
          state.target.info = refreshed.info;
        }
      }
    } catch (error) {
      // Non-fatal: the merge itself succeeded; counts refresh on next selection.
    }
    render();
    window.setTimeout(() => {
      const card = $("result-card");
      if (card && !card.classList.contains("hidden")) {
        card.scrollIntoView({ behavior: "smooth", block: "nearest" });
      }
    }, 60);
  }

  // ------------------------------------------------------------------
  // Main render + events
  // ------------------------------------------------------------------

  function syncTopCardHeights() {
    const sources = document.querySelector(".sources-card");
    const target = document.querySelector(".target-card");
    if (!sources || !target) return;
    target.style.minHeight = "";
    if (!window.matchMedia("(min-width: 941px)").matches) return;
    const noSources = !state.slots.some((slot) => slot.path);
    const noTarget = !(state.target && state.target.info);
    if (noSources && noTarget) {
      target.style.minHeight = `${sources.offsetHeight}px`;
    }
  }

  function render() {
    renderSources();
    renderTarget();
    renderAction();
    renderResult();
    syncTopCardHeights();
  }

  window.addEventListener("resize", syncTopCardHeights);
  if (document.fonts && document.fonts.ready) {
    document.fonts.ready.then(syncTopCardHeights);
  }

  $("source-list").addEventListener("click", (event) => {
    const button = event.target.closest("button[data-action]");
    if (!button) return;
    const holder = button.closest("[data-slot-id]");
    if (!holder) return;
    const id = Number(holder.dataset.slotId);
    const action = button.dataset.action;
    if (action === "choose") chooseForSlot(id);
    else if (action === "remove") removeSlot(id);
    else if (action === "transpose-down") changeTranspose(id, -1);
    else if (action === "transpose-up") changeTranspose(id, 1);
    else if (action === "reveal") {
      const slot = state.slots.find((item) => item.id === id);
      if (slot && slot.path) revealPath(slot.path);
    }
  });

  $("source-list").addEventListener("mousedown", (event) => {
    const title = event.target.closest(".slot-title-row");
    const holder = title ? title.closest("[data-slot-id]") : null;
    if (!holder) return;
    const id = Number(holder.dataset.slotId);
    state.selectedSlotId = id;
    document
      .querySelectorAll("#source-list .slot.selected")
      .forEach((el) => el.classList.remove("selected"));
    holder.classList.add("selected");
  });

  document.addEventListener("mousedown", (event) => {
    if (event.target.closest("#source-list .slot-title-row")) return;
    if (state.selectedSlotId === null) return;
    state.selectedSlotId = null;
    document
      .querySelectorAll("#source-list .slot.selected")
      .forEach((el) => el.classList.remove("selected"));
  });

  let dragState = null;

  function clearDropMarkers() {
    document
      .querySelectorAll(".slot.drop-before, .slot.drop-after")
      .forEach((el) => el.classList.remove("drop-before", "drop-after"));
  }

  $("source-list").addEventListener("dragstart", (event) => {
    const title = event.target.closest(".slot-title-row");
    if (!title || state.busy || anySlotLoading()) {
      event.preventDefault();
      return;
    }
    const holder = title.closest("[data-slot-id]");
    const slot = holder
      ? state.slots.find((item) => item.id === Number(holder.dataset.slotId))
      : null;
    if (!slot || !slot.path) {
      event.preventDefault();
      return;
    }
    state.selectedSlotId = slot.id;
    document
      .querySelectorAll("#source-list .slot.selected")
      .forEach((el) => el.classList.remove("selected"));
    holder.classList.add("selected");
    dragState = { id: slot.id, dropIndex: null };
    holder.classList.add("dragging");
    event.dataTransfer.effectAllowed = "move";
    event.dataTransfer.setData("text/plain", String(slot.id));
  });

  $("source-list").addEventListener("dragover", (event) => {
    if (!dragState) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = "move";
    const list = $("source-list");
    const slotEls = Array.from(list.querySelectorAll(".slot[data-slot-id]"));
    let insertIndex = slotEls.length;
    for (let i = 0; i < slotEls.length; i += 1) {
      const rect = slotEls[i].getBoundingClientRect();
      if (event.clientY < rect.top + rect.height / 2) {
        insertIndex = i;
        break;
      }
    }
    dragState.dropIndex = insertIndex;
    clearDropMarkers();
    if (insertIndex < slotEls.length) {
      slotEls[insertIndex].classList.add("drop-before");
    } else if (slotEls.length) {
      slotEls[slotEls.length - 1].classList.add("drop-after");
    }
  });

  $("source-list").addEventListener("drop", (event) => {
    if (!dragState) return;
    event.preventDefault();
    const fromIndex = state.slots.findIndex((slot) => slot.id === dragState.id);
    let insertIndex = dragState.dropIndex;
    if (fromIndex < 0 || insertIndex === null) {
      dragState = null;
      clearDropMarkers();
      return;
    }
    const [moved] = state.slots.splice(fromIndex, 1);
    let toIndex = insertIndex;
    if (fromIndex < insertIndex) toIndex -= 1;
    state.slots.splice(Math.max(0, Math.min(toIndex, state.slots.length)), 0, moved);
    dragState = null;
    clearDropMarkers();
    invalidateResult();
    render();
  });

  $("source-list").addEventListener("dragend", () => {
    dragState = null;
    clearDropMarkers();
    document.querySelectorAll(".slot.dragging").forEach((el) => el.classList.remove("dragging"));
  });

  $("source-list").addEventListener("change", (event) => {
    const toggle = event.target.closest("input[data-track-toggle]");
    if (toggle) {
      const holder = toggle.closest("[data-slot-id]");
      const slot = holder
        ? state.slots.find((item) => item.id === Number(holder.dataset.slotId))
        : null;
      if (!slot) return;
      const trackId = Number(toggle.dataset.trackId);
      const details = toggle.closest(".track-picker");
      const tracks = Array.isArray(slot.info.tracks) ? slot.info.tracks : [];
      const tracksById = new Map(tracks.map((track) => [track.id, track]));
      const setIncluded = (id, included) => {
        if (included) slot.excludedTracks.delete(id);
        else slot.excludedTracks.add(id);
      };
      const setBox = (id, included) => {
        const box = details && details.querySelector(`input[data-track-id="${id}"]`);
        if (box) box.checked = included;
      };

      if (toggle.dataset.trackKind === "group") {
        const affected = [trackId, ...trackDescendants(trackId, tracks)];
        for (const id of affected) {
          setIncluded(id, toggle.checked);
          setBox(id, toggle.checked);
        }
      } else {
        setIncluded(trackId, toggle.checked);
      }

      // Keep ancestor group checkboxes in sync (indeterminate when partial).
      for (const track of tracks) {
        if (track.kind !== "group") continue;
        const box = details && details.querySelector(`input[data-track-id="${track.id}"]`);
        if (!box) continue;
        const children = trackDescendants(track.id, tracks);
        const checkedCount = children.filter((id) => !slot.excludedTracks.has(id)).length;
        const ownIncluded = !slot.excludedTracks.has(track.id);
        box.checked = ownIncluded && checkedCount === children.length;
        box.indeterminate = checkedCount > 0 && checkedCount < children.length;
      }

      invalidateResult();
      const label = details && details.querySelector("summary span");
      if (label) {
        label.textContent =
          slot.excludedTracks.size === 0
            ? `All ${tracks.length} ${plural(tracks.length, "track", "tracks")} included`
            : `${tracks.filter((t) => !slot.excludedTracks.has(t.id)).length} of ${tracks.length} tracks included`;
      }
      return;
    }
    const input = event.target.closest("input[data-transpose-input]");
    if (!input) return;
    const holder = input.closest("[data-slot-id]");
    if (!holder) return;
    commitTranspose(Number(holder.dataset.slotId), input.value);
  });

  $("source-list").addEventListener("keydown", (event) => {
    const input = event.target.closest("input[data-transpose-input]");
    if (!input) return;
    if (event.key === "Enter") {
      event.preventDefault();
      input.blur();
    } else if (event.key === "Escape") {
      const holder = input.closest("[data-slot-id]");
      const slot = holder
        ? state.slots.find((item) => item.id === Number(holder.dataset.slotId))
        : null;
      input.value = formatSigned(slot ? slot.transpose : 0);
      input.blur();
    }
  });

  $("source-list").addEventListener("focusin", (event) => {
    const input = event.target.closest("input[data-transpose-input]");
    if (input) input.select();
  });

  $("add-source").addEventListener("click", () => {
    addSourceAndChoose();
  });

  $("target-slot").addEventListener("click", (event) => {
    const button = event.target.closest("button[data-target-action]");
    if (!button) return;
    if (button.dataset.targetAction === "choose") chooseTarget();
    else if (button.dataset.targetAction === "clear") clearTarget();
    else if (button.dataset.targetAction === "reveal" && state.target.path) {
      revealPath(state.target.path);
    }
  });

  $("source-recent").addEventListener("click", (event) => {
    handleRecentHostClick(event, "source");
  });

  $("target-recent").addEventListener("click", (event) => {
    handleRecentHostClick(event, "target");
  });

  document.addEventListener("click", (event) => {
    if (!event.target.closest(".recent-dropdown")) closeRecentMenus();
  });

  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") closeRecentMenus();
  });

  $("position-box").addEventListener("change", (event) => {
    const input = event.target.closest('input[name="insert-position"]');
    if (!input) return;
    state.position = input.value === "start" ? "start" : "end";
    invalidateResult();
    render();
  });

  $("merge-btn").addEventListener("click", () => runMergeCheck());

  $("mapping-list").addEventListener("click", (event) => {
    const exclude = event.target.closest('[data-mapping-action="exclude"]');
    if (exclude) excludeMappingRow(Number(exclude.dataset.rowIndex));
  });

  $("mapping-modal").addEventListener("click", (event) => {
    if (event.target === $("mapping-modal")) {
      closeMappingDialog();
    } else if (event.target.closest('[data-mapping-action="cancel"]')) {
      closeMappingDialog();
    }
  });
  $("mapping-cancel").addEventListener("click", () => closeMappingDialog());
  $("mapping-confirm").addEventListener("click", () => confirmMapping());
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && state.mappingDialog) {
      closeMappingDialog();
      return;
    }
    if (event.key === "Tab" && state.mappingDialog) {
      const focusables = Array.from(
        $("mapping-modal").querySelectorAll("button, select, input, [tabindex]:not([tabindex='-1'])")
      ).filter((el) => !el.disabled && el.offsetParent !== null);
      if (!focusables.length) return;
      const first = focusables[0];
      const last = focusables[focusables.length - 1];
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    }
  });

  $("result-card").addEventListener("click", async (event) => {
    const button = event.target.closest("button[data-result-action]");
    if (!button) return;
    const action = button.dataset.resultAction;
    if (action === "close") {
      state.showResult = false;
      renderResult();
    } else if (action === "reveal") {
      revealPath(button.dataset.path);
    } else if (action === "open-target") {
      openPath(button.dataset.path);
    } else if (action === "new-setlist") {
      newSetlist();
    }
  });

  window.addEventListener("pywebviewready", () => {
    checkBridge();
    syncRecents();
  });

  // Initial state: one empty source slot, no target.
  addEmptySlot();
  render();
  window.setTimeout(checkBridge, 500);
  window.setTimeout(syncRecents, 700);
})();
