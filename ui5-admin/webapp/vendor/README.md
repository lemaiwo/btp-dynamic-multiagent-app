# Vendored browser libraries

Downloaded, not built. The admin UI must work with no CDN access.

| File | Source | Version |
| --- | --- | --- |
| `marked.min.js` | https://cdn.jsdelivr.net/npm/marked@15/marked.min.js | 15.x |
| `purify.min.js` | https://cdn.jsdelivr.net/npm/dompurify@3/dist/purify.min.js | 3.x |
| `mermaid.min.js` | https://cdn.jsdelivr.net/npm/mermaid@11/dist/mermaid.min.js | 11.x |

To refresh, download the files again from the sources above and run the
QUnit tests of `webapp/test/unit/ReportRenderer.qunit.ts` (part of
`npm test`), which hold the sanitizer options to what they must remove and keep.
