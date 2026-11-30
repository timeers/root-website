from django.urls import path

from the_gatehouse.views import tester_onboard_required

from . import card_views, map_views, views

urlpatterns = [
    # Forge Home (public landing page)
    path('forge/', views.forge_home, name='forge-home'),
    path('forge/guide/', views.forge_element_guide, name='forge-element-guide'),
    path('forge/how-to/', views.forge_how_to, name='forge-how-to'),

    # ForgedFaction
    path('forge/factions/', views.forgedfaction_admin_list, name='forge-faction-admin-list'),
    path('forge/faction/', views.forgedfaction_list, name='forge-faction-list'),
    path('forge/new/', views.forge_new, name='forge-new'),
    path('forge/faction/new/', views.forgedfaction_create, name='forge-faction-create'),
    path('forge/clockwork/new/', views.forgedfaction_create, {'component': 'Clockwork'}, name='forge-clockwork-create'),
    path('forge/faction/name-check/', views.forgedfaction_name_check, name='forge-faction-name-check'),
    path('forge/faction/<int:pk>/', views.forgedfaction_detail, name='forge-faction-detail'),
    path('forge/faction/<int:pk>/edit/', views.forgedfaction_edit, name='forge-faction-edit'),
    path('forge/faction/<int:pk>/markers/', views.forgedfaction_markers_edit, name='forge-faction-markers-edit'),
    path('forge/faction/<int:pk>/markers/delete/', views.forgedfaction_markers_delete, name='forge-faction-markers-delete'),
    path('forge/faction/<int:pk>/markers/vp.png', views.forgedfaction_vp_marker_png, name='forge-faction-vp-marker-png'),
    path('forge/faction/<int:pk>/markers/relationship.png', views.forgedfaction_relationship_marker_png, name='forge-faction-relationship-marker-png'),
    path('forge/faction/<int:pk>/delete/', views.forgedfaction_delete, name='forge-faction-delete'),
    path('forge/faction/<int:pk>/duplicate/', views.forgedfaction_duplicate, name='forge-faction-duplicate'),
    path('forge/faction/duplicate/status/<str:task_id>/', views.forgedfaction_duplicate_status, name='forge-faction-duplicate-status'),
    path('forge/faction/<int:pk>/submit/', views.forgedfaction_submit, name='forge-faction-submit'),
    path('forge/faction/<int:pk>/link/', views.forgedfaction_link, name='forge-faction-link'),
    path('forge/faction/<int:pk>/unlink/', views.forgedfaction_unlink, name='forge-faction-unlink'),
    path('forge/faction/<int:pk>/sync/', views.forgedfaction_sync, name='forge-faction-sync'),
    path('forge/faction/<int:pk>/pdf/', views.forgedfaction_pdf, name='forge-faction-pdf'),
    path('forge/faction/<int:pk>/components/pdf/', views.forgedfaction_components_pdf, name='forge-faction-components-pdf'),
    path('forge/faction/<int:pk>/cards/pdf/', views.forgedfaction_cards_pdf, name='forge-faction-cards-pdf'),
    path('forge/faction/<int:pk>/cardboard/', views.forgedfaction_cardboard_edit, name='forge-faction-cardboard-edit'),
    path('forge/faction/<int:pk>/tts/', views.forgedfaction_tts, name='forge-faction-tts'),
    path('forge/faction/<int:pk>/tts/submit/', views.forgedfaction_tts_submit, name='forge-faction-tts-submit'),
    path('forge/faction/<int:pk>/tts/withdraw/', views.forgedfaction_tts_withdraw, name='forge-faction-tts-withdraw'),
    path('forge/tts-library/pending/', views.tts_library_pending, name='forge-tts-library-pending'),
    path('forge/tts-library/<int:pk>/approve/', views.tts_library_approve, name='forge-tts-library-approve'),
    path('forge/tts-library/<int:pk>/reject/', views.tts_library_reject, name='forge-tts-library-reject'),
    path('forge/tts-library/<int:pk>/json/', views.tts_library_json, name='forge-tts-library-json'),

    # Maps built from scratch in the map builder (no link from the Forge yet)
    path('forge/map/', map_views.map_list, name='forge-map-list'),
    path('forge/map/new/', map_views.map_create, name='forge-map-create'),
    path('forge/map/<int:pk>/', map_views.map_detail, name='forge-map-detail'),
    path('forge/map/<int:pk>/build/', map_views.map_builder, name='forge-map-builder'),
    path('forge/map/<int:pk>/art/', map_views.map_art, name='forge-map-art'),
    path('forge/map/<int:pk>/pdf/', map_views.map_pdf, name='forge-map-pdf'),
    path('forge/map/<int:pk>/webp/', map_views.map_webp, name='forge-map-webp'),
    path('forge/map/<int:pk>/tts/', map_views.map_tts, name='forge-map-tts'),
    path('forge/map/<int:pk>/setup-card/', map_views.map_setup_card, name='forge-map-setup-card'),
    path('forge/map/<int:pk>/setup-card/render/', map_views.map_setup_card_render, name='forge-map-setup-card-render'),
    # Publishing a map to the Root Database: the same views as factions use
    # (gated for testers here, not in the views, so factions stay open).
    path('forge/map/<int:pk>/submit/', tester_onboard_required(views.forgedfaction_submit), name='forge-map-submit'),
    path('forge/map/<int:pk>/link/', tester_onboard_required(views.forgedfaction_link), name='forge-map-link'),
    path('forge/map/<int:pk>/unlink/', tester_onboard_required(views.forgedfaction_unlink), name='forge-map-unlink'),
    path('forge/map/<int:pk>/sync/', tester_onboard_required(views.forgedfaction_sync), name='forge-map-sync'),

    # FactionSheet Front
    path('forge/faction/<int:faction_pk>/front/new/', views.factionsheet_create, name='forge-sheet-create'),
    path('forge/faction/front/<int:pk>/', views.factionsheet_edit, name='forge-sheet-edit'),
    path('forge/faction/front/<int:pk>/pdf/', views.factionsheet_pdf, name='forge-sheet-pdf'),
    path('forge/faction/front/<int:pk>/pdf/layered/', views.factionsheet_pdf_layered, name='forge-sheet-pdf-layered'),
    path('forge/faction/front/<int:pk>/webp/', views.factionsheet_webp, name='forge-sheet-webp'),
    path('forge/faction/front/<int:pk>/preview/', views.factionsheet_preview, name='forge-sheet-preview'),
    path('forge/faction/front/<int:pk>/preview/save/', views.factionsheet_preview_save, name='forge-sheet-preview-save'),
    path('forge/faction/front/<int:pk>/delete/', views.factionsheet_delete, name='forge-sheet-delete'),
    path('hx/forge/sheet/<int:pk>/flavor/edit/', views.sheet_flavor_edit, name='forge-sheet-flavor-edit'),
    path('hx/forge/sheet/<int:pk>/header/edit/', views.sheet_header_edit, name='forge-sheet-header-edit'),
    path('hx/forge/sheet/<int:pk>/crafted/toggle/', views.sheet_crafted_toggle, name='forge-sheet-crafted-toggle'),
    path('hx/forge/sheet/<int:pk>/layout/toggle/', views.sheet_layout_toggle, name='forge-sheet-layout-toggle'),
    path('hx/forge/sheet/<int:pk>/decree/toggle/', views.sheet_decree_toggle, name='forge-sheet-decree-toggle'),

    # FactionBack
    path('forge/faction/<int:faction_pk>/back/new/', views.factionback_create, name='forge-back-create'),
    path('forge/faction/back/<int:pk>/', views.factionback_edit, name='forge-back-edit'),
    path('forge/faction/back/<int:pk>/pdf/', views.factionback_pdf, name='forge-back-pdf'),
    path('forge/faction/back/<int:pk>/pdf/layered/', views.factionback_pdf_layered, name='forge-back-pdf-layered'),
    path('forge/faction/back/<int:pk>/webp/', views.factionback_webp, name='forge-back-webp'),
    path('forge/faction/back/<int:pk>/delete/', views.factionback_delete, name='forge-back-delete'),

    # SetupCard (child of ForgedFaction)
    path('forge/faction/<int:faction_pk>/adset/new/', views.setup_card_create, name='forge-setup-card-create'),
    path('forge/faction/adset/<int:pk>/', views.setup_card_edit, name='forge-setup-card-edit'),
    path('forge/faction/adset/<int:pk>/pdf/', views.setup_card_pdf, name='forge-setup-card-pdf'),
    path('forge/faction/adset/<int:pk>/pdf/layered/', views.setup_card_pdf_layered, name='forge-setup-card-pdf-layered'),
    path('forge/faction/adset/<int:pk>/webp/', views.setup_card_webp, name='forge-setup-card-webp'),
    path('forge/faction/adset/<int:pk>/delete/', views.setup_card_delete, name='forge-setup-card-delete'),

    # FactionAbility (child of FactionSheet)
    path('hx/forge/sheet/<int:sheet_pk>/ability/add/', views.ability_add, name='forge-ability-add'),
    path('hx/forge/ability/<int:pk>/edit/', views.ability_edit, name='forge-ability-edit'),
    path('hx/forge/ability/<int:pk>/delete/', views.ability_delete, name='forge-ability-delete'),
    path('hx/forge/sheet/<int:sheet_pk>/ability/reorder/', views.ability_reorder, name='forge-ability-reorder'),

    # ContentBox (child of FactionSheet)
    path('hx/forge/sheet/<int:sheet_pk>/content-box/add/', views.contentbox_add, name='forge-contentbox-add'),
    path('hx/forge/sheet/<int:sheet_pk>/content-box/reorder/', views.contentbox_reorder, name='forge-contentbox-reorder'),
    path('hx/forge/content-box/<int:pk>/edit/', views.contentbox_edit, name='forge-contentbox-edit'),
    path('hx/forge/content-box/<int:pk>/delete/', views.contentbox_delete, name='forge-contentbox-delete'),
    path('hx/forge/content-box/<int:content_box_pk>/steps/reorder/', views.phasestep_reorder_in_box, name='forge-contentbox-step-reorder'),

    # PhaseStep (child of FactionSheet)
    path('hx/forge/sheet/<int:sheet_pk>/phase-step/add/', views.phasestep_add, name='forge-phasestep-add'),
    path('hx/forge/phase-step/<int:pk>/edit/', views.phasestep_edit, name='forge-phasestep-edit'),
    path('hx/forge/phase-step/<int:pk>/delete/', views.phasestep_delete, name='forge-phasestep-delete'),
    path('hx/forge/sheet/<int:sheet_pk>/phase-step/<str:phase>/reorder/', views.phasestep_reorder, name='forge-phasestep-reorder'),

    # StepAction (child of PhaseStep)
    path('hx/forge/phase-step/<int:step_pk>/action/add/', views.stepaction_add, name='forge-stepaction-add'),
    path('hx/forge/action/<int:pk>/edit/', views.stepaction_edit, name='forge-stepaction-edit'),
    path('hx/forge/action/<int:pk>/delete/', views.stepaction_delete, name='forge-stepaction-delete'),
    path('hx/forge/phase-step/<int:step_pk>/action/reorder/', views.stepaction_reorder, name='forge-stepaction-reorder'),
    path('hx/forge/phase-step/<int:step_pk>/action/form/', views.stepaction_form, name='forge-stepaction-form'),
    path('hx/forge/phase-step/<int:step_pk>/action-type/set/', views.phasestep_action_type_set, name='forge-phasestep-action-type-set'),
    path('hx/forge/phase-step/<int:step_pk>/cost-image/set/', views.phasestep_cost_image_set, name='forge-phasestep-cost-image-set'),

    # BorderedBox (child of PhaseStep)
    path('hx/forge/phase-step/<int:step_pk>/box/add/', views.borderedbox_add, name='forge-box-add'),
    path('hx/forge/box/<int:pk>/edit/', views.borderedbox_edit, name='forge-box-edit'),
    path('hx/forge/box/<int:pk>/delete/', views.borderedbox_delete, name='forge-box-delete'),

    # Mixed boxes+tracks reorder
    path('hx/forge/phase-step/<int:step_pk>/children/reorder/', views.step_children_reorder, name='forge-step-children-reorder'),

    # CardboardTrack (child of PhaseStep)
    path('hx/forge/phase-step/<int:step_pk>/track/add/', views.track_add, name='forge-track-add'),
    path('hx/forge/track/<int:pk>/edit/', views.track_edit, name='forge-track-edit'),
    path('hx/forge/track/<int:pk>/delete/', views.track_delete, name='forge-track-delete'),

    # CardboardSlot (child of CardboardTrack)
    path('hx/forge/track/<int:track_pk>/slot/<int:row>/<int:col>/upsert/', views.slot_upsert, name='forge-slot-upsert'),
    path('hx/forge/slot/<int:pk>/delete/', views.slot_delete, name='forge-slot-delete'),

    # Legend (child of PhaseStep)
    path('hx/forge/phase-step/<int:step_pk>/legend/add/', views.legend_add, name='forge-legend-add'),
    path('hx/forge/legend/<int:pk>/edit/', views.legend_edit, name='forge-legend-edit'),
    path('hx/forge/legend/<int:pk>/delete/', views.legend_delete, name='forge-legend-delete'),
    path('hx/forge/legend/<int:legend_pk>/row/add/', views.legend_row_add, name='forge-legend-row-add'),
    path('hx/forge/legend-row/<int:pk>/edit/', views.legend_row_edit, name='forge-legend-row-edit'),
    path('hx/forge/legend-row/<int:pk>/delete/', views.legend_row_delete, name='forge-legend-row-delete'),

    # Scale (child of PhaseStep)
    path('hx/forge/phase-step/<int:step_pk>/scale/add/', views.scale_add, name='forge-scale-add'),
    path('hx/forge/scale/<int:pk>/edit/', views.scale_edit, name='forge-scale-edit'),
    path('hx/forge/scale/<int:pk>/delete/', views.scale_delete, name='forge-scale-delete'),
    path('hx/forge/scale/<int:pk>/save/', views.scale_save, name='forge-scale-save'),

    # DecreeSection + CardSlot (children of FactionSheet / DecreeSection)
    path('hx/forge/decree/<int:pk>/edit/', views.decree_edit, name='forge-decree-edit'),
    path('hx/forge/decree/<int:decree_pk>/card-slot/add/', views.cardslot_add, name='forge-cardslot-add'),
    path('hx/forge/decree/<int:decree_pk>/card-slot/reorder/', views.cardslot_reorder, name='forge-cardslot-reorder'),
    path('hx/forge/card-slot/<int:pk>/edit/', views.cardslot_edit, name='forge-cardslot-edit'),
    path('hx/forge/card-slot/<int:pk>/delete/', views.cardslot_delete, name='forge-cardslot-delete'),

    # CardPile (child of FactionSheet)
    path('hx/forge/sheet/<int:sheet_pk>/card-pile/add/', views.cardpile_add, name='forge-cardpile-add'),
    path('hx/forge/sheet/<int:sheet_pk>/card-pile/reorder/', views.cardpile_reorder, name='forge-cardpile-reorder'),
    path('hx/forge/card-pile/<int:pk>/edit/', views.cardpile_edit, name='forge-cardpile-edit'),
    path('hx/forge/card-pile/<int:pk>/delete/', views.cardpile_delete, name='forge-cardpile-delete'),

    # CharacterImage (child of FactionSheet)
    path('hx/forge/sheet/<int:sheet_pk>/character-image/add/', views.character_image_add, name='forge-character-image-add'),
    path('hx/forge/character-image/<int:pk>/edit/', views.character_image_edit, name='forge-character-image-edit'),
    path('hx/forge/character-image/<int:pk>/delete/', views.character_image_delete, name='forge-character-image-delete'),

    # CustomInlineImage (child of FactionSheet)
    path('hx/forge/sheet/<int:sheet_pk>/custom-inline-image/add/', views.custom_inline_image_add, name='forge-custom-inline-image-add'),
    path('hx/forge/custom-inline-image/<int:pk>/edit/', views.custom_inline_image_edit, name='forge-custom-inline-image-edit'),
    path('hx/forge/sheet/<int:sheet_pk>/inline-images.json', views.sheet_inline_images_json, name='forge-sheet-inline-images-json'),

    # ForgedDeckGroup (custom deck attached to a card-type Piece)
    path('forge/piece/<int:piece_pk>/deck/new/', views.forge_deckgroup_add, name='forge-deckgroup-add'),
    path('forge/faction/<int:faction_pk>/deck/new/', views.forge_deckgroup_create_for_faction, name='forge-deckgroup-create-for-faction'),
    path('forge/deck/<int:pk>/', views.forge_deckgroup_detail, name='forge-deckgroup-detail'),
    path('forge/deck/<int:pk>/edit/', views.forge_deckgroup_edit, name='forge-deckgroup-edit'),
    path('forge/deck/<int:pk>/delete/', views.forge_deckgroup_delete, name='forge-deckgroup-delete'),

    # ForgedCard (child of ForgedDeckGroup) — HTMX
    path('hx/forge/deck/<int:group_pk>/card/add/', views.forge_card_add, name='forge-card-add'),
    path('hx/forge/card/<int:pk>/edit/', views.forge_card_edit, name='forge-card-edit'),
    path('hx/forge/card/<int:pk>/delete/', views.forge_card_delete, name='forge-card-delete'),
    path('hx/forge/deck/<int:group_pk>/cards/reorder/', views.forge_card_reorder, name='forge-card-reorder'),

    # Card Builder (tester beta)
    path('forge/card/<int:pk>/build/', card_views.card_builder, name='forge-card-builder'),
    path('forge/card/<int:pk>/build/image/', card_views.card_builder_image, name='forge-card-builder-image'),
    path('forge/card/<int:pk>/build/image/remove/', card_views.card_builder_image_remove,
         name='forge-card-builder-image-remove'),
    path('forge/deck/<int:group_pk>/build-card/', card_views.card_builder_new, name='forge-card-builder-new'),
    path('forge/card/<int:pk>/build/start/', card_views.card_builder_start, name='forge-card-builder-start'),
]
