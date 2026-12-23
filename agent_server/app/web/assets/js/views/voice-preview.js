import { $ } from '../dom.js';

/** Plays a synthesized WAV blob and keeps object URLs from leaking. */
export class VoicePreview {
  constructor() {
    this.audio = $('audio');
    this.hint = $('previewHint');
    this.objectUrl = null;
  }

  stop() {
    if (this.audio) {
      this.audio.pause();
      this.audio.removeAttribute('src');
      this.audio.load();
      this.audio.hidden = true;
    }
    if (this.objectUrl) {
      URL.revokeObjectURL(this.objectUrl);
      this.objectUrl = null;
    }
  }

  async play(blob, label) {
    this.stop();
    this.objectUrl = URL.createObjectURL(blob);
    this.audio.src = this.objectUrl;
    this.audio.hidden = false;
    await this.audio.play();
    this.hint.textContent = '正在播放：' + label;
  }

  clearHint() {
    this.hint.textContent = '';
  }
}
