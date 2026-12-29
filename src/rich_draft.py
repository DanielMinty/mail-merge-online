"""Place rich HTML into the mapped webmail composer and verify the result."""

import base64
import re
import secrets
import time
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit
from weakref import WeakKeyDictionary

from playwright.sync_api import TimeoutError as BrowserTimeout

from merge_core import MergeError
from rich_content import IMAGE_REF, VOID, safe_url


SCRIPT = (Path(__file__).resolve().parent / 'rich_draft.js').read_text(encoding='utf-8')
IMAGE_TAG = re.compile(r'<img\b[^>]*>')
INLINE_SOURCE = re.compile(r'\bsrc="' + IMAGE_REF + r'([a-f0-9]{64})"')
UPLOAD_WAIT = 25
IMAGE_LOAD_WAIT = 8
OUTLOOK_PICTURES = re.compile(r'^(Pictures(?: inline)?|Insert (?:pictures|images)(?: inline)?|Insert picture)$', re.I)
REVIEWABLE_FORMATTING_CHANGES = {'font, color, or text styling', 'table, list, background, or layout'}
FILE_SUFFIX = {'image/png': 'png', 'image/jpeg': 'jpg', 'image/gif': 'gif',
               'image/webp': 'webp', 'image/bmp': 'bmp'}
PREPARED = WeakKeyDictionary()


class ExpectedDraft(HTMLParser):
    """Keep the app's sanitized HTML independent of webmail's HTML parsing hooks."""

    def __init__(self, html):
        super().__init__()
        self.nodes = []
        self.stack = [self.nodes]
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        children = []
        self.stack[-1].append((tag, attrs, children))
        if tag not in VOID:
            self.stack.append(children)

    def handle_endtag(self, tag):
        self.stack.pop()

    def handle_data(self, data):
        self.stack[-1].append(data)


def evaluate(body, action, **kwargs):
    return body.evaluate(SCRIPT, {'action': action, **kwargs})


def provider_image(source):
    return source and (source.startswith('cid:') or safe_url(source, image=True))


def uploaded_source(image, provider):
    source = image['resolved']
    if provider_image(source):
        return source
    # Outlook's native Pictures control uses a blob to display the attached
    # file. An image inserted by our HTML path never has this provider ID.
    if provider == 'outlook' and image['nativeId'] and source.startswith('blob:'):
        return source


def public_image_matches(expected, actual):
    if expected == actual:
        return True
    if not actual or not safe_url(actual, image=True):
        return False
    source = urlsplit(actual)
    intended = urlsplit(expected)
    if (source.scheme, source.netloc.casefold(), source.path or '/', source.query, source.fragment) == (
            intended.scheme, intended.netloc.casefold(), intended.path or '/', intended.query, intended.fragment):
        return True
    return source.hostname.endswith('.googleusercontent.com') and unquote(source.fragment) == expected


def upload_outlook_picture(body, marker, name, image):
    page = body.page
    pictures = page.get_by_role('button', name=OUTLOOK_PICTURES).and_(page.locator(':visible'))
    try:
        if not pictures.count():
            insert = page.get_by_role('tab', name='Insert', exact=True).and_(page.locator(':visible'))
            if insert.count() == 1:
                insert.click(timeout=5000)
                pictures.first.wait_for(state='visible', timeout=5000)
        if pictures.count() != 1:
            raise MergeError('The app could not identify one Outlook Pictures button. Open the Message or Insert ribbon and retry with a fresh draft.')
        if not evaluate(body, 'select-marker', marker=marker):
            raise MergeError('Outlook removed the location of an inline image. Open a fresh draft and try again.')
        with page.expect_file_chooser(timeout=5000) as chooser:
            pictures.click(timeout=5000)
        chooser.value.set_files({'name': name, 'mimeType': image.mime, 'buffer': base64.b64decode(image.data)})
    except BrowserTimeout as exc:
        raise MergeError('Outlook did not open its Pictures upload. Close any open menus, make sure the composer uses HTML, and open a fresh draft.') from exc


def upload_inline(body, image, attrs, index, marker, expected_count, check_stop, provider):
    name = f'inline-{image.key[:10]}.{FILE_SUFFIX[image.mime]}'
    if provider == 'outlook':
        upload_outlook_picture(body, marker, name, image)
    elif not evaluate(body, 'image', marker=marker, image={'mime': image.mime, 'data': image.data, 'name': name}):
        raise MergeError('The mail website removed the location of an inline image. Review the draft.')
    deadline = time.monotonic() + UPLOAD_WAIT
    while time.monotonic() < deadline:
        check_stop()
        images = evaluate(body, 'images')
        if len(images) == expected_count and index < len(images) and images[index]['decoded']:
            source = uploaded_source(images[index], provider)
            if not source:
                body.page.wait_for_timeout(150)
                continue
            evaluate(body, 'remove-marker', marker=marker)
            evaluate(body, 'image-style', index=index, image=attrs)
            return source
        body.page.wait_for_timeout(150)
    raise MergeError(f'The mail website did not display a finished inline upload for image {index + 1}. Review the draft before retrying.')


def write_rich_body(body, message, check_stop, provider='outlook'):
    if not body.evaluate('element => element.isContentEditable'):
        raise MergeError('The mapped body cannot accept rich text. Switch the mailbox composer to HTML and map the editable body in Website setup.')

    inline = {image.key: image for image in message.inline_images}
    markers = []
    image_number = 0
    nonce = secrets.token_hex(12)

    def replace_inline(match):
        nonlocal image_number
        index = image_number
        image_number += 1
        source = INLINE_SOURCE.search(match[0])
        if not source:
            return match[0]
        marker = f'MailMergeImage{nonce}{index}End'
        markers.append((index, marker, inline[source[1]]))
        return '<span>' + marker + '</span>'

    transport = IMAGE_TAG.sub(replace_inline, message.html)
    check_stop()
    expected = evaluate(body, 'expected-images', expectedNodes=ExpectedDraft(message.html).nodes) if image_number else []
    if len(expected) != image_number:
        raise MergeError('An image is outside the visible HTML layout. Place it inside the message or a table cell and try again.')
    if not evaluate(body, 'write', html=transport, text=message.body):
        raise MergeError('The mail website could not insert the formatted HTML. Open a fresh draft and try again.')
    uploaded = {}
    if markers:
        remote_count = image_number - len(markers)
        for count, (index, marker, image) in enumerate(markers, 1):
            check_stop()
            uploaded[index] = upload_inline(body, image, expected[index], index, marker, remote_count + count, check_stop, provider)
    return uploaded


def draft_formatting_changes(page, message):
    draft = PREPARED.get(page)
    return draft[3] if draft and draft[0] is message else ()


def verify_rich_body(body, message, uploaded=None, provider='outlook'):
    first_check = uploaded is not None
    if not first_check:
        previous = PREPARED.get(body.page)
        if previous is None or previous[0] is not message:
            raise MergeError('The formatted draft must be prepared again before sending.')
        _, uploaded, original, _ = previous

    nodes = ExpectedDraft(message.html).nodes
    result = evaluate(body, 'verify', expectedNodes=nodes)
    if first_check:
        deadline = time.monotonic() + IMAGE_LOAD_WAIT
        while (len(result['expectedImages']) == len(result['images'])
               and any(not image['loaded'] for image in result['images'])
               and time.monotonic() < deadline):
            body.page.wait_for_timeout(150)
            result = evaluate(body, 'verify', expectedNodes=nodes)
    if not first_check and result['fingerprint'] != original:
        raise MergeError('The formatted draft changed after it was prepared. Open a fresh draft to review it again.')
    changes = ()
    problems = result['problems']
    if provider in ('gmail', 'outlook'):
        changes = tuple(item for item in problems if item in REVIEWABLE_FORMATTING_CHANGES)
        problems = [item for item in problems if item not in REVIEWABLE_FORMATTING_CHANGES]
    expected = result['expectedImages']
    actual = result['images']
    if len(expected) != len(actual):
        problems.append('image count')
    else:
        for index, (wanted, found) in enumerate(zip(expected, actual)):
            source = wanted['src']
            observed = found['resolved']
            matches = uploaded.get(index) == observed if source.startswith(IMAGE_REF) else public_image_matches(source, observed)
            if not matches or any(wanted[key] is not None and wanted[key] != found[key] for key in ('alt', 'width', 'height', 'align', 'title', 'style')):
                problems.append('image source, size, or description')
                break
            if any((wanted[dimension] or '').isdigit() and found['display' + dimension.title()] > int(wanted[dimension]) + 1
                   for dimension in ('width', 'height')):
                problems.append('displayed image size')
                break
    if problems:
        raise MergeError('The mail website changed the formatted body (' + '; '.join(problems) + '). Review the draft before retrying.')
    failed = next((index for index, image in enumerate(actual, 1) if not image['loaded']), None)
    if failed is not None:
        raise MergeError(f'Image {failed} is present in the draft but did not display. Review the image before sending.')
    if first_check:
        PREPARED[body.page] = (message, uploaded, result['fingerprint'], changes)
