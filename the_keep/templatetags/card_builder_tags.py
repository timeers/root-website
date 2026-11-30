from django import template

from the_keep.services.card_builder import ready_formats

register = template.Library()


@register.inclusion_tag('the_keep/includes/card_format_picker.html', takes_context=True)
def card_chooser(context, action=None, back_url=None):
    """The "what kind of card?" chooser (Card Builder beta, testers only).

    With no `action` it's the deck pages' modal: card_format_picker.js opens it
    (CardChooser.open) with the Simple option and the URL to post to. With an
    `action` it's drawn in the page instead, without Simple, for a builder link
    to a card that has no format yet."""
    return {'formats': ready_formats(), 'action': action, 'back_url': back_url,
            'csrf_token': context.get('csrf_token')}
