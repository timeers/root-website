# Card Builder

A step-by-step editor for laying out a card's front, with each step's controls on the card itself (as in the Map Builder). Saving renders a poker-size card image, the same way the Forge's setup cards are made. It works on the Keep's `Card` and the Forge's `ForgedCard`.

**Status:** tester beta. Every view uses `tester_onboard_required` (pages) or `tester_required` (fetch endpoints), and every button that opens the builder is wrapped in `{% if user.profile.tester %}`.

## Where things live

| Part | File |
|---|---|
| Design schema, cleaning, geometry, rendering | `the_keep/services/card_builder.py` |
| Request handling shared by both apps | `the_keep/services/card_builder_http.py` |
| Keep views (`cards/<id>/build/...`, `decks/<id>/build-card/`) | `the_keep/card_builder_views.py` |
| Forge views (`forge/card/<pk>/build/...`, `forge/deck/<pk>/build-card/`) | `the_forge/card_views.py` |
| Page markup (shared) | `the_keep/templates/the_keep/includes/card_builder.html` |
| Editor script / styles | `the_keep/static/the_keep/card_builder.js`, `card_builder.css` |
| Text typed on the card (mini toolbar, icon picker) | `the_keep/static/the_keep/card_text_editor.js` |
| Shared with the Map Builder: upload box, red ×, popover, choice row, step card | `the_keep/static/the_keep/builder_ui.css`, `includes/builder_upload.html`, `includes/builder_step_card.html` |
| Step progress bar (shared with the Map Builder) | `the_keep/static/the_keep/step_progress.js` |
| "What kind of card?" chooser (deck pages) | `the_keep/templatetags/card_builder_tags.py` (`{% card_chooser %}`), `includes/card_format_picker.html`, `card_format_picker.js` / `.css` |

## Choosing a format

A card's format is chosen on the deck page, before the builder opens, and is fixed from then on: another format means a new card.

1. For testers, **Add Card** and a card's **Edit** open the chooser modal (`CardChooser.open({simple, action})`). It lists **Simple** first (an image-only card: the page's own add or edit modal, opened once the chooser has closed so the modals never stack), then each ready format in `FORMATS` with its `label`, `icon` and one-sentence `hint`. Formats that aren't ready are hidden.
2. A template on Add posts `format` to `build-card/` (`card_builder_http.create_card`): a new card in that format, rendered, then the builder.
3. A template on Edit posts `format` to the card's `build/start/` (`start_card`). A card with no format gets that format's default design without being redrawn, so its uploaded front stays until the first save. A card that has a format keeps it.
4. Edit on a card that already has a format (`data-builder-format` on the row's Edit button) goes straight to its builder: Simple isn't offered for a built card.
5. Non-testers' Add and Edit open the old modals. In the Keep, decks synced from the Forge get no chooser.
6. The server keeps the format fixed: `save_design` and the image uploads and removals refuse a design whose format differs from the stored one (`FORMAT_LOCKED`, a 400). A stored design with no format accepts the first one.
7. Reached directly (an old link), a formatless card's builder page shows the chooser in the page instead (no Simple), posting to `build/start/`; `card_builder.js` never runs without a format.

## Steps

Every format has the same three steps (`FORMATS` `steps`: `layout`, `text`, `review`); `card_builder.js` `STEP_INFO` names them and holds each one's explanation per format.

- **The card carries the controls.** `#cb-ui` is an HTML layer over the SVG; each control is a `.cb-ctl` for one step (`data-step`), placed in card fractions. Its font size is one card point in pixels, so sizes in `em` are card points and everything scales with the card.
  - A Deck card's controls are placed from its display list's `anchors` (`CardDeck.displayList(...).anchors`, JS only): the suit circle, the box, the title, the text, the rewards and their instruction, and the top-board costs, including the empty ones that draw nothing. So they follow `LAYOUT` exactly.
  - A Custom card's are placed from its elements (the art's rect, the title's baseline and fitted size).
- **Layout.**
  - Both formats: the art upload box (`builder_upload.html`); its red × clears the art.
  - Deck:
    - the suit circle opens a popover (`.bu-pop`) of the five suits, the custom suit (once it has an image) and Upload, which replaces the custom suit's image (the `suit` slot);
    - the custom suit's colour dot sits at the circle's bottom left and opens the colour popover;
    - the crafting cost bar under the top bar: the red crafting-off icon clears every cost, the others add one (up to 4), and each cost on the card's top board has a red × to remove it;
    - the Instant / Persistent pill, above the box with a cost and below it without.
  - Custom: the placed art. Click its empty frame to upload, drag it to move it and drag a corner to resize it; its × removes it.
- **Text.** Text is typed on the card in `contenteditable` fields (`card_text_editor.js`), in the card's own faces and sizes, sized from the layout. Not focused, a field shows only its dashed outline over the drawn text. Focused, its own text shows and the SVG text is hidden.
  - Deck:
    - the title, in the top bar without a cost and at the box's top with one;
    - the Effect / Reward pill above the box;
    - the effect, with the Forge faction editor's tools: a Bold / Italic / Bold Italic mini toolbar (in the pill's place while typing) and the inline icon picker, a popover under the field on desktop and a bar pinned above the keyboard on phones (`visualViewport`);
    - or the rewards: "+" (before the rewards, or the instruction) opens the reward popover, each reward has a red ×, and victory points have up/down arrows (−9…+9, skipping 0);
    - the instruction, also typed in place.
  - Custom: the title, with a floating bar (font, colour presets and any colour, size) and a grip to drag it up or down.
- **Step cards.** Each step's explanation opens by itself on its first visit while `config.show_intros` is true (`not profile.card_builder_onboard`); the "i" button beside the step title always opens it. `card_builder_http.save_design` sets `card_builder_onboard` on the user's first rendered save.
- **Save** is only on the last step (Review). A save that renders goes to the card's page (`config.done_url`: `Card.get_absolute_url`, the Keep deck page with the card highlighted; `ForgedCard.get_absolute_url`, the Forge deck page at `#card-<pk>`). A failed or busy save stays on the page with its message.
- **Review** shows the card's image as it was when the page opened (fetched into memory at load, since uploads redraw and replace the stored front as you go), then `>`, then the live preview of the new design (without its controls).
- **Art** always covers the card, centred. There's no background colour: a card without art is grey (`DEFAULT_BACKGROUND`, the Map Builder's `MAP_BLANK`), and `clean_design` forces both.

## Storage

- `Card.design` / `ForgedCard.design` (JSON) is the layout. It is null for a card whose front was uploaded.
- `design_fingerprint` is the md5 of what `front_image` was last rendered from. A save with the same fingerprint doesn't redraw the front. Uploading a front by hand through the deck page clears it.
  - It covers the design, its images (by content), the layout settings (`card_deck.constants_digest`: every upper-case plain-data constant in `card_builder.py`, and for a Deck card in `card_deck.py`, e.g. `LAYOUT`, `SIDE_COST_ORDER`, `TOP_COST_ICON`), the Deck artwork files and inline icons. So changing a layout setting or artwork marks the affected cards as needing a redraw, with nothing to bump.
- `CardDesignImage` / `ForgedCardDesignImage` hold a card's source images.
  - The builder has one image slot each for the background and the art (either can be left empty). `MAX_DESIGN_IMAGES` (5) is only a ceiling on stored images, leaving room for later formats with more slots.
  - Each image is stored upright (EXIF applied), at most 1600 px on its long side, as WebP.
  - The design refers to an image by its `key`. `sha` (md5 of the stored file), `width` and `height` are stored alongside it.
  - **One commit path.** Saves, uploads (`build/image/`, with `slot`) and removals (`build/image/remove/`) all commit through `card_builder_http._commit`: name and tag sync, render, and deleting images the design no longer uses.
    - Uploads and removals send the page's current `design` with them, so an upload is "save, with this image in this slot".
    - The page runs these requests one at a time (a queue in `card_builder.js`), each built from the latest design, so an upload in flight can't be undone by an older save.
  - **Slots:** `background`, a Custom card's art element (by id), `suit` (a Deck card's custom suit image), and `reward` (adds an image reward).

The fingerprint hashes image keys and `sha`, not file paths. A publish or clone copies images to new paths, and the copied card still counts as rendered.

## Design JSON (v1)

```json
{"v": 1, "format": "custom",
 "background": {"color": "#808080", "image": null, "offset": 0.5},
 "elements": [
   {"id": "art", "type": "image", "image": "a1b2c3d4", "x": 0.08, "y": 0.16, "w": 0.84},
   {"id": "title", "type": "text", "role": "title", "text": "Card Name",
    "font": "Luminari", "size": 16, "y": 0.1, "color": "#1b1b1b"}]}
```

- **Coordinates** are fractions of the card measured from the top left, as in SVG. The renderer flips `y` for ReportLab's bottom-left origin.
- **Sizes** are points on the 180 × 249.12 pt card (`CARD_SLOT_W/H` in `the_forge/pdf_engine.py`). The editor's SVG `viewBox` uses the same units.
- **Art** is placed whole, like a FactionSheet's character images. `x`, `y` is its top-left corner and `w` its width, all as card fractions; its height follows the image's shape.
  - Drag it to move it. Drag a corner to scale it with its shape kept; the opposite corner stays put, and whichever axis the pointer moved further along sets the size.
  - It may hang off the card, where it's trimmed, but some of it always stays on the card.
  - The editor draws the selection's handles past the card's edge, so art that hangs off can still be resized.
  - Earlier drafts stored art as a cropped `box`. `migrate_design` turns that into `x`, `y`, `w`.
- **Background image** is scaled to cover the whole card, so it overhangs on one axis only (a wider image left/right, a taller one up/down), and is centred: `background.offset` is always 0.5 and `background.color` always `DEFAULT_BACKGROUND` (grey), which shows when there's no image.
- **Text** is centred horizontally. `y` is the baseline.
- **Elements** are drawn in list order, bottom to top.
- **Title text** syncs to the card's `name` on save. A blank title leaves the name alone.
- **Cleaning:** `clean_design` clamps every number, falls back to defaults for unknown fonts and bad colours, drops unknown image keys and element types, and refuses a design from a newer version.

## Rules mirrored in JS and Python

Change these in both `card_builder.py` and `card_builder.js`:

- **Art** (`art_rect` / `artRect`): `[x·W, y·H, w·W, w·W·imgH/imgW]`.
- **Background** (`cover_rect` / `coverRect`): `scale = max(cardW/imgW, cardH/imgH)`, placed at `((cardW − drawW)·offset, (cardH − drawH)·offset)`. Only one of those terms is non-zero.
- **Title fit** (`fitted_size` / `fittedSize`): text width is linear in size because neither side kerns (the preview turns kerning and ligatures off). The size used is `max(SIZE_MIN, min(size, maxWidth / widthAtSize1))`, where `maxWidth` is the card width less `TITLE_MARGIN` on each side.
- **Fonts:** the preview loads the same font files the server registers, under its own family names (`cb-luminari`, ...) so the site's `Luminari` can't stand in.

## Rendering

`refresh_card_image` builds a one-page ReportLab PDF (`render_design_pdf`) and rasterises it at `CARD_PREVIEW_DPI`, 250 DPI (625 × 865 px), with PyMuPDF. It saves the result through `card.save()` so the old front file is deleted and the Forge faction's timestamp is bumped. The Keep then shrinks card fronts to its `CARD_IMAGE` limit (600 px), the same as uploaded fronts.

The render runs inside `render_slot()`. When every slot is busy:
- A save keeps the design and returns 503, and the front is redrawn on the next save.
- A new card isn't created at all.

## Publishing (Forge → Keep)

`apply_deck_entry` (`the_forge/forms_publish.py`) copies each card's `design` and `design_fingerprint` to the Keep card. It replaces the Keep card's design images with copies of the Forge card's, under the same keys.

Decks synced from the Forge (`DeckGroup.source_fingerprint` set) are read-only in the Keep builder, because the next sync would overwrite them.

## Adding a format

1. Add a preset function to `FORMAT_PRESETS` that returns the format's starting `elements`.
2. Set `ready: True` on its entry in `FORMATS`, with an `icon` (a Bootstrap icon class) and a one-sentence `hint`: the deck pages' chooser lists it from then on.
3. If it needs a new element type (rules text, suit icons, …):
   - add cleaning for it in `_clean_element`
   - draw it in `render_design_pdf` and in `drawCard` (JS)
   - add its controls to the panel
4. For a change that alters existing designs, bump `DESIGN_VERSION` and upgrade old designs in `migrate_design`.
5. Layout settings and artwork are in the fingerprint already; bump `CARD_BUILDER_RENDER_VERSION` only for a change in drawing code (a new piece, a different formula) that no setting reflects.

## Deck format

A suited card for a shared deck, laid out from data rather than placed by hand. The code is `the_keep/services/card_deck.py` (server) and `the_keep/static/the_keep/card_deck.js` (preview).

**Steps:** Card (suit, type and crafting cost) → Text (title, and the box's effect or reward) → Art → Review.

**Data:** `design['deck']`, which `card_deck.clean_deck` cleans and defaults (an old-shaped design simply opens as a default card):
- `suit`: fox, rabbit, mouse, bird, frog or `custom`.
- `custom`: `{image, color}`, the custom suit's image (slot `suit`) and top-bar colour. It's kept while an official suit is chosen, but only drawn for a custom one. Official suits always use their `SUIT_HEX` colour.
- `type`: `instant` or `persistent`.
- `title`.
- `cost`: up to 4 of mouse, fox, rabbit, frog and wild, in order.
- `body`: `effect` (the `text`) or `reward` (the `rewards` and `instruction`). Both are kept; only the chosen one is drawn.
- `rewards`: up to 2, each an item, VP from −9 to +9 (never 0), draw a card, or an uploaded image.
- `instruction`: defaults to "Then discard.".
- `text`: the Forge rich-text editor's HTML, cleaned down to `<strong>`, `<em>`, `<br>` and inline icons `<img data-forge-image="KEY">` (KEY one of the Forge picker's keywords, or one of the card's faction's own icons).
  - **A faction's own icons:** a Forge faction's custom inline icons (`CustomInlineImage`, `custom_image_N`, managed in its faction board's editor) belong to the faction (`faction.custom_inline_images`; read them with `the_forge.inline_images.faction_custom_images`).
    - Its cards may use them: the picker lists them first, by name; saving keeps them; the front, the printed sheet and the card's synced Keep copy draw them.
    - The Keep copy finds them through the Forge faction that published its post. A Keep-only post has none.
    - All of this goes through `card_builder.card_icons(card)` (`card_text.card_icons`), a scope within which the card's text engine knows its faction's icons. Saves, uploads, renders, the card sheet PDF and `render_card_fronts` run inside it.
    - **Moving them from the sheet:** they used to belong to the `FactionSheet`. Run `python manage.py move_custom_inline_images` once on each environment, straight after `migrate` (`--dry-run` to count). Until then, `faction_custom_images` still finds the sheet-only ones. The old `sheet` link is dropped in a later change.

**The cost decides the layout:**
- **No cost:** the title goes in the top bar (`LAYOUT['bar_title']`, shrinking to fit). The box sits at `instant_box` (an Ambush! card's place) or `persistent_box` (a Dominance card's place).
- **A cost:** both cost boards appear, and the title moves into the box at `box`.
- **Box art:** parchment for instant, stone for persistent; a no-cost instant card uses `box/ambush`.

**On save,** the card's name and tags follow the design:
- **name:** the title;
- **tags:** the suit's tag (none for a custom suit), plus `Dominance` for a card with no cost and "Dominance" in its title. A custom-suit Dominance card is tagged just `["Dominance"]`, so TTS writes no suit and Discord colours its embed grey.

**Custom suit circle:** the uploaded image is cover-fitted and clipped to the circle over the top bar's colour (which shows through its clear parts), with a white ring (`LAYOUT['circle_ring']`). With no image yet, the circle is filled with the custom colour. A custom suit uses the bird board for its cost (`SIDE_BOARD_SUIT`).
- In the suit popover, the custom suit is picked like the others, and Upload replaces its image.
- Its colour dot (on the card, at the circle's bottom left) opens only the colours: the suit colours, and any colour.

**Layout:** `card_deck.display_list` turns the design into positioned pieces: rects, images, single lines of text, and wrapped paragraphs.
- `CardDeck.displayList` builds the same list in the browser from the same `LAYOUT` numbers (sent in `config.deck`).
- The server draws the list with ReportLab, and the preview draws it as SVG, reusing nodes by key.
- Change the layout in both places. The browser check compares the two lists piece by piece.

**Wrapped text** (`card_text.py` / `card_text.js`):
- greedy wrap in Baskerville (regular, bold, italic, bold-italic);
- inline icons: `ICON_H` × size tall, their width from the icon's shape (the server measures each once, and `config.deck.inline_icons` gives the preview the same numbers). Their bottom sits `ICON_DROP` × size below the baseline, and an icon joins the word it touches;
- centred lines;
- shrinks in 0.25 pt steps to fit its box;
- each run measured once at 1 pt and scaled, so the two sides break lines identically.

**Artwork:** files go in `the_keep/static/card_builder/deck/`, named as below, each as `.svg` or `.png` (a PNG is taken as 300 dpi).
- **Drawn at native size.** Every piece is drawn at its own size and never stretched. The SVGs are drawn at card scale in mm (the card is 63.5 × 88 mm), so `LAYOUT` only says where each piece goes.
- **Fallbacks.** A missing piece falls back to an existing site image, or a drawn shape at `LAYOUT`'s fallback size.
- **Fingerprinting.** The artwork files, and the inline icons a card's text uses, are part of a Deck card's fingerprint. After adding or editing artwork:
  1. restart the server (`card_deck.asset` caches lookups);
  2. run `python manage.py render_card_fronts` to redraw built cards' saved fronts;
  3. on deploy, run `collectstatic` as usual.
- **SVG checks.** SVGs must avoid filters, masks, embedded bitmaps and live text (svglib, the server's renderer, can't draw them reliably). The crafting boards were checked against Chrome and match.

| File | What | Fallback |
|---|---|---|
| `suit/{fox,rabbit,mouse,bird,frog}` | the suit circle, top left | `images/tags/*_Tag.png` |
| `cost/{mouse,fox,rabbit,frog,wild}` | crafting-cost icons | `pdf/inline/*_craft.png`, Frog tag, a "?" tile |
| `plank/top/{1,2,3,4}` | the top-right cost board for that many costs | a drawn wooden rect |
| `plank/side/{fox,mouse,rabbit,bird}` | the bottom-left cost board, by suit (frog uses bird's: `SIDE_BOARD_SUIT`) | a drawn wooden rect |
| `box/parchment`, `box/stone`, `box/ambush` | text boxes (fixed size; text shrinks to fit, and is trimmed with a warning in the editor if it still doesn't) | ambush: the parchment; else drawn rects |
| `bar_texture` | optional texture over the top bar's colour | none |
| `reward/item/{sword,boot,crossbow,hammer,tea,coin,torch,bag}` | item rewards | `pdf/inline/item_*.png` |
| `reward/vp` | a laurel; "+N" is written over it | `pdf/inline/{N}VP.png` |
| `reward/card` | draw a card | `pdf/inline/+card.png` |

**Tuning the cost icons.** Edit these constants at the top of `card_deck.py`; the preview reads them too.
- `SIDE_COST_STAGGER`: where the icons sit on the bottom-left board for each count, 1–4. Each entry is a list of (x, y) centres as fractions of the board.
- `SIDE_COST_ORDER`: which cost goes at each of those spots, by count (indexes into the card's costs). The spots are drawn in their listed order, so this changes which cost sits where (and in front) without moving anything. Three costs: `[0, 2, 1]`, the first on top, the second in the middle and in front, the third at the bottom behind it.
- `SIDE_COST_ICON`: the one icon size, as a fraction of the board's width.
- `TOP_COST_BOARD_H` and `TOP_COST_ICON`: the top board's height and its icons' size, in points, the same for every cost count (the board's width follows its art's shape). `TOP_COST_PAD` and `TOP_COST_DY`: the icons' inset (share of the board's width) and vertical nudge (share of its height).

## Printed card sheets

The Forge's card sheet PDF (`ForgedCardsLayoutEngine`) draws each card **built in the Card Builder** straight from its design, using `card_builder.draw_design` on the sheet:
- text is real text;
- SVG artwork stays vector, each file stored once per PDF as a form;
- uploaded art goes in at 300 dpi, cropped to the part that shows on the card;
- everything is clipped to the card's cell.

Cards whose front was uploaded by hand are placed as their image, as before. The sheet's cache key includes each card's design fingerprint, the renderer version and the artwork files.
