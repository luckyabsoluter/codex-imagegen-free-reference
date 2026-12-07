# Codex API direct image generation path

Use this reference when the normal built-in `image_gen` tool is unavailable or when local reference-image files must be attached without exposing the agent to one-off Python snippets.

## Summary

The practical Codex-auth path defaults to the Codex Responses hosted-tool route through the OpenAI SDK:

```text
https://chatgpt.com/backend-api/codex/responses
```

It uses the same hosted-tool shape used by Codex itself: `ToolSpec::ImageGeneration` serializes to `{"type":"image_generation","output_format":"png"}` and is included in the Responses request. The payload looks like:

```json
{
  "model": "gpt-5.6-sol",
  "stream": true,
  "tools": [{ "type": "image_generation", "output_format": "png" }]
}
```

The model shown is the current documented Codex default and is illustrative, not pinned by this project. If `--model` is omitted, the CLI resolves the visible model with the highest cache priority from the selected Codex home's `models_cache.json` and sends it explicitly because the ChatGPT-account endpoint rejects model-less requests.

The Codex Image API namespace remains available when explicitly requested with `--transport image-api`.

For Image API requests, `--image-model` overrides `--model`. If neither option is supplied, the request omits the model field and uses the server-selected default.

Prompt-only generation goes to:

```text
https://chatgpt.com/backend-api/codex/images/generations
```

Requests with `--reference`, `--mask`, or `--action edit` go to:

```text
https://chatgpt.com/backend-api/codex/images/edits
```

For the default Responses transport and prompt-only Image API generation, the CLI uses the OpenAI SDK with:

```text
base_url="https://chatgpt.com/backend-api/codex"
```

and the Codex access token from `auth.json`. For image edits, the SDK's public multipart helper does not match this Codex endpoint, so the CLI sends the Codex JSON schema directly: `images: [{ "image_url": "data:image/..." }]`.

```text
python scripts/codex_image_gen.py --transport image-api ...
```

The legacy raw SSE Responses caller remains available only as a deprecated fallback:

```text
python scripts/codex_image_gen.py --transport responses-raw ...
```

The tool object can also carry optional image-generation controls:

```json
{
  "type": "image_generation",
  "output_format": "webp",
  "quality": "high",
  "size": "2048x1152",
  "background": "opaque",
  "output_compression": 80,
  "moderation": "low",
  "action": "generate",
  "partial_images": 2,
  "model": "gpt-image-2"
}
```

Important observations:

- The default Responses transport uses the SDK streaming interface; partial image previews can arrive before the final completed image. Never treat a partial image preview as the completed image, even if it looks usable. Save only the completed `image_generation_call.result` as the final artifact.
- The default Responses transport rejects non-streaming requests with `Stream must be set to true`.
- Local reference images are attached to the default Responses transport as `input_image` items using `data:image/...;base64,...` URLs.
- `--transport responses-raw` is deprecated and exists only to keep the previous direct SSE caller available for debugging.
- With `--transport image-api`, prompt-only generation uses the SDK image generation method, while edits use the direct Codex JSON schema.
- With `--transport image-api`, local reference images are attached to the edit endpoint as JSON `image_url` objects.
- Direct mode supports local mask images. The first `--reference` is the edit target when a mask is used.
- This path uses Codex auth automatically. If `--auth-json /path/to/auth.json` is provided, that exact auth file is used. Otherwise it checks `$CODEX_HOME/auth.json` first, then `~/.codex/auth.json`.
- Omitted Responses `--model` values are resolved from `models_cache.json` beside the selected Codex auth/output root. If that cache is missing or has no visible model, pass `--model` explicitly or run Codex to refresh its model catalog.
- If none of those auth files is available, the CLI exits with a configuration error. It does not require `OPENAI_API_KEY`.

## Optional low-memory mode

Add `--low-memory` to explicitly select the memory-optimized Responses implementation:

```bash
.venv/bin/python scripts/codex_image_gen.py --prompt "A mountain landscape" --low-memory
```

On Windows, use `.venv\Scripts\python.exe` as the interpreter.

Without this option, `--transport responses` uses the OpenAI SDK. With it, the CLI uses `urllib` with the same Codex endpoint, authentication, and image controls. It releases uploaded reference data before consuming the response, processes one SSE event at a time, and decodes output images in 64 KiB Base64 chunks. Preview comparisons read the saved file in chunks, so preview image bytes are not retained in memory. Memory still scales with the reference payload and the largest JSON event.

Low-memory image saves use a temporary file beside the destination and replace the destination only after decoding and writing succeed. Failed saves preserve any existing destination and remove the temporary file.

This option supports `responses`, the deprecated `responses-raw` transport, and Image API generation and edits. Image API JSON responses are parsed in full before chunked decoding, so memory still scales with response size. The low-memory implementation handles SSE parsing and retries directly. It retries transient connection failures and retryable HTTP errors up to twice before streaming begins; interrupted streams are not retried. Dry-run previews report the selected mode with `low_memory`.

When local partial JPEG output is enabled, low-memory mode decodes the source into a temporary file beside the output before converting it. Pillow still needs decoded pixel buffers for JPEG encoding and background compositing, so memory also scales with preview dimensions. No decoded preview buffers are retained between events.

## Why this path is recommended here

The default built-in image path is convenient when the harness exposes the `image_gen` tool, but it has two practical limits for this skill package:

1. It is a harness tool, not a stable script interface that this package can invoke directly.
2. Local filesystem reference images need to be made visible to that harness context first, which is not always available from reusable CLI documentation.

The fallback public OpenAI Image API CLI remains useful for explicit API-key workflows, but it is not the right shape for Codex auth:

- It calls the public `/v1/images/generations` or `/v1/images/edits` path through the public OpenAI base URL.
- It requires `OPENAI_API_KEY`.
- Passing a Codex `access_token` as `OPENAI_API_KEY` is not the native path and can fail, especially for multipart image edit uploads.

Therefore, for Codex-auth generation with local references, prefer:

```text
scripts/codex_image_gen.py
```

## Output policy

The Codex API direct CLI saves generated originals under a date directory. Pass a fixed UTC offset with `--timezone`, or omit it to use the runtime's local date:

```text
<selected-codex-home>/generated_images_free_reference/<YYYY-MM-DD>/
```

If the date directory cannot be created, including when that path is occupied by a file, the CLI falls back to `<selected-codex-home>/generated_images_free_reference/`.

Selection order:

1. The parent directory of an explicit `--auth-json` path
2. `$CODEX_HOME`
3. `~/.codex`

File names use:

```text
<uuid>-<human-readable-name>.<ext>
```

Resolve the human-readable name in this order:

1. Explicit `--name`
2. The filename stem of a file-form `--copy-to`
3. The prompt

An existing directory passed to `--copy-to` does not provide a filename, so the prompt fallback is used. The copied destination and output extension behavior are otherwise unchanged.

Default log names append `.log` to the generated original name. Logs are append-only: the CLI writes start metadata once, then appends response, failure, and CLI-message events without changing earlier records. Start metadata includes the endpoint, transport, output path, invocation, ordered reference and mask paths, and request payload. The invocation includes the working directory, a platform-quoted equivalent command, and the complete argument array. Each input path includes the supplied value and the absolute path resolved from the invocation working directory. Responses event blocks include a separate UTC `logged_at:` line. Image API logs use one JSON object per line with top-level `logged_at`, `event`, and `data` fields. Both formats redact image payloads:

```text
<uuid>-<human-readable-name>.<ext>.log
```

The start metadata uses this shape before the existing redacted request payload:

```json
{
  "invocation": {
    "cwd": "/workspace/project",
    "command": "/usr/bin/python /skills/codex-imagegen-free-reference/scripts/codex_image_gen.py --reference references/product.png --prompt 'Create a studio image'",
    "argv": [
      "/usr/bin/python",
      "/skills/codex-imagegen-free-reference/scripts/codex_image_gen.py",
      "--reference",
      "references/product.png",
      "--prompt",
      "Create a studio image"
    ]
  },
  "inputs": {
    "references": [
      {
        "index": 1,
        "path": "references/product.png",
        "resolved_path": "/workspace/project/references/product.png"
      }
    ],
    "mask": null
  },
  "request": {
    "model": "gpt-5.6-sol"
  }
}
```

For Image API runs, the start and response are separate JSONL records. The response record never replaces or expands the start record:

```jsonl
{"logged_at":"2026-07-12T00:00:00Z","event":"codex_image_gen.start","data":{"request":{"model":"gpt-image-2"}}}
{"logged_at":"2026-07-12T00:00:01Z","event":"image_api.response","data":{"status":"completed","response":{"data":[{"b64_json":"<redacted 12345 chars>"}]}}}
```

Examples:

```text
3d4a3d8c-9b8c-41fd-a79f-9866f5eb2e31-product-packshot.png
8e5f5fb7-3f61-42a4-a90c-358512e3b6c2-landing-page-hero.png
8e5f5fb7-3f61-42a4-a90c-358512e3b6c2-landing-page-hero.png.log
```

Project-local placement should be done by copying the generated original:

```text
$CODEX_HOME/generated_images_free_reference/<YYYY-MM-DD>/<uuid>-<name>.png
→ ./output/imagegen/<name>.png
```

Use `--copy-to` for this. Do not make the Codex home output directory the project source of truth.

## Direct tool options

The Codex direct CLI exposes Image API controls without using `OPENAI_API_KEY`.

- `--model <model>`, an explicit Responses or Image API model override
- `--quality low|medium|high|auto`
- `--size auto|WIDTHxHEIGHT`
- `--output-format png|webp|jpeg`
- `--request-output-compression 0..100` requests output compression, only with `webp` or `jpeg`; the API may not apply it.
- `--local-output-compression 0..100` requests PNG and locally encodes JPEG or WebP using Pillow; it cannot be combined with `--request-output-compression`. JPEG composites transparency over white; WebP preserves transparency.
- `--background transparent|opaque|auto`
- `--moderation auto|low`
- `--action generate|edit|auto`
- `--partial-images 0..3`
- `--partial-output-format jpg|jpeg`, locally encoding partial previews as `.jpg` files; requires `--partial-images 1..3` and Pillow
- `--partial-output-compression 0..100`, independent local JPEG quality (default `90`); higher values mean better quality and generally larger files
- `--partial-background <color|checkerboard>`, the local JPEG transparency background (default `white`); accepts opaque color names and quoted HEX values such as `"#e8eef5"`
- `--timeout <seconds>`, defaulting to `600`
- `--timezone <offset>`, a fixed UTC offset from `-12:00` through `+14:00` used for the dated output directory; accepted examples are `1:30`, `01:00`, `1`, `+01:00`, and `-01:00`
- `--reasoning-effort <value>`, added to Responses payloads as `reasoning: { "effort": <value> }` only when provided
- `--image-model <gpt-image-model>`, mapped to the tool-level `model` field for the default Responses transport and overriding `--model` for `--transport image-api`
- `--input-fidelity high|low`, for models that allow explicit input-fidelity selection
- `--mask <local-image>`, requiring at least one `--reference`
- `--hide-response-details`, suppressing response and exception details in error messages while preserving redacted logs
- `--verbose`, printing debug details

Validation notes:
- For Responses, omitting `--model` selects the visible entry with the highest cache priority from the selected Codex home's `models_cache.json`. The resolved model is always included in the request. The CLI does not silently fall back to a compiled-in model if the cache is unavailable.
- The CLI accepts `auto` or `WIDTHxHEIGHT` for `--size` by default and lets the server decide model-specific support.
- When `--image-model` starts with `gpt-image-2`, the CLI also enforces the documented `gpt-image-2` hard constraints: max edge `<= 3840px`, both edges multiples of `16px`, long-to-short ratio `<= 3:1`, and total pixels between `655,360` and `8,294,400`.
- For other explicit image models, the CLI performs local syntax validation only.
- `--background transparent` requires `png` or `webp`, a transparency-capable image model, and not `gpt-image-2*`.
- `--input-fidelity` is rejected for `gpt-image-1-mini` and `gpt-image-2*`. For `gpt-image-2`, omit the flag because the model already processes every image input at high fidelity and the API does not allow changing it.
- `--partial-images` writes preview files next to the Codex-home original as `<final-stem>-partial-<index>.<ext>` when the selected transport streams previews. Partial image previews are not completed images and must not be used as final artifacts. Without local JPEG conversion, if the last partial image is byte-identical to the completed image, the CLI renames that partial file to the final output path instead of writing a duplicate; `--copy-to` copies only the completed final image.
- The Image API may return a final JSON image even when streaming previews were requested. The CLI selects JSON or SSE decoding from the response Content-Type, saves the completed image normally, and reports when JSON was returned instead of partial previews.
- `--partial-output-format jpg` (or `jpeg`) saves local previews as `<final-stem>-partial-<index>.jpg` and retains them when the completed image arrives. The final output keeps the exact bytes received from the API. Local JPEG settings are never sent to the API and do not change `--output-format`, `--request-output-compression`, or `--background`. They apply to Responses (SDK, raw, and low-memory) and streaming Image API generation; Image API edits do not support partial streaming.
- `--partial-output-compression` and `--partial-background` require `--partial-output-format jpg|jpeg`. JPEG conversion requires Pillow in the active Python environment (`python -m pip install Pillow`). Invalid settings or missing Pillow fail before output creation and authentication. Omitting the conversion option keeps the original partial-saving behavior without requiring Pillow.
- Partial JPEG backgrounds fill only transparent or semi-transparent areas. `checkerboard` selects 16-pixel white and light-gray (`#cccccc`) squares; named and HEX colors must be opaque. Dry-run output reports these local settings under `partial_output` separately from API request fields.
- `--timeout` applies to the raw Responses fallback, SDK Responses calls, low-memory Responses calls, Image API generation, and Image API edit requests.
- `--timezone` changes only the date used for the output directory. It is a fixed offset and does not resolve regional daylight-saving rules. Decimal-hour notation such as `1.5`, invalid minutes, and values outside `-12:00` through `+14:00` are rejected before output path selection or network access.
- `--reasoning-effort` is omitted from the request when the CLI option is not provided, letting the resolved model and server defaults apply. Codex's documented default Power setting is currently `gpt-5.6-sol` with medium reasoning. GPT-5.6 Sol supports `none`, `low`, `medium`, `high`, `xhigh`, and `max` through the API; other models can differ, and additional values may become available, so the CLI does not restrict the value. Check each model page and https://developers.openai.com/api/docs/guides/reasoning when selecting an effort.
- Known issue [RESP-001](known-issues.md#resp-001-responses-reasoning-effort-causes-image-complexity-errors): omit `--reasoning-effort` to avoid observed Responses image complexity errors. The option remains available; see the issue for results and future verification.
- `--hide-response-details` suppresses response and exception details, including HTTP status and response bodies, in failure messages; inspect the redacted log file when those details are needed.
- `--verbose` shows debug details; default output still reports generated originals, partial previews, and copy targets.
- The CLI writes `<final-path>.log` next to the Codex-home original. Every log write appends a new record; response and failure handling never rewrites the start record or any earlier event. Logs start with endpoint, transport, output path, invocation, ordered input paths, and request metadata, and each event timestamp is stored as log metadata. CLI info, debug, and error messages are appended as separate events. Image API JSONL logs redact base64 image payloads; Responses logs keep event structure while redacting image payloads.

## CLI examples

Use ordinary `python`. Do not document environment-manager-specific wrappers here; Python installation and environment selection are user-local concerns.

Generate without references:

```bash
python scripts/codex_image_gen.py \
  --prompt "A clean product packshot on a neutral studio background" \
  --quality high \
  --size 2048x1152 \
  --copy-to output/imagegen/product-packshot.png
```

Fast draft:

```bash
python scripts/codex_image_gen.py \
  --prompt "A clean product thumbnail on a neutral studio background" \
  --quality low \
  --size 1024x1024 \
  --copy-to output/imagegen/product-packshot-draft.png
```

Compressed WebP output:

```bash
python scripts/codex_image_gen.py \
  --prompt "A polished landing-page hero image of a matte ceramic mug on a stone surface" \
  --quality high \
  --size 2048x1152 \
  --output-format webp \
  --request-output-compression 82 \
  --copy-to output/imagegen/mug-hero.webp
```

Generate with one local reference image:

```bash
python scripts/codex_image_gen.py \
  --reference ./references/product-photo.png \
  --prompt "Image A is the product reference. Create a clean studio packshot with soft lighting." \
  --quality high \
  --copy-to output/imagegen/product-packshot-reference.png
```

Attach multiple references by repeating `--reference` in the exact order described by the prompt:

```bash
python scripts/codex_image_gen.py \
  --reference ./references/product-photo.png \
  --reference ./references/brand-style.png \
  --prompt "Image A is the product reference. Image B is only for visual style and color direction." \
  --copy-to output/imagegen/product-brand-style.png
```

Masked edit with an explicit image model:

```bash
python scripts/codex_image_gen.py \
  --reference ./references/product-photo.png \
  --mask ./references/product-mask.png \
  --image-model gpt-image-1.5 \
  --action edit \
  --input-fidelity high \
  --prompt "Change only the masked background area to a clean warm studio backdrop. Keep the product unchanged." \
  --copy-to output/imagegen/product-masked-edit.png
```

Stream partial previews:

```bash
python scripts/codex_image_gen.py \
  --prompt "A detailed architectural visualization at golden hour" \
  --quality high \
  --size 2048x1152 \
  --partial-images 2 \
  --copy-to output/imagegen/architecture-preview.png
```

Use the optional Image API transport only when the generation/edit namespace path is required:

```bash
python scripts/codex_image_gen.py \
  --transport image-api \
  --prompt "A detailed architectural visualization at golden hour" \
  --quality high \
  --size 2048x1152 \
  --partial-images 2 \
  --copy-to output/imagegen/architecture-preview.png
```

Dry-run without network or auth validation (it still reads the selected Codex model cache unless `--model` is provided):

```bash
python scripts/codex_image_gen.py \
  --reference ./references/product-photo.png \
  --prompt "Image A is the product reference." \
  --quality high \
  --size 2048x1152 \
  --name dry-run-example \
  --dry-run
```

## Agent guidance

- Prefer this CLI over ad-hoc embedded Python when using Codex auth and local references.
- Keep prompts in `--prompt` or `--prompt-file`; do not generate temporary runner scripts for routine jobs.
- Do not print auth token values.
- Do not commit generated images or generation logs unless the user explicitly asks.
- Copy selected project-bound outputs into the project path with `--copy-to`.
