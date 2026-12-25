/* Local rehearsal takes. Only the undelayed backing track goes to the
   speakers; compensate the separate recording branch before mixing. */
window.setupRecorder = function (state, formatTime) {
  "use strict";
  const el = id => document.getElementById(id);
  const player = el("player");
  const button = el("record");
  const dialog = el("takes");
  const list = el("take-list");
  const note = el("take-note");
  const Audio = window.AudioContext || window.webkitAudioContext;
  // Seconds. Browser audio latency is an estimate, not a guaranteed
  // round-trip measurement. Use modest directional fallbacks and cap the
  // correction; devices without any usable telemetry get 160 ms.
  const MAX_SYNC_DELAY = 0.75;
  const FALLBACK_OUTPUT = 0.08;
  const FALLBACK_INPUT = 0.08;
  function plausibleLatency(value) {
    return typeof value === "number" && Number.isFinite(value) &&
      value > 0 && value <= 1 ? value : null;
  }
  function estimateSync(ctx, track) {
    const base = plausibleLatency(ctx.baseLatency) || 0;
    const output = plausibleLatency(ctx.outputLatency);
    let input = null;
    try { input = plausibleLatency(track.getSettings?.().latency); }
    catch (_) { /* older browser or unsupported settings */ }
    return {
      seconds: Math.min(MAX_SYNC_DELAY,
        (output === null ? FALLBACK_OUTPUT : output) + base +
        (input === null ? FALLBACK_INPUT : input)),
      mode: output !== null && input !== null ? "estimated" :
        output !== null || input !== null || base > 0 ? "partial" : "fallback"
    };
  }
  let context, source, active, database;
  const temporary = new Map();
  const urls = [];

  function status(text) {
    el("record-status").textContent = text;
    el("record-status").hidden = !text;
  }

  // Resolve on transaction commit, so a quota error still leaves a download.
  async function store(mode, operation) {
    if (!database) {
      database = await new Promise((resolve, reject) => {
        // Retain the existing browser database so saved recordings remain available.
        const open = indexedDB.open("weddingsong-takes", 1);
        open.onupgradeneeded = () => {
          open.result.createObjectStore("takes", { keyPath: "id" }).createIndex("song", "song");
        };
        open.onsuccess = () => resolve(open.result);
        open.onerror = () => reject(open.error);
      });
    }
    return new Promise((resolve, reject) => {
      const tx = database.transaction("takes", mode);
      const request = operation(tx.objectStore("takes"));
      tx.oncomplete = () => resolve(request.result);
      tx.onabort = () => reject(tx.error);
    });
  }

  function clearList() {
    list.querySelectorAll("audio").forEach(audio => audio.pause());
    list.replaceChildren();
    urls.splice(0).forEach(url => URL.revokeObjectURL(url));
  }

  function addTake(take) {
    const card = document.createElement("article");
    const title = document.createElement("strong");
    title.textContent = take.title;
    const info = document.createElement("small");
    info.textContent = [new Date(take.id).toLocaleString(), take.mix, formatTime(take.seconds)].join(" · ");
    const audio = document.createElement("audio");
    audio.controls = true;
    audio.preload = "none";
    audio.src = URL.createObjectURL(take.blob);
    urls.push(audio.src);
    audio.onplay = () => list.querySelectorAll("audio").forEach(other => {
      if (other !== audio) other.pause();
    });
    const actions = document.createElement("div");
    actions.className = "take-actions";
    const download = document.createElement("a");
    download.href = audio.src;
    download.download = take.filename;
    download.textContent = "Download";
    actions.append(download);
    function action(label, click) {
      const control = document.createElement("button");
      control.className = "plain";
      control.textContent = label;
      control.onclick = click;
      actions.append(control);
    }
    if (navigator.share && navigator.canShare) {
      const file = new File([take.blob], take.filename, { type: take.blob.type });
      if (navigator.canShare({ files: [file] })) {
        action("Share", async () => {
          try { await navigator.share({ files: [file] }); }
          catch (e) {
            if (e.name !== "AbortError") note.textContent = "Sharing failed. Try Download instead.";
          }
        });
      }
    }
    action("Delete", async () => {
      if (!confirm("Delete this take from this browser?")) return;
      try {
        if (!temporary.delete(take.id)) await store("readwrite", s => s.delete(take.id));
        audio.pause();
        card.remove();
        if (!list.children.length) note.textContent = "No takes for this song yet.";
      } catch (_) { note.textContent = "Could not delete this take."; }
    });
    card.append(title, info, audio, actions);
    list.append(card);
  }

  async function showTakes(message) {
    const song = state.songId;
    player.pause();
    clearList();
    if (!dialog.open) dialog.showModal();
    note.textContent = "Opening recordings…";
    let saved = [];
    let unavailable = false;
    try { saved = await store("readonly", s => s.index("song").getAll(song)); }
    catch (_) { unavailable = true; }
    if (!dialog.open || song !== state.songId) return;
    clearList();
    const unsaved = [...temporary.values()].filter(t => t.song === song);
    const takes = saved.concat(unsaved).sort((a, b) => b.id - a.id);
    let hint = "Saved in this browser only. Download a copy to keep it.";
    if (!takes.length) hint = "No takes yet. Press Record to capture your voice with the song.";
    if (unavailable || unsaved.length) hint = "Browser storage unavailable. Download before closing this tab.";
    note.textContent = [message, hint].filter(Boolean).join(" ");
    takes.forEach(addTake);
    dialog.scrollTop = 0;
  }

  el("my-takes").onclick = () => showTakes();
  el("close-takes").onclick = () => dialog.close();
  dialog.addEventListener("close", clearList);

  function resumeAudio() {
    if (context && context.state !== "running") return context.resume();
  }

  function ready() {
    button.disabled = active ? !!active.finishing :
      (!state.hasAudio || !player.readyState || !!player.error);
  }

  function detachMusic(session) {
    if (session.musicConnected) {
      source.disconnect(session.music);
      session.musicConnected = false;
    }
  }

  // Buffer when possible without resetting currentTime. Some mobile browsers
  // only fetch once play() is called, so don't wait indefinitely.
  function waitForBuffer(session) {
    if (player.readyState >= 3) return Promise.resolve();
    player.preload = "auto";
    return new Promise(resolve => {
      const done = () => {
        clearTimeout(timer);
        player.removeEventListener("canplay", done);
        player.removeEventListener("error", done);
        session.cancelBufferWait = null;
        resolve();
      };
      const timer = setTimeout(done, 800);
      session.cancelBufferWait = done;
      player.addEventListener("canplay", done, { once: true });
      player.addEventListener("error", done, { once: true });
      if (player.readyState >= 3) done();
    });
  }

  function release(session) {
    clearInterval(session.timer);
    clearTimeout(session.tailTimer);
    session.cancelBufferWait?.();
    detachMusic(session);
    if (session.mic) session.mic.getTracks().forEach(t => t.stop());
    session.input?.disconnect();
    session.voice?.disconnect();
    session.music?.disconnect();
    session.delay?.disconnect();
    if (session.output) session.output.stream.getTracks().forEach(t => t.stop());
    if (active !== session) return;
    active = null;
    button.setAttribute("aria-pressed", "false");
    button.textContent = "Record";
    el("my-takes").disabled = false;
    ready();
  }

  function stopRecorder(session) {
    clearTimeout(session.tailTimer);
    if (session.recorder && session.recorder.state !== "inactive") {
      session.recorder.stop();
    }
    session.mic?.getTracks().forEach(t => t.stop());
  }

  function stop(message, immediate = false) {
    if (!active) return;
    const session = active;
    session.message = message || session.message;
    if (!session.recorder) {
      release(session);
      status("");
      return;
    }
    if (session.finishing) {
      if (immediate) stopRecorder(session);
      return;
    }
    if (session.recorder.state === "inactive") {
      // A browser may have already stopped it and queued its final data and
      // onstop events. Do not release the session until finish() consumes them.
      session.finishing = true;
      detachMusic(session);
      player.pause();
      stopRecorder(session);
      ready();
      return;
    }
    session.finishing = true;
    clearInterval(session.timer);
    // Stop letting new music enter the delay line (even if a new song loads)
    // but keep its already-buffered audio and the matching microphone tail.
    detachMusic(session);
    player.pause();
    button.disabled = true;
    status("Saving take…");
    if (immediate || document.hidden) stopRecorder(session);
    else session.tailTimer = setTimeout(() => stopRecorder(session),
      Math.ceil(session.sync.seconds * 1000) + 50);
  }

  async function finish(session) {
    if (session.finished || active !== session) return;
    session.finished = true;
    const seconds = (performance.now() - session.start) / 1000;
    const type = (session.recorder.mimeType || session.chunks[0]?.type || "audio/webm").split(";")[0];
    const blob = new Blob(session.chunks, { type });
    const take = session.take;
    release(session);
    status("");
    if (!blob.size) {
      status("No audio captured. Please try again.");
      return;
    }
    take.seconds = seconds;
    take.blob = blob;
    const extension = type.includes("mp4") ? "m4a" : type.split("/")[1];
    take.filename = [take.title, take.mix, new Date(take.id).toISOString().slice(0, 19)]
      .join(" - ").replace(/[^\p{L}\p{N} .#-]/gu, "-") + "." + extension;
    try { await store("readwrite", s => s.put(take)); }
    catch (_) { temporary.set(take.id, take); }
    if (state.songId === take.song && !active) showTakes(session.message);
  }

  async function start() {
    if (!Audio || !window.MediaRecorder || !navigator.mediaDevices?.getUserMedia) {
      status("Recording needs a microphone and a supported browser. Open this HTTPS link in Safari or Chrome.");
      return;
    }
    const session = { chunks: [], take: {
      id: Date.now(), song: state.songId, title: el("song-title").textContent,
      mix: [state.keyText, !state.vocals && "instrumental", !state.drums && "no drums"]
        .filter(Boolean).join(" · ")
    }};
    active = session;
    player.pause();
    if (player.ended) player.currentTime = 0;
    button.textContent = "Cancel";
    el("my-takes").disabled = true;
    status("Allow microphone access to record on this device.");
    try {
      // Resume during the tap. A media element can have just one source node.
      if (!context) context = new Audio({ latencyHint: "interactive" });
      await resumeAudio();
      if (active !== session) return;
      // Keep the browser's echo cancellation defaults for speaker use.
      // Latency is only a preference and unsupported constraints are ignored.
      const mic = await navigator.mediaDevices.getUserMedia({ audio: { latency: { ideal: 0.02 } } });
      if (active !== session) {
        mic.getTracks().forEach(t => t.stop());
        return;
      }
      session.mic = mic;
      await resumeAudio();
      if (active !== session) return;
      status("Preparing audio…");
      await waitForBuffer(session);
      if (active !== session) return;
      if (player.error || !state.hasAudio) throw new Error("Backing track unavailable");
      if (!source) {
        source = context.createMediaElementSource(player);
        // The singer must hear the original, undelayed backing track.
        source.connect(context.destination);
      }
      session.sync = estimateSync(context, mic.getAudioTracks()[0]);
      session.take.syncMs = Math.round(session.sync.seconds * 1000);
      session.take.syncMode = session.sync.mode;
      session.output = context.createMediaStreamDestination();
      session.music = context.createGain();
      session.music.gain.value = 0.45;
      session.delay = context.createDelay(MAX_SYNC_DELAY);
      session.delay.delayTime.value = session.sync.seconds;
      source.connect(session.music);
      session.musicConnected = true;
      session.music.connect(session.delay).connect(session.output);
      session.input = context.createMediaStreamSource(mic);
      session.voice = context.createGain();
      session.voice.gain.value = 0.9;
      session.input.connect(session.voice).connect(session.output);
      const mimeType = ["audio/mp4;codecs=mp4a.40.2", "audio/mp4", "audio/webm;codecs=opus", "audio/ogg;codecs=opus"]
        .find(type => MediaRecorder.isTypeSupported(type));
      const recorder = new MediaRecorder(session.output.stream, mimeType ? { mimeType } : {});
      session.recorder = recorder;
      recorder.ondataavailable = event => {
        if (event.data.size) session.chunks.push(event.data);
      };
      recorder.onstop = () => finish(session);
      recorder.onerror = () => stop("Recording was interrupted.", true);
      mic.getAudioTracks()[0].onended = () => stop("Microphone disconnected.");
      session.start = performance.now();
      recorder.start(1000);
      button.textContent = "Stop";
      button.setAttribute("aria-pressed", "true");
      function tick() {
        status("Recording · " + formatTime((performance.now() - session.start) / 1000));
      }
      tick();
      session.timer = setInterval(tick, 500);
      await player.play();
    } catch (error) {
      if (active !== session) return;
      if (session.recorder?.state === "recording") {
        stop("Playback could not start. Try playing the song first.");
        return;
      }
      release(session);
      status(error.name === "NotAllowedError" ?
        "Allow microphone access in browser settings, then tap Record again." :
        "Could not start recording. Check your microphone and try again.");
    }
  }

  button.onclick = () => active ? stop() : start();
  player.addEventListener("loadedmetadata", ready);
  player.addEventListener("pause", () => {
    if (player.paused && active?.recorder) stop();
  });
  player.addEventListener("ended", () => stop());
  player.addEventListener("error", () => { stop("Playback interrupted.", true); ready(); });
  document.addEventListener("visibilitychange", () => {
    if (document.hidden && active) stop("Recording stopped when the page was hidden.", true);
  });
  window.addEventListener("pagehide", () => stop(undefined, true));
  window.addEventListener("popstate", () => { if (dialog.open) dialog.close(); });
  return {
    stop, resumeAudio,
    reset() {
      stop();
      status("");
      button.disabled = true;
    }
  };
};
