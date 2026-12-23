/**
 * HTTP client for the /admin API.
 *
 * Login state is an HttpOnly cookie set by POST /admin/auth/login, so the
 * browser never stores a token in JavaScript.  Every request uses
 * `credentials: "same-origin"` to send the cookie.
 */
export class AdminApi {
  async request(path, { method = 'GET', body, signal } = {}) {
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
        signal,
      });
    } catch (error) {
      if (error && error.name === 'AbortError') throw error;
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

  async dashboard(signal) {
    return (await this.request('/admin/api/dashboard', { signal })).json();
  }

  async presence(signal) {
    return (await this.request('/admin/api/devices/presence', { signal })).json();
  }

  async fetchSettings(signal) {
    return (await this.request('/admin/api/settings', { signal })).json();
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

  async devices(signal) {
    return (await this.request('/admin/api/devices', { signal })).json();
  }

  async device(devicePk, signal) {
    return (
      await this.request('/admin/api/devices/' + encodeURIComponent(devicePk), {
        signal,
      })
    ).json();
  }

  async createDevice(payload) {
    return (
      await this.request('/admin/api/devices', { method: 'POST', body: payload })
    ).json();
  }

  async updateDevice(devicePk, payload) {
    return (
      await this.request('/admin/api/devices/' + encodeURIComponent(devicePk), {
        method: 'POST',
        body: payload,
      })
    ).json();
  }

  async updateDeviceConfig(devicePk, payload) {
    return (
      await this.request(
        `/admin/api/devices/${encodeURIComponent(devicePk)}/config`,
        { method: 'POST', body: payload },
      )
    ).json();
  }

  async revealDeviceToken(devicePk) {
    return (
      await this.request(
        `/admin/api/devices/${encodeURIComponent(devicePk)}/token/reveal`,
        { method: 'POST' },
      )
    ).json();
  }

  async regenerateDeviceToken(devicePk) {
    return (
      await this.request(
        `/admin/api/devices/${encodeURIComponent(devicePk)}/token`,
        { method: 'POST' },
      )
    ).json();
  }

  async deleteDevice(devicePk) {
    return (
      await this.request('/admin/api/devices/' + encodeURIComponent(devicePk), {
        method: 'DELETE',
      })
    ).json();
  }

  async sessions(params = {}, signal) {
    return (
      await this.request('/admin/api/sessions?' + _query(params), { signal })
    ).json();
  }

  async session(sessionId, signal) {
    return (
      await this.request('/admin/api/sessions/' + encodeURIComponent(sessionId), {
        signal,
      })
    ).json();
  }

  async audit(params = {}, signal) {
    return (
      await this.request('/admin/api/audit?' + _query(params), { signal })
    ).json();
  }

  async turns(params = {}, signal) {
    return (
      await this.request('/admin/api/turns?' + _query(params), { signal })
    ).json();
  }

  async turn(turnId, signal) {
    return (
      await this.request('/admin/api/turns/' + encodeURIComponent(turnId), {
        signal,
      })
    ).json();
  }

  async dialoguePreview(payload) {
    return (
      await this.request('/admin/api/dialogue/preview', {
        method: 'POST',
        body: payload,
      })
    ).json();
  }

  async _toError(response) {
    let detail = '';
    try {
      const body = await response.json();
      if (typeof body.detail === 'string') {
        detail = body.detail;
      } else if (Array.isArray(body.detail)) {
        detail = body.detail
          .map((item) => {
            const loc = Array.isArray(item.loc) ? item.loc.slice(1).join('.') : '';
            return loc ? `${loc}: ${item.msg || '参数无效'}` : item.msg || '参数无效';
          })
          .join('；');
      } else if (body.message) {
        detail = String(body.message);
      }
    } catch (_) {
      /* Response body is not JSON. */
    }

    let message = detail;
    if (!message) {
      if (response.status === 401) message = '请先登录';
      else if (response.status === 403) message = '当前账号无权执行此操作，或请求来源不被允许';
      else if (response.status === 404) message = '目标资源不存在';
      else if (response.status === 422) message = '参数校验未通过，请检查输入';
      else if (response.status === 429) message = '尝试次数过多，请稍后再试';
      else if (response.status >= 500) message = '服务内部错误，请稍后重试';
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
