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

    this.temperature.addEventListener('input', () => this.updateTemperature());
  }

  render({ settings }) {
    this.baseUrl.value = settings.llm_base_url || '';
    this.model.value = settings.llm_model || '';
    this.temperature.value = String(settings.llm_temperature ?? 0.7);
    this.thinking.checked = Boolean(settings.thinking);

    // The API key is write-only; never put a masked value back in the input.
    this.apiKey.value = '';
    this.apiKeyHint.textContent = settings.llm_api_key_set
      ? '当前已配置调用 Key，留空保持不变'
      : '当前未配置调用 Key；Ollama 等本地接口可以留空';

    this.updateTemperature();
  }

  updateTemperature() {
    this.tempValue.textContent = Number(this.temperature.value).toFixed(2);
  }

  read() {
    const payload = {
      llm_base_url: this.baseUrl.value.trim(),
      llm_model: this.model.value.trim(),
      llm_temperature: Number(this.temperature.value),
      thinking: this.thinking.checked,
    };
    const apiKey = this.apiKey.value.trim();
    if (apiKey && !apiKey.includes('*') && !apiKey.includes('...')) {
      payload.llm_api_key = apiKey;
    }
    return payload;
  }
}
