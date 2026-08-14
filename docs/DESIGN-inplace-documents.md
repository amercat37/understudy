# Design Record: In-place document tailoring + faithful PDF delivery

**Status: BUILT. Feature branch `feature/resume-inplace-tailoring`.**

Deliver a résumé (or any bound `.docx`) that the agent **edits in place** — preserving the
owner's real fonts, sizes, bullet styles, and page layout — instead of rebuilding it from
markdown (which produced a generic "text-in-Word" file). Adds faithful `.docx → PDF`
rendering and exact page counting via headless LibreOffice.

## Why

The private-email connector rendered attachments from the agent's *markdown* via
`render.render_attachment` → `render_docx`, which opens a **blank** `Document()` and applies
Word's default Heading/Bullet styles. So a tailored résumé lost the owner's Title style, size
hierarchy (16/12/11pt), bullet formatting, and two-page layout, and tended to re-inflate in
length. It read like "markdown loaded into Word."

## What changed

**Image:** headless **LibreOffice Writer** (+ Carlito/Liberation metric-compatible fonts for
Calibri/Arial/Times) added to the Dockerfile. It runs fully offline in the air-gapped compute
sandbox, so the agent can render + count pages, and the app can render the delivery PDF.

**Code (`render.py`):**
- `docx_to_pdf(docx_bytes) -> pdf_bytes` — `soffice --headless --convert-to pdf` with a
  private per-call `UserInstallation` profile (safe under concurrency).
- `pdf_page_count(pdf_bytes) -> int` — via pypdf (0 on failure).

**Code (`runner._prepare_private_emails`):** an email attachment may now reference a file the
sandbox wrote to `./out`:
- `{"name": "Resume.docx", "file": "resume.docx"}` — attach those bytes **verbatim** (the
  in-place-edited document, formatting intact).
- add `"convert": "pdf"` — the app renders that `.docx` to a faithful PDF (and logs a warning
  if a résumé PDF exceeds 2 pages).
- The text-native path (`format`/`markdown`/`rows`/`content`) is **unchanged and
  backward-compatible**; a `{"file": …}` that wasn't produced falls through to it.

**Prompt (job tasks):** the tailoring recipe now tells the agent to open the bound
`.docx` with python-docx and **edit text in place** — change `run.text` only, never add/remove
paragraphs, styles, or fonts — making three surgical, length-neutral edits (rewrite the
Summary, reorder/surface Skills to the posting's keywords, sharpen the 3–6 most-relevant
bullets), keep the EARLIER PROFESSIONAL EXPERIENCE page break, verify ≤2 pages with LibreOffice,
and attach the produced files (docx + a converted PDF for both résumé and cover letter). Never
fabricate; facts and dates unchanged.

## Safety / data

The owner's uploaded asset is **never modified**: each run stages a *copy* of the stored bytes
into a throwaway `./in`, the sandbox edits that copy and writes to `./out`, and the sandbox
only ever mounts the shared scratch workspace — never `/app/data` — so it structurally cannot
reach the stored master.

## Caveat

"Two pages" isn't pixel-perfect from python-docx alone (no page concept), which is exactly why
LibreOffice was added: the agent renders + counts pages and trims wording if it spills, and
the app re-checks the delivery PDF and warns if a résumé exceeds two pages. Length-neutral
editing keeps a two-page original at two pages.

## Testing

`tests/test_resume_delivery.py`: `docx_to_pdf` produces a valid multi-page PDF, `pdf_page_count`
is correct (and 0 on garbage), produced-file attachments are sent verbatim, `convert:"pdf"`
yields a real PDF, the markdown path still works, and a missing produced file falls back
cleanly. Full suite green. Validated live end-to-end on the dev instance against the real
résumé (formatting preserved, two pages, genuinely tailored, docx+PDF delivered).
