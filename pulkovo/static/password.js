(() => {
  const field = document.querySelector('[data-current-password]');
  if (!field) return;
  function clearSavedValue() {
    field.value = '';
    field.readOnly = true;
  }
  clearSavedValue();
  window.addEventListener('pageshow', clearSavedValue);
  field.addEventListener('focus', () => { field.readOnly = false; });
})();
