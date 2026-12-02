// Runs on the browser's audio thread: downsamples the mic (usually 48 kHz) to 16 kHz,
// converts to 16-bit PCM, and posts 20 ms frames (320 samples) to the page.
class MicProcessor extends AudioWorkletProcessor {
  constructor(options) {
    super();
    this.ratio = sampleRate / options.processorOptions.targetRate;
    this.acc = 0;
    this.sum = 0;
    this.count = 0;
    this.frame = new Int16Array(320);
    this.filled = 0;
  }

  process(inputs) {
    const channel = inputs[0] && inputs[0][0];
    if (!channel) return true;
    for (let i = 0; i < channel.length; i++) {
      // Average each group of input samples into one output sample (a simple low-pass
      // filter + decimation; works for non-integer ratios like 44.1k -> 16k too).
      this.sum += channel[i];
      this.count++;
      this.acc += 1;
      if (this.acc >= this.ratio) {
        this.acc -= this.ratio;
        const v = Math.max(-1, Math.min(1, this.sum / this.count));
        this.sum = 0;
        this.count = 0;
        this.frame[this.filled++] = v * 32767;
        if (this.filled === this.frame.length) {
          const out = this.frame.slice();
          this.port.postMessage(out.buffer, [out.buffer]);
          this.filled = 0;
        }
      }
    }
    return true;
  }
}

registerProcessor("mic", MicProcessor);
