// Keep unfinished notebook text within this browser tab. Each editor has its own buffer.
(() => {
  const prefix = 'spe-notebook:' + document.currentScript.dataset.notebook + ':';
  let storage;
  try {
    storage = window.sessionStorage;
  } catch {
    return;
  }
  const query = new URLSearchParams(location.search);
  const savedEditor = query.get('editor');
  const receipt = query.get('receipt');
  if (savedEditor && receipt) {
    const key = prefix + savedEditor;
    const submitted = JSON.parse(storage.getItem(key + ':sent') || 'null');
    if (submitted && submitted.receipt === receipt) {
      if (storage.getItem(key) === submitted.text) storage.removeItem(key);
      storage.removeItem(key + ':sent');
    }
  }

  const forms = document.querySelectorAll('form[data-editor]');
  for (const form of forms) {
    const field = form.elements.text;
    const key = prefix + form.dataset.editor;
    field.addEventListener('input', () => storage.setItem(key, field.value));
    form.addEventListener('submit', () => {
      const receipt = crypto.randomUUID();
      form.elements.buffer_receipt.value = receipt;
      storage.setItem(key, field.value);
      storage.setItem(key + ':sent', JSON.stringify({receipt, text: field.value}));
    });
  }
  function restore() {
    for (const form of forms) {
      const field = form.elements.text;
      const value = storage.getItem(prefix + form.dataset.editor);
      field.value = value === null ? field.defaultValue : value;
    }
  }
  restore();
  window.addEventListener('pageshow', restore);
})();
