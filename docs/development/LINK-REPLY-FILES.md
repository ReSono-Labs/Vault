# Link reply files: images, generated images and documents

Vault can send files with a reply in the Link phone app: images, images it makes with the owner's AI
account, and documents. This note says how it works and how to test it from the phone.

Link contract: SHAREDUX `CONTRACTS.md` C-FILES (§.3 agent to engine, §.5 types and limits, §.6 which
turns, §.7 security), C-DOCS (documents) and C-IMAGEGEN (image generation), Link `integration/app`
91b59db5.

## How it works

| Piece | Where |
|---|---|
| Content checks, limits, the per-turn store, the run view `files[]` | `app/vault_runtime/link_companion/reply_files.py` |
| Which AI account makes images, and the provider calls | `app/vault_runtime/link_companion/image_generation.py` |
| The agent's tools `reply_attach_file` and `reply_generate_image` | `app/vault_runtime/link_companion/reply_file_tools.py` |
| Run view (`GET /link-companion/chat/runs/{id}`) adds `files[]` | `link_companion/chat.py` `handle_chat` |
| Front Door reply adds the same `output_file` items; `features.files_out` and `features.image_generation` | `link_companion/front_door.py` `_output`, `capabilities`; `local_api/routes/link_companion.py` |
| Wiring | `composition.py` (after `ConversationAttachments`) |

- **Form.** A finished run view carries `files[]` items in Link's Front Door form:
  `{"type": "output_file", "media_type": "image/png", "filename": "chart.png", "data_base64": "…"}`.
  Link reads them in `companion_http.rs` `companion_poll` and checks each one again.
- **Inline only.** Link's upload route `POST /agent/v1/files` needs the turn's `X-Link-Turn-Token`. The
  companion wire carries no Link metadata (`carries_metadata: false`), so Vault never gets a token, and
  Vault does not hold the Link tools key. Every file therefore travels inline, and the whole run view
  must stay inside Link's 15 MiB reply bound. Vault keeps 1 MiB for the text, so a reply carries about
  10 MiB of files in total.
- **Types (checked by content, never by name).** Images: PNG, JPEG, GIF, WebP, HEIC, up to 20 MiB each.
  Documents: PDF, plain text, Markdown, CSV, JSON, RTF, DOCX, XLSX, PPTX, up to 50 MiB each. At most 4
  files per reply. SVG, HTML, macro-enabled Office files, ActiveX and OLE objects, external Office
  content, PDF scripts or launch actions, RTF objects, programs and archives are refused.
- **Older phones** see images of the four GH-07 types up to 1.5 MiB; newer phones download larger ones
  from Link's own store.
- **Honest text.** Each tool says `attached: true` or `Not attached: <reason>`. The tool text tells the
  agent to call a file attached only after `attached: true`, and to tell the owner when a file was not
  sent. If a file no longer fits when the run view is built, Vault leaves it out and adds
  "(One file could not be sent with this reply.)" to the reply text. A file Link refuses on its side is
  dropped by Link, and the phone shows its `reply_attachment_dropped` note.
- **Only Link turns.** The tools work only on chat turns that came from the Link app (submission key
  `link:…`), and only while Link is paired. Voice calls do not get them.
- **Storage.** `/var/lib/resono-vault/runtime/link-reply-files/` in the container (folder 0700, files
  0600), one folder per turn, removed after 7 days, at most 2 GiB in total.

### Image generation

No new setting. Vault uses the account from AI setup:

1. the main assistant's account (the `assistant` job, else the selected provider) when it is OpenAI
   (API key or ChatGPT sign-in), xAI or Gemini;
2. otherwise the first connected account of OpenAI, Gemini, xAI.

For OpenAI the method selected in AI setup is used: the ChatGPT sign-in when it is selected and
connected (as the Codex CLI makes images), else the API key. A stored key next to a selected ChatGPT
sign-in is not used for images: it is billed as a separate API account and can have no credits
(2026-12-21: the key answered HTTP 429 `insufficient_quota` / `credit_balance_exhausted`). Failures
log `link_image_generation_failed provider=… method=… status=… type=… code=…`, never the body.

Models: OpenAI Images API `gpt-image-2.5-flare` (always `output_format: png`), xAI
`grok-imagine-image-2.0`, Gemini `gemini-3.1-flash-image`. The ChatGPT sign-in uses the Codex
Responses endpoint with the hosted `image_generation` tool under the main assistant's model; this
path is not documented by OpenAI for third parties and was not tried against a live account.

`features.image_generation: true` is advertised only when such an account is connected; without one
the key is left out (Link vector `imagegen-02-not-advertised`). Link holds no provider key (D-131).
Image generation needs no extra approval, like web search: it spends the owner's provider usage only
when the owner asks for an image. If an approval is wanted later, add `reply_generate_image` to
`conversation_tools/approval_gate.py` `GATED`; it then uses the one Link approval path
(`link_approval_request`).

## Test it from the phone

Only the Vault container needs a restart after an update (`resono-vault-vault-1`, compose project
`resono-vault`). The host worker `resono-vault-link-tools.service` and the Link connector need nothing.

1. In Vault, open AI setup and check that an OpenAI key, a ChatGPT sign-in, an xAI key or a Gemini key
   is connected.
2. In the Link app, open the chat with Vault and send: "Make an image of a lighthouse at sunset and send
   it to me." The reply shows the image. Tap it to open it full screen and save it.
3. Send: "Send me <a PDF, Markdown or text file in Vault's files> as a file." The reply shows the
   document; open it read-only.
4. Dropped case: put an `.svg` file in Vault's files and ask Vault to send it. The reply says the file
   could not be sent, and no image appears.
5. Limit: ask for five images in one message. At most four arrive (fewer when they are large: about
   10 MiB of files fit in one reply), and the reply says which were not sent.

If the image does not appear, check Vault's log for `link_image_generation_failed provider=…` (the
provider refused the call) and the Link app version (it must render reply attachments).
