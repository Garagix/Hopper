// Der Server leitet auch beim ersten Aufruf auf ?fehler=1. Die Meldung gilt nur nach einem echten Versuch.
const fromLogin = document.referrer && new URL(document.referrer).pathname === '/login';
if (fromLogin && new URLSearchParams(location.search).has('fehler')) {
  document.getElementById('login-error').hidden = false;
}
