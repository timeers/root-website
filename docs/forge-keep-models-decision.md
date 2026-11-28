# Forge and Keep piece/card models: why they stay separate
Saving this here to remember why we didn't go with this plan.

**Decided:** 2026-11-25. **Outcome:** not refactored. Both sets of models stay as they are.

## The question
The Keep and the Forge each have near-identical models:

| Keep (`the_keep/models.py`) | Forge (`the_forge/models.py`) |
|---|---|
| `Piece` (FK `parent` → Post) | `Piece` (FK `faction` → ForgedFaction) |
| `DeckGroup` | `ForgedDeckGroup` |
| `CardDeck` | `ForgedCardDeck` |
| `Card` | `ForgedCard` |

Should the Forge use the Keep's models, with a management command that moves the Forge data over and retires the Forge models?

## Option 1: merge into the Keep's tables (rejected)
The two sets aren't really duplicates. Forge rows are **private drafts**, and Keep rows are the **published copy**. Publishing deliberately copies a draft onto the published rows. The Forge pieces are matched to the Keep pieces by name, every change is fingerprinted, and you pick which rows to apply in a diff (`the_forge/forms_publish.py`: `build_piece_plan`, `build_deck_plan`, `apply_deck_entry`, `copy_figures`, `forge_deck_fingerprint`).

Merging the tables would:
- **Not remove the copying.** One table would still hold two rows per piece, a draft and a published one, and the sync code would stay as it is.
- **Put drafts in public queries.** About 90 queries in the Keep and the Warroom, plus the API and the Discord bot, read these models. Each would need a filter so Forge drafts never appear on public pages, and a missed filter would leak unpublished work.
- **Not fit the decks.** Keep decks are per language, with a required `post` and file paths keyed by the Post's slug (`the_keep/services/upload_paths.py`). Forge decks have one-to-one pieces and no language.
- **Need a risky one-off migration** of production rows and their image files.

## Option 2: shared abstract base classes (planned, then dropped)
The idea: keep both sets of tables, and move the shared fields and logic into abstract bases (`BasePiece`, `BaseDeckGroup`, `BaseCardDeck`, `BaseCard`) that both apps inherit. As asked for, it also moved each app's own fields onto the bases (`description`, `suited` and `figure_source_fingerprint` from the Keep; `use_image_on_back` from the Forge), and made `name` optional on both, with the Keep enforcing it.

### What it would have gained
Duplicated code per side, roughly:

| | Lines |
|---|---|
| `Piece` fields | ~7 |
| `Piece.save` version-bump/cleanup loop | ~12 |
| DeckGroup methods (`ordered_cards`, `get_or_create_deck_for_card_index`, `card_count`, `has_actual_cards`) | ~17 |
| CardDeck (`cards_in_deck`, `card_count`) | ~9 |
| Card (ordering `save`, `deck`, `card_index_in_deck`, `tag_string`) | ~24 |
| **Total** | **~70 per side** |

Against that, the new base module would be about 100–120 lines, so the net saving was only **about 20–40 lines**.

### What it would have cost (an outside review found these)
- **The two version-bump rules really differ.**
  - The Keep bumps on any new file, including the first upload, unless the caller already bumped, and doesn't bump when an image is cleared.
  - The Forge bumps only when an existing file is replaced or cleared, ignores explicit bumps, and deletes the files when a piece's type changes.
  - Sharing the loop needs three flags plus a `delete_existing` parameter. That's harder to read than the two plain loops, and the Forge clone service (`the_forge/services/clone.py`) depends on the Forge's exact rules.
- **Spurious publish diffs.** The Faction Back fingerprint serialises every Forge piece with `model_to_dict` (`the_forge/pdf_cache.py`, around line 261). New columns on the Forge `Piece` would change every back's fingerprint, so its preview would regenerate and `preview_version` would bump. Every published faction would then show a "Faction Back changed" row to sync for no reason. That's avoidable only by adding the columns to `_FINGERPRINT_EXCLUDE_FIELDS`.
- **A nullable Keep name.**
  - With `null=True`, a blank name saves as `None`, so there would be two empty states (`None` and `''`). `__str__` and the piece templates would print "None".
  - It needs a `clean()` on each model plus form `__init__` overrides to keep the Keep's names required.
  - Code that creates a Keep piece without a name would no longer fail at the database.
- **Admin changes.** The Keep's `PieceInline` and `CardInline` list no fields, so new columns such as `use_image_on_back` would appear there as editable fields, and the field order would change.
- **Five unused columns and two `AlterField`s** in the production database.
- **Little to gain from sharing:** these models rarely change (Keep `Piece` 20 commits, Forge `Piece` 10, Keep decks and cards 7, Forge 5). The draft and published sides are also likely to keep diverging anyway.

## Decision
Leave both sets of models as they are. The duplication is small and stable, and each refactor would cost more than it saves.

## If it comes up again
- **A no-migration reduced form is possible.** Share only what's truly identical:
  - `BaseCardDeck`: fields and methods;
  - `BaseCard`: `text`, `tags`, `order`, the guarded `save` (reading the stored row through `type(self).objects`), `deck` and `card_index_in_deck`;
  - `BaseDeckGroup`: `allow_reorganization`, `slug` and its four methods;
  - the identical `Piece` fields and `TypeChoices`.

  Leave each `Piece.save()`, each `name`, and each app's own fields where they are.
- **Adding fields to the Forge `Piece`:** add them to `_FINGERPRINT_EXCLUDE_FIELDS` in `the_forge/pdf_cache.py` unless they affect how the Faction Back looks.
- **`tag_string`:** neither `Card` nor `ForgedCard` has any callers. The TTS export builds card descriptions with `card_suits()` (`the_keep/services/tts.py`). The Forge's docstring, which says its version feeds the TTS Description, is out of date. Both could be deleted as a tidy-up.
