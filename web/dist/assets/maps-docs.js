const reference = document.getElementById('maps-reference');
if (reference && window.Scalar) {
  reference.replaceChildren();
  window.Scalar.createApiReference(reference, {
    url: '/api/maps/v1/openapi.json',
    baseServerURL: window.location.origin,
    persistAuth: false,
    telemetry: false,
    hideClientButton: true,
    showDeveloperTools: 'never',
    agent: { disabled: true },
  });
}
