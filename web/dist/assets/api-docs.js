const reference = document.getElementById('api-reference');
if (reference && window.Scalar) {
  const section = new URLSearchParams(window.location.search).get('section');
  const sources = Array.from(reference.querySelectorAll('[data-openapi]'), link => ({
    title: link.textContent.trim(),
    slug: link.dataset.openapi,
    url: link.getAttribute('href'),
    default: link.dataset.openapi === section,
  }));
  reference.replaceChildren();
  window.Scalar.createApiReference(reference, {
    sources,
    baseServerURL: window.location.origin,
    persistAuth: false,
    telemetry: false,
    hideClientButton: true,
    showDeveloperTools: 'never',
    agent: { disabled: true },
  });
}
