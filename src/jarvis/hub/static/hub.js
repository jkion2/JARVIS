// JARVIS hub: conversation, desk list and feed (from the laptop), voice (from the PC).
// API: see jarvis/hub/web.py. Voice protocol: see jarvis/voice/server.py ("ambient" mode).
const $ = (id) => document.getElementById(id);
const TOKEN_KEY = "jarvis_hub_token";

const state = { feed: [], desk: [], voice: null };
// Inside the JARVIS desktop app (jarvis/desktop), Python exposes a few helpers.
const desktop = () => window.pywebview && window.pywebview.api;

// --- access code ------------------------------------------------------------------------
// From the link (https://.../hub/#token=...) or typed once; kept in this device's storage.
function token() {
  const m = location.hash.match(/token=([^&]+)/);
  if (m) {
    localStorage.setItem(TOKEN_KEY, decodeURIComponent(m[1]));
    history.replaceState(null, "", location.pathname + location.search); // not in the address bar
  }
  return localStorage.getItem(TOKEN_KEY);
}

async function api(path, options = {}) {
  const resp = await fetch(`/hub/api/${path}`, {
    ...options,
    headers: { Authorization: `Bearer ${token()}`, "Content-Type": "application/json" },
  });
  if (resp.status === 401) {
    localStorage.removeItem(TOKEN_KEY);
    askForToken("That access code didn't work.");
    throw new Error("unauthorized");
  }
  return resp;
}

function askForToken(message = "") {
  $("token-msg").textContent = message;
  $("token-form").hidden = false;
}

$("token-form").addEventListener("submit", (e) => {
  e.preventDefault();
  localStorage.setItem(TOKEN_KEY, $("token").value.trim());
  $("token-form").hidden = true;
  boot();
});

// --- the orb ----------------------------------------------------------------------------
// Loudness (0..1) of whatever JARVIS is doing: its own speech, or sir's voice while it listens.
function rms(analyser) {
  if (!analyser) return 0;
  const buf = new Float32Array(analyser.fftSize);
  analyser.getFloatTimeDomainData(buf);
  let sum = 0;
  for (const v of buf) sum += v * v;
  return Math.sqrt(sum / buf.length);
}
const orb = new Orb($("orb"), () => {
  if (voice.playing) return Math.min(1, rms(voice.outLevel) * 5);
  if (voice.server === "hearing" && !voice.muted) return Math.min(1, rms(voice.inLevel) * 6);
  return 0;
});

// --- conversation -----------------------------------------------------------------------
// The latest exchange shows as captions under the orb; the full history is one click away.
let captionTimer;
function caption(role, text) {
  clearTimeout(captionTimer);
  if (role === "user") {
    $("cap-you").textContent = text;
    $("cap-jarvis").textContent = "";
  } else {
    $("cap-jarvis").textContent = text;
    captionTimer = setTimeout(() => { $("cap-you").textContent = ""; $("cap-jarvis").textContent = ""; }, 45_000);
  }
}

function addLine(role, text, extra = "") {
  const div = document.createElement("div");
  div.className = `line ${role} ${extra}`.trim();
  div.textContent = text;
  $("log").appendChild(div);
  div.scrollIntoView({ block: "end" });
  if (text !== "…") caption(role, text);
  return div;
}

function setReply(div, text) {
  div.textContent = text;
  div.classList.remove("pending");
  caption("assistant", text);
}

$("history").addEventListener("click", () => {
  const open = $("log").hidden;
  $("log").hidden = !open;
  $("history").setAttribute("aria-pressed", String(open));
  if (open) $("log").scrollTop = $("log").scrollHeight;
});

const PANELS_KEY = "jarvis_hub_panels_hidden";
function setPanels(hidden) {
  document.body.classList.toggle("panels-hidden", hidden);
  localStorage.setItem(PANELS_KEY, hidden ? "1" : "");
}
setPanels(!!localStorage.getItem(PANELS_KEY));
$("panels").addEventListener("click", () => setPanels(!document.body.classList.contains("panels-hidden")));

$("ask").addEventListener("submit", async (e) => {
  e.preventDefault();
  const text = $("text").value.trim();
  if (!text) return;
  $("text").value = "";
  addLine("user", text);
  const pending = addLine("assistant", "…", "pending");
  typing = true;
  renderVoice();
  try {
    const resp = await api("chat", { method: "POST", body: JSON.stringify({ text }) });
    const body = await resp.json();
    setReply(pending, resp.ok ? body.reply : "My language model is offline at the moment, sir. Is the PC asleep?");
  } catch {
    setReply(pending, "I can't reach the laptop right now.");
  }
  typing = false;
  renderVoice();
  orb.flash();
  refresh(); // a reply may have changed the desk list
});

// --- desk list + feed -------------------------------------------------------------------
function renderDesk() {
  const list = $("desk-list");
  list.replaceChildren(
    ...state.desk.map((t) => {
      const li = document.createElement("li");
      const done = document.createElement("button");
      done.title = "Done";
      done.setAttribute("aria-label", `Mark done: ${t.text}`);
      done.onclick = async () => {
        await api(`desk/${t.id}/done`, { method: "POST" });
        state.desk = state.desk.filter((d) => d.id !== t.id);
        renderDesk();
      };
      const span = document.createElement("span");
      span.textContent = t.text;
      li.append(done, span);
      return li;
    }),
  );
  $("desk-empty").hidden = state.desk.length > 0;
  $("desk-count").textContent = state.desk.length || "";
}

function ago(iso) {
  const s = (Date.now() - new Date(iso)) / 1000;
  if (s < 60) return "just now";
  if (s < 3600) return `${Math.round(s / 60)}m ago`;
  if (s < 86400) return `${Math.round(s / 3600)}h ago`;
  return new Date(iso).toLocaleDateString(undefined, { month: "short", day: "numeric" });
}

function renderFeed() {
  $("feed-list").replaceChildren(
    ...state.feed.map((item) => {
      const li = document.createElement("li");
      li.className = `${item.level} ${item.seen ? "" : "unseen"}`;
      const meta = document.createElement("div");
      meta.className = "meta";
      meta.innerHTML = '<span class="lvl"></span>';
      meta.append(`${item.source} · ${ago(item.at)}`);
      const title = document.createElement("div");
      title.className = "title";
      title.textContent = item.title;
      li.append(meta, title);
      if (item.body) {
        const body = document.createElement("div");
        body.className = "body";
        body.textContent = item.body;
        li.append(body);
      }
      return li;
    }),
  );
  $("feed-empty").hidden = state.feed.length > 0;
  const unseen = state.feed.filter((i) => !i.seen).length;
  $("feed-count").textContent = unseen || "";
}

async function refresh() {
  const resp = await api("state");
  const s = await resp.json();
  state.feed = s.feed;
  state.desk = s.desk;
  renderDesk();
  renderFeed();
  return s;
}

setInterval(() => renderFeed(), 60_000); // keep "5m ago" current

// --- live updates (Server-Sent Events over fetch, so the access code goes in a header) --
async function listen() {
  for (;;) {
    try {
      const resp = await api("stream");
      const reader = resp.body.pipeThrough(new TextDecoderStream()).getReader();
      let buffer = "";
      for (;;) {
        const { value, done } = await reader.read();
        if (done) break;
        buffer += value;
        let cut;
        while ((cut = buffer.indexOf("\n\n")) >= 0) {
          const chunk = buffer.slice(0, cut);
          buffer = buffer.slice(cut + 2);
          if (chunk.startsWith("data: ")) onEvent(JSON.parse(chunk.slice(6)));
        }
      }
    } catch (err) {
      if (err.message === "unauthorized") return;
    }
    await new Promise((r) => setTimeout(r, 3000)); // the laptop restarted or Wi-Fi blinked
    refresh().catch(() => {});
  }
}

function greet(text) {
  if (desktop()) desktop().show(); // sir just sat down: bring the window up
  addLine("assistant", text, "greeting");
  say(text);
  refresh();
}

// Opened as the JARVIS app (?app=1): ask for the greeting now; it comes back in the reply.
async function greetOnOpen() {
  if (!new URLSearchParams(location.search).has("app")) return;
  try {
    const resp = await api("presence", { method: "POST", body: JSON.stringify({ event: "launch" }) });
    const body = await resp.json();
    if (body.text) greet(body.text);
  } catch {}
}

function onEvent(event) {
  if (event.type === "feed") {
    state.feed.unshift(event.item);
    state.feed = state.feed.slice(0, 30);
    renderFeed();
    if (event.item.level === "alert") notify(event.item);
  } else if (event.type === "greeting") {
    greet(event.text);
  } else if (event.type === "desk_changed") {
    refresh();
  }
}

function notify(item) {
  // A Windows notification in the corner, only when the window isn't in front.
  if (document.visibilityState === "visible") return;
  if (desktop()) return desktop().notify(`JARVIS · ${item.source}`, item.title);
  if (!("Notification" in window) || Notification.permission !== "granted") return;
  new Notification(`JARVIS · ${item.source}`, { body: item.title, tag: `feed-${item.id}` });
}

// --- voice (PC) -------------------------------------------------------------------------
let typing = false; // waiting on a typed reply
const voice = { inLevel: null, outLevel: null, out: null, ctx: null, stream: null, ws: null, rate: 24000, playHead: 0, sources: new Set(),
  playing: false, server: "listening", engaged: false, muted: false, online: false, wanted: false };

const VOICE_LABELS = {
  off: "Voice off", waiting: "Say “JARVIS”", engaged: "Listening", hearing: "Hearing you…",
  thinking: "Thinking…", speaking: "Speaking", offline: "Voice offline", muted: "Muted",
};

function renderVoice() {
  let s = "off";
  if (voice.wanted) {
    if (!voice.online) s = "offline";
    else if (voice.muted) s = "muted";
    else if (voice.playing) s = "speaking";
    else if (voice.server === "hearing" || voice.server === "thinking") s = voice.server;
    else s = voice.engaged ? "engaged" : "waiting";
  }
  document.body.dataset.voice = s;
  orb.setState(typing && s !== "speaking" ? "thinking" : { off: "idle", waiting: "idle" }[s] ?? s);
  $("voice-label").textContent = VOICE_LABELS[s];
  $("mute").hidden = !voice.wanted;
  $("mute").setAttribute("aria-pressed", String(voice.muted));
  $("mute").title = voice.muted ? "Muted: click to listen again" : "Stop listening";
  $("mic-select").hidden = !voice.wanted || $("mic-select").options.length === 0;
}

function setPlaying(value) {
  if (value === voice.playing) return;
  voice.playing = value;
  sendVoice({ type: "playback", playing: value });
  renderVoice();
}

function sendVoice(msg) {
  if (voice.ws && voice.ws.readyState === WebSocket.OPEN) voice.ws.send(JSON.stringify(msg));
}

function say(text) {
  // Spoken by the PC. Voice may still be connecting (JARVIS just opened): hold it a minute.
  if (voice.muted) return;
  if (voice.online) return sendVoice({ type: "say", text });
  voice.pendingSay = { text, until: Date.now() + 60_000 };
}

// While the JARVIS window is in front, sir is talking to JARVIS: no wake word needed.
function sendAttention() {
  sendVoice({ type: "attention", on: document.visibilityState === "visible" && document.hasFocus() });
}
window.addEventListener("focus", sendAttention);
window.addEventListener("blur", sendAttention);
document.addEventListener("visibilitychange", sendAttention);

function playPcm(buffer) {
  const ctx = voice.ctx;
  const pcm = new Int16Array(buffer);
  const audio = ctx.createBuffer(1, pcm.length, voice.rate);
  const data = audio.getChannelData(0);
  for (let i = 0; i < pcm.length; i++) data[i] = pcm[i] / 32768;
  const src = ctx.createBufferSource();
  src.buffer = audio;
  src.connect(voice.out);
  const at = voice.playHead > ctx.currentTime ? voice.playHead : ctx.currentTime + 0.25;
  src.start(at);
  voice.playHead = at + audio.duration;
  voice.sources.add(src);
  setPlaying(true);
  src.onended = () => {
    voice.sources.delete(src);
    if (voice.sources.size === 0) setPlaying(false);
  };
}

function stopPlayback() {
  for (const src of voice.sources) {
    src.onended = null;
    try { src.stop(); } catch {}
  }
  voice.sources.clear();
  voice.playHead = 0;
  setPlaying(false);
}

async function startVoice() {
  if (!state.voice || voice.wanted) return;
  voice.wanted = true;
  renderVoice();
  try {
    voice.ctx = new AudioContext();
    await voice.ctx.resume();
    // Speech goes out through an analyser, so the orb can pulse with it.
    voice.outLevel = voice.ctx.createAnalyser();
    voice.outLevel.fftSize = 1024;
    voice.out = voice.outLevel;
    voice.outLevel.connect(voice.ctx.destination);
    await voice.ctx.audioWorklet.addModule("/hub/voice/mic-worklet.js");
    voice.mic = new AudioWorkletNode(voice.ctx, "mic", { processorOptions: { targetRate: 16000 } });
    voice.mic.port.onmessage = (e) => {
      if (!voice.muted && voice.ws && voice.ws.readyState === WebSocket.OPEN) voice.ws.send(e.data);
    };
    const silent = voice.ctx.createGain();
    silent.gain.value = 0;
    voice.mic.connect(silent).connect(voice.ctx.destination);
    voice.inLevel = voice.ctx.createAnalyser();
    voice.inLevel.fftSize = 1024;
    await openMic();
    connectVoice();
  } catch (err) {
    voice.wanted = false;
    renderVoice();
    $("voice-label").textContent = "Click to enable voice";
  }
}

// --- which microphone ----------------------------------------------------------------------
const MIC_KEY = "jarvis_hub_mic";

async function openMic() {
  // The chosen mic (kept on this device), or Windows' default if none was chosen or it's gone.
  const wanted = localStorage.getItem(MIC_KEY);
  const audio = { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1 };
  let stream;
  try {
    stream = await navigator.mediaDevices.getUserMedia({ audio: wanted ? { ...audio, deviceId: { exact: wanted } } : audio });
  } catch (err) {
    if (!wanted) throw err;
    localStorage.removeItem(MIC_KEY); // unplugged: fall back to the default
    stream = await navigator.mediaDevices.getUserMedia({ audio });
  }
  if (voice.source) voice.source.disconnect();
  if (voice.stream) voice.stream.getTracks().forEach((t) => t.stop());
  voice.stream = stream;
  voice.source = voice.ctx.createMediaStreamSource(stream);
  voice.source.connect(voice.mic);
  voice.source.connect(voice.inLevel);
  await listMics();
}

async function listMics() {
  const select = $("mic-select");
  const mics = (await navigator.mediaDevices.enumerateDevices()).filter((d) => d.kind === "audioinput");
  const current = voice.stream && voice.stream.getAudioTracks()[0].getSettings().deviceId;
  select.replaceChildren(
    ...mics
      .filter((d) => d.deviceId !== "communications") // a duplicate of one of the others
      .map((d) => {
        const o = document.createElement("option");
        o.value = d.deviceId;
        o.textContent = (d.label || "Microphone").replace(/^(Default|Communications) - /, "");
        if (d.deviceId === "default") o.textContent = `Windows default (${o.textContent})`;
        o.selected = d.deviceId === (localStorage.getItem(MIC_KEY) || current);
        return o;
      }),
  );
  select.hidden = mics.length === 0;
}

$("mic-select").addEventListener("change", async (e) => {
  localStorage.setItem(MIC_KEY, e.target.value);
  try {
    await openMic();
    caption("assistant", `Listening through ${e.target.selectedOptions[0].textContent}, sir.`);
  } catch {
    caption("assistant", "I couldn't open that microphone, sir.");
  }
});
navigator.mediaDevices?.addEventListener?.("devicechange", () => voice.stream && listMics());

function connectVoice() {
  const url = state.voice.url.replace(/^http/, "ws") + "/ws";
  const ws = new WebSocket(url);
  voice.ws = ws;
  ws.binaryType = "arraybuffer";
  ws.onopen = () => ws.send(JSON.stringify({ type: "hello", token: state.voice.token, mode: "ambient" }));
  ws.onmessage = (e) => {
    if (typeof e.data !== "string") return playPcm(e.data);
    const msg = JSON.parse(e.data);
    if (msg.type === "ready") {
      voice.rate = msg.sample_rate;
      voice.online = true;
      sendAttention();
      const held = voice.pendingSay;
      voice.pendingSay = null;
      if (held && Date.now() < held.until) say(held.text);
    } else if (msg.type === "state") {
      voice.server = msg.state;
    } else if (msg.type === "engaged") {
      voice.engaged = msg.engaged;
    } else if (msg.type === "transcript" && !msg.spoken_only) {
      addLine(msg.role, msg.text);
    } else if (msg.type === "interrupt") {
      stopPlayback();
    } else if (msg.type === "mute") {
      // "Mute" / "shut up": the mic stays off until sir turns it back on.
      if (!voice.muted) toggleMute();
      caption("assistant", "Muted. Click the microphone button, or the tray icon, to turn me back on.");
    }
    renderVoice();
  };
  ws.onclose = () => {
    stopPlayback();
    voice.online = false;
    voice.engaged = false;
    renderVoice();
    if (voice.wanted) setTimeout(connectVoice, 5000); // the PC is asleep, off, or restarting
  };
}

$("voice").addEventListener("click", () => {
  if (!voice.wanted) startVoice();
  if ("Notification" in window && Notification.permission === "default") Notification.requestPermission();
});
function toggleMute() {
  voice.muted = !voice.muted;
  if (voice.muted) stopPlayback();
  renderVoice();
}
window.jarvisToggleMute = toggleMute; // the desktop app's tray menu
$("mute").addEventListener("click", toggleMute);

// --- tabs (narrow window / phone) -------------------------------------------------------
document.querySelectorAll(".tabs button").forEach((b) =>
  b.addEventListener("click", () => {
    document.querySelectorAll(".tabs button").forEach((x) => x.setAttribute("aria-selected", String(x === b)));
    document.querySelectorAll(".panel").forEach((p) => p.classList.toggle("active", p.id === b.dataset.tab));
  }),
);

// --- start ------------------------------------------------------------------------------
async function boot() {
  if (!token()) return askForToken();
  try {
    const s = await refresh();
    state.voice = s.voice;
  } catch {
    if (!$("token-form").hidden) return;
    addLine("assistant", "I can't reach the laptop right now. I'll keep trying.");
  }
  listen();
  greetOnOpen();
  // An installed app may start the mic on its own; a plain browser tab needs a click first.
  if (state.voice) startVoice();
  renderVoice();
}

if ("serviceWorker" in navigator) navigator.serviceWorker.register("/hub/sw.js", { scope: "/hub/" });
boot();
