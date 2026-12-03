// Small progressive enhancements (CSP allows only same-origin scripts, no inline handlers).
document.addEventListener("click", (e) => {
  const btn = e.target.closest("[data-copy]");
  if (!btn) return;
  const field = document.querySelector(btn.dataset.copy);
  if (!field) return;
  field.select();
  (navigator.clipboard ? navigator.clipboard.writeText(field.value) : Promise.reject())
    .catch(() => document.execCommand("copy"))
    .finally(() => { const label = btn.textContent; btn.textContent = "Copied ✓"; setTimeout(() => (btn.textContent = label), 2000); });
});
document.addEventListener("submit", (e) => {
  const msg = e.target.dataset && e.target.dataset.confirm;
  if (msg && !window.confirm(msg)) e.preventDefault();
});
