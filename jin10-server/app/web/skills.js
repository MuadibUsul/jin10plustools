import { $, node, api, login, displayTime, toast } from '/workspace.js';

let me, canAdmin = false, skillDirty = () => false;
function field(label, input) { const row = node('label', label, 'field'); row.append(input); return row; }
function msg(text, error = false) {
  const target = $('#skills-status') || $('#skill-status');
  target.textContent = text; target.className = error ? 'error' : 'muted';
}
async function safe(action) { try { await action(); } catch (e) { msg(e.message, true); toast(e.message, 'error'); } }
function badge(item) {
  return node('span', item.enabled ? '已启用' : '已停用', `badge ${item.enabled ? 'ready' : 'warning'}`);
}
function meta(item) {
  const sampleInfo = item.category === 'editorial_quality' ? '适用于新鲜事与注解辅助' : `${item.samples} 条${item.sample_origin === 'verified_sample_reproduction' ? '经需求核对的复现参考' : '历史样本'}`;
  return `${item.skill_id}@${item.version} · ${item.customized ? '团队规范' : '内置规范'} · ${sampleInfo}`;
}

async function renderList() {
  skillDirty = () => false;
  const data = await api('/api/settings/skills');
  const groups = new Map();
  for (const item of data.skills) {
    if (!groups.has(item.group)) groups.set(item.group, []);
    groups.get(item.group).push(item);
  }
  const host = $('#skills-groups'); host.replaceChildren();
  for (const [group, items] of groups) {
    const section = node('section', undefined, 'skill-group');
    section.append(node('h2', group));
    const grid = node('div', undefined, 'skill-grid');
    for (const item of items) {
      const card = node('a', undefined, 'skill-card-link');
      card.href = `/skills/${item.category}/`;
      const head = node('div', undefined, 'skill-card-link-head');
      head.append(node('h3', item.label), badge(item));
      card.append(head, node('p', meta(item), 'skill-id'));
      if (item.description) card.append(node('p', item.description, 'skill-description'));
      const detail = item.updated_at ? `最后修改 ${displayTime(item.updated_at)}${item.updated_by_name ? ` · ${item.updated_by_name}` : ''}`
        : '尚未创建团队版本，使用内置规范';
      card.append(node('p', detail, 'skill-meta'));
      grid.append(card);
    }
    section.append(grid);
    host.append(section);
  }
  msg(`共 ${data.skills.length} 项 Skill。点击卡片进入设置。`);
}

async function saveSkill(item, area, enabled, buttons, instructions = area.value) {
  if (area.readOnly) return;
  const request = { revision: item.revision, enabled: enabled.checked, instructions };
  area.readOnly = true;
  enabled.disabled = true;
  buttons.forEach((button) => { button.disabled = true; });
  msg('正在保存 Skill…');
  try {
    const { skill } = await api(`/api/settings/skills/${encodeURIComponent(item.category)}`, {
      method: 'PUT', json: request,
    });
    renderSkill(skill);
    msg('Skill 已保存，后续任务将使用此版本。');
    toast('Skill 已保存。');
  } finally {
    area.readOnly = false;
    enabled.disabled = false;
    buttons.forEach((button) => { button.disabled = false; });
  }
}

async function renderDetail(category) {
  const data = await api(`/api/settings/skills/${encodeURIComponent(category)}`);
  renderSkill(data.skill);
}

function renderSkill(item) {
  document.title = `${item.label} · Skill 库`;
  $('#skill-title').textContent = item.label;
  $('#skill-subtitle').textContent = `${item.skill_id}@${item.version} · ${item.customized ? '团队规范' : '内置规范'}`;
  const host = $('#skill-detail'); host.replaceChildren();
  const card = node('article', undefined, 'skill-detail-card');
  const head = node('div', undefined, 'skill-card-head');
  head.append(node('h2', 'Skill 规范'), badge(item));
  card.append(head, node('p', meta(item), 'skill-id'));
  if (item.description) card.append(node('p', item.description, 'muted'));
  const area = node('textarea', undefined, 'skill-instructions');
  area.value = item.instructions; area.rows = 16; area.maxLength = 8000;
  area.readOnly = !canAdmin;
  area.setAttribute('aria-label', `${item.label} Skill 规范`);
  const counter = node('p', `${item.instructions.length} / 8000`, 'muted');
  area.addEventListener('keydown', (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 's' && canAdmin && !area.readOnly) {
      e.preventDefault();
      void safe(() => saveSkill(item, area, enabled, buttons));
    }
  });
  area.addEventListener('input', () => { counter.textContent = `${area.value.length} / 8000`; });
  card.append(field(canAdmin ? '编辑规范' : '当前规范', area), counter);
  const controls = node('div', undefined, 'toolbar');
  const enabled = node('input'); enabled.type = 'checkbox'; enabled.checked = item.enabled;
  enabled.disabled = !canAdmin;
  skillDirty = () => canAdmin && (area.value !== item.instructions || enabled.checked !== item.enabled);
  const enabledLabel = node('label', ' 启用此 Skill', 'check-row'); enabledLabel.prepend(enabled);
  controls.append(enabledLabel);
  const save = node('button', '保存 Skill', 'primary'); save.hidden = !canAdmin;
  controls.append(save);
  const restore = node('button', '恢复内置规范'); restore.hidden = !canAdmin || !item.customized;
  const buttons = [save, restore];
  save.onclick = () => safe(() => saveSkill(item, area, enabled, buttons));
  restore.onclick = () => safe(async () => {
    if (!window.confirm('恢复内置规范会覆盖当前团队版本，继续？')) return;
    await saveSkill(item, area, enabled, buttons, '');
  });
  controls.append(restore);
  card.append(controls);
  if (item.updated_at) card.append(node('p', `最后修改：${displayTime(item.updated_at)}${item.updated_by_name ? ` · ${item.updated_by_name}` : ''}`, 'muted'));
  if (item.history_samples?.length) {
    const samples = node('details');
    samples.append(node('summary', `历史文段（${item.history_samples.length}）`));
    for (const sample of item.history_samples) {
      samples.append(node('h3', `${sample.date}${sample.title ? ` · ${sample.title}` : ''}`));
      samples.append(node('p', sample.body, 'muted'));
    }
    card.append(samples);
  }
  if (item.history?.length) {
    const details = node('details');
    details.append(node('summary', `修改记录（${item.history.length}）`));
    for (const entry of [...item.history].reverse()) {
      details.append(node('p', `第 ${entry.revision} 次 · ${displayTime(entry.at)}${entry.by_name ? ` · ${entry.by_name}` : ''} · ${entry.enabled ? '启用' : '停用'} · ${entry.customized ? '团队规范' : '内置规范'}`, 'muted'));
    }
    card.append(details);
  }
  host.append(card);
  const scope = item.category === 'editorial_quality' ? '后续新鲜事与注解辅助的文字质量检查' : '后续固定快讯任务的 Skill 文案产出';
  msg(canAdmin ? `修改会影响${scope}。` : '团队成员可查看 Skill 规范，修改需管理员。');
}

window.addEventListener?.('beforeunload', (event) => {
  if (skillDirty()) { event.preventDefault(); event.returnValue = ''; }
});

const path = location.pathname.replace(/\/+$/, '');
const detail = path.match(/^\/skills\/([a-z0-9._-]+)$/);
try {
  me = await login();
  canAdmin = me.user.role === 'admin';
  if (detail) await renderDetail(detail[1]);
  else await renderList();
} catch (error) { msg(error.message, true); }
