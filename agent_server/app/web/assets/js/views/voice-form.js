import { $ } from '../dom.js';
import { rateHint } from '../format.js';

/** Voice, speech rate, TTS volume and Alibaba Cloud NLS credentials. */
export class VoiceForm {
  constructor() {
    this.voiceSelect = $('voice');
    this.rateInput = $('rate');
    this.volumeInput = $('volume');
    this.pitchInput = $('nlsPitch');

    this.voiceDesc = $('voiceDesc');
    this.rateValue = $('rateVal');
    this.rateHint = $('rateHint');
    this.volumeValue = $('volumeVal');
    this.pitchValue = $('nlsPitchVal');

    this.accessKeyId = $('nlsAccessKeyId');
    this.accessKeySecret = $('nlsAccessKeySecret');
    this.appKey = $('nlsAppKey');
    this.region = $('nlsRegion');

    this.accessKeyIdHint = $('nlsAccessKeyIdHint');
    this.accessKeySecretHint = $('nlsAccessKeySecretHint');
    this.appKeyHint = $('nlsAppKeyHint');

    this.voicesById = new Map();

    this.voiceSelect.addEventListener('change', () => this.updateVoiceDesc());
    this.rateInput.addEventListener('input', () => this.updateRate());
    this.volumeInput.addEventListener('input', () => this.updateVolume());
    this.pitchInput.addEventListener('input', () => this.updatePitch());
  }

  render({ settings, voices = [] }) {
    this._fillVoices(voices, settings.voice);
    this.rateInput.value = String(settings.speech_rate);
    this.volumeInput.value = String(settings.volume);
    this.pitchInput.value = String(settings.nls_tts_pitch ?? 0);
    this.region.value = settings.nls_region || 'cn-shanghai';

    // Secrets are write-only: never put a masked value back in the input.
    this.accessKeyId.value = '';
    this.accessKeySecret.value = '';
    this.appKey.value = '';

    this.accessKeyIdHint.textContent = settings.aliyun_access_key_id_set
      ? `当前：${settings.aliyun_access_key_id}（留空保持不变）`
      : '当前未配置 AccessKey ID';
    this.accessKeySecretHint.textContent = settings.aliyun_access_key_secret_set
      ? '当前已配置 Secret，留空保持不变'
      : '当前未配置 AccessKey Secret';
    this.appKeyHint.textContent = settings.nls_app_key_set
      ? `当前：${settings.nls_app_key}（留空保持不变）`
      : '当前未配置 AppKey';

    this.updateRate();
    this.updateVolume();
    this.updatePitch();
  }

  read() {
    const payload = {
      voice: this.voiceSelect.value,
      speech_rate: Number(this.rateInput.value),
      volume: Number(this.volumeInput.value),
      nls_tts_pitch: Number(this.pitchInput.value),
      nls_region: this.region.value.trim(),
    };

    const isMasked = (value) => value.includes('*') || value.includes('...');
    const accessKeyId = this.accessKeyId.value.trim();
    if (accessKeyId && !isMasked(accessKeyId)) {
      payload.aliyun_access_key_id = accessKeyId;
    }
    const accessKeySecret = this.accessKeySecret.value.trim();
    if (accessKeySecret) {
      payload.aliyun_access_key_secret = accessKeySecret;
    }
    const appKey = this.appKey.value.trim();
    if (appKey && !isMasked(appKey)) {
      payload.nls_app_key = appKey;
    }
    return payload;
  }

  /** Payload for the TTS preview endpoint. */
  voiceSettings() {
    return {
      voice: this.voiceSelect.value,
      speech_rate: Number(this.rateInput.value),
      volume: Number(this.volumeInput.value),
    };
  }

  selectedVoiceLabel() {
    const option = this.voiceSelect.selectedOptions[0];
    return option ? option.textContent : '';
  }

  updateRate() {
    const rate = Number(this.rateInput.value);
    this.rateValue.textContent = String(rate);
    this.rateHint.textContent = rateHint(rate);
  }

  updateVolume() {
    this.volumeValue.textContent = this.volumeInput.value;
  }

  updatePitch() {
    this.pitchValue.textContent = this.pitchInput.value;
  }

  updateVoiceDesc() {
    const selected = this.voicesById.get(this.voiceSelect.value);
    this.voiceDesc.textContent = selected ? selected.desc : '';
  }

  _fillVoices(voices, selected) {
    this.voicesById = new Map(voices.map((voice) => [voice.id, voice]));
    this.voiceSelect.innerHTML = '';
    for (const voice of voices) {
      const option = document.createElement('option');
      option.value = voice.id;
      option.textContent = voice.name + ' · ' + voice.desc;
      this.voiceSelect.appendChild(option);
    }
    this.voiceSelect.value = selected || (voices[0] && voices[0].id) || '';
    this.updateVoiceDesc();
  }
}
