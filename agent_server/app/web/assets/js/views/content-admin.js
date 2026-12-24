import { $, canWrite, setStatus } from '../dom.js';

/** Draft → validation → review → publish → immutable version rollback UI. */
export class ContentAdminView {
  constructor(api, onError, getUser) {
    this.api = api;
    this.onError = onError;
    this.getUser = getUser;
    this.kind = $('contentKind');
    this.resourceId = $('contentResourceId');
    this.data = $('contentData');
    this.note = $('contentNote');
    this.draftsList = $('contentDraftsList');
    this.versionsList = $('contentVersionsList');
    this.status = $('contentAdminStatus');
    $('contentValidateBtn')?.addEventListener('click', () => this.validate());
    $('contentSaveDraftBtn')?.addEventListener('click', () => this.save());
    $('contentReloadBtn')?.addEventListener('click', () => this.load());
  }

  _writer() {
    return canWrite(this.getUser());
  }

  _status(text, kind = '') {
    setStatus(text, kind, 'contentAdminStatus');
  }

  payload() {
    let data;
    try {
      data = JSON.parse(this.data?.value || '{}');
    } catch (error) {
      throw new Error('资源 JSON 格式不正确：' + error.message);
    }
    if (!data || typeof data !== 'object' || Array.isArray(data)) {
      throw new Error('资源 JSON 必须是一个对象。');
    }
    const payload = { kind: this.kind?.value || 'poem', data, note: this.note?.value || '' };
    const id = (this.resourceId?.value || '').trim();
    if (id) payload.id = id;
    return payload;
  }

  async validate() {
    try {
      const result = await this.api.validateContentDraft(this.payload());
      const v = result.validation || {};
      const issues = [...(v.issues || []), ...(v.warnings || []).map((x) => '提醒：' + x)];
      this._status(
        v.ok ? '校验通过，可以保存草稿并提交审核。' : '校验未通过：' + issues.join('；'),
        v.ok ? 'ok' : 'err',
      );
    } catch (error) {
      this._status(error.message || '校验失败', 'err');
    }
  }

  async save() {
    if (!this._writer()) return;
    try {
      const result = await this.api.saveContentDraft(this.payload());
      const draft = result.draft;
      if (draft.id) this.resourceId.value = draft.id;
      const v = draft.validation || {};
      this._status(
        v.ok
          ? `已保存草稿 ${draft.id}（尚未发布）。`
          : `草稿已保存但校验未通过：${(v.issues || []).join('；')}`,
        v.ok ? 'ok' : 'err',
      );
      await this.load();
      await this._onChanged?.();
    } catch (error) {
      this._status('保存草稿失败：' + (error?.message || '请求失败'), 'err');
      this.onError(error);
    }
  }

  _button(text, handler, className = 'ghost small', enabled = true) {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = className;
    button.textContent = text;
    button.disabled = !enabled;
    button.addEventListener('click', handler);
    return button;
  }

  _fillData(draft) {
    this.kind.value = draft.kind;
    this.resourceId.value = draft.id;
    this.data.value = JSON.stringify(draft.data || {}, null, 2);
    this.note.value = draft.note || '';
  }

  async load() {
    if (!this.getUser() || !this.draftsList) return;
    try {
      const result = await this.api.contentManagement();
      this._renderDrafts(result.drafts || []);
      this._renderVersions(result.versions || {});
    } catch (error) {
      this._status('读取内容资源失败：' + (error?.message || '请求失败'), 'err');
    }
  }

  _renderDrafts(drafts) {
    this.draftsList.replaceChildren();
    const title = document.createElement('p');
    title.className = 'hint';
    title.textContent = `草稿与审核状态（${drafts.length}）`;
    this.draftsList.append(title);
    const writer = this._writer();
    for (const draft of drafts.slice(0, 30)) {
      const row = document.createElement('div');
      row.className = 'hint';
      row.style.marginBottom = '8px';
      const statusLabels = {
        draft: '待审核', approved: '已审核待发布', rejected: '已驳回', published: '已发布',
      };
      const label = document.createElement('div');
      label.textContent =
        `#${draft.id} · ${draft.kind} · ${statusLabels[draft.status] || draft.status}` +
        ` · ${draft.validation?.ok ? '校验通过' : '校验未通过'}` +
        ` · ${draft.updated_at || ''}` +
        (draft.validation?.issues?.length ? ` · ${draft.validation.issues.join('；')}` : '');
      row.append(label);
      const actions = document.createElement('div');
      actions.className = 'actions';
      actions.style.marginTop = '4px';
      actions.append(
        this._button('载入编辑', () => this._fillData(draft)),
        this._button('审核通过', async () => {
          try {
            await this.api.reviewContentDraft(draft.id, true);
            this._status(`已审核通过 #${draft.id}，下一步可发布。`, 'ok');
            await this.load();
          } catch (error) {
            this._status('审核失败：' + (error?.message || '请求失败'), 'err');
          }
        }, 'ghost small', writer),
        this._button('驳回', async () => {
          try {
            await this.api.reviewContentDraft(draft.id, false);
            this._status(`已驳回 #${draft.id}。`, 'ok');
            await this.load();
          } catch (error) {
            this._status('审核失败：' + (error?.message || '请求失败'), 'err');
          }
        }, 'ghost small', writer),
        this._button('发布', async () => {
          try {
            const result = await this.api.publishContentDraft(draft.id);
            this._status(`已发布 #${draft.id}，版本 ${result.version.version}。`, 'ok');
            await this.load();
            await this._onChanged?.();
          } catch (error) {
            this._status('发布失败：' + (error?.message || '请求失败'), 'err');
          }
        }, 'small', writer),
        this._button('删除草稿', async () => {
          if (!window.confirm(`确定删除草稿 #${draft.id} 吗？已发布版本不会删除。`)) return;
          try {
            await this.api.deleteContentDraft(draft.id);
            this._status(`已删除草稿 #${draft.id}。`, 'ok');
            await this.load();
          } catch (error) {
            this._status('删除失败：' + (error?.message || '请求失败'), 'err');
          }
        }, 'ghost small', writer),
      );
      row.append(actions);
      this.draftsList.append(row);
    }
  }

  _renderVersions(versions) {
    this.versionsList.replaceChildren();
    const title = document.createElement('p');
    title.className = 'hint';
    title.textContent = '已发布版本（可回退；回退会生成新的版本记录）';
    this.versionsList.append(title);
    const writer = this._writer();
    for (const [kind, list] of Object.entries(versions)) {
      const header = document.createElement('div');
      header.className = 'hint';
      header.style.marginTop = '6px';
      header.textContent = `${kind}：${list.length} 个版本`;
      this.versionsList.append(header);
      for (const version of [...list].reverse().slice(0, 8)) {
        const row = document.createElement('div');
        row.className = 'hint';
        row.textContent =
          `v${version.version} · ${version.published_at} · ${version.published_by || '管理员'} · ` +
          `${version.note || ''} · ${(version.items || []).length} 项`;
        row.append(
          ' ',
          this._button('回退到此版本', async () => {
            if (!window.confirm(`确定把 ${kind} 回退到版本 ${version.version} 吗？`)) return;
            try {
              const result = await this.api.rollbackContent(kind, version.version);
              this._status(`已回退，生成新版本 v${result.version.version}。`, 'ok');
              await this.load();
            } catch (error) {
              this._status('回退失败：' + (error?.message || '请求失败'), 'err');
            }
          }, 'ghost small', writer),
        );
        this.versionsList.append(row);
      }
    }
  }
}
