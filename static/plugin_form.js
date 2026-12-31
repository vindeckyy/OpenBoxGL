/* Shared plugin settings renderer: JSON-Schema subset used by local plugins. */
import { escapeHtml } from './util.js';

function fieldValue(values, name, field) {
  return values[name] !== undefined ? values[name] : field.default;
}

function numericAttr(name, value) {
  if (typeof value === 'boolean' || value === null || value === undefined || value === '') return '';
  const text = String(value);
  if (!/^-?\d+(?:\.\d+)?$/.test(text)) return '';
  return ` ${name}="${text}"`;
}

/**
 * Render schema fields into HTML. Each row carries `data-setting`, so the
 * Settings search sees dynamically rendered plugin settings.
 */
export function pluginSettingsFields(schema = {}, values = {}, { pluginName = '', idPrefix = 'plugin', settingsField = true } = {}) {
  const properties = schema.properties || {};
  const required = new Set(schema.required || []);
  return Object.entries(properties).map(([name, field]) => {
    const value = fieldValue(values, name, field);
    const dataSetting = escapeHtml([name, field.title || '', pluginName].filter(Boolean).join(' '));
    // FE-96: only the copy inside the Settings dialog belongs to the settings
    // search/tab filter. The same form is rendered into the Plugins and
    // Storefront dialogs, where `data-settings-panel` made Settings' search hide
    // fields that dialog had nothing to do with.
    const wrapper = settingsField
      ? `class="field wide settings-field" data-settings-panel="plugins" data-setting="${dataSetting}"`
      : 'class="field wide"';
    const label = `<span>${escapeHtml(field.title || name)}${required.has(name) ? ' *' : ''}</span>`;
    const desc = field.description ? `<small>${escapeHtml(field.description)}</small>` : '';
    const fieldName = escapeHtml(name);
    const type = escapeHtml(field.type || 'string');
    let input;
    if (field.enum) {
      input = `<select name="${fieldName}" data-plugin-setting-type="${type}">${field.enum.map(option => `<option value="${escapeHtml(String(option))}"${String(option) === String(value ?? '') ? ' selected' : ''}>${escapeHtml(String(option))}</option>`).join('')}</select>`;
    } else if (field.type === 'boolean') {
      input = `<input type="checkbox" name="${fieldName}" data-plugin-setting-type="boolean"${value ? ' checked' : ''}>`;
    } else if (field.type === 'integer' || field.type === 'number') {
      input = `<input type="number" name="${fieldName}" data-plugin-setting-type="${type}" value="${escapeHtml(String(value ?? ''))}"${numericAttr('min', field.minimum)}${numericAttr('max', field.maximum)}${field.type === 'integer' ? ' step="1"' : ' step="any"'}>`;
    } else if (field.format === 'password') {
      const placeholder = 'Stored; leave blank to keep';
      input = `<span class="path-input-row"><input type="password" name="${fieldName}" data-plugin-setting-type="password" value="" placeholder="${escapeHtml(placeholder)}" autocomplete="new-password"><label class="check"><input type="checkbox" data-plugin-clear-secret="${fieldName}"> Clear stored</label></span>`;
    } else {
      input = `<input type="text" name="${fieldName}" data-plugin-setting-type="string" value="${escapeHtml(String(value ?? ''))}"${numericAttr('maxlength', field.maxLength)}>`
    }
    return `<label ${wrapper} data-plugin-setting-row="${fieldName}" data-plugin-settings-prefix="${escapeHtml(idPrefix)}">${label}${input}${desc}</label>`;
  }).join('');
}

/** Collect a rendered form back into the values payload. */
export function collectPluginSettings(container) {
  const values = {};
  container.querySelectorAll('[name][data-plugin-setting-type]').forEach(input => {
    const type = input.dataset.pluginSettingType;
    if (type === 'boolean') {
      // FE-136: `{type:'boolean', enum:[true,false]}` takes the renderer's enum
      // branch and comes back as a <select> whose only values are the strings
      // "true"/"false". Reading `.checked` off a select is `undefined`, and
      // JSON.stringify then dropped the key entirely, so the switch could never be
      // saved. A checkbox still reports through `.checked`.
      const isSelect = String(input.tagName || '').toUpperCase() === 'SELECT';
      values[input.name] = isSelect ? String(input.value).toLowerCase() === 'true' : Boolean(input.checked);
    }
    else if (type === 'integer') { if (input.value !== '') values[input.name] = parseInt(input.value, 10); }
    else if (type === 'number') { if (input.value !== '') values[input.name] = parseFloat(input.value); }
    else values[input.name] = input.value;
  });
  return values;
}

/**
 * Render fields plus an optional Save button. `onSave` receives the collected
 * values and the container. The caller owns the request and success behavior.
 */
export function renderPluginSettings(container, schema, values, { onSave, pluginName = '', idPrefix = 'plugin', saveLabel = 'Save plugin settings', settingsField = true } = {}) {
  const fields = pluginSettingsFields(schema, values, { pluginName, idPrefix, settingsField });
  container.innerHTML = `<div class="form-grid" data-plugin-settings-fields>${fields || '<p class="description">This plugin has no settings.</p>'}</div>${onSave ? `<div class="extras"><button type="button" class="icon-button" data-plugin-settings-save>${escapeHtml(saveLabel)}</button></div>` : ''}`;
  if (onSave) {
    container.querySelector('[data-plugin-settings-save]').onclick = () => onSave(collectPluginSettings(container), container);
  }
  return container;
}
