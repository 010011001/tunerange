/* Client-side import preview. Deliberately does not contact an import API,
   upload a file or retrieve a URL. Server-side authorization and limits must
   precede enabling public import. This script never touches the song player. */
(() => {
  "use strict";
  const byId = id => document.getElementById(id);
  const fileTab = byId("import-file-tab");
  if (!fileTab) return;
  const urlTab = byId("import-youtube-tab");
  const fileInput = byId("import-audio");
  const drop = byId("import-drop");
  const urlInput = byId("import-youtube-url");
  const check = byId("import-check");
  const status = byId("import-status");
  let mode = "file";
  let file = null;
  const maxBytes = 50 * 1024 * 1024;
  const icons = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="m5 12 5 5 9-10"/></svg>';
  function clearStatus() { status.hidden = true; status.textContent = ""; }
  function show(msg, error = false) {
    status.textContent = msg;
    status.dataset.error = String(error);
    status.hidden = false;
  }
  function switchTo(next) {
    mode = next;
    fileTab.setAttribute("aria-pressed", String(next === "file"));
    urlTab.setAttribute("aria-pressed", String(next === "youtube"));
    byId("import-file-panel").hidden = next !== "file";
    byId("import-youtube-panel").hidden = next !== "youtube";
    check.innerHTML = (next === "file" ? "Check audio file " : "Check YouTube link ") + icons;
    clearStatus();
  }
  function selectFile(files) {
    clearStatus();
    file = null;
    byId("import-file-name").textContent = "Choose or drop an audio file";
    byId("import-file-detail").textContent = "MP3, WAV, M4A or FLAC · up to 50 MB";
    if (files.length !== 1) { show("Choose just one audio file.", true); return; }
    const next = files[0];
    if (!/\.(mp3|wav|m4a|flac)$/i.test(next.name)) { show("Choose an MP3, WAV, M4A or FLAC audio file.", true); return; }
    if (!next.size || next.size > maxBytes) { show("Choose a non-empty audio file no larger than 50 MB.", true); return; }
    file = next;
    byId("import-file-name").textContent = next.name;
    byId("import-file-detail").textContent = (next.size / 1024 / 1024).toFixed(1) + " MB · Choose another file";
  }
  function checkLink(value) {
    let link;
    try { link = new URL(value.trim()); } catch (_) { return "Paste a valid HTTPS YouTube video link."; }
    const host = link.hostname.toLowerCase();
    if (link.protocol !== "https:" || link.username || link.password || link.port ||
        !["youtube.com","www.youtube.com","m.youtube.com","music.youtube.com","youtu.be"].includes(host)) return "Use an HTTPS link from YouTube or youtu.be.";
    if (link.pathname === "/playlist") return "Playlists aren't supported. Copy a standalone link to one song.";
    let id;
    if (host === "youtu.be") id = /^\/([\w-]{11})\/?$/.exec(link.pathname)?.[1];
    else if (link.pathname === "/watch" && link.searchParams.getAll("v").length === 1) id = link.searchParams.get("v");
    else if (link.pathname.startsWith("/shorts/")) id = /^\/shorts\/([\w-]{11})\/?$/.exec(link.pathname)?.[1];
    else if (link.pathname.startsWith("/live/")) return "Live stream links aren't supported. Choose a recorded song.";
    if (!id || !/^[A-Za-z0-9_-]{11}$/.test(id)) return "Choose a single standard YouTube video link.";
    return null;
  }
  document.querySelector(".import-primary").addEventListener("click", () => {
    byId("song-import").scrollIntoView({block:"start", behavior:"auto"});
    (mode === "file" ? fileTab : urlTab).focus({preventScroll:true});
  });
  fileTab.addEventListener("click", () => switchTo("file"));
  urlTab.addEventListener("click", () => switchTo("youtube"));
  drop.addEventListener("click", () => fileInput.click());
  fileInput.addEventListener("change", () => { if (fileInput.files.length) selectFile(fileInput.files); fileInput.value = ""; });
  drop.addEventListener("dragover", e => { e.preventDefault(); drop.classList.add("is-dragging"); });
  drop.addEventListener("dragleave", () => drop.classList.remove("is-dragging"));
  drop.addEventListener("drop", e => { e.preventDefault(); drop.classList.remove("is-dragging"); selectFile(e.dataTransfer.files); });
  urlInput.addEventListener("input", clearStatus);
  check.addEventListener("click", () => {
    if (mode === "file") {
      if (!file) return show("Choose a supported audio file first.", true);
      show("File selected. Audio format, duration and content will be verified when imports are enabled.");
    } else {
      const error = checkLink(urlInput.value);
      if (error) return show(error, true);
      show("Single-video link recognized. Duration, availability and music content still need server verification. No download started.");
    }
  });
  urlInput.addEventListener("keydown", e => { if (e.key === "Enter") { e.preventDefault(); check.click(); } });
})();
