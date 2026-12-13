/**
 * HTTP client for the /admin API.
 *
 * Login state is an HttpOnly cookie set by POST /admin/auth/login, so the
 * browser never stores a token in JavaScript.  Every request uses
 * `credentials: "same-origin"` to send the cookie.
 */
export class AdminApi {
  async request(path, { method = 'GET', body } = {}) {
    const headers = new Headers();
    if (body !== undefined) {
      headers.set('Content-Type', 'application/json');
    }

    let response;
    try {
      response = await fetch(path, {
        method,
        headers,
        body: body === undefined ? undefined : JSON.stringify(body),
        credentials: 'same-origin',
        cache: 'no-store',
      });
    } catch (error) {
      const wrapped = new Error('无法连接服务，请检查网络或服务是否启动');
      wrapped.cause = error;
      throw wrapped;
    }
    if (!response.ok) {
      throw await this._toError(response);
    }
    return response;
  }

  async status() {
    return (await this.request('/admin/auth/status')).json();
  }

  async login(username, password) {
    return (
      await this.request('/admin/auth/login', {
        method: 'POST',
        body: { username, password },
      })
    ).json();
  }

  async logout() {
    return (await this.request('/admin/auth/logout', { method: 'POST' })).json();
  }

  async me() {
    return (await this.request('/admin/auth/me')).json();
  }

  async setup(payload) {
    return (
      await this.request('/admin/auth/setup', { method: 'POST', body: payload })
    ).json();
  }

  async changePassword(payload) {
    return (
      await this.request('/admin/auth/password', {
        method: 'POST',
        body: payload,
      })
    ).json();
  }

  async dashboard() {
    return (await this.request('/admin/api/dashboard')).json();
  }

  async fetchSettings() {
    return (await this.request('/admin/api/settings')).json();
  }

  async updateSettings(payload) {
    return (
      await this.request('/admin/api/settings', { method: 'POST', body: payload })
    ).json();
  }

  async synthesizePreview(payload) {
    const response = await this.request('/admin/api/tts/preview', {
      method: 'POST',
      body: payload,
    });
    return response.blob();
  }

  async testLlm(payload) {
    return (
      await this.request('/admin/api/llm/test', {
        method: 'POST',
        body: payload,
      })
    ).json();
  }

  async presets() {
    return (await this.request('/admin/api/presets')).json();
  }

  async createPreset(payload) {
    return (
      await this.request('/admin/api/presets', {
        method: 'POST',
        body: payload,
      })
    ).json();
  }

  async deletePreset(presetId) {
    return (
      await this.request('/admin/api/presets/' + encodeURIComponent(presetId), {
        method: 'DELETE',
      })
    ).json();
  }

  async devices() {
    return (await this.request('/admin/api/devices')).json();
  }

  async device(deviceId) {
    return (
      await this.request('/admin/api/devices/' + encodeURIComponent(deviceId))
    ).json();
  }

  async createDevice(payload) {
    return (
      await this.request('/admin/api/devices', { method: 'POST', body: payload })
    ).json();
  }

  async updateDevice(deviceId, payload) {
    return (
      await this.request('/admin/api/devices/' + encodeURIComponent(deviceId), {
        method: 'POST',
        body: payload,
      })
    ).json();
  }

  async updateDeviceConfig(deviceId, payload) {
    return (
      await this.request(
        `/admin/api/devices/${encodeURIComponent(deviceId)}/config`,
        { method: 'POST', body: payload },
      )
    ).json();
  }

  async regenerateDeviceToken(deviceId) {
    return (
      await this.request(
        `/admin/api/devices/${encodeURIComponent(deviceId)}/token`,
        { method: 'POST' },
      )
    ).json();
  }

  async deleteDevice(deviceId) {
    return (
      await this.request('/admin/api/devices/' + encodeURIComponent(deviceId), {
        method: 'DELETE',
      })
    ).json();
  }

  async sessions(params = {}) {
    return (await this.request('/admin/api/sessions?' + _query(params))).json();
  }

  async session(sessionId) {
    return (
      await this.request('/admin/api/sessions/' + encodeURIComponent(sessionId))
    ).json();
  }

  async audit(params = {}) {
    return (await this.request('/admin/api/audit?' + _query(params))).json();
  }

  async _toError(response) {
    let detail = '';
    try {
      const body = await response.json();
      detail = body.detail || body.message || '';
    } catch (_) {
      /* Response body is not JSON. */
    }

    let message = detail;
    if (!message) {
      if (response.status === 401) message = '请先登录';
      else if (response.status === 403) message = '没有权限或后台未初始化';
      else if (response.status === 429) message = '尝试次数过多，请稍后再试';
      else message = 'HTTP ' + response.status;
    }

    const error = new Error(message);
    error.status = response.status;
    error.detail = detail;
    return error;
  }
}

function _query(params) {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== null && value !== '') {
      search.set(key, String(value));
    }
  }
  return search.toString();
}
