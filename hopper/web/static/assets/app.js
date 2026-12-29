fetch('/api/me')
  .then((response) => response.json())
  .then(({ user }) => { document.getElementById('user').textContent = user.name; });
