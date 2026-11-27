# Card Builder

A step-by-step editor for laying out a card's front: a title, a background (a colour or an image) and art. Saving renders a poker-size card image, the same way the Forge's setup cards are made. It works on the Keep's `Card` and the Forge's `ForgedCard`.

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
| Step progress bar (shared with the Map Builder) | `the_keep/static/the_keep/step_progress.js` |

## Steps

1. **Format** always comes first. Each format in `FORMATS` lists the steps that follow it (`steps`, e.g. Custom: `background`, `content`, `review`). Only formats that need a background get the Background step.
2. Until Next locks a format in, the track shows only Format, with the rest of it left empty. Locking a format saves the card. A different format from before starts from its own preset layout, keeping the title text.
3. A new card has no format (`design.format` is null), so the builder opens on Format. A card that has a format reopens on the step after it.
4. `locked_format` (from a post page, say) leaves the Format step out.

## Storage

- `Card.design` / `ForgedCard.design` (JSON) is the layout. It is null for a card whose front was uploaded.
- `design_fingerprint` is the md5 of what `front_image` was last rendered from. A save with the same fingerprint doesn't redraw the front. Uploading a front by hand through the deck page clears it.
- `CardDesignImage` / `ForgedCardDesignImage` hold a card's source images.
  - The builder has one image slot each for the background and the art (either can be left empty). `MAX_DESIGN_IMAGES` (5) is only a ceiling on stored images, leaving room for later formats with more slots.
  - Each image is stored upright (EXIF applied), at most 1600 px on its long side, as WebP.
  - The design refers to an image by its `key`. `sha` (md5 of the stored file), `width` and `height` are stored alongside it.
  - Slots change on the server straight away, without waiting for Save:
    - an upload (`build/image/`, with `slot`) puts the image in the card's saved design and deletes the image it replaces;
    - Remove (`build/image/remove/`) empties the slot and deletes its image.

    Either way the front is redrawn. So a card only stores the images its design shows, and a reload shows what's in each slot. A save also deletes any image its design no longer uses.

The fingerprint hashes image keys and `sha`, not file paths. A publish or clone copies images to new paths, and the copied card still counts as rendered.

## Design JSON (v1)

```json
{"v": 1, "format": "custom",
 "background": {"color": "#e8dcc0", "image": null},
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
- **Background image** is scaled to cover the whole card, so it overhangs on one axis only: a wider image left/right, a taller one up/down. On the Format & Background step, dragging the card slides it along that axis only. `background.offset` places it along that axis: 0 lines up its left/top edge with the card's, 1 its right/bottom edge, and 0.5 (the default, and the value after each new upload) centres it.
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
2. Set `ready: True` on its entry in `FORMATS`.
3. If it needs a new element type (rules text, suit icons, …):
   - add cleaning for it in `_clean_element`
   - draw it in `render_design_pdf` and in `drawCard` (JS)
   - add its controls to the panel
4. For a change that alters existing designs, bump `DESIGN_VERSION` and upgrade old designs in `migrate_design`.
5. To redraw every built card, bump `CARD_BUILDER_RENDER_VERSION`.
6. `config.locked_format` (`builder_config(..., locked_format=...)`) fixes the format and skips the step, e.g. when the builder is opened from a Vagabond post.

## Deck format

A suited card for a shared deck, laid out from data rather than placed by hand. The code is `the_keep/services/card_deck.py` (server) and `the_keep/static/the_keep/card_deck.js` (preview).

**Steps:**
- Craftable and Ambush!: Format → Card → Art → Text → Review.
- Dominance: Format → Card → Text → Review.

`FORMATS['deck']['steps_by_kind']` sets these, and changing the kind on the Card step rebuilds the track.

**Data:** `design['deck']`, which `card_deck.clean_deck` cleans:
- `suit`: fox, rabbit, mouse, bird or frog.
- `kind`: craftable, ambush or dominance.
- `bar_color`: the top bar. It follows the suit's colour (`SUIT_HEX`) unless changed by hand.
- `title`: craftable cards only.
- `craft`:
  - `type`: item, persistent or instant.
  - `cost`: up to 5 of mouse, fox, rabbit, frog and wild, in order.
  - `rewards`: up to 2, each an item, VP 1–9, draw a card, or a custom image in slot `reward-1` or `reward-2`.
  - `instruction`: defaults to "Then discard.".
- `text`: the description, or a Dominance card's win condition. It's the Forge rich-text editor's HTML, cleaned down to `<strong>`, `<em>` and `<br>`.

**On save,** the card's name and tags follow the design:
- craftable: name = the title, tags `[Suit]`;
- Ambush!: "Rabbit Ambush", tags `[Suit]`;
- Dominance: "Mouse Dominance", tags `[Suit, "Dominance"]`.

**Layout:** `card_deck.display_list` turns the design into positioned pieces: rects, images, single lines of text, and wrapped paragraphs.
- `CardDeck.displayList` builds the same list in the browser from the same `LAYOUT` numbers (sent in `config.deck`).
- The server draws the list with ReportLab, and the preview draws it as SVG, reusing nodes by key.
- Change the layout in both places. The browser check compares the two lists piece by piece.

**Wrapped text** (`card_text.py` / `card_text.js`):
- greedy wrap in Baskerville (regular, bold, italic, bold-italic);
- centred lines;
- shrinks in 0.25 pt steps to fit its box;
- each run measured once at 1 pt and scaled, so the two sides break lines identically.

**Artwork:** files go in `the_keep/static/card_builder/deck/`, named as below, each as `.svg` or `.png` (a PNG is taken as 300 dpi).
- **Drawn at native size.** Every piece is drawn at its own size and never stretched. The SVGs are drawn at card scale in mm (the card is 63.5 × 88 mm), so `LAYOUT` only says where each piece goes.
- **Fallbacks.** A missing piece falls back to an existing site image, or a drawn shape at `LAYOUT`'s fallback size.
- **Fingerprinting.** The artwork files are part of a Deck card's fingerprint. After adding or editing artwork:
  1. restart the server (`card_deck.asset` caches lookups);
  2. run `python manage.py render_card_fronts` to redraw built cards' saved fronts;
  3. on deploy, run `collectstatic` as usual.
- **SVG checks.** SVGs must avoid filters, masks, embedded bitmaps and live text (svglib, the server's renderer, can't draw them reliably). The crafting boards were checked against Chrome and match.

| File | What | Fallback |
|---|---|---|
| `suit/{fox,rabbit,mouse,bird,frog}` | the suit circle, top left | `images/tags/*_Tag.png` |
| `cost/{mouse,fox,rabbit,frog,wild}` | crafting-cost icons | `pdf/inline/*_craft.png`, Frog tag, a "?" tile |
| `plank/top/{1,2,3,4}` | the top-right cost board for that many costs | a drawn wooden rect |
| `plank/side/{fox,mouse,rabbit,bird}` | the bottom-left cost board, by suit (frog uses rabbit's: `SIDE_BOARD_SUIT`) | a drawn wooden rect |
| `box/parchment`, `box/stone`, `box/ambush` | text boxes (fixed size; text shrinks to fit, and is trimmed with a warning in the editor if it still doesn't) | ambush: the parchment; else drawn rects |
| `bar_texture` | optional texture over the top bar's colour | none |
| `reward/item/{sword,boot,crossbow,hammer,tea,coin,torch,bag}` | item rewards | `pdf/inline/item_*.png` |
| `reward/vp` | a laurel; "+N" is written over it | `pdf/inline/{N}VP.png` |
| `reward/card` | draw a card | `pdf/inline/+card.png` |
| `dominance/{suit}` | the whole Dominance card (over the bar colour) | cream card with a stone box |

**Tuning the cost icons.** Edit these constants at the top of `card_deck.py`; the preview reads them too.
- `SIDE_COST_STAGGER`: where the icons sit on the bottom-left board for each count, 1–4. Each entry is a list of (x, y) centres as fractions of the board.
- `SIDE_COST_ICON`: the one icon size, as a fraction of the board's width.
- `TOP_COST_PAD` and `TOP_COST_ICON`: the top board's inset and icon size.

## Printed card sheets

The Forge's card sheet PDF (`ForgedCardsLayoutEngine`) draws each card **built in the Card Builder** straight from its design, using `card_builder.draw_design` on the sheet:
- text is real text;
- SVG artwork stays vector, each file stored once per PDF as a form;
- uploaded art goes in at 300 dpi, cropped to the part that shows on the card;
- everything is clipped to the card's cell.

Cards whose front was uploaded by hand are placed as their image, as before. The sheet's cache key includes each card's design fingerprint, the renderer version and the artwork files.
