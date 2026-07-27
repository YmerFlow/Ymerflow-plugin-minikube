// crypto.randomUUID() only exists in secure contexts (HTTPS, or a browser's notion of
// "localhost") — plain http:// on a non-localhost dev host leaves crypto.randomUUID undefined
// and throws "crypto.randomUUID is not a function". Fall back to crypto.getRandomValues, which
// is available in all contexts, still HTTPS-quality randomness.
export function generateUUID() {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID();
  }
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, '0'));
  return `${hex.slice(0, 4).join('')}-${hex.slice(4, 6).join('')}-${hex.slice(6, 8).join('')}-${hex.slice(8, 10).join('')}-${hex.slice(10, 16).join('')}`;
}
