"""Portable email HTML, with local images kept separate from per-row markup."""
from __future__ import annotations

import base64
import binascii
import hashlib
import re
from dataclasses import dataclass
from html import escape
from html.parser import HTMLParser
from urllib.parse import urlsplit


TAGS = frozenset('a b blockquote br caption center code col colgroup dd del div dl dt em font h1 h2 h3 h4 h5 h6 hr i img ins li mark ol p pre s small span strike strong sub sup table tbody td th thead tfoot tr tt u ul'.split())
VOID = frozenset(('br', 'col', 'hr', 'img'))
DISCARD = frozenset('audio button form head iframe math noscript object script select style svg template textarea title video'.split())
BLOCKS = frozenset('blockquote caption center dd div dl dt h1 h2 h3 h4 h5 h6 hr li ol p pre table td th tr ul'.split())
ATTRS = frozenset('align alt bgcolor border cellpadding cellspacing color colspan dir face height lang role rowspan scope size span start title valign width'.split())
CSS_PROPERTY = re.compile(r'(?:background|border|color|direction|display|float|height|letter-spacing|line-height|list-style|margin|max-height|max-width|min-height|min-width|overflow-wrap|padding|table-layout|text|vertical-align|white-space|width|word-break|word-spacing)(?:-[a-z]+)*\Z')
CSS_URL = re.compile(r'''url\(\s*(?:"([^"]*)"|'([^']*)'|([^\s)'"(]+))\s*\)''', re.I)
CSS_TOKEN = re.compile(r'''"[^"]*"|'[^']*'|[();]''')
DATA_IMAGE = re.compile(r'data:(image/(?:png|jpeg|gif|webp|bmp));base64,([A-Za-z0-9+/=\s]+)\Z', re.I)
IMAGE_SIGNATURES = {'image/png': (b'\x89PNG\r\n\x1a\n',), 'image/jpeg': (b'\xff\xd8\xff',),
                    'image/gif': (b'GIF87a', b'GIF89a'), 'image/webp': (b'RIFF',), 'image/bmp': (b'BM',)}
IMAGE_REF = 'mailmerge-inline:'


class RichContentError(ValueError):
    pass


def safe_url(value, image=False):
    if not value or any(ch.isspace() or ord(ch) < 32 for ch in value) or '\\' in value:
        return False
    try:
        parts = urlsplit(value)
        if parts.scheme in ('https', 'http'):
            return bool(parts.hostname) and parts.username is None and parts.password is None
        return not image and parts.scheme in ('mailto', 'tel') and bool(parts.path)
    except ValueError:
        return False


def css_declarations(style):
    start, depth = 0, 0
    for match in CSS_TOKEN.finditer(style):
        token = match[0]
        if token == '(':
            depth += 1
        elif token == ')':
            depth -= 1
        elif token == ';' and depth == 0:
            yield style[start:match.start()]
            start = match.end()
    yield style[start:]


def safe_style(style):
    result = []
    for declaration in css_declarations(style):
        name, sep, value = declaration.partition(':')
        name, value = name.strip().lower(), value.strip()
        if not sep or not value or not CSS_PROPERTY.fullmatch(name):
            continue
        if re.search(r'[\\{}<>\x00-\x08\x0e-\x1f]|/\*|\b(?:expression|image-set|var)\s*\(', value, re.I):
            continue
        matches = list(CSS_URL.finditer(value))
        if re.search(r'\burl\s*\(', CSS_URL.sub('', value), re.I):
            continue
        if matches and (name not in ('background', 'background-image') or any(
                not safe_url(next(part for part in match.groups() if part is not None), image=True) for match in matches)):
            continue
        result.append(f'{name}: {value}')
    return '; '.join(result)


@dataclass(frozen=True)
class InlineImage:
    key: str
    mime: str
    data: str

    @property
    def url(self):
        return f'data:{self.mime};base64,{self.data}'


class EmailHTML(HTMLParser):
    def __init__(self, *, template=False, render=None, images=None):
        super().__init__(convert_charrefs=True)
        self.template = template
        self.render = render
        self.images = {} if images is None else images
        self.html = []
        self.text = []
        self.stack = []
        self.discard = []
        self.has_content = False

    def handle_starttag(self, tag, attrs):
        if self.discard or tag in DISCARD:
            if tag not in VOID and tag not in ('input', 'link', 'meta', 'source', 'embed'):
                self.discard.append(tag)
            return
        if tag == 'body':
            if not attrs:
                return
            self.handle_starttag('div', attrs)
            return
        if tag not in TAGS:
            return
        clean = {}
        for name, raw in attrs:
            if raw is None or name in clean:
                continue
            if name == 'style':
                clean[name] = safe_style(raw)
            elif name in ATTRS or (tag, name) in (('a', 'href'), ('img', 'src'), ('table', 'background'), ('td', 'background'), ('th', 'background')):
                value = self.render(raw) if self.render and name in ('alt', 'title', 'href', 'src', 'background') else raw
                if name == 'src':
                    value = self.image_source(value)
                elif name in ('href', 'background') and not safe_url(value, image=name == 'background'):
                    if self.template and '{{' in value and '}}' in value:
                        pass
                    elif name == 'href' or self.render:
                        raise RichContentError('Use an HTTP, HTTPS, mailto, or tel address for links and an HTTP or HTTPS address for backgrounds.')
                    else:
                        continue
                clean[name] = value
        if tag == 'img':
            if not clean.get('src'):
                raise RichContentError('An image has no usable source. Insert the image file or use its public HTTP or HTTPS URL.')
            self.has_content = True
            if clean.get('alt'):
                self.text.append(clean['alt'])
        elif tag in BLOCKS or tag == 'br':
            self.text.append('\n')
        self.html.append('<' + tag + ''.join(f' {name}="{escape(value, quote=True)}"' for name, value in clean.items() if value) + '>')
        if tag not in VOID:
            self.stack.append(tag)

    def image_source(self, value):
        if safe_url(value, image=True) or (self.template and '{{' in value and '}}' in value):
            return value
        if value.startswith(IMAGE_REF) and value[len(IMAGE_REF):] in self.images:
            return value
        match = DATA_IMAGE.fullmatch(value)
        if match:
            mime = match[1].lower()
            try:
                blob = base64.b64decode(re.sub(r'\s', '', match[2]), validate=True)
                if blob.startswith(IMAGE_SIGNATURES[mime]) and (mime != 'image/webp' or blob[8:12] == b'WEBP'):
                    key = hashlib.sha256(blob).hexdigest()
                    self.images.setdefault(key, InlineImage(key, mime, base64.b64encode(blob).decode('ascii')))
                    return IMAGE_REF + key
            except (ValueError, binascii.Error):
                pass
        raise RichContentError('Use a PNG, JPEG, GIF, WebP or BMP file, or an image with a public HTTP or HTTPS URL.')

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if self.discard:
            if tag in self.discard:
                del self.discard[len(self.discard) - 1 - self.discard[::-1].index(tag):]
            return
        if tag == 'body':
            return
        if tag in self.stack:
            while self.stack:
                closed = self.stack.pop()
                self.html.append(f'</{closed}>')
                if closed in BLOCKS:
                    self.text.append('\n')
                if closed == tag:
                    break

    def handle_data(self, data):
        if self.discard:
            return
        if self.render:
            rendered = self.render(data)
            if rendered != data and '\n' in rendered:
                self.has_content |= bool(rendered.strip())
                self.text.append(rendered)
                self.html.append('<br>'.join(escape(line, quote=False) for line in rendered.split('\n')))
                return
            data = rendered
        self.has_content |= bool(data.strip())
        self.text.append(data)
        self.html.append(escape(data, quote=False))

    def finish(self, source):
        self.feed(source)
        self.close()
        self.discard.clear()
        while self.stack:
            self.handle_endtag(self.stack[-1])
        return ''.join(self.html)


def with_image_data(html, images):
    return re.sub(r'(?<=src=")mailmerge-inline:([a-f0-9]{64})(?=")', lambda match: images[match[1]].url, html)


def plain_html(text):
    return '<br>'.join(escape(line) for line in text.split('\n'))


def plain_summary(pieces):
    return re.sub(r'\n[\s\n]*\n', '\n\n', ''.join(pieces)).strip()


class RichTemplate:
    def __init__(self, source):
        parser = EmailHTML(template=True)
        self.html = parser.finish(source)
        self.images = parser.images
        self.has_content = parser.has_content
        self.text = plain_summary(parser.text)

    def for_editing(self):
        return with_image_data(self.html, self.images)

    def render(self, render):
        parser = EmailHTML(render=render, images=self.images.copy())
        html = parser.finish(self.html)
        text = plain_summary(parser.text)
        images = tuple(parser.images[key] for key in dict.fromkeys(re.findall(r'(?<=src=")mailmerge-inline:([a-f0-9]{64})(?=")', html)))
        return html, text, images
