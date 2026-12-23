import { $ } from '../dom.js';

/** OpenAI-compatible endpoint, model, API key, temperature and thinking. */
export class LlmForm {
  constructor() {
    this.baseUrl = $('llmBaseUrl');
    this.model = $('llmModel');
    this.apiKey = $('llmApiKey');
    this.apiKeyHint = $('llmApiKeyHint');
    this.temperature = $('llmTemperature');
    this.tempValue = $('llmTempVal');
    this.thinking = $('llmThinking');
    this.dirty = false;

    this.temperature.addEventListener('input', () => {
      this.updateTemperature();
      this.dirty = true;
    });
    for (const el of [this.baseUrl, this.model, this.apiKey, this.thinking]) {
      el.addEventListener('input', () => { this.dirty = true; });
      el.addEventListener('change', () => { this.dirty = true; });
    }
  }

  render({ settings }, { canWrite = true, canEditSecrets = true } = {}) {
    this.baseUrl.value = settings.llm_base_url || '';
    this.model.value = settings.llm_model || '';
    this.temperature.value = String(settings.llm_temperature ?? 0.7);
    this.thinking.checked = Boolean(settings.thinking);
    this.apiKey.value = '';

    this.baseUrl.disabled = !canWrite;
    this.model.disabled = !canWrite;
    this.temperature.disabled = !canWrite;
    this.thinking.disabled = !canWrite;
    this.apiKey.disabled = !canEditSecrets;

    if (!canEditSecrets && canWrite) {
      this.apiKeyHint.textContent = settings.llm_api_key_set
        ? '已配置 API Key（仅超级管理员可修改全局凭据）'
        : '未配置 API Key（仅超级管理员可修改全局凭据）';
    } else {
      this.apiKeyHint.textContent = settings.llm_api_key_set
        ? '当前已配置调用 Key，留空保持不变'
        : '当前未配置调用 Key；Ollama 等本地接口可以留空';
    }

    this.updateTemperature();
    this.dirty = false;
  }

  updateTemperature() {
    this.tempValue.textContent = Number(this.temperature.value).toFixed(2);
  }

  read({ includeSecret = true } = {}) {
    const payload = {
      llm_base_url: this.baseUrl.value.trim(),
      llm_model: this.model.value.trim(),
      llm_temperature: Number(this.temperature.value),
      thinking: this.thinking.checked,
    };
    if (includeSecret) {
      const apiKey = this.apiKey.value.trim();
      if (apiKey && !apiKey.includes('*') && !apiKey.includes('...')) {
        payload.llm_api_key = apiKey;
      }
    }
    return payload;
  }
}
