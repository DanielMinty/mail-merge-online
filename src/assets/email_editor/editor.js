'use strict';

const byId = id => document.getElementById(id);
const editable = byId('editable');
const source = byId('source');
const dialog = byId('insert');
const insertError = byId('insert-error');
let range;
let mode = 'visual';
let activeDialog;
let busy = false;
let dirty = false;

function status(message, error = false) {
  byId('status').textContent = message;
  byId('status').dataset.error = error;
}

async function request(action, html) {
  const response = await fetch(action, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({html})
  });
  const data = await response.json();
  if (!response.ok) throw new Error(data.error);
  return data;
}

async function run(operation) {
  if (busy) return;
  busy = true;
  status('');
  byId('save').disabled = true;
  try {
    await operation();
  } catch (error) {
    status(error.message, true);
  } finally {
    busy = false;
    byId('save').disabled = false;
  }
}

function loadVisual(html) {
  editable.innerHTML = html;
  range = undefined;
}

async function setMode(next) {
  if (mode === next) return;
  if (next === 'source') source.value = editable.innerHTML;
  else loadVisual((await request('clean', source.value)).html);
  mode = next;
  source.hidden = next !== 'source';
  editable.hidden = byId('format').hidden = next !== 'visual';
  byId('visual-mode').setAttribute('aria-pressed', next === 'visual');
  byId('source-mode').setAttribute('aria-pressed', next === 'source');
  (next === 'source' ? source : editable).focus();
}

function rememberSelection() {
  const selection = window.getSelection();
  if (selection.rangeCount && editable.contains(selection.getRangeAt(0).commonAncestorContainer)) {
    range = selection.getRangeAt(0).cloneRange();
  }
}

document.addEventListener('selectionchange', () => {
  if (editable.contains(document.activeElement)) rememberSelection();
});

function restoreSelection() {
  editable.focus();
  if (!range || !editable.contains(range.commonAncestorContainer)) {
    range = document.createRange();
    range.selectNodeContents(editable);
    range.collapse(false);
  }
  const selection = window.getSelection();
  selection.removeAllRanges();
  selection.addRange(range);
}

function format(action, value = null) {
  restoreSelection();
  document.execCommand(action, false, value);
  rememberSelection();
  dirty = true;
}

function insertHTML(html) {
  format('insertHTML', html);
}

function imageData(file) {
  if (file.size > 25 * 1024 * 1024) throw new Error('Choose an image smaller than 25 MB.');
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result);
    reader.onerror = () => reject(new Error('Could not read this image. Choose the file again.'));
    reader.readAsDataURL(file);
  });
}

function publicAddress(value, link = false) {
  const trimmed = value.trim();
  // Fully personalized addresses are validated after merging each row.
  const sample = trimmed.replace(/\{\{[^{}]+\}\}/g, 'field');
  if (sample === 'field') return trimmed;
  const allowed = link ? /^(https?:\/\/|mailto:|tel:)/i : /^https?:\/\//i;
  if (!allowed.test(sample) || !URL.canParse(sample)) {
    throw new Error(link ? 'Use an HTTP, HTTPS, mailto or tel address.' : 'Use a public HTTP or HTTPS image URL.');
  }
  return trimmed;
}

function createTable(rowCount, columns, header) {
  const table = document.createElement('table');
  table.style.borderCollapse = 'collapse';
  for (let row = 0; row < rowCount; row++) {
    const line = table.insertRow();
    for (let col = 0; col < columns; col++) {
      const cell = document.createElement(header && row === 0 ? 'th' : 'td');
      cell.style.cssText = 'border: 1px solid #acb8c8; padding: 6px 10px; text-align: left';
      cell.textContent = header && row === 0 ? `Heading ${col + 1}` : '\u00a0';
      line.append(cell);
    }
  }
  return table;
}

function openDialog(name) {
  activeDialog = name;
  byId('insert-title').textContent = {link: 'Insert link', image: 'Insert image', table: 'Insert table', background: 'Message background'}[name];
  byId('link-text').value = range?.toString() || '';
  byId('image-file').value = '';
  insertError.textContent = '';
  for (const fieldset of dialog.querySelectorAll('fieldset')) {
    fieldset.disabled = fieldset.hidden = fieldset.id !== name;
  }
  dialog.showModal();
}

async function applyDialog() {
  if (activeDialog === 'link') {
    const address = publicAddress(byId('link-url').value, true);
    const anchor = document.createElement('a');
    anchor.setAttribute('href', address);
    anchor.textContent = byId('link-text').value || address;
    dialog.close();
    if (range && !range.collapsed && range.toString() === anchor.textContent) format('createLink', address);
    else insertHTML(anchor.outerHTML);
  } else if (activeDialog === 'image') {
    const file = byId('image-file').files[0];
    const image = document.createElement('img');
    image.setAttribute('src', file ? await imageData(file) : publicAddress(byId('image-url').value));
    image.alt = byId('image-alt').value;
    if (byId('image-width').value) image.width = Number(byId('image-width').value);
    const clean = await request('clean', image.outerHTML);
    dialog.close();
    insertHTML(clean.html);
  } else if (activeDialog === 'table') {
    const table = createTable(Number(byId('rows').value), Number(byId('columns').value), byId('headings').checked);
    dialog.close();
    insertHTML(table.outerHTML + '<div><br></div>');
  } else {
    const color = byId('background-color').value;
    const address = byId('background-image').value.trim();
    const url = address ? publicAddress(address) : '';
    if (url.includes('{{')) throw new Error('Use a fixed public URL for the background image.');
    const current = editable.firstElementChild;
    const table = editable.childNodes.length === 1 && current?.matches('table[role=presentation]') && current.rows.length === 1
      ? current : document.createElement('table');
    const cell = table === current ? table.rows[0].cells[0] : table.insertRow().insertCell();
    if (table !== current) cell.innerHTML = editable.innerHTML || '<br>';
    table.setAttribute('role', 'presentation');
    table.setAttribute('width', '100%');
    cell.setAttribute('bgcolor', color);
    cell.style.backgroundColor = color;
    cell.style.padding = '16px';
    cell.style.backgroundImage = url ? `url(${JSON.stringify(url)})` : '';
    dialog.close();
    restoreSelection();
    window.getSelection().selectAllChildren(editable);
    range = window.getSelection().getRangeAt(0).cloneRange();
    insertHTML(table.outerHTML);
  }
}

dialog.querySelector('form').addEventListener('submit', async event => {
  if (event.submitter?.value === 'cancel') return;
  event.preventDefault();
  insertError.textContent = '';
  const button = dialog.querySelector('[value=apply]');
  button.disabled = true;
  try {
    await applyDialog();
  } catch (error) {
    insertError.textContent = error.message;
  } finally {
    button.disabled = false;
  }
});

for (const button of document.querySelectorAll('#format button')) {
  button.addEventListener('mousedown', event => event.preventDefault());
  button.addEventListener('click', () => {
    if (button.dataset.dialog) openDialog(button.dataset.dialog);
    else format(button.dataset.command);
  });
}
for (const control of document.querySelectorAll('#format select, #format input[type=color]')) {
  control.addEventListener('change', () => {
    if (!control.value) return;
    const command = control.dataset.command;
    if (['align', 'list', 'more'].includes(command)) format(control.value);
    else format(command, control.value);
    if (control.matches('select')) control.selectedIndex = 0;
  });
}
for (const surface of [editable, source]) surface.addEventListener('input', () => { dirty = true; });
editable.addEventListener('click', event => {
  if (event.target.closest('a')) event.preventDefault();
});
editable.addEventListener('drop', event => event.preventDefault());
editable.addEventListener('paste', event => {
  event.preventDefault();
  const clipboard = event.clipboardData;
  const text = clipboard.getData('text/plain');
  const html = clipboard.getData('text/html');
  const images = Array.from(clipboard.files).filter(file => file.type.startsWith('image/'));
  run(async () => {
    if (html) {
      try {
        insertHTML((await request('clean', html)).html);
        return;
      } catch (error) {
        if (!images.length) throw error;
      }
    }
    if (!images.length) {
      format('insertText', text);
      return;
    }
    const content = document.createElement('div');
    for (const file of images) {
      const image = document.createElement('img');
      image.src = await imageData(file);
      content.append(image);
    }
    insertHTML((await request('clean', content.innerHTML)).html);
  });
});
byId('visual-mode').onclick = () => run(() => setMode('visual'));
byId('source-mode').onclick = () => run(() => setMode('source'));
byId('import').onclick = () => byId('html-file').click();
byId('html-file').onchange = event => run(async () => {
  const input = event.currentTarget;
  const file = input.files[0];
  input.value = '';
  if (!file || (dirty && !window.confirm('Replace the contents of this editor with the HTML file?'))) return;
  const html = (await request('clean', await file.text())).html;
  if (mode === 'visual') loadVisual(html);
  else source.value = html;
  dirty = true;
  status('HTML imported. Review the template before saving.');
});
byId('field').onchange = event => {
  const select = event.currentTarget;
  if (!select.value) return;
  if (mode === 'visual') format('insertText', select.value);
  else {
    source.setRangeText(select.value, source.selectionStart, source.selectionEnd, 'end');
    source.focus();
    dirty = true;
  }
  select.selectedIndex = 0;
};

function finish(message) {
  dirty = false;
  byId('actions').hidden = byId('compose').hidden = true;
  status(message);
}

byId('save').onclick = () => run(async () => {
  await request('save', mode === 'visual' ? editable.innerHTML : source.value);
  finish('Saved. You can close this tab and return to Web Mail Merge.');
});
byId('cancel').onclick = () => run(async () => {
  if (dirty && !window.confirm('Discard your unsaved changes?')) return;
  await request('cancel', '');
  finish('Editing cancelled. You can close this tab.');
});
window.addEventListener('beforeunload', event => {
  if (dirty) event.preventDefault();
});

run(async () => {
  const response = await fetch('data');
  const data = await response.json();
  if (!response.ok) throw new Error(data.error);
  byId('title').textContent = document.title = data.title;
  byId('subtitle').textContent = data.subtitle;
  if (data.preview) {
    const iframe = byId('preview');
    iframe.srcdoc = '<!doctype html><meta charset="utf-8"><style>body{font:15px/1.5 Arial,sans-serif;color:#222;margin:24px} img{max-width:100%} a{pointer-events:none}</style>' + data.html;
    iframe.hidden = false;
    return;
  }
  byId('save').textContent = data.saveLabel;
  for (const field of data.fields) byId('field').append(new Option(field, field));
  byId('merge-fields').hidden = !data.fields.length;
  loadVisual(data.html);
  byId('actions').hidden = byId('compose').hidden = false;
});
