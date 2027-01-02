const form = document.getElementById('loginForm');
const usernameInput = document.getElementById('username');
const passwordInput = document.getElementById('password');
const errorBox = document.getElementById('loginError');
const submitBtn = document.getElementById('loginBtn');
const vaultKeptNotice = document.getElementById('vaultKeptNotice');

try {
  if (vaultKeptNotice && sessionStorage.getItem('mediflow_vault_kept') === '1') {
    vaultKeptNotice.hidden = false;
  }
} catch {}

function showError(message) {
  errorBox.textContent = message;
  errorBox.hidden = false;
}

form.addEventListener('submit', async (event) => {
  event.preventDefault();
  errorBox.hidden = true;
  const username = usernameInput.value.trim();
  const password = passwordInput.value;
  if (!username || !password) {
    showError('Enter both your username and password.');
    return;
  }
  submitBtn.disabled = true;
  submitBtn.textContent = 'Signing in…';
  try {
    const response = await fetch('/api/auth/login', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({username, password}),
    });
    const raw = await response.text();
    let data = null;
    try { data = raw ? JSON.parse(raw) : null; } catch {}
    if (!response.ok) {
      throw new Error(data?.detail || `Sign in failed (HTTP ${response.status}).`);
    }
    try { sessionStorage.removeItem('mediflow_vault_kept'); } catch {}
    window.location.replace('/');
  } catch (error) {
    showError(error.message || 'Unable to sign in right now.');
    passwordInput.value = '';
    passwordInput.focus();
  } finally {
    submitBtn.disabled = false;
    submitBtn.textContent = 'Sign in →';
  }
});

