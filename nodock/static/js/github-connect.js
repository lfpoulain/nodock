/* Connexion a GitHub: send the app manifest to GitHub right away (the button stays as a fallback). */
(function () {
  const form = document.getElementById('github-manifest-form');
  if (form) form.submit();
})();
