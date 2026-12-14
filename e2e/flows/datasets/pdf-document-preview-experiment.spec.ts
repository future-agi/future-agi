import { test } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import { runPdfPreviewFlow } from './pdf-document-preview.parts';

// Split from pdf-document-preview.spec.ts so DATA-E2E-003 and DATA-E2E-004
// schedule onto separate shards/workers.
test('DATA-E2E-004: experiment PDFs render without a runtime CDN worker', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'DATA-E2E-004', area: 'datasets',
    userGoal: 'Read a stored PDF from an experiment cell without a CDN dependency and recognize an unreadable document',
    steps: ['create a document dataset and upload a synthetic PDF through the product input',
      'open the experiment document preview with external runtime requests denied',
      'read both pages and the JPEG 2000 image, navigate back, follow the in-document link to page 2,'
        + ' follow section links to a position on the same page and on page 2,'
        + ' close and reopen, then download the PDF',
      'upload an unreadable PDF and verify the error state with no rendered page'],
    backendChecks: ['the stored dataset and document cell belong to the actor scope',
      'the storage URL and browser download return exactly the uploaded PDF bytes',
      'the document cell opens the correct PDF through a same-origin worker without a CDN request',
      'the JPEG 2000 image is decoded with same-origin decoder files and painted on the page',
      'the in-document link moves the preview to its page and the external link opens in a new tab',
      'a section link scrolls its destination position to the top of the preview, on its own page or another'],
  }),
}, async ({ page, context, actor, probe }, testInfo) => {
  // 2 * (ASYNC_JOB 60s + 15 UI_READY 60s) + 120s setup headroom.
  test.setTimeout(2_040_000);
  await runPdfPreviewFlow('experiment', { page, context, actor, probe }, testInfo);
});
