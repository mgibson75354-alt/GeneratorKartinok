'use strict';
// Forward MAX launch data only between pages of this app. The API verifies the signature.
window.ImageGeneratorMax = Object.freeze({
  async initData() {
    for (let attempt = 0; attempt < 21; attempt++) {
      const data = window.WebApp?.initData ||
        new URLSearchParams(window.location.hash.slice(1)).get('WebAppData');
      if (typeof data === 'string' && data.length > 0 && data.length <= 20000) return data;
      if (attempt < 20) await new Promise(resolve => setTimeout(resolve, 100));
    }
    return '';
  },
  link(id, data) {
    const link = document.getElementById(id);
    if (!link) return;
    const url = new URL(link.getAttribute('href'), window.location.href);
    if (url.origin !== window.location.origin) return;
    url.hash = 'WebAppData=' + encodeURIComponent(data);
    link.href = url.href;
  }
});
