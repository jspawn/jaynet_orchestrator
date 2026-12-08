---
name: image
description: Get information out of an image — OCR text from a screenshot or scan, or describe what a picture shows. Load when an image is uploaded and you need the text in it or need to understand what it depicts.
---
# Reading images

This skill is for understanding an EXISTING image. If the user wants an
image CREATED (draw, paint, generate a picture), load the `imagegen` skill
instead — it uses the local `image.generate` tool.

## 1. Pick the right vision strength — automatic routing, no user prompt needed

Multimodal reads run through `llm.call` with `images=[...]`. Pass `strength`
to pick the specialist when the image type is clear from the user's request, or
omit `strength` to use general-purpose `vision`:

| Image type | Call |
|---|---|
| General, diagram, puzzle, mixed, or **unknown** | `llm.call(task="...", images=[path])` (general `vision`) |
| **UI screenshot / webpage / app interface / layout** | `llm.call(task="...", images=[path], strength="screenshot-vision")` |
| **Document / scan / table / chart / form / dense text** | `llm.call(task="...", images=[path], strength="ocr-vision")` |
| **Natural photo / scene / artwork / captioning** | `llm.call(task="...", images=[path], strength="photo-vision")` |

Each `images` entry is a workspace path (`png/jpg/jpeg/webp/gif/bmp`, ≤10 MB)
or a data URL. Passing an explicit cloud `model` sends the image off-box (same
privacy gate as any cloud `llm.call`).

### Automatic triage fallback (when the type isn't obvious)

When you don't yet know what kind of image it is — or general `vision` gives an
uncertain/incomplete read — **do not ask the user which model to use**:

1. Start with one general `vision` call (`llm.call(images=[path])`) asking it to
   answer the user's question **and** classify the image as one of
   `screenshot`, `document-ocr`, `photo`, or `diagram-grid`.
2. If the answer is uncertain, or the image clearly belongs to a specialist
   category (`screenshot` → `screenshot-vision`, `document-ocr` → `ocr-vision`,
   `photo` → `photo-vision`), immediately run one targeted follow-up call with
   that `strength`.

## 2. Cropping & grid labeling for boards, grids, and dense small text

Full-image VLMs routinely misindex coordinates on grids or misread tiny fonts
(especially **flipped chessboards** where Black's view puts `1..8` top-to-bottom
and `h..a` left-to-right). Before trusting a raw full-image read:

- **Chessboards / game boards / structured grids:**
  1. Use `code.check` (Python + PIL) to inspect dimensions and read the edge
     coordinate labels so you know the exact orientation (`a..h` vs `h..a`,
     `8..1` vs `1..8`).
  2. Draw crisp high-contrast coordinate labels onto each square — and/or crop
     occupied squares into a labeled contact sheet (e.g. `h5`, `e3`, `d4`, …) —
     then pass the labeled/cropped image(s) to `llm.call(images=[...])` so the
     model only classifies piece type + color per square instead of doing mental
     8×8 indexing.
  3. For chess puzzles, transcribe the verified position to FEN and validate
     legality and the candidate move in Python (`python-chess` if installed, or
     a short move-check script) via `code.check` before answering.
- **Dense worksheets, small fractions, tables, or tight rows:**
  1. Crop the specific region of interest at 2×–4× upscale with Python + PIL in
     `code.check` and send the crop to `llm.call(..., strength="ocr-vision")`
     (or general `vision`).
  2. Cross-check exact printed text and numbers with `tesseract` below.

## 3. Exact printed text cross-check (`tesseract`)

For screenshots, scans, or photos of documents, extract exact text with
`tesseract` via `code.check`:

    code.check(command="tesseract <path-to-image> stdout")

For multi-language or dense block layouts:
`tesseract <img> stdout -l eng+deu --psm 6`. Use this alongside `ocr-vision` to
cross-check exact digits, fractions, codes, or tables.

## Notes

- Never describe or transcribe an image you haven't actually run through OCR
  or a real vision model — report what the tool returned, and say if it
  returned nothing.
- If the vision endpoint returns an error, don't retry the identical call
  blindly; switch to another `strength`, crop/OCR with `tesseract`, or report
  the concrete error.
- If the analysis is uncertain or partial, still produce your best-effort
  answer (and any requested output file) and state the uncertainty clearly.
- The uploaded image is also viewable in the chat UI; the user can see it even
  when you can't.
