// Läuft vor dem ersten Zeichnen, damit eine dunkle Seite nicht kurz hell aufblitzt.
// Der Browser merkt sich nur das Ergebnis, die Wahl selbst liegt auf dem Server.
const Theme = {
  apply(theme) {
    if (theme === 'light' || theme === 'dark') document.documentElement.dataset.theme = theme;
    else delete document.documentElement.dataset.theme;
    try { localStorage.setItem('hopper-theme', theme); } catch { /* gesperrt: gilt nur für diese Seite */ }
  },
};
try { Theme.apply(localStorage.getItem('hopper-theme') || 'system'); } catch { /* gesperrt */ }
window.Theme = Theme;
