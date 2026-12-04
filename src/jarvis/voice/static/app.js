// JARVIS voice call. See server.py for the WebSocket protocol.
const $ = (id) => document.getElementById(id);
const TOKEN_KEY = "jarvis_voice_token";

let ctx = null; // AudioContext
let stream = null; // mic
let mic = null; // AudioWorkletNode
let ws = null;
let active = false;
let ttsRate = 24000;
let serverState = "listening";
let playHead = 0;
let playing = false;
const sources = new Set();
let wakeLock = null;

// --- access code ------------------------------------------------------------------------
// Taken from the link JARVIS sends with !voice (https://.../#token=...) or typed in once.
// The #fragment never leaves the phone in HTTP requests. It stays in the address so
// "Add to Home Screen" keeps it (home-screen apps get their own storage on iOS).
function getToken() {
  const m = location.hash.match(/token=([^&]+)/);
  if (m) localStorage.setItem(TOKEN_KEY, decodeURIComponent(m[1]));
  return localStorage.getItem(TOKEN_KEY);
}

// --- UI -------------------------------------------------------------------------------
const LABELS = {
  idle: "Tap to talk to JARVIS",
  connecting: "Connecting…",
  listening: "Listening",
  hearing: "Listening…",
  thinking: "Thinking…",
  speaking: "Speaking",
  offline: "Can't reach JARVIS. Is the PC on?",
};

function render() {
  const state = !active ? "idle" : playing ? "speaking" : serverState;
  document.body.dataset.state = state;
  $("status").textContent = LABELS[state] || state;
  $("end").hidden = !active;
}

function addLine(role, text) {
  const div = document.createElement("div");
  div.className = `line ${role}`;
  div.textContent = text;
  $("log").appendChild(div);
  div.scrollIntoView({ block: "end", behavior: "smooth" });
}

// --- playback ---------------------------------------------------------------------------
function setPlaying(value) {
  if (value === playing) return;
  playing = value;
  // Tell the server, so it raises the bar for "the user started talking" while JARVIS's
  // own voice might leak back into the mic.
  if (ws && ws.readyState === WebSocket.OPEN) {
    ws.send(JSON.stringify({ type: "playback", playing: value }));
  }
  render();
}

function playPcm(buffer) {
  const pcm = new Int16Array(buffer);
  const audio = ctx.createBuffer(1, pcm.length, ttsRate);
  const data = audio.getChannelData(0);
  for (let i = 0; i < pcm.length; i++) data[i] = pcm[i] / 32768;
  const src = ctx.createBufferSource();
  src.buffer = audio;
  src.connect(ctx.destination);
  // Queue chunks back to back. A reply's first chunk waits 0.25 s, so a late network packet
  // doesn't leave a gap mid-word (gaps made the first reply sound choppy and unlike itself).
  const at = playHead > ctx.currentTime ? playHead : ctx.currentTime + 0.25;
  src.start(at);
  playHead = at + audio.duration;
  sources.add(src);
  setPlaying(true);
  src.onended = () => {
    sources.delete(src);
    if (sources.size === 0) setPlaying(false);
  };
}

function stopPlayback() {
  for (const src of sources) {
    src.onended = null;
    try {
      src.stop();
    } catch {}
  }
  sources.clear();
  playHead = 0;
  setPlaying(false);
}

// --- connection ---------------------------------------------------------------------------
function connect(token) {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  ws = new WebSocket(`${proto}://${location.host}/ws`);
  ws.binaryType = "arraybuffer";
  ws.onopen = () => ws.send(JSON.stringify({ type: "hello", token }));
  ws.onmessage = (e) => {
    if (typeof e.data !== "string") return playPcm(e.data);
    const msg = JSON.parse(e.data);
    if (msg.type === "ready") {
      ttsRate = msg.sample_rate;
      serverState = "listening";
    } else if (msg.type === "state") {
      serverState = msg.state;
    } else if (msg.type === "transcript") {
      addLine(msg.role, msg.text);
    } else if (msg.type === "interrupt") {
      stopPlayback();
    }
    render();
  };
  ws.onclose = (e) => {
    stopPlayback();
    if (e.code === 4401) {
      localStorage.removeItem(TOKEN_KEY);
      end();
      askForToken("That access code didn't work.");
    } else if (active) {
      serverState = "offline";
      render();
      setTimeout(() => active && connect(token), 3000);
    }
  };
}

// --- start / end ----------------------------------------------------------------------------
async function start() {
  const token = getToken();
  if (!token) return askForToken();
  active = true;
  serverState = "connecting";
  render();
  try {
    // iOS only allows audio to start inside a tap, so all of this runs from the click.
    ctx = new AudioContext();
    await ctx.resume();
    if (navigator.audioSession) navigator.audioSession.type = "play-and-record";
    stream = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1 },
    });
    await ctx.audioWorklet.addModule("/static/mic-worklet.js");
    mic = new AudioWorkletNode(ctx, "mic", { processorOptions: { targetRate: 16000 } });
    mic.port.onmessage = (e) => {
      if (ws && ws.readyState === WebSocket.OPEN) ws.send(e.data);
    };
    const silent = ctx.createGain(); // keeps the worklet running without echoing the mic
    silent.gain.value = 0;
    ctx.createMediaStreamSource(stream).connect(mic).connect(silent).connect(ctx.destination);
    connect(token);
    keepAwake();
  } catch (err) {
    end();
    $("status").textContent = `Microphone unavailable: ${err.message}`;
  }
}

function end() {
  active = false;
  stopPlayback();
  if (ws) {
    ws.onclose = null;
    ws.close();
    ws = null;
  }
  if (stream) stream.getTracks().forEach((t) => t.stop());
  if (ctx) ctx.close();
  ctx = stream = mic = null;
  if (wakeLock) wakeLock.release().catch(() => {});
  wakeLock = null;
  render();
}

async function keepAwake() {
  // The call only works while the page is on screen, so stop the phone from locking.
  try {
    if ("wakeLock" in navigator && active) wakeLock = await navigator.wakeLock.request("screen");
  } catch {}
}
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible" && active) keepAwake();
});

function askForToken(message = "") {
  $("token-msg").textContent = message;
  $("token-form").hidden = false;
}

$("token-form").addEventListener("submit", (e) => {
  e.preventDefault();
  localStorage.setItem(TOKEN_KEY, $("token").value.trim());
  $("token-form").hidden = true;
  start();
});
$("orb").addEventListener("click", () => {
  if (!active) start();
  else if (playing) stopPlayback(); // tap to cut JARVIS off
});
$("end").addEventListener("click", end);
render();
