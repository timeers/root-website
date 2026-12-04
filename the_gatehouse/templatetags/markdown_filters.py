from django import template

from the_gatehouse.services.markdown_utils import render_description_markdown, render_inline_markdown

register = template.Library()


@register.filter(name='render_markdown')
def render_markdown(value):
    return render_description_markdown(value)


@register.filter(name='render_inline_markdown')
def render_inline_markdown_filter(value):
    return render_inline_markdown(value)
